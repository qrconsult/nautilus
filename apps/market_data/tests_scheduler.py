import os
import sys
import time
import threading
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings, UserTradingProfile
from apps.core.models import SystemHeartbeat
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.management.commands import run_scheduler as run_scheduler_cmd
from apps.market_data.models import DerivativesMetric
from apps.market_data.derivatives_writer import DerivativesWriteOutcome, OUTCOME_ACCEPTED
from apps.market_data.tasks import (
    _pairs_that_must_stay,
    run_market_data_scheduler,
    scheduler_source,
)
from apps.execution.models import Position, TradeProposal
from apps.strategies.models import CarryPosition, RadarSnapshot
from scheduler_safety.tests.isolation_guard import (
    reset_scheduler_env,
    restore_scheduler_env,
    snapshot_scheduler_env,
)


class _UnguardedSchedulerTestMixin:
    """Match pytest conftest env reset for direct scheduler calls.

    Django test runner loads the local .env (lease mode/enrollment), so
    direct scheduler calls fail closed unless the sanctioned test-only
    opt-out is active for the test.
    """

    def setUp(self):
        self._scheduler_env = snapshot_scheduler_env()
        reset_scheduler_env(allow_unguarded=True)
        self.addCleanup(restore_scheduler_env, self._scheduler_env)
        super().setUp()


class SchedulerTasksTests(_UnguardedSchedulerTestMixin, SimpleTestCase):
    def test_scheduler_source_from_environment(self):
        with patch.dict(os.environ, {'NAUTILUS_SCHEDULER_SOURCE': 'docker'}):
            self.assertEqual(scheduler_source(), 'docker')
        with patch.dict(os.environ, {'NAUTILUS_SCHEDULER_SOURCE': ''}):
            self.assertEqual(scheduler_source(), 'in_app')

    def test_scheduler_calls_funding_and_rss(self):
        from types import SimpleNamespace

        fake_session = SimpleNamespace(
            verify_cycle=lambda: True,
            release=lambda: None,
            event_sink=None,
            handle=None,
        )
        fake_channel = SimpleNamespace(value='cli_once')
        with patch.dict(os.environ, {}, clear=False), \
             patch('apps.market_data.management.commands.run_scheduler.run_market_data_scheduler', return_value=0), \
             patch('apps.market_data.management.commands.run_scheduler.backfill_funding') as funding, \
             patch('apps.market_data.management.commands.run_scheduler.sync_rss') as rss, \
             patch('apps.market_data.management.commands.run_scheduler.run_verdicts'), \
             patch('apps.market_data.management.commands.run_scheduler.maybe_rotate_pairs', return_value=0), \
             patch.object(run_scheduler_cmd.Command, '_open_guarded_session',
                          return_value=(fake_session, fake_channel)):
            os.environ.pop('NAUTILUS_SCHEDULER_SOURCE', None)
            call_command('run_scheduler', once=True, verbosity=0)
            self.assertEqual(os.environ.get('NAUTILUS_SCHEDULER_SOURCE'), 'worker')
        funding.assert_called_once()
        rss.assert_called_once()

    def test_run_full_cycle_calls_verdict_pass(self):
        with patch('apps.market_data.management.commands.run_scheduler.run_market_data_scheduler', return_value=0), \
             patch('apps.market_data.management.commands.run_scheduler.run_verdicts') as verdicts, \
             patch('apps.market_data.management.commands.run_scheduler.sync_rss'), \
             patch('apps.market_data.management.commands.run_scheduler.backfill_funding'), \
             patch('apps.market_data.management.commands.run_scheduler.maybe_rotate_pairs', return_value=0):
            run_scheduler_cmd.run_full_cycle(force_secondary=True)
        verdicts.assert_called_once()

    def test_verdict_failure_does_not_break_cycle(self):
        # Сантехника ловится в run_verdicts, поэтому рвём сервис, а не обёртку.
        # Вызов идёт напрямую в run_full_cycle, а не через call_command: в
        # Command.handle весь цикл обёрнут в try/except, и тест через него
        # проходил бы даже при полностью сломанной обработке ошибки.
        with patch('apps.market_data.management.commands.run_scheduler.run_market_data_scheduler', return_value=0), \
             patch('apps.decision.verdicts.SignalVerdictService.run', side_effect=RuntimeError('сбой')), \
             patch('apps.market_data.management.commands.run_scheduler.sync_rss') as rss, \
             patch('apps.market_data.management.commands.run_scheduler.backfill_funding') as funding, \
             patch('apps.market_data.management.commands.run_scheduler.maybe_rotate_pairs', return_value=0):
            run_scheduler_cmd.run_full_cycle(force_secondary=True)  # не бросает
        rss.assert_called_once()
        funding.assert_called_once()

    def test_verdict_pass_runs_before_rss(self):
        # Порядок «данные -> вердикт -> RSS» осознан, но без теста съедет
        # при первой же правке функции.
        order = []
        with patch('apps.market_data.management.commands.run_scheduler.run_market_data_scheduler', return_value=0), \
             patch('apps.market_data.management.commands.run_scheduler.run_verdicts', side_effect=lambda: order.append('verdicts')), \
             patch('apps.market_data.management.commands.run_scheduler.sync_rss', side_effect=lambda: order.append('rss')), \
             patch('apps.market_data.management.commands.run_scheduler.backfill_funding'), \
             patch('apps.market_data.management.commands.run_scheduler.maybe_rotate_pairs', return_value=0):
            run_scheduler_cmd.run_full_cycle(force_secondary=True)
        self.assertEqual(order, ['verdicts', 'rss'])

    def test_verdict_import_failure_does_not_break_cycle(self):
        # Импорт стоит внутри try: иначе ошибка импорта уносит sync_rss,
        # backfill_funding и ротацию пар каждый цикл.
        with patch.dict(sys.modules, {'apps.decision.verdicts': None}), \
             patch('apps.market_data.management.commands.run_scheduler.run_market_data_scheduler', return_value=0), \
             patch('apps.market_data.management.commands.run_scheduler.sync_rss') as rss, \
             patch('apps.market_data.management.commands.run_scheduler.backfill_funding') as funding, \
             patch('apps.market_data.management.commands.run_scheduler.maybe_rotate_pairs', return_value=0):
            run_scheduler_cmd.run_full_cycle(force_secondary=True)  # не бросает
        rss.assert_called_once()
        funding.assert_called_once()

    def test_verdict_skipped_without_provider_is_logged(self):
        # Пропуск без строки в логе выглядит как «работает».
        with patch('apps.market_data.management.commands.run_scheduler.run_market_data_scheduler', return_value=0), \
             patch('apps.decision.verdicts.SignalVerdictService.run', return_value={
                 'enabled': True, 'evaluated': 0, 'approved': 0, 'rejected': 0,
                 'unavailable': 0, 'skipped_budget': False, 'expired': 0,
                 'skipped_not_configured': True,
             }), \
             patch('apps.market_data.management.commands.run_scheduler.sync_rss'), \
             patch('apps.market_data.management.commands.run_scheduler.backfill_funding'), \
             patch('apps.market_data.management.commands.run_scheduler.maybe_rotate_pairs', return_value=0):
            with self.assertLogs(
                'apps.market_data.management.commands.run_scheduler',
                level='WARNING',
            ) as logs:
                run_scheduler_cmd.run_full_cycle(force_secondary=True)
        self.assertTrue(
            any('не настроен' in line for line in logs.output),
            logs.output,
        )

    def test_run_full_cycle_throttles_funding_backfill_and_rss_sync(self):
        now_box = {'t': 1000.0}

        def fake_monotonic():
            return now_box['t']

        with patch.object(run_scheduler_cmd, '_LAST_FUNDING_BACKFILL_TS', None, create=True), \
             patch.object(run_scheduler_cmd, '_LAST_RSS_SYNC_TS', None, create=True), \
             patch('apps.market_data.management.commands.run_scheduler.time.monotonic', side_effect=fake_monotonic), \
             patch('apps.market_data.management.commands.run_scheduler.run_market_data_scheduler', return_value=1) as sched, \
             patch('apps.market_data.management.commands.run_scheduler.backfill_funding', return_value=0) as funding, \
             patch('apps.market_data.management.commands.run_scheduler.sync_rss', return_value={}) as rss, \
             patch('apps.market_data.management.commands.run_scheduler.run_verdicts'), \
             patch('apps.market_data.management.commands.run_scheduler.maybe_rotate_pairs', return_value=0):
            run_scheduler_cmd.run_full_cycle()
            now_box['t'] += 300.0
            run_scheduler_cmd.run_full_cycle()
            self.assertEqual(sched.call_count, 2)
            self.assertEqual(funding.call_count, 1)
            self.assertEqual(rss.call_count, 1)

            now_box['t'] += 960.0
            run_scheduler_cmd.run_full_cycle()
            self.assertEqual(sched.call_count, 3)
            self.assertEqual(rss.call_count, 2)
            self.assertEqual(funding.call_count, 1)

            now_box['t'] += 2400.0
            run_scheduler_cmd.run_full_cycle()
            self.assertEqual(sched.call_count, 4)
            self.assertEqual(funding.call_count, 2)

    @override_settings(MDF_FUNDING_WRITER_INTEGRATION_ENABLED=True)
    def test_backfill_funding_passes_utc_times_when_contract_flag_enabled(self):
        fake_exchange = SimpleNamespace(exchange_id='bybit')
        fake_pair = SimpleNamespace(
            exchange_id=1,
            exchange=fake_exchange,
            symbol='BTC/USDT:USDT',
        )
        fake_qs = MagicMock()
        fake_qs.select_related.return_value = [fake_pair]
        fake_collector = MagicMock()
        fake_collector.get_market.return_value = {'id': 'BTCUSDT'}
        fake_collector.backfill_funding_for_pair.return_value = 3

        with patch('apps.exchanges.models.TradingPair.objects.filter', return_value=fake_qs), \
             patch('apps.market_data.services.CryptoCollector', return_value=fake_collector):
            updated = run_scheduler_cmd.backfill_funding()

        self.assertEqual(updated, 3)
        self.assertEqual(fake_collector.backfill_funding_for_pair.call_count, 1)
        args, kwargs = fake_collector.backfill_funding_for_pair.call_args
        self.assertEqual(args, (fake_pair,))
        self.assertEqual(kwargs['days'], 30)
        self.assertIsNotNone(kwargs['evaluation_time'])
        self.assertIsNotNone(kwargs['collection_timestamp'])
        self.assertEqual(kwargs['evaluation_time'].utcoffset(), timedelta(0))
        self.assertEqual(kwargs['collection_timestamp'].utcoffset(), timedelta(0))


