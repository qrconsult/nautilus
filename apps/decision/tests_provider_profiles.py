import importlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests
from cryptography.fernet import InvalidToken
from django.apps import apps as django_apps
from django.contrib.auth.models import User
from django.db import connection
from django.test import RequestFactory, TestCase

from apps.accounts.models import SystemGlobalSettings
from apps.decision.advisor import (
    NautilusAdvisorService,
    _MODELS_CACHE,
    _call_openai_compat,
)
from apps.decision.models import AdvisorCredential, LLMProviderProfile
from apps.decision.provider_probe import _redact, probe_full, probe_quick
from apps.decision.provider_registry import seed_profile_from_settings
from apps.decision.verdicts import (
    SignalVerdictService, VerdictConfigError, _call_provider,
)


class LLMProviderProfileModelTests(TestCase):
    def test_profile_stores_key_encrypted(self):
        profile = LLMProviderProfile.objects.create(
            name='NVIDIA NIM',
            kind='openai_compat',
            base_url='https://integrate.api.nvidia.com/v1',
            api_key='nvapi-secret',
            default_model='minimaxai/minimax-m3.1-flash',
        )
        profile.refresh_from_db()
        self.assertEqual(profile.api_key, 'nvapi-secret')
        self.assertTrue(profile.has_key)
        with connection.cursor() as cur:
            cur.execute(
                "SELECT api_key FROM decision_llmproviderprofile WHERE id=%s",
                [profile.pk],
            )
            raw = cur.fetchone()[0]
        self.assertTrue(str(raw).startswith('enc:v1:'))

    def test_has_key_false_for_blank_key(self):
        profile = LLMProviderProfile.objects.create(name='Без ключа', kind='openai_compat')
        self.assertFalse(profile.has_key)

    def test_active_profile_is_nullable_and_cleared_on_delete(self):
        profile = LLMProviderProfile.objects.create(name='OpenRouter', kind='openai_compat')
        settings = SystemGlobalSettings.get_settings()
        settings.active_llm_profile = profile
        settings.save()
        self.assertEqual(SystemGlobalSettings.get_settings().active_llm_profile_id, profile.pk)
        profile.delete()
        settings.refresh_from_db()
        self.assertIsNone(settings.active_llm_profile_id)


class AdvisorConfigFromProfileTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.patcher = patch(
            'apps.decision.advisor._config_path',
            return_value=Path(self.tmp) / 'advisor_config.json',
        )
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        # Окружение не должно подменять ключ профиля: тесты проверяют только БД.
        self.env_patcher = patch.dict(os.environ, {'NAUTILUS_ADVISOR_API_KEY': ''})
        self.env_patcher.start()
        self.addCleanup(self.env_patcher.stop)

    @property
    def config_path(self):
        return Path(self.tmp) / 'advisor_config.json'

    def test_active_profile_overrides_file_config(self):
        self.config_path.write_text(
            json.dumps({
                'backend': 'hermes_cli',
                'model': 'stale-model',
                'base_url': 'https://stale',
                'system_prompt': 'из файла',
            }, ensure_ascii=False),
            encoding='utf-8',
        )
        profile = LLMProviderProfile.objects.create(
            name='NVIDIA NIM', kind='openai_compat',
            base_url='https://integrate.api.nvidia.com/v1',
            api_key='nvapi-secret',
            default_model='minimaxai/minimax-m3.1-flash',
            max_tokens=4000, timeout_sec=180,
        )
        settings = SystemGlobalSettings.get_settings()
        settings.active_llm_profile = profile
        settings.save()

        cfg = NautilusAdvisorService.get_config(mask_secret=False)
        self.assertEqual(cfg['backend'], 'openai_compat')
        self.assertEqual(cfg['model'], 'minimaxai/minimax-m3.1-flash')
        self.assertEqual(cfg['base_url'], 'https://integrate.api.nvidia.com/v1')
        self.assertEqual(cfg['api_key'], 'nvapi-secret')
        self.assertEqual(cfg['max_tokens'], 4000)
        self.assertEqual(cfg['timeout_sec'], 180)
        self.assertEqual(cfg['profile_id'], profile.pk)
        # Ключи, которых нет в профиле, продолжают приходить из файла.
        self.assertEqual(cfg['system_prompt'], 'из файла')

    def test_profile_without_key_falls_back_to_advisor_credential(self):
        AdvisorCredential.set_key('sk-global')
        profile = LLMProviderProfile.objects.create(
            name='OpenRouter', kind='openai_compat',
            base_url='https://openrouter.ai/api/v1', api_key='',
        )
        settings = SystemGlobalSettings.get_settings()
        settings.active_llm_profile = profile
        settings.save()

        cfg = NautilusAdvisorService.get_config(mask_secret=False)
        self.assertEqual(cfg['api_key'], 'sk-global')

    def test_no_profile_keeps_legacy_behaviour(self):
        SystemGlobalSettings.get_settings()
        cfg = NautilusAdvisorService.get_config(mask_secret=False)
        self.assertEqual(cfg['backend'], 'quant_local')
        self.assertIsNone(cfg.get('profile_id'))

    def test_clearing_profile_reverts_to_file_config(self):
        """Отключение профиля возвращает значения из файла, а не профиля."""
        self.config_path.write_text(
            json.dumps({
                'backend': 'hermes_cli',
                'model': 'file-model',
                'base_url': 'https://file.example/v1',
            }, ensure_ascii=False),
            encoding='utf-8',
        )
        profile = LLMProviderProfile.objects.create(
            name='NVIDIA NIM', kind='openai_compat',
            base_url='https://integrate.api.nvidia.com/v1',
            api_key='nvapi-secret',
            default_model='minimaxai/minimax-m3.1-flash',
        )
        settings = SystemGlobalSettings.get_settings()
        settings.active_llm_profile = profile
        settings.save()

        NautilusAdvisorService.save_config({'system_prompt': 'x'})

        # Профиль не должен просочиться в файл ни одним своим ключом.
        on_disk = json.loads(self.config_path.read_text(encoding='utf-8'))
        for leaked in ('max_tokens', 'timeout_sec', 'profile_id', 'profile_name', 'api_key'):
            self.assertNotIn(leaked, on_disk)
        self.assertEqual(on_disk['backend'], 'hermes_cli')
        self.assertEqual(on_disk['system_prompt'], 'x')

        settings.active_llm_profile = None
        settings.save()

        cfg = NautilusAdvisorService.get_config(mask_secret=False)
        self.assertEqual(cfg['backend'], 'hermes_cli')
        self.assertEqual(cfg['model'], 'file-model')
        self.assertEqual(cfg['base_url'], 'https://file.example/v1')
        self.assertIsNone(cfg.get('profile_id'))
        self.assertIsNone(cfg.get('profile_name'))


