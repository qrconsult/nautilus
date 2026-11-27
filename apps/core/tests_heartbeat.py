from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.core.models import SystemHeartbeat
from apps.core.runtime_manager import RuntimeServiceManager
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.models import RadarSnapshot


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

    def test_worker_heartbeat_is_authoritative_and_reports_source_and_snapshot_status(self):
        SystemHeartbeat.objects.update_or_create(
            name='market_data_scheduler',
            defaults={'last_seen': timezone.now(), 'details': {'source': 'worker'}},
        )
        self.assertTrue(RuntimeServiceManager.external_scheduler_active())
        self.assertEqual(ExchangeAccount.objects.filter(user=self.user).count(), 0)

        resp = self.client.get('/api/system/services/')
        self.assertEqual(resp.status_code, 200)
        hb = resp.json()['services']['scheduler_heartbeat']
        self.assertTrue(hb['authoritative'])
        self.assertEqual(hb['source'], 'worker')
        self.assertIsNone(hb['snapshots_age_minutes'])
        self.assertFalse(hb['snapshots_stale'])

        with patch('apps.execution.mvp_views.RuntimeServiceManager.start_loop') as mock_start:
            post_resp = self.client.post(
                '/api/system/services/',
                data='{"service": "scheduler", "action": "start"}',
                content_type='application/json',
            )
        self.assertEqual(post_resp.status_code, 409)
        mock_start.assert_not_called()

    def test_services_endpoint_reports_snapshot_staleness_for_account(self):
        account = ExchangeAccount.objects.create(
            user=self.user,
            name='Bybit Heartbeat',
            exchange_id='bybit',
            balance_usdt=Decimal('1000'),
            is_testnet=True,
        )
        pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT',
            exchange=account,
            base_asset='BTC',
            quote_asset='USDT',
            is_active=True,
        )
        snap = RadarSnapshot.objects.create(
            account=account,
            pair=pair,
            strategy_mode='AUTO',
            action='HOLD',
            timeframe='4h',
        )
        stale_ts = timezone.now() - timedelta(minutes=20)
        RadarSnapshot.objects.filter(pk=snap.pk).update(computed_at=stale_ts)

        resp = self.client.get(f'/api/system/services/?account_id={account.id}')
        self.assertEqual(resp.status_code, 200)
        hb = resp.json()['services']['scheduler_heartbeat']
        self.assertTrue(hb['snapshots_stale'])
        self.assertIsNotNone(hb['snapshots_age_minutes'])
        self.assertGreaterEqual(hb['snapshots_age_minutes'], 15.0)