class SchedulerProcessIsolationTests(_UnguardedSchedulerTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username='sched-iso', password='pw')
        profile, _ = UserTradingProfile.objects.get_or_create(user=self.user)
        profile.has_completed_onboarding = True
        profile.save(update_fields=['has_completed_onboarding'])
        self.account = ExchangeAccount.objects.create(
            user=self.user,
            name='Bybit Iso',
            exchange_id='bybit',
            balance_usdt=Decimal('1000'),
            is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account,
            symbol='BTC/USDT:USDT',
            base_asset='BTC',
            quote_asset='USDT',
            is_active=True,
        )
        DerivativesMetric.objects.create(
            pair=self.pair,
            timestamp=timezone.now(),
            mark_price=Decimal('50000'),
            funding_rate=Decimal('0.0001'),
            open_interest=Decimal('1000000'),
        )
        self.client.force_login(self.user)

    def test_get_views_do_not_call_ensure_scheduler_running(self):
        with patch('apps.core.runtime_manager.RuntimeServiceManager.ensure_scheduler_running') as mock_ensure, \
             patch('apps.execution.views.CarryAnalyzer.scan', return_value=[]):
            for path in (
                '/signals/',
                '/overview/',
                '/',
                f'/api/signals/live/?account_id={self.account.id}&refresh=0',
            ):
                resp = self.client.get(path)
                self.assertEqual(resp.status_code, 200, msg=f"{path} returned {resp.status_code}")
        mock_ensure.assert_not_called()

    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing', return_value=[])
    @patch('apps.market_data.tasks.evaluate_active_strategy', return_value={'action': 'HOLD'})
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_scheduler_records_pid_interval_and_refreshes_radar_snapshots(
        self, collector_cls, _eval_strategy, _trailing,
    ):
        gs = SystemGlobalSettings.get_settings()
        gs.strategy_mode = 'TRIPLE_SUPERTREND'
        gs.execution_mode = 'EXPERT'
        gs.save()

        collector = collector_cls.return_value
        collector.fetch_and_save_derivatives.return_value = SimpleNamespace(
            mark_price=Decimal('50000'),
            spot_price=None,
            funding_rate=Decimal('0.0001'),
            open_interest=Decimal('1000000'),
        )
        collector.fetch_market_snapshot.return_value = {}
        collector.fetch_ohlcv_rows.return_value = []

        run_market_data_scheduler()

        fetched_tfs = [c.args[1] for c in collector.fetch_ohlcv_rows.call_args_list]
        for tf in ('1h', '4h', '12h', '1d'):
            self.assertIn(tf, fetched_tfs)

        hb = SystemHeartbeat.objects.get(name='market_data_scheduler')
        self.assertEqual(hb.details.get('pid'), os.getpid())
        self.assertEqual(hb.details.get('interval_min'), 5)

        self.assertTrue(
            RadarSnapshot.objects.filter(
                account=self.account,
                pair=self.pair,
                strategy_mode='TRIPLE_SUPERTREND',
            ).exists()
        )
        self.assertTrue(
            RadarSnapshot.objects.filter(
                account=self.account,
                pair=self.pair,
                strategy_mode='AUTO',
            ).exists()
        )
        self.assertTrue(
            RadarSnapshot.objects.filter(
                account=self.account,
                pair=self.pair,
                strategy_mode='ALL',
            ).exists()
        )

    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing', return_value=[])
    @patch('apps.market_data.tasks.evaluate_active_strategy', return_value={'action': 'HOLD'})
    @patch('apps.market_data.tasks.CryptoCollector')
    @patch('apps.execution.outcome_evaluator.SignalOutcomeEvaluator.evaluate_account', return_value={'checked': 0, 'finalized': 0, 'statuses': {}})
    def test_scheduler_runs_signal_outcome_evaluator(
        self, mock_eval_account, collector_cls, _eval_strategy, _trailing,
    ):
        gs = SystemGlobalSettings.get_settings()
        gs.strategy_mode = 'TRIPLE_SUPERTREND'
        gs.execution_mode = 'SIGNALS'
        gs.save()

        collector = collector_cls.return_value
        collector.fetch_and_save_derivatives.return_value = SimpleNamespace(
            mark_price=Decimal('50000'),
            spot_price=None,
            funding_rate=Decimal('0.0001'),
            open_interest=Decimal('1000000'),
        )
        collector.fetch_market_snapshot.return_value = {}
        collector.fetch_ohlcv_rows.return_value = []

        run_market_data_scheduler()

        mock_eval_account.assert_called_once_with(self.account)