class ListModelsDraftTests(TestCase):
    def setUp(self):
        # Сохранённая конфигурация: адрес и ключ, которые не должны уехать на
        # черновой адрес, выбранный вызывающей стороной.
        config_patcher = patch(
            'apps.decision.advisor._read_config_file',
            return_value={
                'backend': 'openai_compat',
                'base_url': 'https://saved.example/v1',
            },
        )
        config_patcher.start()
        self.addCleanup(config_patcher.stop)
        self.env_patcher = patch.dict(os.environ, {'NAUTILUS_ADVISOR_API_KEY': ''})
        self.env_patcher.start()
        self.addCleanup(self.env_patcher.stop)
        AdvisorCredential.set_key('saved-secret')
        cache_patcher = patch.dict(_MODELS_CACHE, {}, clear=True)
        cache_patcher.start()
        self.addCleanup(cache_patcher.stop)

    @patch('apps.decision.advisor.requests.get')
    def test_draft_base_url_and_key_are_used(self, mock_get):
        mock_get.return_value.json.return_value = {
            'data': [{'id': 'minimaxai/minimax-m3.1-flash'}, {'id': 'z-ai/glm-5.3-flash'}],
        }

        result = NautilusAdvisorService.list_models(
            'openai_compat', refresh=True,
            base_url='https://integrate.api.nvidia.com/v1',
            api_key='nvapi-secret',
        )

        self.assertTrue(result['ok'])
        self.assertEqual(result['models'], ['minimaxai/minimax-m3.1-flash', 'z-ai/glm-5.3-flash'])
        called_url = mock_get.call_args[0][0]
        self.assertEqual(called_url, 'https://integrate.api.nvidia.com/v1/models')
        self.assertEqual(
            mock_get.call_args[1]['headers']['Authorization'], 'Bearer nvapi-secret',
        )

    @patch('apps.decision.advisor.requests.get')
    def test_draft_base_url_does_not_send_saved_key(self, mock_get):
        """Черновой адрес без ключа: сохранённый ключ не уходит на чужой хост."""
        mock_get.return_value.json.return_value = {'data': [{'id': 'model-a'}]}

        with patch.object(
            NautilusAdvisorService, 'get_config',
            side_effect=AssertionError('черновой вызов не должен читать конфигурацию'),
        ):
            result = NautilusAdvisorService.list_models(
                'openai_compat', refresh=True, base_url='https://draft.example/v1',
            )

        self.assertTrue(result['ok'])
        self.assertEqual(mock_get.call_args[0][0], 'https://draft.example/v1/models')
        self.assertNotIn('Authorization', mock_get.call_args[1]['headers'])

    @patch('apps.decision.advisor.requests.get')
    def test_draft_key_with_saved_base_url_keeps_working(self, mock_get):
        """Обратное направление: «исправил ключ» при сохранённом адресе."""
        mock_get.return_value.json.return_value = {'data': [{'id': 'model-a'}]}

        result = NautilusAdvisorService.list_models(
            'openai_compat', refresh=True, api_key='draft-secret',
        )

        self.assertTrue(result['ok'])
        self.assertEqual(mock_get.call_args[0][0], 'https://saved.example/v1/models')
        self.assertEqual(
            mock_get.call_args[1]['headers']['Authorization'], 'Bearer draft-secret',
        )

    @patch('apps.decision.advisor.requests.get')
    def test_cache_is_keyed_by_base_url(self, mock_get):
        mock_get.return_value.json.return_value = {'data': [{'id': 'model-a'}]}
        NautilusAdvisorService.list_models(
            'openai_compat', refresh=True, base_url='https://a.example/v1', api_key='k1',
        )
        # Второй вызов без refresh: при кэше по одному backend он вернул бы
        # список первого адреса и не сходил бы на второй.
        second = NautilusAdvisorService.list_models(
            'openai_compat', refresh=False, base_url='https://b.example/v1', api_key='k2',
        )
        # Третий — повтор первого адреса: без кэша он снова сходил бы в сеть,
        # поэтому проверяем ещё и попадание в кэш.
        third = NautilusAdvisorService.list_models(
            'openai_compat', refresh=False, base_url='https://a.example/v1', api_key='k1',
        )
        urls = [c[0][0] for c in mock_get.call_args_list]
        self.assertEqual(urls, ['https://a.example/v1/models', 'https://b.example/v1/models'])
        self.assertEqual(mock_get.call_count, 2)
        self.assertFalse(second['cached'])
        self.assertTrue(third['cached'])

    @patch('apps.decision.advisor.requests.get')
    def test_http_error_reports_reason_without_key(self, mock_get):
        mock_get.return_value.raise_for_status.side_effect = requests.HTTPError(
            '401 Client Error: Unauthorized for url: https://draft.example/v1/models'
        )

        result = NautilusAdvisorService.list_models(
            'openai_compat', refresh=True,
            base_url='https://draft.example/v1', api_key='draft-secret',
        )

        self.assertFalse(result['ok'])
        self.assertEqual(result['models'], [])
        self.assertIn('401', result['detail'])
        self.assertNotIn('draft-secret', result['detail'])
        self.assertNotIn('saved-secret', result['detail'])


