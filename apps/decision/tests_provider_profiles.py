import json
import os
import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.db import connection
from django.test import TestCase

from apps.accounts.models import SystemGlobalSettings
from apps.decision.advisor import NautilusAdvisorService
from apps.decision.models import AdvisorCredential, LLMProviderProfile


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
