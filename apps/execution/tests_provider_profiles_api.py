import json
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase

from apps.accounts.models import SystemGlobalSettings
from apps.decision.advisor import NautilusAdvisorService
from apps.decision.models import LLMProviderProfile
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

    def test_delete_deactivates_and_clears_active_profile(self):
        profile = LLMProviderProfile.objects.create(name='P', kind='openai_compat')
        settings_obj = SystemGlobalSettings.get_settings()
        settings_obj.active_llm_profile = profile
        settings_obj.save()

        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'delete', 'profile_id': profile.pk}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        profile.refresh_from_db()
        self.assertFalse(profile.is_active)
        self.assertIsNone(SystemGlobalSettings.get_settings().active_llm_profile_id)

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

    def test_activate_restores_soft_deleted_profile(self):
        profile = LLMProviderProfile.objects.create(
            name='P', kind='openai_compat', api_key='stored-key-value',
            base_url='https://provider.example/v1',
        )
        self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'activate', 'profile_id': profile.pk}),
            content_type='application/json',
        )
        deleted = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'delete', 'profile_id': profile.pk}),
            content_type='application/json',
        )
        self.assertEqual(deleted.status_code, 200)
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
