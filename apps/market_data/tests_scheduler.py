import os
import threading
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings, UserTradingProfile
from apps.core.models import SystemHeartbeat
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.management.commands import run_scheduler as run_scheduler_cmd
from apps.market_data.models import DerivativesMetric
from apps.market_data.tasks import run_market_data_scheduler, scheduler_source
from apps.execution.models import TradeProposal
from apps.strategies.models import RadarSnapshot


class SchedulerTasksTests(SimpleTestCase):
    def test_scheduler_source_from_environment(self):
        with patch.dict(os.environ, {'NAUTILUS_SCHEDULER_SOURCE': 'docker'}):
            self.assertEqual(scheduler_source(), 'docker')
        with patch.dict(os.environ, {'NAUTILUS_SCHEDULER_SOURCE': ''}):
            self.assertEqual(scheduler_source(), 'in_app')

    def test_scheduler_calls_funding_and_rss(self):
        with patch.dict(os.environ, {}, clear=False), \
             patch('apps.market_data.management.commands.run_scheduler.run_market_data_scheduler', return_value=0), \
             patch('apps.market_data.management.commands.run_scheduler.backfill_funding') as funding, \
             patch('apps.market_data.management.commands.run_scheduler.sync_rss') as rss, \
             patch('apps.market_data.management.commands.run_scheduler.maybe_rotate_pairs', return_value=0):
            os.environ.pop('NAUTILUS_SCHEDULER_SOURCE', None)
            call_command('run_scheduler', once=True, verbosity=0)
            self.assertEqual(os.environ.get('NAUTILUS_SCHEDULER_SOURCE'), 'worker')
        funding.assert_called_once()
        rss.assert_called_once()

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


class SchedulerProcessIsolationTests(TestCase):
    def setUp(self):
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


class SchedulerSignalCardLimitTests(TestCase):
    """За цикл создаётся не больше N карточек — только самые сильные сетапы.

    Без лимита стратегия на 1000 пар даёт 500 карточек за цикл: это вход по
    половине рынка. Статистика по такому потоку показывает средний результат
    рынка, а не работу стратегии.
    """

    SYMBOLS = ('AAA/USDT:USDT', 'BBB/USDT:USDT', 'CCC/USDT:USDT', 'DDD/USDT:USDT')
    STRENGTH = {
        'AAA/USDT:USDT': 3.0,
        'BBB/USDT:USDT': 1.0,
        'CCC/USDT:USDT': 2.5,
        'DDD/USDT:USDT': 0.5,
    }

    def setUp(self):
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
        """0 = без ограничения: прежнее поведение сохраняется."""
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


class SchedulerBatchCollectionTests(TestCase):
    """Снимок рынка, отбор по ликвидности и свечи в потоках."""

    SYMBOLS = ('AAA/USDT:USDT', 'BBB/USDT:USDT', 'CCC/USDT:USDT')

    def setUp(self):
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
                              'open_interest_usd': None},
            'BBB/USDT:USDT': {'turnover_24h': Decimal('900'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'open_interest_usd': None},
            'CCC/USDT:USDT': {'turnover_24h': Decimal('500'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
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
        # Пустой снимок — это деградация: цикл пошёл по одной паре, и это видно.
        self.assertFalse(hb.details.get('snapshot_ok'))

    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing', return_value=[])
    @patch('apps.execution.outcome_evaluator.SignalOutcomeEvaluator.evaluate_account', return_value={'checked': 0, 'finalized': 0, 'statuses': {}})
    @patch('apps.market_data.tasks.evaluate_active_strategy', return_value={'action': 'HOLD'})
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_pair_with_open_position_stays_in_cycle_despite_liquidity_cut(
        self, collector_cls, _eval, _eval_account, _trailing,
    ):
        """Пара с открытой позицией обязана попасть в цикл: иначе стоп не проверяется."""
        from apps.execution.models import Position

        snapshot = {
            'AAA/USDT:USDT': {'turnover_24h': Decimal('900'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'open_interest_usd': None},
            'BBB/USDT:USDT': {'turnover_24h': Decimal('800'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'open_interest_usd': None},
            'CCC/USDT:USDT': {'turnover_24h': Decimal('10'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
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
        """0 — это «все пары». Проверяем на непустом снимке, где лимит реально мог бы сработать."""
        snapshot = {
            'AAA/USDT:USDT': {'turnover_24h': Decimal('900'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'open_interest_usd': None},
            'BBB/USDT:USDT': {'turnover_24h': Decimal('800'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'open_interest_usd': None},
            'CCC/USDT:USDT': {'turnover_24h': Decimal('700'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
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
        """Если нельзя определить пары с позициями, отбор выключается целиком."""
        snapshot = {
            'AAA/USDT:USDT': {'turnover_24h': Decimal('900'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'open_interest_usd': None},
            'BBB/USDT:USDT': {'turnover_24h': Decimal('800'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'open_interest_usd': None},
            'CCC/USDT:USDT': {'turnover_24h': Decimal('700'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'open_interest_usd': None},
        }
        self._prepare(collector_cls, snapshot, 1)

        with patch(
            'apps.market_data.tasks.Position.objects.filter',
            side_effect=RuntimeError('нет таблицы'),
        ):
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
        """Клиент CCXT не потокобезопасен: у каждого потока должен быть свой."""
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
                name = threading.current_thread().name
                used.setdefault(name, set()).add(id(client))
                return [{'timestamp': timezone.now(), 'open': Decimal('1'),
                         'high': Decimal('1'), 'low': Decimal('1'),
                         'close': Decimal('1'), 'volume': Decimal('1')}]

            client.fetch_ohlcv_rows.side_effect = rows
            return client

        collector_cls.side_effect = make_client

        run_market_data_scheduler()

        self.assertGreater(len(used), 1, msg='свечи грузились в одном потоке')
        for name, client_ids in used.items():
            self.assertEqual(
                len(client_ids), 1,
                msg=f'поток {name} использовал {len(client_ids)} клиентов',
            )
        self.assertEqual(len({next(iter(v)) for v in used.values()}), len(used))

    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing', return_value=[])
    @patch('apps.execution.outcome_evaluator.SignalOutcomeEvaluator.evaluate_account', return_value={'checked': 0, 'finalized': 0, 'statuses': {}})
    @patch('apps.market_data.tasks.evaluate_active_strategy', return_value={'action': 'HOLD'})
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_pair_missing_from_snapshot_is_logged(
        self, collector_cls, _eval, _eval_account, _trailing,
    ):
        """Пара-призрак (нет в снимке) не должна исчезать молча."""
        snapshot = {
            'AAA/USDT:USDT': {'turnover_24h': Decimal('900'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'open_interest_usd': None},
            'BBB/USDT:USDT': {'turnover_24h': Decimal('800'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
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
                raise RuntimeError('биржа не ответила')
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

