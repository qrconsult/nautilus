from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import IntegrityError
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import DerivativesMetric
from apps.market_data.quality import fetch_latest_metrics_for_pairs
from apps.strategies.models import RadarSnapshot, SignalPlanLink
from apps.strategies.snapshots import RadarSnapshotService
from apps.strategies.studio import StrategyStudioService


class RadarSnapshotModelAndBatchTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('snap_u', password='pw')
        self.account = ExchangeAccount.objects.create(user=self.user, name='Bybit', exchange_id='bybit')
        self.btc = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT', base_asset='BTC', quote_asset='USDT',
        )
        self.eth = TradingPair.objects.create(
            exchange=self.account, symbol='ETH/USDT:USDT', base_asset='ETH', quote_asset='USDT',
        )

    def test_radar_snapshot_unique_constraint(self):
        snap = RadarSnapshot.objects.create(
            account=self.account,
            pair=self.btc,
            strategy_mode='AUTO',
            action='LONG',
            timeframe='4h',
        )
        self.assertEqual(snap.has_candles, False)
        self.assertEqual(snap.scan_payload, {})
        with self.assertRaises(IntegrityError):
            RadarSnapshot.objects.create(
                account=self.account,
                pair=self.btc,
                strategy_mode='AUTO',
                action='SHORT',
                timeframe='1h',
            )

    def test_fetch_latest_metrics_for_pairs_batches_and_picks_newest_timestamp(self):
        now = timezone.now()
        DerivativesMetric.objects.create(
            pair=self.btc,
            mark_price=Decimal('90000'),
            funding_rate=Decimal('0.0001'),
            open_interest=Decimal('1000'),
            timestamp=now - timedelta(minutes=10),
        )
        newest_btc = DerivativesMetric.objects.create(
            pair=self.btc,
            mark_price=Decimal('91000'),
            funding_rate=Decimal('0.0002'),
            open_interest=Decimal('1100'),
            timestamp=now,
        )
        with self.assertNumQueries(2):
            result = fetch_latest_metrics_for_pairs([self.btc, self.eth])
        self.assertEqual(result[self.btc.id].id, newest_btc.id)
        self.assertNotIn(self.eth.id, result)

    def test_fetch_latest_metrics_for_pairs_empty_returns_empty_with_zero_queries(self):
        with self.assertNumQueries(0):
            self.assertEqual(fetch_latest_metrics_for_pairs([]), {})


class RadarSnapshotServiceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('svc_u', password='pw')
        self.account = ExchangeAccount.objects.create(user=self.user, name='Bybit', exchange_id='bybit')
        self.pair = TradingPair.objects.create(exchange=self.account, symbol='BTC/USDT:USDT', base_asset='BTC', quote_asset='USDT')
        self.pair2 = TradingPair.objects.create(exchange=self.account, symbol='ETH/USDT:USDT', base_asset='ETH', quote_asset='USDT')
        self.gs = SystemGlobalSettings.get_settings()

    def _fake_eval(self, action='LONG'):
        now = timezone.now()
        return {
            'action': action,
            'strategy': 'triple_supertrend',
            'reason': '3/3 bull',
            'entry_price': Decimal('95000.5'),
            'stop_loss': Decimal('93000.0'),
            'take_profit': Decimal('99000.0'),
            'confidence': 0.8,
            'timeframe': '4h',
            'signal_at': now,
            'source_timeframe': '4h',
            'tf_matrix': [{'tf': '4h', 'label': '4h', 'action': action, 'signal_at': now, 'bars': ['drop_me']}],
            'evals_by_tf': {'4h': {'action': action, 'timeframe': '4h', 'metrics': {'bull_supertrends': 3, 'bear_supertrends': 0}, 'signal_at': now}},
        }

    def test_build_scan_payload_normalizes_json_and_preserves_metrics_without_raw_bars(self):
        payload = RadarSnapshotService.build_scan_payload(self._fake_eval())
        self.assertIsInstance(payload['entry_price'], float)
        self.assertIsInstance(payload['signal_at'], str)
        self.assertEqual(payload['evals_by_tf']['4h']['metrics']['bull_supertrends'], 3)
        self.assertNotIn('bars', payload['tf_matrix'][0])

    def test_refresh_and_stale_passthrough_vs_missing_writethrough(self):
        with patch('apps.strategies.snapshots.evaluate_active_strategy_multitf', return_value=self._fake_eval()) as mock_eval, \
             patch('apps.strategies.snapshots.get_pair_market_snapshot', return_value={'mark_price': 95000.0, 'change_24h_pct': 2.5, 'volume_24h_usd': 1e8, 'open_interest_usd': 5e7, 'funding_pct': 0.01, 'has_candles': True}):
            snaps = RadarSnapshotService.refresh_for_account(self.account, pairs=[self.pair], strategy_modes={'AUTO'}, global_settings=self.gs)
            self.assertEqual(len(snaps), 1)
            self.assertEqual(mock_eval.call_count, 1)

            # Force stale (>15 min) -> GET path returns stale snapshot in O(1) with 0 evals
            RadarSnapshot.objects.filter(id=snaps[0].id).update(computed_at=timezone.now() - timedelta(minutes=25))
            mock_eval.reset_mock()
            by_pair, meta = RadarSnapshotService.get_or_compute_for_account(self.account, [self.pair], strategy_mode='AUTO', global_settings=self.gs)
            self.assertEqual(mock_eval.call_count, 0)
            self.assertTrue(meta['is_stale'])
            self.assertGreater(meta['age_minutes'], 20.0)

            # Missing pair2 triggers write-through only for pair2
            by_pair2, meta2 = RadarSnapshotService.get_or_compute_for_account(self.account, [self.pair, self.pair2], strategy_mode='AUTO', global_settings=self.gs)
            self.assertEqual(mock_eval.call_count, 1)
            self.assertEqual(meta2['recomputed_missing_count'], 1)
            self.assertIn(self.pair2.id, by_pair2)

    def test_watchlist_snapshot_keeps_every_link_of_pair(self):
        SignalPlanLink.objects.create(
            pair=self.pair, strategy='trend_breakout', timeframe='1d', priority=0,
        )
        SignalPlanLink.objects.create(
            pair=self.pair, strategy='triple_supertrend', timeframe='1d', priority=5,
        )
        link_evals = [
            {'action': 'HOLD', 'strategy': 'trend_breakout', 'timeframe': '1d',
             'reason': 'нет пробоя'},
            {'action': 'LONG', 'strategy': 'triple_supertrend', 'timeframe': '1d',
             'entry_price': 100.0, 'stop_loss': 95.0, 'take_profit': 110.0},
        ]
        with patch('apps.strategies.snapshots.evaluate_active_strategy_multitf',
                   return_value=self._fake_eval()), \
             patch('apps.strategies.snapshots.evaluate_plan_links',
                   return_value=link_evals), \
             patch('apps.strategies.snapshots.get_pair_market_snapshot',
                   return_value={'mark_price': 95000.0, 'has_candles': True}):
            snaps = RadarSnapshotService.refresh_for_account(
                self.account, pairs=[self.pair], strategy_modes={'WATCHLIST'},
                global_settings=self.gs,
            )
        self.assertEqual(len(snaps), 1)
        links = snaps[0].scan_payload['links']
        self.assertEqual(
            [item['strategy'] for item in links],
            ['trend_breakout', 'triple_supertrend'],
        )
        self.assertEqual(links[1]['action'], 'LONG')

    def test_watchlist_snapshot_without_links_is_recomputed(self):
        RadarSnapshot.objects.create(
            account=self.account, pair=self.pair, strategy_mode='WATCHLIST',
            action='HOLD', timeframe='4h', scan_payload={'action': 'HOLD'},
        )
        with patch('apps.strategies.snapshots.evaluate_active_strategy_multitf',
                   return_value=self._fake_eval()), \
             patch('apps.strategies.snapshots.evaluate_plan_links',
                   return_value=[{'action': 'HOLD', 'strategy': 'trend_breakout',
                                  'timeframe': '1d'}]), \
             patch('apps.strategies.snapshots.get_pair_market_snapshot',
                   return_value={'mark_price': 95000.0, 'has_candles': True}):
            by_pair, meta = RadarSnapshotService.get_or_compute_for_account(
                self.account, [self.pair], strategy_mode='WATCHLIST',
                global_settings=self.gs,
            )
        self.assertEqual(meta['recomputed_missing_count'], 1)
        self.assertIn('links', by_pair[self.pair.id].scan_payload)

    def test_refresh_updates_existing_computed_at_explicitly(self):
        old_ts = timezone.now() - timedelta(minutes=30)
        existing = RadarSnapshot.objects.create(
            account=self.account, pair=self.pair, strategy_mode='AUTO', action='HOLD', timeframe='4h',
        )
        RadarSnapshot.objects.filter(id=existing.id).update(computed_at=old_ts)
        metric = DerivativesMetric.objects.create(
            pair=self.pair,
            mark_price=Decimal('95500.25'),
            funding_rate=Decimal('0.00015'),
            open_interest=Decimal('60000000'),
            timestamp=timezone.now(),
        )
        with patch('apps.strategies.snapshots.evaluate_active_strategy_multitf', return_value=self._fake_eval('SHORT')), \
             patch('apps.strategies.snapshots.get_pair_market_snapshot', return_value={'mark_price': 95000.0, 'change_24h_pct': -1.2, 'volume_24h_usd': 2e8, 'open_interest_usd': 5e7, 'funding_pct': 0.01, 'has_candles': True}):
            snaps = RadarSnapshotService.refresh_for_account(
                self.account,
                pairs=[self.pair],
                strategy_modes={'AUTO'},
                global_settings=self.gs,
                metric_by_pair={self.pair.id: metric},
            )
        refreshed = RadarSnapshot.objects.get(id=existing.id)
        self.assertEqual(len(snaps), 1)
        self.assertEqual(refreshed.action, 'SHORT')
        self.assertEqual(refreshed.mark_price, Decimal('95500.25000000'))
        self.assertAlmostEqual(refreshed.funding_rate, 0.00015)
        self.assertGreater(refreshed.computed_at, old_ts + timedelta(minutes=10))

    def test_effective_mode_studio_override_and_invalidation(self):
        RadarSnapshot.objects.create(account=self.account, pair=self.pair, strategy_mode='STUDIO_ACTIVE', action='LONG', timeframe='4h')
        with patch('apps.strategies.studio.StrategyStudioService.get_active_strategy', return_value={'id': 'custom_1', 'builtin': False}):
            self.assertEqual(RadarSnapshotService.effective_strategy_mode(self.gs), 'STUDIO_ACTIVE')
        with patch('apps.strategies.studio.StrategyStudioService._save_all'):
            StrategyStudioService.save_strategy({'id': 'custom_1', 'name': 'MyRule', 'timeframe': '4h', 'rules': []})
        self.assertFalse(RadarSnapshot.objects.filter(strategy_mode='STUDIO_ACTIVE').exists())

    def test_studio_delete_set_active_and_activate_and_sync_invalidate_snapshots(self):
        custom_list = [
            {'id': 'preset_triple_st', 'name': 'Triple', 'builtin': True, 'active': False, 'timeframe': '4h'},
            {'id': 'custom_1', 'name': 'Custom', 'builtin': False, 'active': True, 'timeframe': '4h'},
        ]
        RadarSnapshot.objects.create(account=self.account, pair=self.pair, strategy_mode='STUDIO_ACTIVE', action='LONG', timeframe='4h')
        with patch('apps.strategies.studio.StrategyStudioService.list_strategies', return_value=[dict(x) for x in custom_list]), \
             patch('apps.strategies.studio.StrategyStudioService._save_all'):
            self.assertTrue(StrategyStudioService.delete_strategy('custom_1'))
        self.assertFalse(RadarSnapshot.objects.filter(strategy_mode='STUDIO_ACTIVE').exists())

        RadarSnapshot.objects.create(account=self.account, pair=self.pair, strategy_mode='STUDIO_ACTIVE', action='LONG', timeframe='4h')
        with patch('apps.strategies.studio.StrategyStudioService.list_strategies', return_value=[dict(x) for x in custom_list]), \
             patch('apps.strategies.studio.StrategyStudioService._save_all'):
            StrategyStudioService.set_active('preset_triple_st')
        self.assertFalse(RadarSnapshot.objects.filter(strategy_mode='STUDIO_ACTIVE').exists())

        RadarSnapshot.objects.create(account=self.account, pair=self.pair, strategy_mode='STUDIO_ACTIVE', action='LONG', timeframe='4h')
        RadarSnapshot.objects.create(account=self.account, pair=self.pair, strategy_mode='TRIPLE_SUPERTREND', action='SHORT', timeframe='4h')
        with patch('apps.strategies.studio.StrategyStudioService.list_strategies', return_value=[dict(x) for x in custom_list]), \
             patch('apps.strategies.studio.StrategyStudioService._save_all'):
            _, target_mode = StrategyStudioService.activate_and_sync('preset_triple_st', global_settings=self.gs)
        self.assertEqual(target_mode, 'TRIPLE_SUPERTREND')
        self.assertFalse(RadarSnapshot.objects.filter(strategy_mode='STUDIO_ACTIVE').exists())
        self.assertFalse(RadarSnapshot.objects.filter(strategy_mode='TRIPLE_SUPERTREND').exists())

    def test_invalidate_filters_and_empty_get_or_compute(self):
        RadarSnapshot.objects.create(account=self.account, pair=self.pair, strategy_mode='AUTO', action='LONG', timeframe='4h')
        RadarSnapshot.objects.create(account=self.account, pair=self.pair2, strategy_mode='AUTO', action='SHORT', timeframe='4h')
        deleted = RadarSnapshotService.invalidate(account=self.account, pair=self.pair, strategy_mode='AUTO')
        self.assertEqual(deleted, 1)
        self.assertEqual(RadarSnapshot.objects.filter(account=self.account).count(), 1)

        by_pair, meta = RadarSnapshotService.get_or_compute_for_account(self.account, [], strategy_mode='AUTO', global_settings=self.gs)
        self.assertEqual(by_pair, {})
        self.assertFalse(meta['is_stale'])
        self.assertEqual(meta['recomputed_missing_count'], 0)

    def test_refresh_deduplicates_pairs_and_handles_concurrent_insert_conflict(self):
        fake_market = {
            'mark_price': 95000.0,
            'change_24h_pct': 1.5,
            'volume_24h_usd': 1e8,
            'open_interest_usd': 5e7,
            'funding_pct': 0.01,
            'has_candles': True,
        }
        calls = 0

        def eval_with_concurrent_insert(pair, account, global_settings, *, strategy_mode=None):
            nonlocal calls
            calls += 1
            # Simulate a concurrent worker inserting the same unique key mid-flight
            if calls == 1:
                RadarSnapshot.objects.get_or_create(
                    account=account,
                    pair=pair,
                    strategy_mode=strategy_mode or 'AUTO',
                    defaults={
                        'action': 'HOLD',
                        'timeframe': '4h',
                        'scan_payload': {'source': 'concurrent_worker'},
                    },
                )
            return self._fake_eval('LONG')

        with patch('apps.strategies.snapshots.evaluate_active_strategy_multitf', side_effect=eval_with_concurrent_insert), \
             patch('apps.strategies.snapshots.get_pair_market_snapshot', return_value=fake_market):
            snaps = RadarSnapshotService.refresh_for_account(
                self.account,
                pairs=[self.pair, self.pair, self.pair2, self.pair],
                strategy_modes={'AUTO'},
                global_settings=self.gs,
            )

        self.assertEqual(calls, 2)
        self.assertEqual(len(snaps), 2)
        self.assertEqual(RadarSnapshot.objects.filter(account=self.account, strategy_mode='AUTO').count(), 2)
        updated_pair1 = RadarSnapshot.objects.get(account=self.account, pair=self.pair, strategy_mode='AUTO')
        self.assertEqual(updated_pair1.action, 'LONG')
        self.assertEqual(updated_pair1.scan_payload.get('reason'), '3/3 bull')
