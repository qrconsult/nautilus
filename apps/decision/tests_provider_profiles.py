from django.db import connection
from django.test import TestCase

from apps.accounts.models import SystemGlobalSettings
from apps.decision.models import LLMProviderProfile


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
