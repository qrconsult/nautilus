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

    def test_scheduler_counts_as_active_by_fresh_heartbeat(self):
        # Воркер запущен отдельной командой: флаг running в веб-процессе false,
        # но циклы идут. Страница обязана показывать «работает», а не «пауза».
        SystemHeartbeat.objects.update_or_create(
            name='market_data_scheduler',
            defaults={'last_seen': timezone.now(), 'details': {'source': 'in_app'}},
        )
        resp = self.client.get('/api/system/services/')
        data = resp.json()['services']
        self.assertTrue(data['scheduler_heartbeat']['fresh'])
        self.assertTrue(data['scheduler']['active'])
        self.assertFalse(data['scheduler']['running'])
        self.assertIn('heartbeat', data['scheduler']['last_status'])
        self.assertIsNotNone(data['scheduler']['last_run'])

    def test_scheduler_with_dead_process_pid_is_not_active(self):
        # Метка свежая, но процесса с этим PID уже нет: планировщик остановлен,
        # а не работает. Иначе экран показывает идущую обработку при выключке.
        SystemHeartbeat.objects.update_or_create(
            name='market_data_scheduler',
            defaults={
                'last_seen': timezone.now(),
                'details': {'source': 'worker', 'pid': 29728},
            },
        )
        with patch('apps.core.scheduler_worker.pid_alive', return_value=False):
            data = self.client.get('/api/system/services/').json()['services']
        self.assertFalse(data['scheduler_heartbeat']['fresh'])
        self.assertFalse(data['scheduler']['active'])
        self.assertFalse(data['scheduler']['process_alive'])

    def test_scheduler_stale_heartbeat_is_not_active(self):
        SystemHeartbeat.objects.update_or_create(
            name='market_data_scheduler',
            defaults={
                'last_seen': timezone.now() - timedelta(minutes=40),
                'details': {'source': 'in_app'},
            },
        )
        resp = self.client.get('/api/system/services/')
        data = resp.json()['services']
        self.assertFalse(data['scheduler_heartbeat']['fresh'])
        self.assertFalse(data['scheduler']['active'])

    def test_scheduler_without_heartbeat_is_not_active(self):
        data = self.client.get('/api/system/services/').json()['services']
        self.assertFalse(data['scheduler']['active'])
        self.assertFalse(data['scheduler']['heartbeat_fresh'])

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

    def test_services_endpoint_ignores_deactivated_pairs_and_uses_newest_active_snapshot(self):
        account = ExchangeAccount.objects.create(
            user=self.user,
            name='Bybit Freshness Consistency',
            exchange_id='bybit',
            balance_usdt=Decimal('1000'),
            is_testnet=True,
        )
        active_fresh_pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT',
            exchange=account,
            base_asset='BTC',
            quote_asset='USDT',
            is_active=True,
        )
        active_stale_pair = TradingPair.objects.create(
            symbol='ETH/USDT:USDT',
            exchange=account,
            base_asset='ETH',
            quote_asset='USDT',
            is_active=True,
        )
        inactive_pair = TradingPair.objects.create(
            symbol='SOL/USDT:USDT',
            exchange=account,
            base_asset='SOL',
            quote_asset='USDT',
            is_active=False,
        )
        now = timezone.now()
        snap_fresh = RadarSnapshot.objects.create(
            account=account, pair=active_fresh_pair, strategy_mode='AUTO', action='HOLD', timeframe='4h',
        )
        snap_inactive = RadarSnapshot.objects.create(
            account=account, pair=inactive_pair, strategy_mode='AUTO', action='HOLD', timeframe='4h',
        )
        RadarSnapshot.objects.filter(pk=snap_fresh.pk).update(computed_at=now - timedelta(minutes=2))
        RadarSnapshot.objects.filter(pk=snap_inactive.pk).update(computed_at=now - timedelta(minutes=60))

        # Only fresh active snapshot + stale deactivated snapshot -> must be fresh (~2 min), NOT stale
        resp_fresh = self.client.get(f'/api/system/services/?account_id={account.id}')
        self.assertEqual(resp_fresh.status_code, 200)
        hb_fresh = resp_fresh.json()['services']['scheduler_heartbeat']
        self.assertFalse(hb_fresh['snapshots_stale'])
        self.assertIsNotNone(hb_fresh['snapshots_age_minutes'])
        self.assertLess(hb_fresh['snapshots_age_minutes'], 5.0)

        # A stale active pair alongside a fresh one is normal for batched refresh:
        # freshness follows the newest snapshot, so the badge stays fresh.
        snap_active_stale = RadarSnapshot.objects.create(
            account=account, pair=active_stale_pair, strategy_mode='AUTO', action='HOLD', timeframe='4h',
        )
        RadarSnapshot.objects.filter(pk=snap_active_stale.pk).update(computed_at=now - timedelta(minutes=25))

        resp_batched = self.client.get(f'/api/system/services/?account_id={account.id}')
        self.assertEqual(resp_batched.status_code, 200)
        hb_batched = resp_batched.json()['services']['scheduler_heartbeat']
        self.assertFalse(hb_batched['snapshots_stale'])
        self.assertLess(hb_batched['snapshots_age_minutes'], 5.0)

        # When every active snapshot is old, the pipeline really is stale.
        RadarSnapshot.objects.filter(pk=snap_fresh.pk).update(computed_at=now - timedelta(minutes=30))

        resp_stale = self.client.get(f'/api/system/services/?account_id={account.id}')
        self.assertEqual(resp_stale.status_code, 200)
        hb_stale = resp_stale.json()['services']['scheduler_heartbeat']
        self.assertTrue(hb_stale['snapshots_stale'])
        self.assertGreaterEqual(hb_stale['snapshots_age_minutes'], 20.0)
        self.assertLess(hb_stale['snapshots_age_minutes'], 40.0)
