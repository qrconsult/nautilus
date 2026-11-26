from django.contrib.auth.models import User
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from apps.core.models import SystemHeartbeat
from apps.core.runtime_manager import RuntimeServiceManager


class SchedulerHeartbeatTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('heartbeat_user', password='pw', is_staff=True)
        self.client.force_login(self.user)

    def test_external_heartbeat_overrides_inprocess_status(self):
        SystemHeartbeat.objects.update_or_create(
            name='market_data_scheduler',
            defaults={'last_seen': timezone.now(), 'details': {'source': 'docker'}},
        )
        resp = self.client.get('/api/system/services/')
        self.assertEqual(resp.status_code, 200)
        hb = resp.json()['services']['scheduler_heartbeat']
        self.assertTrue(hb['authoritative'])
        self.assertIsNotNone(hb['last_seen'])
        self.assertLess(hb['age_minutes'], 2)

    def test_external_scheduler_blocks_in_app_start(self):
        SystemHeartbeat.objects.update_or_create(
            name='market_data_scheduler',
            defaults={'last_seen': timezone.now(), 'details': {'source': 'docker'}},
        )
        with patch('apps.execution.mvp_views.RuntimeServiceManager.start_loop') as mock_start:
            resp = self.client.post(
                '/api/system/services/',
                data='{"service": "scheduler", "action": "start"}',
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 409)
        mock_start.assert_not_called()

    def test_in_app_heartbeat_is_not_external(self):
        SystemHeartbeat.objects.update_or_create(
            name='market_data_scheduler',
            defaults={'last_seen': timezone.now(), 'details': {'source': 'in_app'}},
        )
        self.assertFalse(RuntimeServiceManager.external_scheduler_active())

    def test_no_heartbeat_is_not_authoritative(self):
        resp = self.client.get('/api/system/services/')
        hb = resp.json()['services']['scheduler_heartbeat']
        self.assertFalse(hb['authoritative'])
        self.assertIsNone(hb['last_seen'])