class SchedulerSignalCardLimitTests(_UnguardedSchedulerTestMixin, TestCase):
    """Р—Р° С†РёРєР» СЃРѕР·РґР°С‘С‚СЃСЏ РЅРµ Р±РѕР»СЊС€Рµ N РєР°СЂС‚РѕС‡РµРє вЂ” С‚РѕР»СЊРєРѕ СЃР°РјС‹Рµ СЃРёР»СЊРЅС‹Рµ СЃРµС‚Р°РїС‹.

    Р‘РµР· Р»РёРјРёС‚Р° СЃС‚СЂР°С‚РµРіРёСЏ РЅР° 1000 РїР°СЂ РґР°С‘С‚ 500 РєР°СЂС‚РѕС‡РµРє Р·Р° С†РёРєР»: СЌС‚Рѕ РІС…РѕРґ РїРѕ
    РїРѕР»РѕРІРёРЅРµ СЂС‹РЅРєР°. РЎС‚Р°С‚РёСЃС‚РёРєР° РїРѕ С‚Р°РєРѕРјСѓ РїРѕС‚РѕРєСѓ РїРѕРєР°Р·С‹РІР°РµС‚ СЃСЂРµРґРЅРёР№ СЂРµР·СѓР»СЊС‚Р°С‚
    СЂС‹РЅРєР°, Р° РЅРµ СЂР°Р±РѕС‚Сѓ СЃС‚СЂР°С‚РµРіРёРё.
    """

    SYMBOLS = ('AAA/USDT:USDT', 'BBB/USDT:USDT', 'CCC/USDT:USDT', 'DDD/USDT:USDT')
    STRENGTH = {
        'AAA/USDT:USDT': 3.0,
        'BBB/USDT:USDT': 1.0,
        'CCC/USDT:USDT': 2.5,
        'DDD/USDT:USDT': 0.5,
    }

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username='sched-limit', password='pw')
        profile, _ = UserTradingProfile.objects.get_or_create(user=self.user)
        profile.has_completed_onboarding = True
        profile.save(update_fields=['has_completed_onboarding'])
        self.account = ExchangeAccount.objects.create(
            user=self.user,
            name='Bybit Limit',
            exchange_id='bybit',
            balance_usdt=Decimal('1000'),
            is_testnet=True,
        )
        for symbol in self.SYMBOLS:
            TradingPair.objects.create(
                exchange=self.account,
                symbol=symbol,
                base_asset=symbol.split('/')[0],
                quote_asset='USDT',
                min_notional=Decimal('5.0'),
                is_active=True,
            )

    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing', return_value=[])
    @patch('apps.execution.outcome_evaluator.SignalOutcomeEvaluator.evaluate_account', return_value={'checked': 0, 'finalized': 0, 'statuses': {}})
    @patch('apps.market_data.tasks.CryptoCollector')
    @patch('apps.market_data.tasks.evaluate_active_strategy')
    def test_creates_only_strongest_cards_up_to_limit(
        self, mock_eval, collector_cls, _eval_account, _trailing,
    ):
        gs = SystemGlobalSettings.get_settings()
        gs.strategy_mode = 'STUDIO_ACTIVE'
        gs.execution_mode = 'SIGNALS'
        gs.max_signal_cards_per_cycle = 2
        gs.save()

        collector = collector_cls.return_value
        collector.fetch_and_save_derivatives.return_value = None
        collector.fetch_market_snapshot.return_value = {}
        collector.fetch_ohlcv_rows.return_value = []

        def fake_eval(pair, *args, **kwargs):
            return {
                'pair': pair.symbol,
                'action': 'LONG',
                'strategy': 'preset_triple_st',
                'source': 'studio',
                'timeframe': '4h',
                'signal_at': '2026-11-30T00:00:00+00:00',
                'entry_price': Decimal('100.00'),
                'stop_loss': Decimal('98.00'),
                'take_profit': None,
                'setup_strength': self.STRENGTH[pair.symbol],
                'reason': '',
            }

        mock_eval.side_effect = fake_eval

        run_market_data_scheduler()

        created = list(
            TradeProposal.objects.filter(account=self.account).select_related('pair')
        )
        self.assertEqual(len(created), 2)
        self.assertEqual(
            sorted(p.pair.symbol for p in created),
            ['AAA/USDT:USDT', 'CCC/USDT:USDT'],
        )

        hb = SystemHeartbeat.objects.get(name='market_data_scheduler')
        self.assertEqual(hb.details.get('signals_found'), 4)
        self.assertEqual(hb.details.get('proposals_created'), 2)
        self.assertEqual(hb.details.get('proposals_skipped_by_limit'), 2)

    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing', return_value=[])
    @patch('apps.execution.outcome_evaluator.SignalOutcomeEvaluator.evaluate_account', return_value={'checked': 0, 'finalized': 0, 'statuses': {}})
    @patch('apps.market_data.tasks.CryptoCollector')
    @patch('apps.market_data.tasks.evaluate_active_strategy')
    def test_zero_limit_means_no_limit(
        self, mock_eval, collector_cls, _eval_account, _trailing,
    ):
        """0 = Р±РµР· РѕРіСЂР°РЅРёС‡РµРЅРёСЏ: РїСЂРµР¶РЅРµРµ РїРѕРІРµРґРµРЅРёРµ СЃРѕС…СЂР°РЅСЏРµС‚СЃСЏ."""
        gs = SystemGlobalSettings.get_settings()
        gs.strategy_mode = 'STUDIO_ACTIVE'
        gs.execution_mode = 'SIGNALS'
        gs.max_signal_cards_per_cycle = 0
        gs.save()

        collector = collector_cls.return_value
        collector.fetch_and_save_derivatives.return_value = None
        collector.fetch_market_snapshot.return_value = {}
        collector.fetch_ohlcv_rows.return_value = []

        mock_eval.return_value = {
            'action': 'LONG',
            'strategy': 'preset_triple_st',
            'source': 'studio',
            'timeframe': '4h',
            'signal_at': '2026-11-30T00:00:00+00:00',
            'entry_price': Decimal('100.00'),
            'stop_loss': Decimal('98.00'),
            'take_profit': None,
            'setup_strength': 1.0,
            'reason': '',
        }

        run_market_data_scheduler()

        self.assertEqual(TradeProposal.objects.filter(account=self.account).count(), 4)


