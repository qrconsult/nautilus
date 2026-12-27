import json
import tempfile
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase

from apps.accounts.models import SystemGlobalSettings
from apps.decision.advisor import NautilusAdvisorService
from apps.decision.models import AdvisorCredential, LLMProviderProfile
from apps.execution.mvp_views import _llm_probe_spec


class AdvisorProfilesApiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('admin', password='pass', is_staff=True)
        self.client.force_login(self.user)

    def test_create_profile_never_returns_key(self):
        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({
                'action': 'create', 'name': 'NVIDIA NIM', 'kind': 'openai_compat',
                'base_url': 'https://integrate.api.nvidia.com/v1',
                'api_key': 'nvapi-secret', 'default_model': 'm1',
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertTrue(payload['ok'])
        self.assertTrue(payload['profile']['has_api_key'])
        self.assertNotIn('api_key', payload['profile'])
        self.assertNotIn('nvapi-secret', resp.content.decode('utf-8'))

    def test_activate_sets_settings(self):
        profile = LLMProviderProfile.objects.create(
            name='P', kind='openai_compat', api_key='test-key-value',
            base_url='https://provider.example/v1',
        )
        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'activate', 'profile_id': profile.pk}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(SystemGlobalSettings.get_settings().active_llm_profile_id, profile.pk)

    def test_profile_without_key_cannot_be_activated(self):
        profile = LLMProviderProfile.objects.create(name='P', kind='openai_compat')
        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'activate', 'profile_id': profile.pk}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIsNone(SystemGlobalSettings.get_settings().active_llm_profile_id)

    def test_non_staff_cannot_manage_profiles(self):
        self.client.force_login(User.objects.create_user('plain', password='pass'))
        resp = self.client.get('/api/advisor/profiles/')
        self.assertEqual(resp.status_code, 403)

    def test_models_endpoint_requires_staff(self):
        # Список моделей может дотянуться до системного ключа, поэтому
        # не-админ не должен иметь к нему доступа.
        self.client.force_login(User.objects.create_user('plain2', password='pass'))
        resp = self.client.get(
            '/api/advisor/profiles/models/',
            {'kind': 'openai_compat', 'base_url': 'https://attacker.example/v1'},
        )
        self.assertEqual(resp.status_code, 403)

    def test_update_with_empty_key_keeps_stored_key(self):
        profile = LLMProviderProfile.objects.create(
            name='P', kind='openai_compat', api_key='stored-key-value',
        )
        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({
                'action': 'update', 'profile_id': profile.pk,
                'name': 'P2', 'kind': 'openai_compat', 'api_key': '',
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        profile.refresh_from_db()
        self.assertEqual(profile.name, 'P2')
        self.assertEqual(profile.api_key, 'stored-key-value')
        self.assertTrue(resp.json()['profile']['has_api_key'])

    def test_delete_removes_profile_and_clears_active(self):
        profile = LLMProviderProfile.objects.create(
            name='P', kind='openai_compat', api_key='stored-key-value',
            base_url='https://provider.example/v1',
        )
        profile_pk = profile.pk
        settings_obj = SystemGlobalSettings.get_settings()
        settings_obj.active_llm_profile = profile
        settings_obj.save()

        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'delete', 'profile_id': profile_pk}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()['ok'])
        # Удаление жёсткое: строка исчезает вместе с ключом, иначе через
        # интерфейс нельзя стереть сохранённый секрет.
        self.assertFalse(LLMProviderProfile.objects.filter(pk=profile_pk).exists())
        self.assertIsNone(SystemGlobalSettings.get_settings().active_llm_profile_id)

    def test_delete_unknown_profile_returns_404(self):
        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'delete', 'profile_id': 999999}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 404)

    def test_delete_inactive_profile_leaves_active_profile_untouched(self):
        active = LLMProviderProfile.objects.create(
            name='A', kind='openai_compat', api_key='stored-key-value',
            base_url='https://a.example/v1', default_model='a-model',
        )
        inactive = LLMProviderProfile.objects.create(
            name='B', kind='openai_compat', is_active=False,
        )
        inactive_pk = inactive.pk
        settings_obj = SystemGlobalSettings.get_settings()
        settings_obj.active_llm_profile = active
        settings_obj.save()

        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'delete', 'profile_id': inactive_pk}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(LLMProviderProfile.objects.filter(pk=inactive_pk).exists())
        active.refresh_from_db()
        self.assertTrue(active.is_active)
        self.assertEqual(
            SystemGlobalSettings.get_settings().active_llm_profile_id, active.pk,
        )

    def test_list_profiles_never_returns_key(self):
        LLMProviderProfile.objects.create(
            name='P', kind='openai_compat', api_key='stored-key-value',
        )
        resp = self.client.get('/api/advisor/profiles/')
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn('stored-key-value', resp.content.decode('utf-8'))
        profile = resp.json()['profiles'][0]
        self.assertNotIn('api_key', profile)
        self.assertTrue(profile['has_api_key'])

    def test_models_draft_address_does_not_get_saved_key(self):
        # Черновой адрес без чернового ключа — запрос без Authorization:
        # сохранённый ключ на чужой хост не подставляется.
        profile = LLMProviderProfile.objects.create(
            name='P', kind='openai_compat', api_key='stored-key-value',
            base_url='https://saved.example/v1',
        )
        with mock.patch(
            'apps.execution.mvp_views.NautilusAdvisorService.list_models',
            return_value={'ok': True, 'backend': 'openai_compat', 'models': [], 'detail': ''},
        ) as patched:
            resp = self.client.get(
                '/api/advisor/profiles/models/',
                {
                    'profile_id': profile.pk,
                    'kind': 'openai_compat',
                    'base_url': 'https://attacker.example/v1',
                },
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            patched.call_args.kwargs['base_url'], 'https://attacker.example/v1',
        )
        self.assertIsNone(patched.call_args.kwargs['api_key'])
        self.assertNotIn('stored-key-value', resp.content.decode('utf-8'))

    def test_models_draft_address_without_profile_has_no_key(self):
        # Тот же случай без profile_id: ключ взять неоткуда, кроме query.
        with mock.patch(
            'apps.execution.mvp_views.NautilusAdvisorService.list_models',
            return_value={'ok': True, 'backend': 'openai_compat', 'models': [], 'detail': ''},
        ) as patched:
            resp = self.client.get(
                '/api/advisor/profiles/models/',
                {'kind': 'openai_compat', 'base_url': 'https://attacker.example/v1'},
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            patched.call_args.kwargs['base_url'], 'https://attacker.example/v1',
        )
        self.assertIsNone(patched.call_args.kwargs['api_key'])

    def test_models_post_accepts_draft_key_from_body(self):
        # Черновой ключ принимается только телом: строка запроса попадает
        # в журналы доступа сервера.
        with mock.patch(
            'apps.execution.mvp_views.NautilusAdvisorService.list_models',
            return_value={'ok': True, 'backend': 'openai_compat', 'models': [], 'detail': ''},
        ) as patched:
            resp = self.client.post(
                '/api/advisor/profiles/models/',
                data=json.dumps({
                    'kind': 'openai_compat',
                    'base_url': 'https://draft.example/v1',
                    'api_key': 'draft-key-value',
                    'refresh': 1,
                }),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            patched.call_args.kwargs['base_url'], 'https://draft.example/v1',
        )
        self.assertEqual(patched.call_args.kwargs['api_key'], 'draft-key-value')
        self.assertTrue(patched.call_args.kwargs['refresh'])
        self.assertNotIn('draft-key-value', resp.content.decode('utf-8'))

    def test_models_get_ignores_api_key_from_query_string(self):
        # Регрессионный пин: GET не читает ключ из строки запроса вовсе,
        # даже если он там оказался.
        with mock.patch(
            'apps.execution.mvp_views.NautilusAdvisorService.list_models',
            return_value={'ok': True, 'backend': 'openai_compat', 'models': [], 'detail': ''},
        ) as patched:
            resp = self.client.get(
                '/api/advisor/profiles/models/',
                {
                    'kind': 'openai_compat',
                    'base_url': 'https://draft.example/v1',
                    'api_key': 'query-key-value',
                },
            )
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(patched.call_args.kwargs['api_key'])
        self.assertNotIn('query-key-value', resp.content.decode('utf-8'))

    def test_models_post_requires_staff(self):
        self.client.force_login(User.objects.create_user('plain5', password='pass'))
        resp = self.client.post(
            '/api/advisor/profiles/models/',
            data=json.dumps({'kind': 'openai_compat', 'base_url': 'https://x.example/v1'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 403)

    def test_models_put_is_rejected(self):
        resp = self.client.put(
            '/api/advisor/profiles/models/',
            data=json.dumps({'kind': 'openai_compat'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 405)

    def test_models_post_coerces_boolean_refresh(self):
        # JSON `true` приходит как bool: str(True) — 'True', и без приведения
        # к нижнему регистру флаг молча терялся.
        with mock.patch(
            'apps.execution.mvp_views.NautilusAdvisorService.list_models',
            return_value={'ok': True, 'backend': 'openai_compat', 'models': [], 'detail': ''},
        ) as patched:
            resp = self.client.post(
                '/api/advisor/profiles/models/',
                data=json.dumps({
                    'kind': 'openai_compat',
                    'base_url': 'https://draft.example/v1',
                    'refresh': True,
                }),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(patched.call_args.kwargs['refresh'])

    def test_models_saved_kind_change_without_key_is_rejected(self):
        # Сохранённый профиль google, тип в теле переключён на openai_compat,
        # нового ключа нет и адрес не передан: сервер взял бы сохранённый
        # ключ Google и отправил его на публичный адрес OpenAI.
        profile = LLMProviderProfile.objects.create(
            name='Gemini', kind='google', api_key='stored-google-key',
        )
        with mock.patch(
            'apps.execution.mvp_views.NautilusAdvisorService.list_models',
            return_value={'ok': True, 'backend': 'openai_compat', 'models': [], 'detail': ''},
        ) as patched:
            resp = self.client.post(
                '/api/advisor/profiles/models/',
                data=json.dumps({
                    'kind': 'openai_compat',
                    'profile_id': profile.pk,
                }),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json()['error'],
            'Тип провайдера изменён, но профиль не сохранён. '
            'Сохраните профиль, затем повторите.',
        )
        self.assertFalse(patched.called)
        self.assertNotIn('stored-google-key', resp.content.decode('utf-8'))

    def test_models_saved_kind_change_with_draft_base_url_is_allowed(self):
        # С черновым адресом сохранённый ключ не используется вообще,
        # поэтому «бесключевой» сценарий остаётся разрешённым.
        profile = LLMProviderProfile.objects.create(
            name='Gemini', kind='google', api_key='stored-google-key',
        )
        with mock.patch(
            'apps.execution.mvp_views.NautilusAdvisorService.list_models',
            return_value={'ok': True, 'backend': 'openai_compat', 'models': [], 'detail': ''},
        ) as patched:
            resp = self.client.post(
                '/api/advisor/profiles/models/',
                data=json.dumps({
                    'kind': 'openai_compat',
                    'profile_id': profile.pk,
                    'base_url': 'https://ollama.example/v1',
                }),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            patched.call_args.kwargs['base_url'], 'https://ollama.example/v1',
        )
        self.assertIsNone(patched.call_args.kwargs['api_key'])
        self.assertNotIn('stored-google-key', resp.content.decode('utf-8'))

    def test_models_typed_key_reaches_outbound_authorization_header(self):
        # Ключ из тела заменяет сохранённый и без чернового адреса. Проверяем
        # именно исходящий запрос: у google/anthropic список моделей берёт ключ
        # из конфигурации, а не из аргумента, поэтому перенос ключа виден
        # только у openai_compat — там ключ действительно уходит в заголовок.
        profile = LLMProviderProfile.objects.create(
            name='NVIDIA', kind='openai_compat', api_key='stored-nvidia-key',
            base_url='https://provider.example/v1',
        )
        reply = mock.MagicMock()
        reply.raise_for_status.return_value = None
        reply.json.return_value = {'data': [{'id': 'model-one'}]}
        with mock.patch(
            'apps.decision.advisor.requests.get', return_value=reply,
        ) as patched:
            resp = self.client.post(
                '/api/advisor/profiles/models/',
                data=json.dumps({
                    'kind': 'openai_compat', 'profile_id': profile.pk,
                    'api_key': 'typed-key-value', 'refresh': 1,
                }),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            patched.call_args.args[0], 'https://provider.example/v1/models',
        )
        self.assertEqual(
            patched.call_args.kwargs['headers'],
            {'Authorization': 'Bearer typed-key-value'},
        )
        self.assertEqual(resp.json()['models'], ['model-one'])
        self.assertNotIn('stored-nvidia-key', resp.content.decode('utf-8'))

    def test_models_keyless_profile_kind_change_is_allowed(self):
        # У профиля нет ключа — переносить нечего, и запрет не нужен.
        profile = LLMProviderProfile.objects.create(
            name='Local', kind='openai_compat',
        )
        with mock.patch(
            'apps.execution.mvp_views.NautilusAdvisorService.list_models',
            return_value={'ok': True, 'backend': 'google', 'models': [], 'detail': ''},
        ) as patched:
            resp = self.client.post(
                '/api/advisor/profiles/models/',
                data=json.dumps({'kind': 'google', 'profile_id': profile.pk}),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(patched.called)

    def test_test_endpoint_saved_kind_change_without_key_is_rejected(self):
        profile = LLMProviderProfile.objects.create(
            name='Gemini', kind='google', api_key='stored-google-key',
        )
        with mock.patch('apps.execution.mvp_views.probe_quick') as patched:
            resp = self.client.post(
                '/api/advisor/profiles/test/',
                data=json.dumps({
                    'mode': 'quick', 'kind': 'openai_compat',
                    'profile_id': profile.pk,
                }),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(patched.called)
        self.assertNotIn('stored-google-key', resp.content.decode('utf-8'))

    def test_update_kind_change_without_key_clears_stored_key(self):
        # Ключ одного вендора не переносится на хост другого: при смене типа
        # без нового ключа сохранённый стирается.
        profile = LLMProviderProfile.objects.create(
            name='Gemini', kind='google', api_key='stored-google-key',
        )
        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({
                'action': 'update', 'profile_id': profile.pk,
                'name': 'Gemini', 'kind': 'openai_compat',
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()['profile']['has_api_key'])
        profile.refresh_from_db()
        self.assertEqual(profile.api_key, '')
        self.assertEqual(profile.kind, 'openai_compat')

    def test_update_kind_change_with_new_key_stores_it(self):
        profile = LLMProviderProfile.objects.create(
            name='Gemini', kind='google', api_key='stored-google-key',
        )
        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({
                'action': 'update', 'profile_id': profile.pk,
                'name': 'Gemini', 'kind': 'openai_compat',
                'api_key': 'new-openai-key',
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()['profile']['has_api_key'])
        profile.refresh_from_db()
        self.assertEqual(profile.api_key, 'new-openai-key')

    def test_update_kind_change_without_key_on_active_profile_clears_active(self):
        profile = LLMProviderProfile.objects.create(
            name='Gemini', kind='google', api_key='stored-google-key',
        )
        settings_obj = SystemGlobalSettings.get_settings()
        settings_obj.active_llm_profile = profile
        settings_obj.save()

        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({
                'action': 'update', 'profile_id': profile.pk,
                'name': 'Gemini', 'kind': 'openai_compat',
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(SystemGlobalSettings.get_settings().active_llm_profile_id)
        self.assertIsNone(
            NautilusAdvisorService.get_config(mask_secret=False)['profile_id'],
        )

    def test_update_without_kind_change_keeps_stored_key(self):
        # Контроль: смена одного названия ключ не трогает.
        profile = LLMProviderProfile.objects.create(
            name='Gemini', kind='google', api_key='stored-google-key',
        )
        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({
                'action': 'update', 'profile_id': profile.pk,
                'name': 'Gemini 2', 'kind': 'google',
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        profile.refresh_from_db()
        self.assertEqual(profile.api_key, 'stored-google-key')

    def test_template_kind_change_guard_ignores_typed_key(self):
        # Пин на шаблон: набранный ключ не должен снимать запрет — сервер его
        # в этой ветке игнорирует, поэтому «ввёл ключ» ничего не разрешает.
        source = Path(settings.BASE_DIR, 'templates', 'advisor.html').read_text(encoding='utf-8')
        start = source.index('function savedKindChanged')
        body = source[start:start + 600]
        self.assertNotIn('form.api_key', body)
        # Текст константы разбит на две JS-строки, поэтому проверяем половины.
        self.assertIn('Тип провайдера изменён, но профиль не сохранён. ', source)
        self.assertIn('Сохраните профиль, затем повторите.', source)
        self.assertNotIn('Сохраните профиль или введите ключ для нового типа', source)

    def test_config_post_with_action_test_consumes_active_profile_id(self):
        # Заявка страницы вынимается из тела до ветки `test`, поэтому не
        # может протечь ни в ответ, ни в проверку подключения.
        resp = self.client.post(
            '/api/advisor/config/',
            data=json.dumps({
                'action': 'test',
                'backend': 'quant_local',
                'active_profile_id': 42,
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn('active_profile_id', resp.json())

    def test_test_endpoint_requires_staff(self):
        self.client.force_login(User.objects.create_user('plain3', password='pass'))
        resp = self.client.post(
            '/api/advisor/profiles/test/',
            data=json.dumps({'mode': 'quick', 'kind': 'openai_compat'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 403)

    def test_test_endpoint_fills_spec_from_profile(self):
        profile = LLMProviderProfile.objects.create(
            name='P', kind='openai_compat', api_key='stored-key-value',
            base_url='https://provider.example/v1', default_model='m1',
        )
        probe_result = {
            'ok': True, 'mode': 'quick', 'elapsed_sec': 0.1, 'models': ['m1'], 'detail': 'ok',
        }
        with mock.patch(
            'apps.execution.mvp_views.probe_quick', return_value=probe_result,
        ) as patched:
            resp = self.client.post(
                '/api/advisor/profiles/test/',
                data=json.dumps({'mode': 'quick', 'profile_id': profile.pk}),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()['ok'])
        spec = patched.call_args.args[0]
        self.assertEqual(spec['base_url'], 'https://provider.example/v1')
        self.assertEqual(spec['api_key'], 'stored-key-value')
        self.assertEqual(spec['default_model'], 'm1')

    def test_test_endpoint_full_mode_uses_probe_full(self):
        probe_result = {
            'ok': True, 'mode': 'full', 'elapsed_sec': 1.2,
            'answer': 'ok', 'detail': 'ok', 'reasoning_only': False,
        }
        with mock.patch(
            'apps.execution.mvp_views.probe_full', return_value=probe_result,
        ) as patched:
            resp = self.client.post(
                '/api/advisor/profiles/test/',
                data=json.dumps({
                    'mode': 'full', 'kind': 'openai_compat',
                    'base_url': 'https://provider.example/v1',
                }),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['mode'], 'full')
        self.assertTrue(patched.called)

    def test_test_endpoint_draft_address_does_not_get_profile_key(self):
        # Черновой адрес в теле — ключ только из тела, сохранённый не уходит.
        profile = LLMProviderProfile.objects.create(
            name='P', kind='openai_compat', api_key='stored-key-value',
            base_url='https://saved.example/v1',
        )
        probe_result = {
            'ok': False, 'mode': 'quick', 'elapsed_sec': 0.0, 'models': [], 'detail': 'нет',
        }
        with mock.patch(
            'apps.execution.mvp_views.probe_quick', return_value=probe_result,
        ) as patched:
            resp = self.client.post(
                '/api/advisor/profiles/test/',
                data=json.dumps({
                    'mode': 'quick', 'profile_id': profile.pk,
                    'base_url': 'https://attacker.example/v1',
                }),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 200)
        spec = patched.call_args.args[0]
        self.assertEqual(spec['base_url'], 'https://attacker.example/v1')
        self.assertFalse(spec['api_key'])
        self.assertNotIn('stored-key-value', resp.content.decode('utf-8'))

    def test_update_deactivating_active_profile_clears_settings(self):
        profile = LLMProviderProfile.objects.create(name='P', kind='openai_compat')
        settings_obj = SystemGlobalSettings.get_settings()
        settings_obj.active_llm_profile = profile
        settings_obj.save()
        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({
                'action': 'update', 'profile_id': profile.pk,
                'name': 'P', 'is_active': False,
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(SystemGlobalSettings.get_settings().active_llm_profile_id)

    def test_unknown_action_returns_400(self):
        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'bogus'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 400)

    def test_clearing_key_of_active_profile_clears_settings(self):
        # Активный профиль без ключа перестаёт быть системным: иначе советник
        # подставит чужой ключ из AdvisorCredential на адрес этого профиля.
        profile = LLMProviderProfile.objects.create(
            name='P', kind='openai_compat', api_key='stored-key-value',
            base_url='https://provider.example/v1',
        )
        activate = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'activate', 'profile_id': profile.pk}),
            content_type='application/json',
        )
        self.assertEqual(activate.status_code, 200)
        self.assertEqual(
            SystemGlobalSettings.get_settings().active_llm_profile_id, profile.pk,
        )

        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({
                'action': 'update', 'profile_id': profile.pk,
                'name': 'P', 'clear_api_key': True,
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()['profile']['has_api_key'])
        profile.refresh_from_db()
        self.assertFalse(profile.has_key)
        self.assertIsNone(SystemGlobalSettings.get_settings().active_llm_profile_id)
        self.assertIsNone(
            NautilusAdvisorService.get_config(mask_secret=False)['profile_id'],
        )

    def test_activate_rejects_key_without_base_url(self):
        profile = LLMProviderProfile.objects.create(
            name='NVIDIA', kind='openai_compat', api_key='stored-key-value',
        )
        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'activate', 'profile_id': profile.pk}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            resp.json()['error'], 'Укажите адрес API (base_url) перед активацией.',
        )
        self.assertIsNone(SystemGlobalSettings.get_settings().active_llm_profile_id)

        profile.base_url = 'https://provider.example/v1'
        profile.save()
        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'activate', 'profile_id': profile.pk}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            SystemGlobalSettings.get_settings().active_llm_profile_id, profile.pk,
        )

    def test_activate_google_profile_without_base_url(self):
        # У Gemini и Anthropic адрес не используется: резолвер и тест
        # провайдера его игнорируют. Требовать его значило бы сделать такие
        # профили неактивируемыми — поле скрыто в форме.
        profile = LLMProviderProfile.objects.create(
            name='Gemini', kind='google', api_key='stored-key-value',
        )
        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'activate', 'profile_id': profile.pk}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            SystemGlobalSettings.get_settings().active_llm_profile_id, profile.pk,
        )
        profile.refresh_from_db()
        self.assertTrue(profile.is_active)

    def test_activate_anthropic_profile_without_base_url(self):
        profile = LLMProviderProfile.objects.create(
            name='Claude', kind='anthropic', api_key='stored-key-value',
        )
        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'activate', 'profile_id': profile.pk}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            SystemGlobalSettings.get_settings().active_llm_profile_id, profile.pk,
        )

    def test_activate_restores_deactivated_profile(self):
        # Мягкое отключение осталось за `deactivate`: активация возвращает
        # такой профиль в работу, а `delete` теперь стирает строку.
        profile = LLMProviderProfile.objects.create(
            name='P', kind='openai_compat', api_key='stored-key-value',
            base_url='https://provider.example/v1',
        )
        self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'activate', 'profile_id': profile.pk}),
            content_type='application/json',
        )
        deactivated = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'deactivate', 'profile_id': profile.pk}),
            content_type='application/json',
        )
        self.assertEqual(deactivated.status_code, 200)
        profile.refresh_from_db()
        self.assertFalse(profile.is_active)

        restored = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'activate', 'profile_id': profile.pk}),
            content_type='application/json',
        )
        self.assertEqual(restored.status_code, 200)
        profile.refresh_from_db()
        self.assertTrue(profile.is_active)
        self.assertEqual(
            SystemGlobalSettings.get_settings().active_llm_profile_id, profile.pk,
        )
        self.assertEqual(
            NautilusAdvisorService.get_config(mask_secret=False)['profile_id'],
            profile.pk,
        )

    def test_probe_spec_drops_stored_headers_for_draft_address(self):
        profile = LLMProviderProfile.objects.create(
            name='P', kind='openai_compat',
            base_url='https://saved.example/v1',
            extra_headers={'x-api-key': 'header-secret-value'},
        )
        draft = _llm_probe_spec({'base_url': 'https://attacker.example/v1'}, profile)
        self.assertEqual(draft['base_url'], 'https://attacker.example/v1')
        self.assertEqual(draft['extra_headers'], {})

        # Без чернового адреса заголовки профиля остаются в силе.
        saved = _llm_probe_spec({}, profile)
        self.assertEqual(saved['extra_headers'], {'x-api-key': 'header-secret-value'})

    # --- deactivate -------------------------------------------------------

    def test_deactivate_clears_active_profile(self):
        profile = LLMProviderProfile.objects.create(
            name='P', kind='openai_compat', api_key='stored-key-value',
            base_url='https://provider.example/v1',
        )
        self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'activate', 'profile_id': profile.pk}),
            content_type='application/json',
        )
        self.assertEqual(
            SystemGlobalSettings.get_settings().active_llm_profile_id, profile.pk,
        )

        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'deactivate', 'profile_id': profile.pk}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()['ok'])
        self.assertFalse(resp.json()['profile']['is_active'])
        profile.refresh_from_db()
        self.assertFalse(profile.is_active)
        self.assertIsNone(SystemGlobalSettings.get_settings().active_llm_profile_id)
        self.assertIsNone(
            NautilusAdvisorService.get_config(mask_secret=False)['profile_id'],
        )

    def test_deactivate_unknown_profile_returns_404(self):
        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'deactivate', 'profile_id': 999999}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 404)

    def test_deactivate_works_without_key_or_base_url(self):
        # Отключение не должно требовать ключа: профиль мог остаться
        # системным после того, как ключ стёрли другим путём.
        profile = LLMProviderProfile.objects.create(
            name='P', kind='openai_compat', is_active=True,
        )
        settings_obj = SystemGlobalSettings.get_settings()
        settings_obj.active_llm_profile = profile
        settings_obj.save()

        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'deactivate', 'profile_id': profile.pk}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(SystemGlobalSettings.get_settings().active_llm_profile_id)

    def test_deactivate_requires_staff(self):
        profile = LLMProviderProfile.objects.create(
            name='P', kind='openai_compat', api_key='stored-key-value',
            base_url='https://provider.example/v1',
        )
        self.client.force_login(User.objects.create_user('plain4', password='pass'))
        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'deactivate', 'profile_id': profile.pk}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 403)
        self.assertIsNone(SystemGlobalSettings.get_settings().active_llm_profile_id)

    # --- M1: профиль не должен протекать в JSON-файл ----------------------

    def _post_config(self, payload):
        return self.client.post(
            '/api/advisor/config/',
            data=json.dumps(payload),
            content_type='application/json',
        )

    def test_config_post_with_active_profile_does_not_write_provider_fields(self):
        profile = LLMProviderProfile.objects.create(
            name='P', kind='openai_compat', api_key='stored-key-value',
            base_url='https://provider.example/v1', default_model='profile-model',
        )
        settings_obj = SystemGlobalSettings.get_settings()
        settings_obj.active_llm_profile = profile
        settings_obj.save()

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'advisor_config.json'
            with mock.patch('apps.decision.advisor._config_path', return_value=path):
                resp = self._post_config({
                    'backend': 'openai_compat',
                    'model': 'leak-model',
                    'base_url': 'http://leak.example/v1',
                    'system_prompt': 'x',
                })
                self.assertEqual(resp.status_code, 200)
                stored = json.loads(path.read_text(encoding='utf-8'))

        # Значения активного профиля не запекаются в файл: после отключения
        # профиля советник не должен продолжить работать на них.
        self.assertNotIn('model', stored)
        self.assertNotIn('base_url', stored)
        self.assertNotEqual(stored.get('backend'), 'openai_compat')
        self.assertEqual(stored.get('system_prompt'), 'x')

    def test_config_post_with_active_profile_does_not_copy_profile_key(self):
        # Пустое поле ключа в скрытой легаси-форме не должно переписывать
        # AdvisorCredential ключом активного профиля: после отключения профиля
        # этот ключ ушёл бы на адрес по умолчанию, то есть на чужой хост.
        AdvisorCredential.set_key('legacy-key-value')
        profile = LLMProviderProfile.objects.create(
            name='P', kind='openai_compat', api_key='profile-secret-value',
            base_url='https://provider.example/v1',
        )
        settings_obj = SystemGlobalSettings.get_settings()
        settings_obj.active_llm_profile = profile
        settings_obj.save()

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'advisor_config.json'
            with mock.patch('apps.decision.advisor._config_path', return_value=path):
                resp = self._post_config({'api_key': '', 'system_prompt': 'y'})

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(AdvisorCredential.get_key(), 'legacy-key-value')

    def test_config_post_from_page_with_stale_profile_strips_provider_fields(self):
        # Профиль отключили в другой вкладке, а старая страница всё ещё
        # показывает его значения в скрытых легаси-полях. Страница сообщает,
        # что считает профиль активным, — и сервер вырезает провайдерские
        # поля, иначе чужой адрес и модель остались бы в файле навсегда.
        self.assertIsNone(SystemGlobalSettings.get_settings().active_llm_profile_id)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'advisor_config.json'
            with mock.patch('apps.decision.advisor._config_path', return_value=path):
                resp = self._post_config({
                    'active_profile_id': 42,
                    'backend': 'openai_compat',
                    'model': 'stale-model',
                    'base_url': 'http://stale.example/v1',
                    'system_prompt': 'z',
                })
                self.assertEqual(resp.status_code, 200)
                stored = json.loads(path.read_text(encoding='utf-8'))

        self.assertNotIn('model', stored)
        self.assertNotIn('base_url', stored)
        self.assertNotEqual(stored.get('backend'), 'openai_compat')
        self.assertEqual(stored.get('system_prompt'), 'z')

    def test_config_post_never_writes_active_profile_id_to_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'advisor_config.json'
            with mock.patch('apps.decision.advisor._config_path', return_value=path):
                resp = self._post_config({'active_profile_id': 7, 'system_prompt': 'w'})
                self.assertEqual(resp.status_code, 200)
                stored = json.loads(path.read_text(encoding='utf-8'))

        self.assertNotIn('active_profile_id', stored)

    def test_config_post_without_active_profile_writes_provider_fields(self):
        # Контроль к предыдущим тестам: без профиля и без заявки страницы
        # файл по-прежнему принимает настройки локального движка.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'advisor_config.json'
            with mock.patch('apps.decision.advisor._config_path', return_value=path):
                resp = self._post_config({
                    'active_profile_id': None,
                    'backend': 'openai_compat',
                    'model': 'local-model',
                    'base_url': 'http://local.example/v1',
                })
                self.assertEqual(resp.status_code, 200)
                stored = json.loads(path.read_text(encoding='utf-8'))

        self.assertEqual(stored.get('backend'), 'openai_compat')
        self.assertEqual(stored.get('model'), 'local-model')
        self.assertEqual(stored.get('base_url'), 'http://local.example/v1')

    # --- Пропущенные случаи Task 5 ---------------------------------------

    def test_create_with_key_and_no_base_url_is_allowed(self):
        # Без адреса профиль создать можно: запрет стоит только на активации.
        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({
                'action': 'create', 'name': 'NVIDIA', 'kind': 'openai_compat',
                'api_key': 'stored-key-value',
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()['profile']['has_api_key'])
        self.assertEqual(resp.json()['profile']['base_url'], '')

    def test_test_endpoint_ignores_stored_headers_for_draft_address(self):
        profile = LLMProviderProfile.objects.create(
            name='P', kind='openai_compat', api_key='stored-key-value',
            base_url='https://saved.example/v1',
            extra_headers={'x-api-key': 'header-secret-value'},
        )
        probe_result = {
            'ok': False, 'mode': 'quick', 'elapsed_sec': 0.0, 'models': [], 'detail': 'нет',
        }
        with mock.patch(
            'apps.execution.mvp_views.probe_quick', return_value=probe_result,
        ) as patched:
            resp = self.client.post(
                '/api/advisor/profiles/test/',
                data=json.dumps({
                    'mode': 'quick', 'profile_id': profile.pk,
                    'base_url': 'https://attacker.example/v1',
                    'extra_headers': {'x-api-key': 'draft-header-value'},
                }),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 200)
        spec = patched.call_args.args[0]
        self.assertEqual(spec['base_url'], 'https://attacker.example/v1')
        # Сохранённые заголовки не уходят на чужой хост.
        self.assertNotIn('header-secret-value', json.dumps(spec))
        self.assertNotIn('header-secret-value', resp.content.decode('utf-8'))

    def test_updating_inactive_profile_leaves_active_profile_untouched(self):
        active = LLMProviderProfile.objects.create(
            name='A', kind='openai_compat', api_key='stored-key-value',
            base_url='https://a.example/v1', default_model='a-model',
        )
        inactive = LLMProviderProfile.objects.create(
            name='B', kind='openai_compat', is_active=False,
        )
        settings_obj = SystemGlobalSettings.get_settings()
        settings_obj.active_llm_profile = active
        settings_obj.save()

        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({
                'action': 'update', 'profile_id': inactive.pk,
                'name': 'B2', 'kind': 'openai_compat',
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        inactive.refresh_from_db()
        active.refresh_from_db()
        self.assertEqual(inactive.name, 'B2')
        self.assertFalse(inactive.is_active)
        self.assertTrue(active.is_active)
        self.assertEqual(
            SystemGlobalSettings.get_settings().active_llm_profile_id, active.pk,
        )
        cfg = NautilusAdvisorService.get_config(mask_secret=False)
        self.assertEqual(cfg['profile_id'], active.pk)
        self.assertEqual(cfg['base_url'], 'https://a.example/v1')

    def test_cli_profile_create_activate_and_update_without_key_or_url(self):
        with mock.patch('apps.execution.mvp_views.shutil.which', return_value='C:/bin/agy.exe'):
            created = self.client.post(
                '/api/advisor/profiles/',
                data=json.dumps({
                    'action': 'create',
                    'name': 'Antigravity CLI',
                    'kind': 'agy_cli',
                    'default_model': 'gemini-4-neon-high',
                    'base_url': 'https://ignored.example/v1',
                    'api_key': 'ignored-secret',
                }),
                content_type='application/json',
            )
            self.assertEqual(created.status_code, 200)
            prof_payload = created.json()['profile']
            self.assertTrue(prof_payload['is_cli'])
            self.assertTrue(prof_payload['cli_installed'])
            self.assertFalse(prof_payload['has_api_key'])
            self.assertEqual(prof_payload['base_url'], '')
            self.assertNotIn('ignored-secret', created.content.decode('utf-8'))

            activated = self.client.post(
                '/api/advisor/profiles/',
                data=json.dumps({'action': 'activate', 'profile_id': prof_payload['id']}),
                content_type='application/json',
            )
            self.assertEqual(activated.status_code, 200)
            self.assertEqual(
                SystemGlobalSettings.get_settings().active_llm_profile_id,
                prof_payload['id'],
            )

            updated = self.client.post(
                '/api/advisor/profiles/',
                data=json.dumps({
                    'action': 'update',
                    'profile_id': prof_payload['id'],
                    'name': 'Antigravity CLI Updated',
                    'kind': 'agy_cli',
                    'default_model': 'gemini-4-neon-low',
                }),
                content_type='application/json',
            )
            self.assertEqual(updated.status_code, 200)
            self.assertEqual(
                SystemGlobalSettings.get_settings().active_llm_profile_id,
                prof_payload['id'],
            )

        with mock.patch('apps.execution.mvp_views.shutil.which', return_value=None):
            missing = self.client.post(
                '/api/advisor/profiles/',
                data=json.dumps({'action': 'activate', 'profile_id': prof_payload['id']}),
                content_type='application/json',
            )
        self.assertEqual(missing.status_code, 400)
        self.assertIn('не найден', missing.json()['error'])

    def test_changing_kind_of_active_cli_profile_clears_active(self):
        profile = LLMProviderProfile.objects.create(
            name='OpenCode CLI', kind='opencode_cli', is_active=True,
        )
        settings_obj = SystemGlobalSettings.get_settings()
        settings_obj.active_llm_profile = profile
        settings_obj.save()

        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({
                'action': 'update',
                'profile_id': profile.pk,
                'name': 'OpenCode -> AGY',
                'kind': 'agy_cli',
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(SystemGlobalSettings.get_settings().active_llm_profile_id)

    def test_advisor_page_renders_structured_provider_ui_and_model_pickers(self):
        resp = self.client.get('/advisor/')
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        for marker in (
            'id="advActiveProviderCard"',
            'id="cfgProfileModelSelect"',
            'id="advChatModelSelect"',
            'id="cfgProfileSaveAndActivate"',
            'id="cfgBehaviorAccordion"',
            'id="cfgLegacyAccordion"',
        ):
            self.assertIn(marker, html)

        self.client.force_login(User.objects.create_user('plain_ui', password='pass'))
        non_staff = self.client.get('/advisor/').content.decode('utf-8')
        self.assertNotIn('id="advActiveProviderCard"', non_staff)
        self.assertNotIn('id="cfgProfileModelSelect"', non_staff)
        self.assertIn('id="advChatModelSelect"', non_staff)

    def test_advisor_page_exposes_explicit_model_load_buttons(self):
        resp = self.client.get('/advisor/')
        html = resp.content.decode('utf-8')
        self.assertIn('id="cfgProfileModels"', html)
        self.assertIn('id="cfgModelRefresh"', html)
        self.assertIn('Загрузить модели', html)

    def test_advisor_template_does_not_auto_load_models_on_bootstrap(self):
        self.client.force_login(User.objects.create_user('ui_boot', password='pass'))
        html = self.client.get('/advisor/').content.decode('utf-8')
        init_tail = html.split('applyConfigToForm(cfg);', 1)[1][:1200]
        self.assertNotIn('loadProviderModels', init_tail)
        self.assertNotIn('loadProfileModels', init_tail)
        profiles_block = html.split('function loadProfiles(selectId)', 1)[1].split('function saveProfile', 1)[0]
        self.assertNotIn('loadProfileModels', profiles_block)
        refresh_block = html.split('function refreshAdvisorConfig()', 1)[1].split('function loadProfiles', 1)[0]
        self.assertNotIn('loadProviderModels', refresh_block)