class ProviderProbeTests(TestCase):
    def setUp(self):
        # SSRF fail-closed validation now runs before any outbound request.
        # Tests use fake domains (x.example) that cannot resolve in a sandbox,
        # so mock the validator to pass. Tests that verify refusal behavior
        # (non-openai kind, missing base_url) fail before URL validation and
        # are unaffected by this mock.
        patcher = patch(
            'apps.decision.provider_probe.is_safe_public_http_url',
            return_value=True,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    @patch('apps.decision.provider_probe.requests.get')
    def test_quick_reports_models_and_elapsed(self, mock_get):
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {'data': [{'id': 'm1'}, {'id': 'm2'}]}

        result = probe_quick({
            'kind': 'openai_compat', 'base_url': 'https://x.example/v1',
            'api_key': 'k', 'timeout_sec': 5,
        })
        self.assertTrue(result['ok'])
        self.assertEqual(result['models'], ['m1', 'm2'])
        self.assertIn('2', result['detail'])

    @patch('apps.decision.provider_probe.requests.get')
    def test_quick_reports_http_error_text(self, mock_get):
        mock_get.return_value.status_code = 401
        mock_get.return_value.text = '{"error":"invalid key"}'

        result = probe_quick({'kind': 'openai_compat', 'base_url': 'https://x.example/v1', 'api_key': 'bad'})
        self.assertFalse(result['ok'])
        self.assertIn('401', result['detail'])

    @patch('apps.decision.provider_probe.requests.post')
    def test_full_reports_answer_and_elapsed(self, mock_post):
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {
            'choices': [{'message': {'content': 'ok'}}],
        }

        result = probe_full({
            'kind': 'openai_compat', 'base_url': 'https://x.example/v1',
            'api_key': 'k', 'default_model': 'm1', 'max_tokens': 4000, 'timeout_sec': 5,
        })
        self.assertTrue(result['ok'])
        self.assertEqual(result['answer'], 'ok')
        self.assertGreaterEqual(result['elapsed_sec'], 0)
        self.assertFalse(result['reasoning_only'])

    @patch('apps.decision.provider_probe.requests.post')
    def test_full_flags_reasoning_only_empty_content(self, mock_post):
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {
            'choices': [{'message': {'content': '', 'reasoning_content': 'думал долго'}}],
        }

        result = probe_full({
            'kind': 'openai_compat', 'base_url': 'https://x.example/v1',
            'api_key': 'k', 'default_model': 'm1', 'max_tokens': 32, 'timeout_sec': 5,
        })
        self.assertFalse(result['ok'])
        self.assertTrue(result['reasoning_only'])
        self.assertIn('рассужд', result['detail'])

    @patch('apps.decision.provider_probe.requests.post')
    def test_full_reports_timeout(self, mock_post):
        import requests as real_requests

        mock_post.side_effect = real_requests.Timeout('read timed out')

        result = probe_full({
            'kind': 'openai_compat', 'base_url': 'https://x.example/v1',
            'api_key': 'k', 'default_model': 'm1', 'timeout_sec': 5,
        })
        self.assertFalse(result['ok'])
        self.assertIn('таймаут', result['detail'].lower())

    @patch('apps.decision.provider_probe.requests.post')
    def test_full_never_leaks_api_key_into_detail(self, mock_post):
        """Провайдер вернул ключ в теле ошибки — в интерфейс он попасть не должен."""
        mock_post.return_value.status_code = 401
        mock_post.return_value.text = '{"error":"invalid api key nvapi-secret"}'

        result = probe_full({
            'kind': 'openai_compat', 'base_url': 'https://x.example/v1',
            'api_key': 'nvapi-secret', 'default_model': 'm1', 'timeout_sec': 5,
        })
        self.assertFalse(result['ok'])
        self.assertIn('401', result['detail'])
        self.assertNotIn('nvapi-secret', result['detail'])
        for value in result.values():
            self.assertNotIn('nvapi-secret', str(value))

    @patch('apps.decision.provider_probe.requests.post')
    def test_full_sends_minimum_max_tokens(self, mock_post):
        """Маленький лимит из профиля не должен давать ложный вердикт."""
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {
            'choices': [{'message': {'content': 'ok'}}],
        }

        probe_full({
            'kind': 'openai_compat', 'base_url': 'https://x.example/v1',
            'api_key': 'k', 'default_model': 'm1', 'max_tokens': 32, 'timeout_sec': 5,
        })

        body = mock_post.call_args[1]['json']
        self.assertEqual(body['max_tokens'], 200)
        self.assertEqual(body['model'], 'm1')
        self.assertEqual(body['messages'], [{'role': 'user', 'content': 'Ответь ровно: ok'}])

    @patch('apps.decision.provider_probe.requests.get')
    def test_quick_refuses_non_openai_kind(self, mock_get):
        """Gemini/Anthropic: запрос не отправляем, честно сообщаем об ограничении."""
        for kind in ('google', 'anthropic'):
            with self.subTest(kind=kind):
                result = probe_quick({
                    'kind': kind, 'base_url': 'https://x.example/v1',
                    'api_key': 'k', 'timeout_sec': 5,
                })
                self.assertFalse(result['ok'])
                self.assertEqual(result['mode'], 'quick')
                self.assertEqual(result['models'], [])
                self.assertEqual(result['elapsed_sec'], 0.0)
                self.assertEqual(
                    result['detail'],
                    'Тест подключения поддерживает только OpenAI-совместимые провайдеры.',
                )
        mock_get.assert_not_called()

    @patch('apps.decision.provider_probe.requests.post')
    def test_full_refuses_non_openai_kind(self, mock_post):
        for kind in ('google', 'anthropic'):
            with self.subTest(kind=kind):
                result = probe_full({
                    'kind': kind, 'base_url': 'https://x.example/v1',
                    'api_key': 'k', 'default_model': 'm1', 'timeout_sec': 5,
                })
                self.assertFalse(result['ok'])
                self.assertEqual(result['mode'], 'full')
                self.assertEqual(result['answer'], '')
                self.assertFalse(result['reasoning_only'])
                self.assertEqual(result['elapsed_sec'], 0.0)
                self.assertEqual(
                    result['detail'],
                    'Тест подключения поддерживает только OpenAI-совместимые провайдеры.',
                )
        mock_post.assert_not_called()

    @patch('apps.decision.provider_probe.requests.post')
    def test_full_scrubs_key_from_answer(self, mock_post):
        """Ответ модели может содержать ключ — в интерфейс он уходить не должен."""
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {
            'choices': [{'message': {'content': 'ключ nvapi-secret принят, ответ: ok'}}],
        }

        result = probe_full({
            'kind': 'openai_compat', 'base_url': 'https://x.example/v1',
            'api_key': 'nvapi-secret', 'default_model': 'm1', 'timeout_sec': 5,
        })

        self.assertTrue(result['ok'])
        self.assertNotIn('nvapi-secret', result['answer'])
        self.assertIn('ответ: ok', result['answer'])
        for value in result.values():
            self.assertNotIn('nvapi-secret', str(value))

    @patch('apps.decision.provider_probe.requests.get')
    def test_quick_timeout_is_capped_by_profile(self, mock_get):
        """Сохранённый профиль несёт timeout_sec=180 — быстрый режим не должен ждать столько."""
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {'data': [{'id': 'm1'}]}

        probe_quick({
            'kind': 'openai_compat', 'base_url': 'https://x.example/v1',
            'api_key': 'k', 'timeout_sec': 180,
        })

        self.assertEqual(mock_get.call_args[1]['timeout'], 15)

    @patch('apps.decision.provider_probe.requests.get')
    def test_quick_timeout_respects_shorter_profile(self, mock_get):
        """Короткий таймаут профиля применяется как есть, а не поднимается до 15 с."""
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {'data': [{'id': 'm1'}]}

        probe_quick({
            'kind': 'openai_compat', 'base_url': 'https://x.example/v1',
            'api_key': 'k', 'timeout_sec': 5,
        })

        self.assertEqual(mock_get.call_args[1]['timeout'], 5)

    def test_redact_masks_short_key(self):
        """detail и логи маскируют ключ любой длины: 7-символьный токен шлюза тоже."""
        result = _redact('ошибка: неверный mytoken', {'api_key': 'mytoken'})

        self.assertIn('***', result)
        self.assertNotIn('mytoken', result)

    @patch('apps.decision.provider_probe.requests.get')
    def test_quick_refuses_key_without_base_url(self, mock_get):
        """Ключ без адреса не должен уехать на публичный адрес OpenAI."""
        result = probe_quick({'kind': 'openai_compat', 'api_key': 'nvapi-secret', 'base_url': ''})

        self.assertFalse(result['ok'])
        self.assertEqual(result['detail'], 'Не задан base_url.')
        mock_get.assert_not_called()

    @patch('apps.decision.provider_probe.requests.post')
    def test_full_refuses_key_without_base_url(self, mock_post):
        result = probe_full({
            'kind': 'openai_compat', 'api_key': 'nvapi-secret', 'base_url': '   ',
            'default_model': 'm1', 'timeout_sec': 5,
        })

        self.assertFalse(result['ok'])
        self.assertEqual(result['detail'], 'Не задан base_url.')
        self.assertFalse(result['reasoning_only'])
        mock_post.assert_not_called()

    @patch('apps.decision.provider_probe.requests.post')
    def test_full_flags_finish_reason_length(self, mock_post):
        """Обрыв по лимиту без reasoning_content — тоже отдельный исход."""
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {
            'choices': [{'message': {'content': ''}, 'finish_reason': 'length'}],
        }

        result = probe_full({
            'kind': 'openai_compat', 'base_url': 'https://x.example/v1',
            'api_key': 'k', 'default_model': 'm1', 'max_tokens': 4000, 'timeout_sec': 5,
        })

        self.assertFalse(result['ok'])
        self.assertTrue(result['reasoning_only'])
        self.assertIn('лимит', result['detail'].lower())

    @patch('apps.decision.provider_probe.requests.get')
    def test_quick_reports_timeout(self, mock_get):
        import requests as real_requests

        mock_get.side_effect = real_requests.Timeout('connect timed out')

        result = probe_quick({
            'kind': 'openai_compat', 'base_url': 'https://x.example/v1',
            'api_key': 'k', 'timeout_sec': 5,
        })

        self.assertFalse(result['ok'])
        self.assertTrue(result['detail'].startswith('Таймаут'))
        self.assertEqual(result['models'], [])

    @patch('apps.decision.provider_probe.requests.get')
    @patch('apps.decision.provider_probe.requests.post')
    def test_empty_spec_does_not_raise(self, mock_post, mock_get):
        """Спецификация без ключей: обе функции обязаны вернуть результат, не упасть."""
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {'data': []}
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {'choices': []}

        quick = probe_quick({})
        full = probe_full({})

        self.assertTrue(quick['ok'])
        self.assertEqual(quick['mode'], 'quick')
        self.assertEqual(quick['models'], [])
        # Пустая спецификация — не отказ: запрос уходит, провайдер отвечает пустотой.
        mock_post.assert_called_once()
        self.assertFalse(full['ok'])
        self.assertEqual(full['mode'], 'full')
        self.assertEqual(full['answer'], '')
        self.assertFalse(full['reasoning_only'])
        self.assertIn('Провайдер вернул пустой ответ', full['detail'])


class OpenAiCompatLimitsTests(TestCase):
    def _prepare(self, mock_urlopen):
        mock_resp = mock_urlopen.return_value.__enter__.return_value
        mock_resp.read.return_value = json.dumps({
            'choices': [{'message': {'content': 'ok'}}],
        }).encode('utf-8')
        return mock_resp

    @patch('urllib.request.urlopen')
    def test_max_tokens_and_timeout_are_forwarded(self, mock_urlopen):
        self._prepare(mock_urlopen)

        _call_openai_compat(
            'https://x.example/v1', 'k', 'm1',
            [{'role': 'user', 'content': 'hi'}],
            max_tokens=4000, timeout_sec=180,
        )

        request_obj = mock_urlopen.call_args[0][0]
        body = json.loads(request_obj.data.decode('utf-8'))
        self.assertEqual(body['max_tokens'], 4000)
        self.assertEqual(mock_urlopen.call_args[1]['timeout'], 180)

    @patch('urllib.request.urlopen')
    def test_max_tokens_none_is_omitted(self, mock_urlopen):
        self._prepare(mock_urlopen)

        _call_openai_compat(
            'https://x.example/v1', 'k', 'm1',
            [{'role': 'user', 'content': 'hi'}],
            max_tokens=None, timeout_sec=180,
        )

        body = json.loads(mock_urlopen.call_args[0][0].data.decode('utf-8'))
        self.assertNotIn('max_tokens', body)

    @patch('urllib.request.urlopen')
    def test_max_tokens_zero_is_omitted(self, mock_urlopen):
        """0 и '0' не должны уезжать шлюзу: часть из них отвергает такой запрос."""
        for value in (0, '0', '-5', 'abc'):
            with self.subTest(max_tokens=value):
                self._prepare(mock_urlopen)
                _call_openai_compat(
                    'https://x.example/v1', 'k', 'm1',
                    [{'role': 'user', 'content': 'hi'}],
                    max_tokens=value, timeout_sec=180,
                )
                body = json.loads(mock_urlopen.call_args[0][0].data.decode('utf-8'))
                self.assertNotIn('max_tokens', body)

    @patch('urllib.request.urlopen')
    def test_timeout_none_falls_back_to_180(self, mock_urlopen):
        """timeout=None не должен превращаться в timeout=0 (неблокирующий вызов)."""
        self._prepare(mock_urlopen)

        _call_openai_compat(
            'https://x.example/v1', 'k', 'm1',
            [{'role': 'user', 'content': 'hi'}],
            max_tokens=4000, timeout_sec=None,
        )

        self.assertEqual(mock_urlopen.call_args[1]['timeout'], 180)

    @patch('urllib.request.urlopen')
    def test_timeout_string_is_coerced(self, mock_urlopen):
        """Файл конфигурации может отдать timeout_sec строкой."""
        self._prepare(mock_urlopen)

        _call_openai_compat(
            'https://x.example/v1', 'k', 'm1',
            [{'role': 'user', 'content': 'hi'}],
            max_tokens=4000, timeout_sec='240',
        )

        self.assertEqual(mock_urlopen.call_args[1]['timeout'], 240)

    @patch('urllib.request.urlopen')
    def test_max_tokens_infinite_is_omitted(self, mock_urlopen):
        """Бесконечность из JSON (1e400) не должна ронять вызов: ключ не уходит."""
        self._prepare(mock_urlopen)

        _call_openai_compat(
            'https://x.example/v1', 'k', 'm1',
            [{'role': 'user', 'content': 'hi'}],
            max_tokens=float('inf'), timeout_sec=180,
        )

        body = json.loads(mock_urlopen.call_args[0][0].data.decode('utf-8'))
        self.assertNotIn('max_tokens', body)

    @patch('urllib.request.urlopen')
    def test_max_tokens_float_is_truncated(self, mock_urlopen):
        """Дробное значение усекается до целого, а не отбрасывается."""
        self._prepare(mock_urlopen)

        _call_openai_compat(
            'https://x.example/v1', 'k', 'm1',
            [{'role': 'user', 'content': 'hi'}],
            max_tokens=4000.7, timeout_sec=180,
        )

        body = json.loads(mock_urlopen.call_args[0][0].data.decode('utf-8'))
        self.assertEqual(body['max_tokens'], 4000)

    @patch('urllib.request.urlopen')
    def test_timeout_bool_falls_back_to_180(self, mock_urlopen):
        """bool — не таймаут: True не должен стать таймаутом в одну секунду."""
        for value in (True, False):
            with self.subTest(timeout_sec=value):
                self._prepare(mock_urlopen)
                _call_openai_compat(
                    'https://x.example/v1', 'k', 'm1',
                    [{'role': 'user', 'content': 'hi'}],
                    max_tokens=4000, timeout_sec=value,
                )
                self.assertEqual(mock_urlopen.call_args[1]['timeout'], 180)


class VerdictCallConfigTests(TestCase):
    def test_profile_supplies_openai_compat_config(self):
        profile = LLMProviderProfile.objects.create(
            name='NVIDIA NIM', kind='openai_compat',
            base_url='https://integrate.api.nvidia.com/v1',
            api_key='nvapi-secret',
            default_model='minimaxai/minimax-m3.1-flash',
            max_tokens=4000, timeout_sec=180,
        )
        settings = SystemGlobalSettings.get_settings()
        settings.active_llm_profile = profile
        settings.save()

        cfg = SignalVerdictService.resolve_call_config(settings)
        self.assertEqual(cfg['provider'], 'openai_compat')
        self.assertEqual(cfg['base_url'], 'https://integrate.api.nvidia.com/v1')
        self.assertEqual(cfg['api_key'], 'nvapi-secret')
        self.assertEqual(cfg['model'], 'minimaxai/minimax-m3.1-flash')
        self.assertEqual(cfg['max_tokens'], 4000)
        self.assertTrue(SignalVerdictService.is_configured())

    # Патчится openai.OpenAI: _call_provider импортирует SDK внутри функции,
    # поэтому имени на уровне модуля verdicts нет.
    @patch('openai.OpenAI')
    def test_openai_compat_branch_uses_base_url_and_max_tokens(self, mock_openai):
        mock_client = mock_openai.return_value
        mock_client.chat.completions.create.return_value.choices = [
            SimpleNamespace(message=SimpleNamespace(content='{"is_approved":true}')),
        ]

        text = _call_provider(
            'openai_compat', 'm1', 'k', 'sys', 'user', 120,
            base_url='https://x.example/v1', max_tokens=4000,
        )

        self.assertEqual(text, '{"is_approved":true}')
        self.assertEqual(mock_openai.call_args[1]['base_url'], 'https://x.example/v1')
        kwargs = mock_client.chat.completions.create.call_args[1]
        self.assertEqual(kwargs['max_tokens'], 4000)

    def test_unsupported_provider_still_raises_config_error(self):
        with self.assertRaises(VerdictConfigError):
            _call_provider('local', 'm', 'k', 's', 'u', 20)

    def test_no_profile_keeps_legacy_config(self):
        """Без профиля резолвер отдаёт прежние значения и пустой адрес."""
        settings = SystemGlobalSettings.get_settings()
        settings.default_llm_provider = 'openai'
        settings.default_model_name = 'gpt-4o-mini'
        settings.ai_verdict_timeout_sec = 25
        settings.save()
        with patch('apps.decision.verdicts.AdvisorCredential.get_key', return_value=''):
            cfg = SignalVerdictService.resolve_call_config(settings)
            self.assertEqual(cfg['provider'], 'openai')
            self.assertEqual(cfg['model'], 'gpt-4o-mini')
            self.assertEqual(cfg['api_key'], '')
            self.assertEqual(cfg['base_url'], '')
            self.assertIsNone(cfg['max_tokens'])
            self.assertEqual(cfg['timeout_sec'], 25)
            self.assertIsNone(cfg['profile_id'])
            # resolve_provider обязан отдавать ровно первые три значения.
            self.assertEqual(
                SignalVerdictService.resolve_provider(settings),
                (cfg['provider'], cfg['model'], cfg['api_key']),
            )

    def test_profile_is_used_by_resolve_provider(self):
        """resolve_provider строится на resolve_call_config: расхождению неоткуда взяться."""
        profile = LLMProviderProfile.objects.create(
            name='OpenRouter', kind='openai_compat',
            base_url='https://openrouter.ai/api/v1', api_key='cret',
            default_model='z-ai/glm-5.3-flash',
        )
        settings = SystemGlobalSettings.get_settings()
        settings.default_llm_provider = 'google'
        settings.default_model_name = 'gemini-2.5-flash'
        settings.active_llm_profile = profile
        settings.save()

        cfg = SignalVerdictService.resolve_call_config(settings)
        self.assertEqual(
            SignalVerdictService.resolve_provider(settings),
            ('openai_compat', 'z-ai/glm-5.3-flash', 'cret'),
        )
        self.assertEqual(
            SignalVerdictService.resolve_provider(settings),
            (cfg['provider'], cfg['model'], cfg['api_key']),
        )

    @patch('openai.OpenAI')
    def test_openai_compat_without_base_url_refuses_to_call(self, mock_openai):
        """Пустой адрес — не повод уйти на публичный api.openai.com с чужим ключом."""
        profile = LLMProviderProfile.objects.create(
            name='Без адреса', kind='openai_compat', base_url='',
            api_key='nvapi-secret', default_model='m1',
        )
        settings = SystemGlobalSettings.get_settings()
        settings.active_llm_profile = profile
        settings.save()

        cfg = SignalVerdictService.resolve_call_config(settings)
        self.assertEqual(cfg['base_url'], '')
        self.assertFalse(SignalVerdictService.is_configured())
        with self.assertRaises(VerdictConfigError) as ctx:
            _call_provider(
                cfg['provider'], cfg['model'], cfg['api_key'], 'sys', 'user',
                cfg['timeout_sec'], base_url=cfg['base_url'], max_tokens=cfg['max_tokens'],
            )
        self.assertEqual(
            str(ctx.exception),
            'Не задан адрес API (base_url) для профиля провайдера.',
        )
        mock_openai.assert_not_called()

    @patch('openai.OpenAI')
    def test_openai_compat_omits_max_tokens_when_none(self, mock_openai):
        """None не должен уходить как "max_tokens": null — SDK такой ключ не выкидывает."""
        mock_client = mock_openai.return_value
        mock_client.chat.completions.create.return_value.choices = [
            SimpleNamespace(message=SimpleNamespace(content='ok')),
        ]

        _call_provider(
            'openai_compat', 'm1', 'k', 'sys', 'user', 120,
            base_url='https://x.example/v1', max_tokens=None,
        )

        kwargs = mock_client.chat.completions.create.call_args[1]
        self.assertNotIn('max_tokens', kwargs)

    def test_openai_compat_omits_max_tokens_on_the_wire(self):
        """Проверка на настоящей сериализации SDK: в теле запроса ключа нет."""
        import httpx
        from openai import OpenAI as real_openai_client

        bodies = []

        def handler(request):
            bodies.append(json.loads(request.content.decode('utf-8')))
            return httpx.Response(200, json={
                'id': 'chatcmpl-test', 'object': 'chat.completion', 'created': 0,
                'model': 'm1',
                'choices': [{
                    'index': 0,
                    'message': {'role': 'assistant', 'content': '{"is_approved":true}'},
                    'finish_reason': 'stop',
                }],
            })

        def factory(**kwargs):
            kwargs['http_client'] = httpx.Client(transport=httpx.MockTransport(handler))
            return real_openai_client(**kwargs)

        with patch('openai.OpenAI', side_effect=factory):
            text = _call_provider(
                'openai_compat', 'm1', 'k', 'sys', 'user', 120,
                base_url='https://x.example/v1', max_tokens=None,
            )

        self.assertEqual(text, '{"is_approved":true}')
        self.assertEqual(len(bodies), 1)
        self.assertNotIn('max_tokens', bodies[0])
        self.assertEqual(bodies[0]['temperature'], 0.2)

    def test_blank_profile_model_resolves_to_default(self):
        """Пустая модель профиля: резолвер называет умолчание, а не пустую строку."""
        profile = LLMProviderProfile.objects.create(
            name='Шлюз без модели', kind='openai_compat',
            base_url='https://x.example/v1', api_key='nvapi-secret',
            default_model='',
        )
        settings = SystemGlobalSettings.get_settings()
        settings.active_llm_profile = profile
        settings.save()

        cfg = SignalVerdictService.resolve_call_config(settings)
        self.assertEqual(cfg['model'], 'gpt-4o-mini')
        # Запись вердикта берёт модель отсюда же: расхождения с вызовом нет.
        self.assertEqual(
            SignalVerdictService.resolve_provider(settings),
            ('openai_compat', 'gpt-4o-mini', 'nvapi-secret'),
        )

    @patch('openai.OpenAI')
    def test_openai_compat_sends_the_resolved_model(self, mock_openai):
        """В вызов уходит ровно та модель, которую назвал резолвер."""
        profile = LLMProviderProfile.objects.create(
            name='Шлюз без модели', kind='openai_compat',
            base_url='https://x.example/v1', api_key='nvapi-secret',
            default_model='',
        )
        settings = SystemGlobalSettings.get_settings()
        settings.active_llm_profile = profile
        settings.save()
        cfg = SignalVerdictService.resolve_call_config(settings)

        mock_openai.return_value.chat.completions.create.return_value.choices = [
            SimpleNamespace(message=SimpleNamespace(content='ok')),
        ]
        _call_provider(
            cfg['provider'], cfg['model'], cfg['api_key'], 'sys', 'user',
            cfg['timeout_sec'], base_url=cfg['base_url'], max_tokens=cfg['max_tokens'],
        )

        kwargs = mock_openai.return_value.chat.completions.create.call_args[1]
        self.assertEqual(kwargs['model'], 'gpt-4o-mini')
        self.assertEqual(kwargs['model'], cfg['model'])


class SeedProfileTests(TestCase):
    def test_profile_without_key_is_not_activated(self):
        settings = SystemGlobalSettings.get_settings()
        settings.default_llm_provider = 'google'
        settings.default_model_name = 'gemini-2.5-flash'
        settings.save()
        AdvisorCredential.set_key('')

        seed_profile_from_settings()

        profile = LLMProviderProfile.objects.filter(kind='google').first()
        self.assertIsNotNone(profile)
        settings.refresh_from_db()
        self.assertIsNone(settings.active_llm_profile_id)

    def test_profile_with_key_is_activated(self):
        settings = SystemGlobalSettings.get_settings()
        settings.default_llm_provider = 'anthropic'
        settings.default_model_name = 'claude-3-5-haiku-20241022'
        settings.save()
        AdvisorCredential.set_key('sk-ant-test')

        seed_profile_from_settings()

        settings.refresh_from_db()
        self.assertIsNotNone(settings.active_llm_profile_id)
        self.assertEqual(settings.active_llm_profile.kind, 'anthropic')

    def test_verdict_limits_have_new_defaults(self):
        settings = SystemGlobalSettings.get_settings()
        self.assertEqual(settings.ai_verdict_timeout_sec, 120)
        self.assertEqual(settings.ai_verdict_budget_sec, 300)
        self.assertEqual(settings.ai_verdict_batch_size, 5)

    def test_unreadable_key_does_not_break_seed(self):
        """Нечитаемый старый секрет не роняет перенос: профиль без ключа."""
        settings = SystemGlobalSettings.get_settings()
        settings.default_llm_provider = 'google'
        settings.default_model_name = 'gemini-2.5-flash'
        settings.save()

        with patch(
            'apps.decision.models.AdvisorCredential.get_key',
            side_effect=InvalidToken,
        ):
            profile = seed_profile_from_settings()

        self.assertIsNotNone(profile)
        self.assertFalse(profile.has_key)
        settings.refresh_from_db()
        self.assertIsNone(settings.active_llm_profile_id)

    def test_seed_works_with_historical_models(self):
        """Путь миграции: исторические модели дают то же поведение."""
        settings = SystemGlobalSettings.get_settings()
        settings.default_llm_provider = 'google'
        settings.default_model_name = 'gemini-2.5-flash'
        settings.save()
        AdvisorCredential.set_key('')

        profile = seed_profile_from_settings(django_apps)

        self.assertIsNotNone(profile)
        self.assertEqual(profile.kind, 'google')
        self.assertEqual(profile.name, 'Google Gemini')
        self.assertFalse(profile.has_key)
        settings.refresh_from_db()
        self.assertIsNone(settings.active_llm_profile_id)

    def test_seed_with_historical_models_activates_profile_with_key(self):
        settings = SystemGlobalSettings.get_settings()
        settings.default_llm_provider = 'anthropic'
        settings.default_model_name = 'claude-3-5-haiku-20241022'
        settings.save()
        AdvisorCredential.set_key('sk-ant-test')

        seed_profile_from_settings(django_apps)

        settings.refresh_from_db()
        self.assertIsNotNone(settings.active_llm_profile_id)
        self.assertEqual(settings.active_llm_profile.kind, 'anthropic')


class VerdictLimitsMigrationTests(TestCase):
    """Данные обновляет только RunPython миграции 0026 — проверяем его напрямую."""

    @staticmethod
    def _migration():
        return importlib.import_module(
            'apps.accounts.migrations.0026_raise_verdict_limits',
        )

    def _row_with_old_limits(self):
        settings = SystemGlobalSettings.get_settings()
        settings.ai_verdict_timeout_sec = 20
        settings.ai_verdict_budget_sec = 60
        settings.ai_verdict_batch_size = 10
        settings.save()
        return settings

    def test_forward_raises_limits_of_existing_row(self):
        settings = self._row_with_old_limits()

        self._migration().raise_verdict_limits(django_apps, None)

        settings.refresh_from_db()
        self.assertEqual(settings.ai_verdict_timeout_sec, 120)
        self.assertEqual(settings.ai_verdict_budget_sec, 300)
        self.assertEqual(settings.ai_verdict_batch_size, 5)

    def test_reverse_restores_old_limits(self):
        settings = SystemGlobalSettings.get_settings()

        self._migration().lower_verdict_limits(django_apps, None)

        settings.refresh_from_db()
        self.assertEqual(settings.ai_verdict_timeout_sec, 20)
        self.assertEqual(settings.ai_verdict_budget_sec, 60)
        self.assertEqual(settings.ai_verdict_batch_size, 10)

    def test_no_row_is_not_created(self):
        SystemGlobalSettings.objects.all().delete()

        self._migration().raise_verdict_limits(django_apps, None)

        self.assertEqual(SystemGlobalSettings.objects.count(), 0)



class LLMProviderProfileAdminTests(TestCase):
    """Смена типа профиля в админке не должна переносить ключ между вендорами."""

    def setUp(self):
        from django.contrib import admin as django_admin
        self.user = User.objects.create_superuser('root', 'root@example.com', 'pass')
        self.model_admin = django_admin.site._registry[LLMProviderProfile]

    def _save(self, profile, changed_data):
        request = RequestFactory().post('/admin/')
        request.user = self.user
        form = SimpleNamespace(changed_data=changed_data)
        self.model_admin.save_model(request, profile, form, change=True)

    def test_kind_change_clears_key_and_active_profile(self):
        profile = LLMProviderProfile.objects.create(
            name='Gemini', kind='google', api_key='stored-google-key',
        )
        settings_obj = SystemGlobalSettings.get_settings()
        settings_obj.active_llm_profile = profile
        settings_obj.save()

        profile.kind = 'openai_compat'
        self._save(profile, ['kind'])

        profile.refresh_from_db()
        self.assertEqual(profile.api_key, '')
        self.assertIsNone(SystemGlobalSettings.get_settings().active_llm_profile_id)

    def test_rename_keeps_key(self):
        profile = LLMProviderProfile.objects.create(
            name='Gemini', kind='google', api_key='stored-google-key',
        )

        profile.name = 'Gemini 2'
        self._save(profile, ['name'])

        profile.refresh_from_db()
        self.assertEqual(profile.api_key, 'stored-google-key')

    def test_clear_active_profile_is_noop_for_inactive_profile(self):
        from apps.decision.provider_registry import clear_active_profile

        active = LLMProviderProfile.objects.create(
            name='A', kind='openai_compat', api_key='stored-key-value',
        )
        other = LLMProviderProfile.objects.create(
            name='B', kind='openai_compat', api_key='stored-key-value',
        )
        settings_obj = SystemGlobalSettings.get_settings()
        settings_obj.active_llm_profile = active
        settings_obj.save()

        self.assertFalse(clear_active_profile(other))
        self.assertEqual(
            SystemGlobalSettings.get_settings().active_llm_profile_id, active.pk,
        )

    def test_clear_active_profile_returns_true_for_active_profile(self):
        from apps.decision.provider_registry import clear_active_profile

        active = LLMProviderProfile.objects.create(
            name='A', kind='openai_compat', api_key='stored-key-value',
        )
        settings_obj = SystemGlobalSettings.get_settings()
        settings_obj.active_llm_profile = active
        settings_obj.save()

        self.assertTrue(clear_active_profile(active))
        self.assertIsNone(SystemGlobalSettings.get_settings().active_llm_profile_id)


class CliProfileSupportTests(TestCase):
    """CLI-провайдеры (OpenCode, Hermes, Antigravity agy) в реестре профилей."""

    def test_parse_model_lines_extracts_tab_separated_agy_models(self):
        from apps.decision.advisor import _parse_model_lines

        raw = (
            "Fetching available models...\n"
            "gemini-4-neon-high\tGemini 4 Neon (High)\n"
            "claude-sonnet-5-5-medium\tClaude Sonnet 5.5 (Medium)\n"
        )
        self.assertEqual(
            _parse_model_lines(raw),
            ['gemini-4-neon-high', 'claude-sonnet-5-5-medium'],
        )

    def test_call_agy_cli_attaches_print_flag_with_equals_and_strips_ansi(self):
        from apps.decision.advisor import _call_agy_cli

        fake_proc = MagicMock()
        fake_proc.poll.return_value = 0
        fake_proc.returncode = 0
        fake_proc.communicate.return_value = ('\x1b[32mOK\x1b[0m\n', '')
        with patch('apps.decision.advisor.shutil.which', return_value='C:/bin/agy.exe'), \
             patch('apps.decision.advisor.subprocess.Popen', return_value=fake_proc) as mock_popen:
            answer = _call_agy_cli('Привет', model='gemini-4-neon-high', timeout_sec=30)

        self.assertEqual(answer, 'OK')
        cmd = mock_popen.call_args.args[0]
        self.assertEqual(
            cmd[:5],
            ['C:/bin/agy.exe', '--output-format', 'text', '--disable-slash-commands', '--model'],
        )
        self.assertEqual(cmd[5], 'gemini-4-neon-high')
        self.assertEqual(cmd[6], '--print=Привет')

    def test_probe_quick_and_full_for_cli_kinds(self):
        with patch('apps.decision.provider_probe.shutil.which', return_value='C:/bin/agy.exe'), \
             patch(
                 'apps.decision.advisor.NautilusAdvisorService.list_models',
                 return_value={'ok': True, 'backend': 'agy_cli', 'models': ['m1'], 'detail': 'ok'},
             ):
            q_res = probe_quick({'kind': 'agy_cli'})
        self.assertTrue(q_res['ok'])
        self.assertEqual(q_res['models'], ['m1'])

        with patch('apps.decision.provider_probe.shutil.which', return_value=None):
            missing_q = probe_quick({'kind': 'opencode_cli'})
            missing_f = probe_full({'kind': 'hermes_cli'})
        self.assertFalse(missing_q['ok'])
        self.assertIn('не найден', missing_q['detail'])
        self.assertFalse(missing_f['ok'])
        self.assertIn('не найден', missing_f['detail'])

        with patch('apps.decision.provider_probe.shutil.which', return_value='C:/bin/agy.exe'), \
             patch('apps.decision.advisor._call_agy_cli', return_value='ok'):
            f_res = probe_full({'kind': 'agy_cli', 'default_model': 'gemini-4-neon-high'})
        self.assertTrue(f_res['ok'])
        self.assertEqual(f_res['answer'], 'ok')
        self.assertFalse(f_res['reasoning_only'])

    def test_cli_profile_does_not_configure_verdicts_and_does_not_burn_attempts(self):
        from apps.decision.verdicts import SignalVerdictService, VerdictConfigError, _call_provider

        profile = LLMProviderProfile.objects.create(
            name='AGY', kind='agy_cli', default_model='gemini-4-neon-high',
        )
        settings_obj = SystemGlobalSettings.get_settings()
        settings_obj.active_llm_profile = profile
        settings_obj.save()

        self.assertFalse(SignalVerdictService.is_configured())
        cfg = NautilusAdvisorService.get_config(mask_secret=False)
        self.assertEqual(cfg['backend'], 'agy_cli')
        self.assertEqual(cfg['api_key'], '')

        with self.assertRaises(VerdictConfigError):
            _call_provider('agy_cli', 'gemini-4-neon-high', '', 'sys', 'user', 10)