class SchedulerBatchCollectionTests(_UnguardedSchedulerTestMixin, TestCase):
    """РЎРЅРёРјРѕРє СЂС‹РЅРєР°, РѕС‚Р±РѕСЂ РїРѕ Р»РёРєРІРёРґРЅРѕСЃС‚Рё Рё СЃРІРµС‡Рё РІ РїРѕС‚РѕРєР°С…."""

    SYMBOLS = ('AAA/USDT:USDT', 'BBB/USDT:USDT', 'CCC/USDT:USDT')

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username='sched-batch', password='pw')
        profile, _ = UserTradingProfile.objects.get_or_create(user=self.user)
        profile.has_completed_onboarding = True
        profile.save(update_fields=['has_completed_onboarding'])
        self.account = ExchangeAccount.objects.create(
            user=self.user,
            name='Bybit Batch',
            exchange_id='bybit',
            balance_usdt=Decimal('1000'),
            is_testnet=True,
        )
        for symbol in self.SYMBOLS:
            TradingPair.objects.create(
                exchange=self.account,
                symbol=symbol,
                base_asset=symbol.split('/')[0],
                quote_asset='USDT',
                min_notional=Decimal('5.0'),
                is_active=True,
            )

    def _prepare(self, collector_cls, snapshot, liquidity):
        gs = SystemGlobalSettings.get_settings()
        gs.strategy_mode = 'STUDIO_ACTIVE'
        gs.execution_mode = 'SIGNALS'
        gs.max_pairs_by_liquidity = liquidity
        gs.save()

        collector = collector_cls.return_value
        collector.fetch_market_snapshot.return_value = snapshot
        collector.fetch_and_save_derivatives.return_value = SimpleNamespace(
            mark_price=Decimal('1'),
            spot_price=None,
            funding_rate=Decimal('0'),
            open_interest=Decimal('0'),
        )
        collector.fetch_ohlcv_rows.return_value = []
        collector.save_candles.return_value = 0
        return collector

    @patch('apps.market_data.tasks.rotate_stale_proposals', return_value=[])
    @patch('apps.market_data.tasks.CarryEngine.manage_account', return_value={
        'opened': 0, 'updated': 0, 'updates': [], 'errors': [],
    })
    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing', return_value=[])
    @patch('apps.execution.outcome_evaluator.SignalOutcomeEvaluator.evaluate_account', return_value={'checked': 0, 'finalized': 0, 'statuses': {}})
    @patch('apps.market_data.tasks.evaluate_active_strategy', return_value={'action': 'HOLD'})
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_contract_outcome_uses_saved_metric_for_scheduler_prices(
        self, collector_cls, _eval, _eval_account, _trailing, _manage, rotate_mock,
    ):
        pair = TradingPair.objects.get(exchange=self.account, symbol=self.SYMBOLS[0])
        snapshot = {
            pair.symbol: {
                'turnover_24h': Decimal('1'), 'price': Decimal('1'),
                'funding_rate': Decimal('0'), 'open_interest': None,
                'funding_known': True, 'open_interest_usd': None,
            }
        }
        self._prepare(collector_cls, snapshot, 0)
        saved = DerivativesMetric.objects.create(
            pair=pair,
            timestamp=timezone.now(),
            mark_price=Decimal('123'),
            spot_price=Decimal('120'),
            funding_rate=Decimal('0.01'),
        )
        outcome = DerivativesWriteOutcome(
            outcome=OUTCOME_ACCEPTED, metric_id=saved.pk, status='OK',
        )
        collector = collector_cls.return_value

        def fetch_result(symbol, *args, **kwargs):
            return outcome if symbol == pair.symbol else None

        collector.fetch_and_save_derivatives.side_effect = fetch_result
        with patch('apps.market_data.tasks._derivatives_writer_integration_enabled', return_value=True):
            run_market_data_scheduler()

        current_prices = rotate_mock.call_args.kwargs['current_prices']
        self.assertEqual(current_prices.get(pair.symbol), Decimal('123'))

    @patch('apps.market_data.tasks.rotate_stale_proposals', return_value=[])
    @patch('apps.market_data.tasks.CarryEngine.manage_account', return_value={
        'opened': 0, 'updated': 0, 'updates': [], 'errors': [],
    })
    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing', return_value=[])
    @patch('apps.execution.outcome_evaluator.SignalOutcomeEvaluator.evaluate_account', return_value={'checked': 0, 'finalized': 0, 'statuses': {}})
    @patch('apps.market_data.tasks.evaluate_active_strategy', return_value={'action': 'HOLD'})
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_contract_evaluation_time_follows_snapshot_collection(
        self, collector_cls, _eval, _eval_account, _trailing, _manage, _rotate,
    ):
        pair = TradingPair.objects.get(exchange=self.account, symbol=self.SYMBOLS[0])
        started = timezone.now()
        event_time = started + timedelta(seconds=1)
        snapshot_done = started + timedelta(seconds=2)
        clock = {'now': started}
        snapshot = {
            pair.symbol: {
                'turnover_24h': Decimal('1'), 'price': Decimal('1'),
                'funding_rate': Decimal('0'), 'open_interest': None,
                'funding_known': True, 'open_interest_usd': None,
                'event_timestamp': event_time,
            }
        }
        self._prepare(collector_cls, snapshot, 0)
        collector = collector_cls.return_value
        collector.fetch_and_save_derivatives.return_value = None

        def fetch_snapshot():
            clock['now'] = snapshot_done
            return snapshot

        collector.fetch_market_snapshot.side_effect = fetch_snapshot
        with patch('apps.market_data.tasks.timezone.now', side_effect=lambda: clock['now']), patch(
            'apps.market_data.tasks._derivatives_writer_integration_enabled', return_value=True,
        ):
            run_market_data_scheduler()

        snapshot_call = next(
            call for call in collector.fetch_and_save_derivatives.call_args_list
            if call.args[0] == pair.symbol
        )
        kwargs = snapshot_call.kwargs
        self.assertEqual(kwargs['collection_timestamp'], snapshot_done)
        self.assertGreaterEqual(kwargs['evaluation_time'], event_time)
        fallback_calls = [
            call for call in collector.fetch_and_save_derivatives.call_args_list
            if call.args[0] != pair.symbol
        ]
        self.assertTrue(fallback_calls)
        self.assertTrue(all('evaluation_time_provider' in call.kwargs for call in fallback_calls))

    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing', return_value=[])
    @patch('apps.execution.outcome_evaluator.SignalOutcomeEvaluator.evaluate_account', return_value={'checked': 0, 'finalized': 0, 'statuses': {}})
    @patch('apps.market_data.tasks.evaluate_active_strategy', return_value={'action': 'HOLD'})
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_selects_most_liquid_pairs(
        self, collector_cls, _eval, _eval_account, _trailing,
    ):
        snapshot = {
            'AAA/USDT:USDT': {'turnover_24h': Decimal('100'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'funding_known': True,
                              'open_interest_usd': None},
            'BBB/USDT:USDT': {'turnover_24h': Decimal('900'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'funding_known': True,
                              'open_interest_usd': None},
            'CCC/USDT:USDT': {'turnover_24h': Decimal('500'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'funding_known': True,
                              'open_interest_usd': None},
        }
        self._prepare(collector_cls, snapshot, 2)

        run_market_data_scheduler()

        hb = SystemHeartbeat.objects.get(name='market_data_scheduler')
        self.assertEqual(hb.details.get('pairs_selected'), 2)
        self.assertEqual(hb.details.get('pairs_skipped'), 1)
        self.assertIsNotNone(hb.details.get('snapshot_ms'))
        self.assertTrue(hb.details.get('snapshot_ok'))
        self.assertEqual(hb.details.get('snapshot_symbols'), 3)

    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing', return_value=[])
    @patch('apps.execution.outcome_evaluator.SignalOutcomeEvaluator.evaluate_account', return_value={'checked': 0, 'finalized': 0, 'statuses': {}})
    @patch('apps.market_data.tasks.evaluate_active_strategy', return_value={'action': 'HOLD'})
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_empty_snapshot_falls_back_to_all_pairs(
        self, collector_cls, _eval, _eval_account, _trailing,
    ):
        self._prepare(collector_cls, {}, 2)

        run_market_data_scheduler()

        hb = SystemHeartbeat.objects.get(name='market_data_scheduler')
        self.assertEqual(hb.details.get('pairs_selected'), 3)
        self.assertEqual(hb.details.get('pairs_skipped'), 0)
        # РџСѓСЃС‚РѕР№ СЃРЅРёРјРѕРє вЂ” СЌС‚Рѕ РґРµРіСЂР°РґР°С†РёСЏ: С†РёРєР» РїРѕС€С‘Р» РїРѕ РѕРґРЅРѕР№ РїР°СЂРµ, Рё СЌС‚Рѕ РІРёРґРЅРѕ.
        self.assertFalse(hb.details.get('snapshot_ok'))

    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing', return_value=[])
    @patch('apps.execution.outcome_evaluator.SignalOutcomeEvaluator.evaluate_account', return_value={'checked': 0, 'finalized': 0, 'statuses': {}})
    @patch('apps.market_data.tasks.evaluate_active_strategy', return_value={'action': 'HOLD'})
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_running_heartbeat_keeps_previous_snapshot_flag(
        self, collector_cls, _eval, _eval_account, _trailing,
    ):
        """РџРѕРєР° С†РёРєР» РёРґС‘С‚, РїСЂРµРґСѓРїСЂРµР¶РґРµРЅРёРµ Рѕ СЃРЅРёРјРєРµ РЅРµ РґРѕР»Р¶РЅРѕ РїСЂРѕРїР°РґР°С‚СЊ."""
        SystemHeartbeat.objects.update_or_create(
            name='market_data_scheduler',
            defaults={
                'last_seen': timezone.now(),
                'details': {'state': 'ok', 'snapshot_ok': False, 'snapshot_symbols': 0},
            },
        )
        collector = self._prepare(collector_cls, {}, 2)
        observed = {}

        def snapshot():
            hb = SystemHeartbeat.objects.get(name='market_data_scheduler')
            observed.update(hb.details or {})
            return {}

        collector.fetch_market_snapshot.side_effect = snapshot

        run_market_data_scheduler()

        self.assertEqual(observed.get('state'), 'running')
        self.assertIs(observed.get('snapshot_ok'), False)

    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing', return_value=[])
    @patch('apps.execution.outcome_evaluator.SignalOutcomeEvaluator.evaluate_account', return_value={'checked': 0, 'finalized': 0, 'statuses': {}})
    @patch('apps.market_data.tasks.evaluate_active_strategy', return_value={'action': 'HOLD'})
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_pair_with_open_position_stays_in_cycle_despite_liquidity_cut(
        self, collector_cls, _eval, _eval_account, _trailing,
    ):
        """РџР°СЂР° СЃ РѕС‚РєСЂС‹С‚РѕР№ РїРѕР·РёС†РёРµР№ РѕР±СЏР·Р°РЅР° РїРѕРїР°СЃС‚СЊ РІ С†РёРєР»: РёРЅР°С‡Рµ СЃС‚РѕРї РЅРµ РїСЂРѕРІРµСЂСЏРµС‚СЃСЏ."""
        snapshot = {
            'AAA/USDT:USDT': {'turnover_24h': Decimal('900'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'funding_known': True,
                              'open_interest_usd': None},
            'BBB/USDT:USDT': {'turnover_24h': Decimal('800'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'funding_known': True,
                              'open_interest_usd': None},
            'CCC/USDT:USDT': {'turnover_24h': Decimal('10'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'funding_known': True,
                              'open_interest_usd': None},
        }
        collector = self._prepare(collector_cls, snapshot, 2)
        ccc = TradingPair.objects.get(exchange=self.account, symbol='CCC/USDT:USDT')
        Position.objects.create(
            account=self.account, pair=ccc, side='LONG', status='OPEN',
            size=Decimal('100'),
            entry_price=Decimal('1'), stop_loss_price=Decimal('0.9'),
        )

        run_market_data_scheduler()

        hb = SystemHeartbeat.objects.get(name='market_data_scheduler')
        self.assertEqual(hb.details.get('pairs_selected'), 3)
        self.assertEqual(hb.details.get('pairs_skipped'), 0)

    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing', return_value=[])
    @patch('apps.execution.outcome_evaluator.SignalOutcomeEvaluator.evaluate_account', return_value={'checked': 0, 'finalized': 0, 'statuses': {}})
    @patch('apps.market_data.tasks.evaluate_active_strategy', return_value={'action': 'HOLD'})
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_zero_limit_selects_all_pairs(
        self, collector_cls, _eval, _eval_account, _trailing,
    ):
        """0 вЂ” СЌС‚Рѕ В«РІСЃРµ РїР°СЂС‹В». РџСЂРѕРІРµСЂСЏРµРј РЅР° РЅРµРїСѓСЃС‚РѕРј СЃРЅРёРјРєРµ, РіРґРµ Р»РёРјРёС‚ СЂРµР°Р»СЊРЅРѕ РјРѕРі Р±С‹ СЃСЂР°Р±РѕС‚Р°С‚СЊ."""
        snapshot = {
            'AAA/USDT:USDT': {'turnover_24h': Decimal('900'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'funding_known': True,
                              'open_interest_usd': None},
            'BBB/USDT:USDT': {'turnover_24h': Decimal('800'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'funding_known': True,
                              'open_interest_usd': None},
            'CCC/USDT:USDT': {'turnover_24h': Decimal('700'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'funding_known': True,
                              'open_interest_usd': None},
        }
        self._prepare(collector_cls, snapshot, 0)

        run_market_data_scheduler()

        hb = SystemHeartbeat.objects.get(name='market_data_scheduler')
        self.assertEqual(hb.details.get('pairs_selected'), 3)
        self.assertEqual(hb.details.get('pairs_skipped'), 0)

    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing', return_value=[])
    @patch('apps.execution.outcome_evaluator.SignalOutcomeEvaluator.evaluate_account', return_value={'checked': 0, 'finalized': 0, 'statuses': {}})
    @patch('apps.market_data.tasks.evaluate_active_strategy', return_value={'action': 'HOLD'})
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_liquidity_cut_disabled_when_protection_unavailable(
        self, collector_cls, _eval, _eval_account, _trailing,
    ):
        """Р•СЃР»Рё РЅРµР»СЊР·СЏ РѕРїСЂРµРґРµР»РёС‚СЊ РїР°СЂС‹ СЃ РїРѕР·РёС†РёСЏРјРё, РѕС‚Р±РѕСЂ РІС‹РєР»СЋС‡Р°РµС‚СЃСЏ С†РµР»РёРєРѕРј."""
        snapshot = {
            'AAA/USDT:USDT': {'turnover_24h': Decimal('900'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'funding_known': True,
                              'open_interest_usd': None},
            'BBB/USDT:USDT': {'turnover_24h': Decimal('800'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'funding_known': True,
                              'open_interest_usd': None},
            'CCC/USDT:USDT': {'turnover_24h': Decimal('700'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'funding_known': True,
                              'open_interest_usd': None},
        }
        self._prepare(collector_cls, snapshot, 1)

        # РџР°С‚С‡РёРј СЃР°РјСѓ С„СѓРЅРєС†РёСЋ, Р° РЅРµ Position.objects.filter: РёРЅР°С‡Рµ С‚РµСЃС‚
        # РїСЂРѕРІРµСЂСЏРµС‚ РЅРµ В«РѕС‚Р±РѕСЂ РІС‹РєР»СЋС‡РµРЅВ», Р° С‚Рѕ, С‡С‚Рѕ РѕР±С…РѕРґ РїР°СЂ РЅРµ С‚СЂРѕРіР°РµС‚
        # Position РІРѕРІСЃРµ, вЂ” Рё РїСЂРѕС…РѕРґРёС‚ СЃР»СѓС‡Р°Р№РЅРѕ.
        with patch('apps.market_data.tasks._pairs_that_must_stay', return_value=None):
            run_market_data_scheduler()

        hb = SystemHeartbeat.objects.get(name='market_data_scheduler')
        self.assertEqual(hb.details.get('pairs_selected'), 3)
        self.assertEqual(hb.details.get('pairs_skipped'), 0)

    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing', return_value=[])
    @patch('apps.execution.outcome_evaluator.SignalOutcomeEvaluator.evaluate_account', return_value={'checked': 0, 'finalized': 0, 'statuses': {}})
    @patch('apps.market_data.tasks.evaluate_active_strategy', return_value={'action': 'HOLD'})
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_each_worker_thread_uses_its_own_exchange_client(
        self, collector_cls, _eval, _eval_account, _trailing,
    ):
        """РљР»РёРµРЅС‚ CCXT РЅРµ РїРѕС‚РѕРєРѕР±РµР·РѕРїР°СЃРµРЅ: Сѓ РєР°Р¶РґРѕРіРѕ РїРѕС‚РѕРєР° РґРѕР»Р¶РµРЅ Р±С‹С‚СЊ СЃРІРѕР№."""
        gs = SystemGlobalSettings.get_settings()
        gs.strategy_mode = 'STUDIO_ACTIVE'
        gs.execution_mode = 'SIGNALS'
        gs.max_pairs_by_liquidity = 0
        gs.save()

        used = {}

        def make_client(*args, **kwargs):
            client = MagicMock()
            client.fetch_market_snapshot.return_value = {}
            client.fetch_and_save_derivatives.return_value = SimpleNamespace(
                mark_price=Decimal('1'), spot_price=None,
                funding_rate=Decimal('0'), open_interest=Decimal('0'),
            )
            client.save_candles.return_value = 0

            def rows(symbol, timeframe, limit):
                # Задержка держит поток занятым, пока пул не поднимет остальные:
                # иначе одна быстрая задача успевает забрать все пары, и тест
                # падает не из-за ошибки в коде, а из-за планировщика потоков.
                time.sleep(0.05)
                name = threading.current_thread().name
                used.setdefault(name, set()).add(id(client))
                return [{'timestamp': timezone.now(), 'open': Decimal('1'),
                         'high': Decimal('1'), 'low': Decimal('1'),
                         'close': Decimal('1'), 'volume': Decimal('1')}]

            client.fetch_ohlcv_rows.side_effect = rows
            return client

        collector_cls.side_effect = make_client

        run_market_data_scheduler()

        self.assertGreater(len(used), 1, msg='СЃРІРµС‡Рё РіСЂСѓР·РёР»РёСЃСЊ РІ РѕРґРЅРѕРј РїРѕС‚РѕРєРµ')
        for name, client_ids in used.items():
            self.assertEqual(
                len(client_ids), 1,
                msg=f'РїРѕС‚РѕРє {name} РёСЃРїРѕР»СЊР·РѕРІР°Р» {len(client_ids)} РєР»РёРµРЅС‚РѕРІ',
            )
        self.assertEqual(len({next(iter(v)) for v in used.values()}), len(used))

    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing', return_value=[])
    @patch('apps.execution.outcome_evaluator.SignalOutcomeEvaluator.evaluate_account', return_value={'checked': 0, 'finalized': 0, 'statuses': {}})
    @patch('apps.market_data.tasks.evaluate_active_strategy', return_value={'action': 'HOLD'})
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_pair_missing_from_snapshot_is_logged(
        self, collector_cls, _eval, _eval_account, _trailing,
    ):
        """РџР°СЂР°-РїСЂРёР·СЂР°Рє (РЅРµС‚ РІ СЃРЅРёРјРєРµ) РЅРµ РґРѕР»Р¶РЅР° РёСЃС‡РµР·Р°С‚СЊ РјРѕР»С‡Р°."""
        snapshot = {
            'AAA/USDT:USDT': {'turnover_24h': Decimal('900'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'funding_known': True,
                              'open_interest_usd': None},
            'BBB/USDT:USDT': {'turnover_24h': Decimal('800'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'funding_known': True,
                              'open_interest_usd': None},
        }
        self._prepare(collector_cls, snapshot, 0)

        with self.assertLogs('apps.market_data.tasks', level='WARNING') as captured:
            run_market_data_scheduler()

        self.assertTrue(
            any('CCC/USDT:USDT' in line for line in captured.output),
            msg=captured.output,
        )

    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing', return_value=[])
    @patch('apps.execution.outcome_evaluator.SignalOutcomeEvaluator.evaluate_account', return_value={'checked': 0, 'finalized': 0, 'statuses': {}})
    @patch('apps.market_data.tasks.evaluate_active_strategy', return_value={'action': 'HOLD'})
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_candle_worker_exception_does_not_break_cycle(
        self, collector_cls, _eval, _eval_account, _trailing,
    ):
        collector = self._prepare(collector_cls, {}, 0)
        calls = {'n': 0}

        def flaky_rows(symbol, timeframe, limit):
            calls['n'] += 1
            if calls['n'] == 1:
                raise RuntimeError('Р±РёСЂР¶Р° РЅРµ РѕС‚РІРµС‚РёР»Р°')
            return []

        collector.fetch_ohlcv_rows.side_effect = flaky_rows

        run_market_data_scheduler()

        hb = SystemHeartbeat.objects.get(name='market_data_scheduler')
        self.assertEqual(hb.details.get('state'), 'ok')
        self.assertGreater(calls['n'], 1)

    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing', return_value=[])
    @patch('apps.execution.outcome_evaluator.SignalOutcomeEvaluator.evaluate_account', return_value={'checked': 0, 'finalized': 0, 'statuses': {}})
    @patch('apps.market_data.tasks.evaluate_active_strategy', return_value={'action': 'HOLD'})
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_candles_fetched_in_workers_and_saved_on_main_thread(
        self, collector_cls, _eval, _eval_account, _trailing,
    ):
        collector = self._prepare(collector_cls, {}, 0)

        fetch_threads, save_threads = set(), set()

        def fake_rows(symbol, timeframe, limit):
            fetch_threads.add(threading.current_thread().name)
            return [{'timestamp': timezone.now(), 'open': Decimal('1'),
                     'high': Decimal('1'), 'low': Decimal('1'),
                     'close': Decimal('1'), 'volume': Decimal('1')}]

        def fake_save(pair, timeframe, rows):
            save_threads.add(threading.current_thread().name)
            return 0

        collector.fetch_ohlcv_rows.side_effect = fake_rows
        collector.save_candles.side_effect = fake_save

        run_market_data_scheduler()

        self.assertTrue(fetch_threads)
        self.assertTrue(all(name.startswith('ThreadPoolExecutor') for name in fetch_threads))
        self.assertEqual(save_threads, {threading.main_thread().name})



class ProtectedPairsTests(TestCase):
    """РџР°СЂС‹, РєРѕС‚РѕСЂС‹Рµ РЅРµР»СЊР·СЏ С‚РµСЂСЏС‚СЊ РёР· С†РёРєР»Р° СЂР°РґРё РѕС‚Р±РѕСЂР° РїРѕ Р»РёРєРІРёРґРЅРѕСЃС‚Рё."""

    SYMBOLS = ('AAA/USDT:USDT', 'BBB/USDT:USDT', 'CCC/USDT:USDT')

    def setUp(self):
        user = User.objects.create_user(username='protect-pairs', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=user, name='Protect', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        self.pairs = {}
        for symbol in self.SYMBOLS:
            self.pairs[symbol] = TradingPair.objects.create(
                exchange=self.account, symbol=symbol,
                base_asset=symbol.split('/')[0], quote_asset='USDT',
                min_notional=Decimal('5.0'), is_active=True,
            )

    def _proposal(self, symbol, expires_in_hours):
        return TradeProposal.objects.create(
            account=self.account, pair=self.pairs[symbol], mode='PAPER',
            side='LONG', size_usd=Decimal('10'), entry_price=Decimal('1'),
            stop_loss_price=Decimal('0.9'),
            expires_at=timezone.now() + timedelta(hours=expires_in_hours),
        )

    def test_open_position_is_protected(self):
        pair = self.pairs['AAA/USDT:USDT']
        Position.objects.create(
            account=self.account, pair=pair, side='LONG', status='OPEN',
            size=Decimal('10'), entry_price=Decimal('1'),
            stop_loss_price=Decimal('0.9'),
        )

        protected, truncated = _pairs_that_must_stay(self.account)

        self.assertIn(pair.id, protected)
        self.assertEqual(truncated, 0)

    def test_open_carry_position_is_protected(self):
        """РљСЌСЂСЂРё вЂ” РґРІРµ РЅРѕРіРё; Р±РµР· С†РµРЅС‹ РїР°СЂС‹ РµС‘ С‚РµРєСѓС‰СѓСЋ Р±Р°Р·Сѓ Рё PnL РЅРµ РїРѕСЃС‡РёС‚Р°С‚СЊ."""
        pair = self.pairs['BBB/USDT:USDT']
        CarryPosition.objects.create(
            account=self.account, pair=pair, status='OPEN',
            spot_symbol='BBB/USDT', perp_symbol='BBB/USDT:USDT',
            spot_qty=Decimal('10'), perp_qty=Decimal('10'),
            spot_entry_price=Decimal('1'), perp_entry_price=Decimal('1'),
            spot_current_price=Decimal('1'), perp_current_price=Decimal('1'),
            capital_usd=Decimal('20'),
        )

        protected, truncated = _pairs_that_must_stay(self.account)

        self.assertIn(pair.id, protected)
        self.assertEqual(truncated, 0)

    def test_finished_cards_are_not_protected(self):
        pair = self.pairs['AAA/USDT:USDT']
        proposal = self._proposal('AAA/USDT:USDT', 2)
        proposal.outcome_is_final = True
        proposal.save(update_fields=['outcome_is_final'])

        protected, truncated = _pairs_that_must_stay(self.account)

        self.assertNotIn(pair.id, protected)
        self.assertEqual(truncated, 0)

    def test_watchlist_plan_pairs_are_protected(self):
        """Связка рабочего набора не должна выпадать из цикла по ликвидности.

        Если её пара окажется за пределами отбора, сигнал по ней просто не
        посчитается — и рабочий набор молча перестанет торговать.
        """
        from apps.strategies.models import SignalPlanLink

        pair = self.pairs['AAA/USDT:USDT']
        SignalPlanLink.objects.create(
            pair=pair, strategy='trend_breakout', timeframe='1d',
        )

        protected, truncated = _pairs_that_must_stay(
            self.account, strategy_mode='WATCHLIST',
        )

        self.assertIn(pair.id, protected)
        self.assertEqual(truncated, 0)

    def test_plan_pairs_are_not_protected_in_other_modes(self):
        """В остальных режимах план не влияет на отбор пар."""
        from apps.strategies.models import SignalPlanLink

        pair = self.pairs['AAA/USDT:USDT']
        SignalPlanLink.objects.create(
            pair=pair, strategy='trend_breakout', timeframe='1d',
        )

        protected, _truncated = _pairs_that_must_stay(
            self.account, strategy_mode='AUTO',
        )

        self.assertNotIn(pair.id, protected)

    def test_truncation_keeps_cards_with_nearest_deadline(self):
        """РЈСЃРµС‡РµРЅРёРµ РЅРµ РґРѕР»Р¶РЅРѕ РЅР°РІСЃРµРіРґР° РѕСЃС‚Р°РІР»СЏС‚СЊ РІ С†РёРєР»Рµ РѕРґРЅРё Рё С‚Рµ Р¶Рµ РєР°СЂС‚РѕС‡РєРё."""
        self._proposal('AAA/USDT:USDT', 5)
        self._proposal('BBB/USDT:USDT', 1)
        self._proposal('CCC/USDT:USDT', 3)

        protected, truncated = _pairs_that_must_stay(self.account, limit=2)

        self.assertEqual(truncated, 1)
        self.assertIn(self.pairs['BBB/USDT:USDT'].id, protected)
        self.assertIn(self.pairs['CCC/USDT:USDT'].id, protected)
        self.assertNotIn(self.pairs['AAA/USDT:USDT'].id, protected)

    def test_query_failure_disables_selection(self):
        """РћС€РёР±РєР° Р·Р°РїСЂРѕСЃР° вЂ” СЌС‚Рѕ В«РЅРµ РѕС‚Р±РёСЂР°Р№ РІРѕРІСЃРµВ», Р° РЅРµ В«Р·Р°С‰РёС‚С‹ РЅРµС‚В»."""
        with patch(
            'apps.market_data.tasks.TradeProposal.objects.filter',
            side_effect=RuntimeError('РЅРµС‚ С‚Р°Р±Р»РёС†С‹'),
        ):
            result = _pairs_that_must_stay(self.account)

        self.assertIsNone(result)

class CandleThrottleTests(SimpleTestCase):
    """РћРіСЂР°РЅРёС‡РёС‚РµР»СЊ С‡Р°СЃС‚РѕС‚С‹: РґРµСЃСЏС‚СЊ РїРѕС‚РѕРєРѕРІ РЅРµ РґРѕР»Р¶РЅС‹ РґР°РІР°С‚СЊ РґРµСЃСЏС‚СЊ С‡Р°СЃС‚РѕС‚."""

    def test_throttle_spaces_sequential_requests(self):
        from apps.market_data import tasks as tasks_module

        tasks_module._candle_last_request[0] = 0.0
        started = time.monotonic()
        for _ in range(4):
            tasks_module._throttle_candle_request()
        elapsed = time.monotonic() - started

        # Р§РµС‚С‹СЂРµ РІС‹Р·РѕРІР° вЂ” С‚СЂРё РёРЅС‚РµСЂРІР°Р»Р°. РџРµСЂРІС‹Р№ РЅРµ Р¶РґС‘С‚: Р»РёРјРёС‚ СѓР¶Рµ В«РґР°РІРЅРѕВ».
        self.assertGreaterEqual(elapsed, 2.5 * tasks_module.CANDLE_MIN_INTERVAL)
