import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import Candle, DerivativesMetric, FundingHistory
from apps.strategies.backtest import BacktestEngine, Bar, FundingPoint
from apps.strategies.carry import CarryAnalyzer
from apps.strategies.dsr import TRIALS_MULTIPLICITY
from apps.strategies.gate import GateDecision, ResearchGate
from apps.strategies.models import (
    BacktestResult, OrchestratorDecision, PathConfig, StrategyParams,
)
from apps.strategies.orchestrator import Orchestrator
from apps.strategies.optimizer import StrategyOptimizer
from apps.strategies.services import FundingOISqueezeStrategy, ModerateTrendStrategy


class ResearchGateStatusTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='gate-user', password='x')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Gate', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC',
        )

    def test_status_explains_low_dsr(self):
        BacktestResult.objects.create(
            pair=self.pair, strategy='moderate_trend', engine_version=ResearchGate.ENGINE_VERSION,
            status='PASSED', is_oos_positive=True, oos_trades=50,
            oos_max_drawdown_pct=Decimal('5'), deflated_sharpe=Decimal('0.02'),
            deflated_sharpe_multiplicity=Decimal('0.02'),
            deflated_sharpe_trials=TRIALS_MULTIPLICITY,
            oos_net_return_pct=Decimal('3'), data_end=timezone.now(),
        )
        result = ResearchGate.status_for_pair(self.pair, strategy='moderate_trend')
        self.assertIn('dsr', json.dumps(result, ensure_ascii=False).lower())
        self.assertIn('live_blocked_reason', result)
        self.assertFalse(result['allowed'])


class StrategyParamsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='strat-user', password='x')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Strat', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            symbol='ETH/USDT:USDT', exchange=self.account, base_asset='ETH',
        )

    def test_from_db_applies_active_params(self):
        StrategyParams.objects.create(
            pair=self.pair,
            high_funding_threshold=Decimal('0.00045'),
            low_funding_threshold=Decimal('-0.00035'),
            stop_loss_pct=Decimal('0.02'),
            take_profit_pct=Decimal('0.05'),
            is_active=True,
        )
        strategy = FundingOISqueezeStrategy.from_db(self.pair.symbol, account=self.account)
        self.assertEqual(strategy.high_funding, Decimal('0.00045000'))
        self.assertEqual(strategy.low_funding, Decimal('-0.00035000'))
        self.assertEqual(strategy.stop_loss_pct, Decimal('0.020000'))
        self.assertEqual(strategy.take_profit_pct, Decimal('0.050000'))

    def test_from_db_ignores_inactive_params(self):
        StrategyParams.objects.create(pair=self.pair, is_active=False)
        strategy = FundingOISqueezeStrategy.from_db(self.pair.symbol, account=self.account)
        self.assertEqual(strategy.high_funding, FundingOISqueezeStrategy.DEFAULT_HIGH_FUNDING)

    def test_analyze_uses_params_for_levels(self):
        StrategyParams.objects.create(
            pair=self.pair, high_funding_threshold=Decimal('0.0001'),
            low_funding_threshold=Decimal('-0.0001'),
            stop_loss_pct=Decimal('0.02'), take_profit_pct=Decimal('0.10'),
            is_active=True,
        )
        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        Candle.objects.create(
            pair=self.pair, timeframe='1h', timestamp=now - timedelta(hours=1),
            open=Decimal('200'), high=Decimal('201'), low=Decimal('199'),
            close=Decimal('200'), volume=Decimal('10'),
        )
        FundingHistory.objects.create(
            pair=self.pair, timestamp=now, rate=Decimal('0.001'),
            interval_hours=8, source='bybit',
        )
        DerivativesMetric.objects.create(
            pair=self.pair, timestamp=now, funding_rate=Decimal('0.001'),
            open_interest=Decimal('1'), mark_price=Decimal('200'),
        )
        strategy = FundingOISqueezeStrategy.from_db(self.pair.symbol, account=self.account)
        signal = strategy.analyze(self.pair.symbol, account=self.account)
        self.assertEqual(signal['action'], 'SHORT')
        self.assertAlmostEqual(float(signal['stop_loss']), 204.0, places=6)
        self.assertAlmostEqual(float(signal['take_profit']), 180.0, places=6)

    def test_analyze_is_exchange_scoped(self):
        other = ExchangeAccount.objects.create(
            user=self.user, name='Strat OKX', exchange_id='okx',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        DerivativesMetric.objects.create(
            pair=self.pair, timestamp=timezone.now(), funding_rate=Decimal('0.001'),
            open_interest=Decimal('1'), mark_price=Decimal('200'),
        )
        strategy = FundingOISqueezeStrategy()
        signal = strategy.analyze(self.pair.symbol, account=other)
        self.assertEqual(signal['action'], 'HOLD')
        self.assertIn('не найдена', signal['reason'].lower())


class OptimizerTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='opt-user', password='x')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Opt', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            symbol='SOL/USDT:USDT', exchange=self.account, base_asset='SOL',
        )

    def _seed_history(self, candles=80, metrics=80):
        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        price = Decimal('100')
        for i in range(candles):
            ts = now - timedelta(hours=candles - i)
            delta = Decimal('1.0') if i % 3 else Decimal('-0.8')
            price += delta
            Candle.objects.create(
                pair=self.pair, timeframe='1h', timestamp=ts,
                open=price, high=price + 2, low=price - 2,
                close=price, volume=Decimal('10'),
            )
        for i in range(min(metrics, candles)):
            ts = now - timedelta(hours=candles - i)
            funding = (
                Decimal('0.0005') if i % 4 == 0
                else Decimal('-0.0004') if i % 4 == 2
                else Decimal('0.00005')
            )
            DerivativesMetric.objects.create(
                pair=self.pair, timestamp=ts, funding_rate=funding,
                open_interest=Decimal('1000'), open_interest_usd=Decimal('100000'),
                mark_price=price,
            )

    def test_optimizer_persists_and_activates_best_params(self):
        self._seed_history()
        result = StrategyOptimizer.optimize_thresholds(
            self.pair.symbol, n_trials=3, account=self.account
        )
        self.assertNotIn('error', result, result.get('error'))
        self.assertTrue(result['applied'])

        active = StrategyParams.objects.filter(pair=self.pair, is_active=True)
        self.assertEqual(active.count(), 1)
        params = active.first()
        self.assertEqual(params.trials, 3)
        self.assertGreaterEqual(params.high_funding_threshold, Decimal('0.0001'))
        self.assertLessEqual(params.high_funding_threshold, Decimal('0.0006'))

        strategy = FundingOISqueezeStrategy.from_db(self.pair.symbol, account=self.account)
        self.assertEqual(strategy.high_funding, params.high_funding_threshold)

    def test_optimizer_deactivates_previous_params(self):
        old = StrategyParams.objects.create(pair=self.pair, is_active=True, trials=1)
        self._seed_history()
        StrategyOptimizer.optimize_thresholds(self.pair.symbol, n_trials=2, account=self.account)
        old.refresh_from_db()
        self.assertFalse(old.is_active)

    def test_optimizer_refuses_without_history(self):
        result = StrategyOptimizer.optimize_thresholds(
            self.pair.symbol, n_trials=2, account=self.account
        )
        self.assertIn('error', result)
        self.assertIn('свечей', result['error'])
        self.assertFalse(StrategyParams.objects.filter(pair=self.pair).exists())


class ResearchTestBase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='research-user', password='x')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Research', exchange_id='bybit',
            balance_usdt=Decimal('10000'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC',
            min_notional=Decimal('5'),
        )
        self.now = timezone.now().replace(minute=0, second=0, microsecond=0)

    def seed_history(
        self, bars=420, funding_rate='0.0002', extreme_funding=True,
        spot_price=None,
    ):
        price = 100.0
        for i in range(bars):
            ts = self.now - timedelta(hours=bars - i)
            price = 100.0 + i * 0.04 + (2.0 if i % 20 < 10 else -2.0)
            Candle.objects.create(
                pair=self.pair, timeframe='1h', timestamp=ts,
                open=Decimal(str(price)), high=Decimal(str(price + 1.5)),
                low=Decimal(str(price - 1.5)), close=Decimal(str(price + 0.2)),
                volume=Decimal('10'),
            )
        for i in range(0, bars, 8):
            ts = self.now - timedelta(hours=bars - i)
            rate = Decimal(funding_rate)
            if extreme_funding:
                if i % 40 == 0:
                    rate = Decimal('0.001')
                elif i % 40 == 20:
                    rate = Decimal('-0.001')
            FundingHistory.objects.create(
                pair=self.pair, timestamp=ts, rate=rate,
                interval_hours=8, source='bybit',
            )
        DerivativesMetric.objects.create(
            pair=self.pair, timestamp=self.now, funding_rate=Decimal(funding_rate),
            open_interest=Decimal('1000'), open_interest_usd=Decimal('100000'),
            mark_price=Decimal('100'),
            spot_price=Decimal(str(spot_price)) if spot_price is not None else None,
        )

    def add_fresh_carry_metric(self, spot_price=None, mark_price='100', funding_rate='0.0002'):
        """Add a fresh BTC/ETH metric with both legs for carry execution tests."""
        DerivativesMetric.objects.create(
            pair=self.pair, timestamp=timezone.now(),
            funding_rate=Decimal(funding_rate),
            open_interest=Decimal('1000'), open_interest_usd=Decimal('100000'),
            mark_price=Decimal(str(mark_price)),
            spot_price=Decimal(str(spot_price if spot_price is not None else mark_price)),
            next_funding_time=timezone.now() + timedelta(hours=8),
        )


class CarryAnalyzerTests(ResearchTestBase):
    def test_net_apr_after_fees_and_capital_split(self):
        self.seed_history(bars=420, funding_rate='0.0002', extreme_funding=False)
        result = CarryAnalyzer.analyze_pair(
            self.pair, now=self.now, capital_split_pct=50, min_net_apr_pct=5, days=30,
        )
        # 0.0002 * 3 * 365 = 21.9% gross; 50% capital = 10.95%; fees 1.68%.
        self.assertAlmostEqual(result['funding_30d_apr_pct'], 21.9, places=1)
        self.assertAlmostEqual(result['net_apr_pct'], 9.27, places=1)
        self.assertTrue(result['is_actionable'])

    def test_negative_funding_is_not_actionable(self):
        self.seed_history(bars=420, funding_rate='-0.0001', extreme_funding=False)
        result = CarryAnalyzer.analyze_pair(
            self.pair, now=self.now, capital_split_pct=50, min_net_apr_pct=5, days=30,
        )
        self.assertLess(result['net_apr_pct'], 0)
        self.assertFalse(result['is_actionable'])

    def test_scan_persists_snapshot(self):
        self.seed_history(extreme_funding=False)
        results = CarryAnalyzer.scan(self.account, min_net_apr_pct=5, save=True)
        self.assertEqual(len(results), 1)
        self.assertTrue(self.pair.carry_snapshots.exists())


ALL_MODE_STRATEGY_KEYS = (
    'trend_breakout', 'volatility_squeeze', 'mean_reversion',
    'triple_supertrend', 'moderate_trend', 'funding_squeeze',
)


class ResearchGateTests(ResearchTestBase):
    def _result(self, **kwargs):
        defaults = dict(
            pair=self.pair, strategy='funding_squeeze', engine_version='wf-v1',
            status='PASSED', data_end=self.now, oos_net_return_pct=Decimal('5'),
            oos_max_drawdown_pct=Decimal('5'), oos_trades=10,
            deflated_sharpe=Decimal('0.9'),
            deflated_sharpe_multiplicity=Decimal('0.9'),
            deflated_sharpe_trials=TRIALS_MULTIPLICITY,
            is_oos_positive=True,
        )
        defaults.update(kwargs)
        return BacktestResult.objects.create(**defaults)

    def test_blocks_without_result(self):
        settings = SystemGlobalSettings.get_settings()
        settings.require_research_approval = True
        settings.save()
        decision = ResearchGate.evaluate(self.pair, settings)
        self.assertFalse(decision.allowed)

    def test_allows_fresh_positive_oos(self):
        settings = SystemGlobalSettings.get_settings()
        settings.require_research_approval = True
        settings.min_oos_trades = 3
        settings.max_oos_drawdown_pct = Decimal('25')
        settings.min_deflated_sharpe = Decimal('0')
        settings.research_max_age_days = 180
        settings.save()
        self._result()
        decision = ResearchGate.evaluate(self.pair, settings)
        self.assertTrue(decision.allowed, decision.reason)

    def test_selects_backtest_for_requested_strategy(self):
        settings = SystemGlobalSettings.get_settings()
        settings.require_research_approval = True
        settings.min_oos_trades = 3
        settings.max_oos_drawdown_pct = Decimal('25')
        settings.min_deflated_sharpe = Decimal('0')
        settings.research_max_age_days = 180
        settings.save()

        self._result(
            strategy='funding_squeeze', status='FAILED',
            oos_net_return_pct=Decimal('-1'), is_oos_positive=False,
        )
        self._result(strategy='moderate_trend')

        moderate = ResearchGate.evaluate(
            self.pair, settings, strategy='moderate_trend',
        )
        self.assertTrue(moderate.allowed, moderate.reason)
        self.assertEqual(moderate.result.strategy, 'moderate_trend')

        funding = ResearchGate.evaluate(
            self.pair, settings, strategy='funding_squeeze',
        )
        self.assertFalse(funding.allowed)

    def test_selects_backtest_for_requested_timeframe(self):
        settings = SystemGlobalSettings.get_settings()
        settings.require_research_approval = True
        settings.min_oos_trades = 3
        settings.max_oos_drawdown_pct = Decimal('25')
        settings.min_deflated_sharpe = Decimal('0')
        settings.research_max_age_days = 180
        settings.save()

        self._result(strategy='volatility_squeeze', timeframe='12h')
        # Провал на 1h создан позже и без фильтра по ТФ перекрыл бы 12h.
        self._result(
            strategy='volatility_squeeze', timeframe='1h', status='FAILED',
            oos_net_return_pct=Decimal('-1'), is_oos_positive=False,
        )

        passed = ResearchGate.evaluate(
            self.pair, settings, strategy='volatility_squeeze', timeframe='12h',
        )
        self.assertTrue(passed.allowed, passed.reason)
        self.assertEqual(passed.result.timeframe, '12h')

        blocked = ResearchGate.evaluate(
            self.pair, settings, strategy='volatility_squeeze', timeframe='1h',
        )
        self.assertFalse(blocked.allowed)

    def test_blocks_stale_or_thin_result(self):
        settings = SystemGlobalSettings.get_settings()
        settings.require_research_approval = True
        settings.min_oos_trades = 3
        settings.save()
        self._result(oos_trades=1)
        self.assertFalse(ResearchGate.evaluate(self.pair, settings).allowed)

        BacktestResult.objects.all().delete()
        self._result(data_end=self.now - timedelta(days=365))
        self.assertFalse(ResearchGate.evaluate(self.pair, settings).allowed)

    def _research_settings_for_all(self):
        settings = SystemGlobalSettings.get_settings()
        settings.require_research_approval = True
        settings.min_oos_trades = 3
        settings.max_oos_drawdown_pct = Decimal('25')
        settings.min_deflated_sharpe = Decimal('0')
        settings.research_max_age_days = 180
        settings.save()
        return settings

    def _seed_all_results(self, overrides=None):
        overrides = overrides or {}
        for strategy in ALL_MODE_STRATEGY_KEYS:
            params = {'strategy': strategy}
            params.update(overrides.get(strategy, {}))
            self._result(**params)

    def test_all_gate_requires_every_strategy_passed(self):
        settings = self._research_settings_for_all()
        self._seed_all_results({
            'trend_breakout': dict(
                status='FAILED', oos_net_return_pct=Decimal('-1'),
                is_oos_positive=False,
            ),
        })
        decision = ResearchGate.evaluate(self.pair, settings, strategy='all')
        self.assertFalse(decision.allowed)
        self.assertIn('trend_breakout', decision.reason)

    def test_all_gate_allows_when_every_strategy_passed(self):
        settings = self._research_settings_for_all()
        self._seed_all_results()
        decision = ResearchGate.evaluate(self.pair, settings, strategy='all')
        self.assertTrue(decision.allowed, decision.reason)

    def test_all_gate_blocks_when_a_strategy_has_no_backtest(self):
        settings = self._research_settings_for_all()
        for strategy in ALL_MODE_STRATEGY_KEYS:
            if strategy != 'triple_supertrend':
                self._result(strategy=strategy)
        decision = ResearchGate.evaluate(self.pair, settings, strategy='all')
        self.assertFalse(decision.allowed)
        self.assertIn('triple_supertrend', decision.reason)

    def test_all_gate_blocks_stale_strategy(self):
        settings = self._research_settings_for_all()
        self._seed_all_results({
            'mean_reversion': dict(data_end=self.now - timedelta(days=365)),
        })
        decision = ResearchGate.evaluate(self.pair, settings, strategy='all')
        self.assertFalse(decision.allowed)
        self.assertIn('mean_reversion', decision.reason)

    def test_all_gate_status_for_pair_reports_blocking_strategy(self):
        self._research_settings_for_all()
        self._seed_all_results({
            'volatility_squeeze': dict(
                status='FAILED', oos_net_return_pct=Decimal('-2'),
                is_oos_positive=False,
            ),
        })
        status = ResearchGate.status_for_pair(self.pair, strategy='all')
        self.assertFalse(status['allowed'])
        self.assertIn('volatility_squeeze', status['live_blocked_reason'])

    def test_strategy_for_mode_maps_all_to_aggregate_gate(self):
        self.assertEqual(ResearchGate.strategy_for_mode('ALL'), 'all')
        self.assertEqual(tuple(ResearchGate.ALL_STRATEGIES), ALL_MODE_STRATEGY_KEYS)

    def _walk_forward_with_passing_gate(self, strategy='trend_breakout'):
        self.seed_history(bars=420)
        # Изолируем саму маркировку: отдельный бэктест «прошёл» гейт,
        # но в ALL это не должно давать LIVE без остальных пяти стратегий.
        with patch.object(
            ResearchGate, 'evaluate_result',
            return_value=GateDecision(True, 'тест: гейт пройден'),
        ):
            return BacktestEngine.run_walk_forward(
                self.pair, strategy=strategy, train_days=7, test_days=2,
                step_days=2, min_train_bars=50, min_test_bars=10,
            )

    def test_all_mode_does_not_approve_single_passing_result(self):
        settings = self._research_settings_for_all()
        settings.strategy_mode = 'ALL'
        settings.save(update_fields=['strategy_mode'])
        result = self._walk_forward_with_passing_gate()
        self.assertNotEqual(result.status, 'INSUFFICIENT')
        self.assertFalse(result.approved_for_live)

    def test_all_mode_approves_result_when_every_strategy_passed(self):
        settings = self._research_settings_for_all()
        settings.strategy_mode = 'ALL'
        settings.save(update_fields=['strategy_mode'])
        for strategy in ALL_MODE_STRATEGY_KEYS:
            if strategy != 'trend_breakout':
                self._result(strategy=strategy)
        result = self._walk_forward_with_passing_gate()
        self.assertTrue(result.approved_for_live)

    def test_single_mode_keeps_per_result_approval(self):
        settings = self._research_settings_for_all()
        settings.strategy_mode = 'TREND_BREAKOUT'
        settings.save(update_fields=['strategy_mode'])
        result = self._walk_forward_with_passing_gate()
        self.assertTrue(result.approved_for_live)


class BacktestEngineTests(ResearchTestBase):
    def test_signal_enters_next_bar_open(self):
        t0 = self.now - timedelta(hours=3)
        bars = [
            Bar(t0, 100, 101, 99, 100, 1),
            Bar(t0 + timedelta(hours=1), 110, 111, 109, 110, 1),
            Bar(t0 + timedelta(hours=2), 110, 111, 109, 110, 1),
        ]
        funding = [FundingPoint(t0 + timedelta(hours=1), 0.001, 8)]
        params = {'high_threshold': 0.0003, 'low_threshold': -1.0,
                  'sl_pct': 0.01, 'tp_pct': 0.02, 'max_hold_bars': 1}
        sim = BacktestEngine.simulate(bars, funding, params, strategy='funding_squeeze')
        self.assertEqual(len(sim['trades']), 1)
        trade = sim['trades'][0]
        self.assertEqual(trade['side'], 'SHORT')
        self.assertAlmostEqual(trade['entry'], 110 * (1 - 0.0002), places=6)

    def test_stop_wins_when_stop_and_tp_hit_same_bar(self):
        t0 = self.now - timedelta(hours=3)
        bars = [
            Bar(t0, 100, 101, 99, 100, 1),
            Bar(t0 + timedelta(hours=1), 110, 115, 105, 110, 1),
            Bar(t0 + timedelta(hours=2), 110, 111, 109, 110, 1),
        ]
        funding = [FundingPoint(t0 + timedelta(hours=1), 0.001, 8)]
        params = {'high_threshold': 0.0003, 'low_threshold': -1.0,
                  'sl_pct': 0.01, 'tp_pct': 0.02, 'max_hold_bars': 5}
        sim = BacktestEngine.simulate(bars, funding, params, strategy='funding_squeeze')
        self.assertEqual(sim['trades'][0]['reason'], 'stop')

    def test_funding_is_charged_on_settlement(self):
        t0 = self.now - timedelta(hours=4)
        bars = [
            Bar(t0, 100, 101, 99, 100, 1),
            Bar(t0 + timedelta(hours=1), 100, 101, 99, 100, 1),
            Bar(t0 + timedelta(hours=2), 100, 101, 99, 100, 1),
            Bar(t0 + timedelta(hours=3), 100, 101, 99, 100, 1),
            Bar(t0 + timedelta(hours=4), 100, 101, 99, 100, 1),
        ]
        funding = [
            FundingPoint(t0 + timedelta(hours=1), 0.001, 8),
            FundingPoint(t0 + timedelta(hours=3), 0.001, 8),
        ]
        params = {'high_threshold': 0.0003, 'low_threshold': -1.0,
                  'sl_pct': 0.05, 'tp_pct': 0.10, 'max_hold_bars': 3}
        sim = BacktestEngine.simulate(bars, funding, params, strategy='funding_squeeze')
        self.assertEqual(len(sim['trades']), 1)
        # SHORT получает положительный funding.
        self.assertGreater(sim['trades'][0]['funding'], 0)
        self.assertGreater(sim['trades'][0]['fees'], 0)

    def test_walk_forward_persists_only_oos_metrics(self):
        self.seed_history(bars=420)
        result = BacktestEngine.run_walk_forward(
            self.pair, strategy='funding_squeeze', train_days=7, test_days=2,
            step_days=2, min_train_bars=50, min_test_bars=10,
        )
        self.assertIn(result.status, ('PASSED', 'FAILED', 'INSUFFICIENT'))
        if result.status != 'INSUFFICIENT':
            self.assertGreaterEqual(result.folds, 1)
            self.assertEqual(result.engine_version, 'wf-v1')
            self.assertIn('net_return_pct', result.metrics)

    def test_supertrend_and_wavetrend_have_no_lookahead(self):
        from apps.strategies.backtest import _supertrend, _wavetrend

        t0 = self.now - timedelta(hours=80)
        bars = []
        price = 100.0
        for i in range(60):
            price += 1.2 if i < 35 else -2.5
            bars.append(Bar(t0 + timedelta(hours=i), price, price + 1.0, price - 1.0, price, 100.0))

        band_full, dir_full = _supertrend(bars, period=10, multiplier=2.0)
        wt1_full, wt2_full = _wavetrend(bars, n1=10, n2=21)

        # Prefix up to bar 40 must match identically (zero lookahead).
        band_prefix, dir_prefix = _supertrend(bars[:41], period=10, multiplier=2.0)
        wt1_prefix, wt2_prefix = _wavetrend(bars[:41], n1=10, n2=21)
        self.assertEqual(dir_full[40], dir_prefix[40])
        self.assertAlmostEqual(band_full[40], band_prefix[40], places=8)
        self.assertAlmostEqual(wt1_full[40], wt1_prefix[40], places=8)
        self.assertAlmostEqual(wt2_full[40], wt2_prefix[40], places=8)
        # Direction flips from bullish in uptrend to bearish in sharp selloff.
        self.assertEqual(dir_full[30], 1)
        self.assertEqual(dir_full[55], -1)

    def test_stepped_trailing_stop_locks_profit_without_intrabar_lookahead(self):
        from unittest.mock import patch

        t0 = self.now - timedelta(hours=6)
        bars = [
            Bar(t0, 100.0, 100.5, 99.5, 100.0, 10.0),
            # Entry at bar[1].open=100, stop_pct=0.02 (R=2.0), high=105 (+2.5R -> 3 steps of 0.75R -> new stop = entry + 1.5R ~= 103.0)
            Bar(t0 + timedelta(hours=1), 100.0, 105.0, 99.5, 104.0, 10.0),
            # Reversal hits trailed stop around 103 (profitable exit, NOT initial stop at 98!)
            Bar(t0 + timedelta(hours=2), 104.0, 104.2, 101.0, 101.5, 10.0),
            Bar(t0 + timedelta(hours=3), 101.5, 102.0, 101.0, 101.5, 10.0),
        ]
        sig = {'side': 1, 'stop_pct': 0.02, 'tp_pct': 0.20, 'step_r': 0.75}
        with patch.object(BacktestEngine, '_signal_triple_supertrend', side_effect=[sig, None, None]):
            sim = BacktestEngine.simulate(
                bars, [], {'step_r': 0.75, 'max_hold_bars': 10}, strategy='triple_supertrend',
            )
        self.assertEqual(len(sim['trades']), 1)
        trade = sim['trades'][0]
        self.assertEqual(trade['reason'], 'stop')
        self.assertGreater(trade['exit'], trade['entry'] * 1.025)
        self.assertGreater(trade['pnl'], 0)

    def test_frontman_strategies_default_grids_and_simulate_smoke(self):
        t0 = self.now - timedelta(hours=260)
        bars = []
        price = 100.0
        for i in range(250):
            delta = 0.6 if (i // 20) % 2 == 0 else -0.45
            price = max(10.0, price + delta)
            bars.append(Bar(t0 + timedelta(hours=i), price, price + 1.2, price - 1.2, price + 0.2, 100.0))
        for strat in ('wave_reversal', 'ema_supertrend', 'triple_supertrend'):
            grid = BacktestEngine._default_grid(strat)
            self.assertGreaterEqual(len(grid), 6)
            sim = BacktestEngine.simulate(bars, [], grid[0], strategy=strat, timeframe='4h')
            self.assertIn('metrics', sim)
            self.assertEqual(len(sim['curve']), len(bars))


class ModerateTrendStrategyTests(ResearchTestBase):
    def test_returns_hold_without_enough_history(self):
        signal = ModerateTrendStrategy().analyze(self.pair.symbol, account=self.account)
        self.assertEqual(signal['action'], 'HOLD')
        self.assertEqual(signal['strategy'], 'moderate_trend')

    def test_analyze_with_full_history_returns_valid_signal(self):
        self.seed_history(bars=260)
        signal = ModerateTrendStrategy().analyze(self.pair.symbol, account=self.account)
        self.assertIn(signal['action'], ('LONG', 'SHORT', 'HOLD'))
        self.assertEqual(signal['strategy'], 'moderate_trend')



class OrchestratorTests(ResearchTestBase):
    def _enable_carry_execution(self):
        settings = SystemGlobalSettings.get_settings()
        settings.carry_execution_enabled = True
        settings.save()

    def _fix_mark_price(self):
        last = Candle.objects.filter(pair=self.pair, timeframe='1h').order_by('-timestamp').first()
        DerivativesMetric.objects.update_or_create(
            pair=self.pair, timestamp=self.now,
            defaults={
                'funding_rate': Decimal('0.0002'),
                'open_interest': Decimal('1000'),
                'open_interest_usd': Decimal('100000'),
                'mark_price': last.close if last else Decimal('100'),
            },
        )

    def test_default_paths_are_conservative(self):
        configs = {c.path: c for c in PathConfig.ensure_defaults()}
        self.assertFalse(configs['MARKET_MAKING'].is_enabled)
        self.assertFalse(configs['MARKET_MAKING'].execution_ready)
        self.assertFalse(configs['MARKET_MAKING'].live_ready)
        self.assertTrue(configs['CARRY'].is_enabled)
        self.assertTrue(configs['CARRY'].execution_ready)
        self.assertFalse(configs['CARRY'].live_ready)
        self.assertTrue(configs['DIRECTIONAL'].execution_ready)
        self.assertTrue(configs['DIRECTIONAL'].live_ready)

    def test_without_pair_yolo_holds_cash(self):
        decision = Orchestrator.evaluate(
            self.account, pair=None, mode='YOLO', trade_mode='PAPER', persist=False,
        )
        self.assertEqual(decision['cash_pct'], 100.0)
        self.assertEqual(decision['allocated_pct'], 0.0)
        statuses = {p['path']: p['status'] for p in decision['paths']}
        self.assertEqual(statuses['MARKET_MAKING'], 'DISABLED')
        self.assertEqual(statuses['CARRY'], 'UNAVAILABLE')
        self.assertEqual(statuses['DIRECTIONAL'], 'UNAVAILABLE')

    def test_yolo_paper_allocates_to_ready_directional_path(self):
        self.seed_history(bars=420, funding_rate='0.0002', extreme_funding=False)
        self._fix_mark_price()
        decision = Orchestrator.evaluate(
            self.account, self.pair, mode='YOLO', trade_mode='PAPER', persist=False,
        )
        paths = {p['path']: p for p in decision['paths']}
        self.assertEqual(paths['DIRECTIONAL']['status'], 'READY', paths['DIRECTIONAL'])
        # No spot_price in the legacy fixture: carry must stay unavailable
        # rather than opening a one-legged position.
        self.assertEqual(paths['CARRY']['status'], 'UNAVAILABLE', paths['CARRY'])
        self.assertGreater(paths['DIRECTIONAL']['allocation_pct'], 0)
        self.assertLessEqual(paths['DIRECTIONAL']['allocation_pct'], 35.0)
        self.assertGreaterEqual(decision['cash_pct'], 30.0)
        self.assertAlmostEqual(decision['allocated_pct'] + decision['cash_pct'], 100.0, places=2)

    def test_yolo_live_is_blocked_without_research_approval(self):
        self.seed_history(bars=420, funding_rate='0.0002', extreme_funding=False)
        self._fix_mark_price()
        settings = SystemGlobalSettings.get_settings()
        settings.require_research_approval = True
        settings.save()
        decision = Orchestrator.evaluate(
            self.account, self.pair, mode='YOLO', trade_mode='LIVE', persist=False,
        )
        paths = {p['path']: p for p in decision['paths']}
        self.assertEqual(paths['DIRECTIONAL']['status'], 'BLOCKED_LIVE', paths['DIRECTIONAL'])
        self.assertEqual(decision['cash_pct'], 100.0)

    def test_carry_never_allocates_without_paired_leg_executor(self):
        self.seed_history(bars=420, funding_rate='0.0002', extreme_funding=False)
        self._fix_mark_price()
        self.add_fresh_carry_metric()
        PathConfig.objects.filter(path='CARRY').update(execution_ready=False)
        decision = Orchestrator.evaluate(
            self.account, self.pair, mode='YOLO', trade_mode='PAPER', persist=False,
        )
        carry = next(p for p in decision['paths'] if p['path'] == 'CARRY')
        self.assertTrue(carry['metrics']['is_actionable'])
        self.assertEqual(carry['status'], 'ANALYTICS_ONLY')
        self.assertEqual(carry['allocation_pct'], 0.0)

    def test_carry_paper_allocates_when_executor_and_data_are_ready(self):
        self.seed_history(bars=420, funding_rate='0.0002', extreme_funding=False)
        self._fix_mark_price()
        self.add_fresh_carry_metric()
        self._enable_carry_execution()
        decision = Orchestrator.evaluate(
            self.account, self.pair, mode='YOLO', trade_mode='PAPER', persist=False,
        )
        paths = {p['path']: p for p in decision['paths']}
        self.assertEqual(paths['CARRY']['status'], 'READY', paths['CARRY'])
        self.assertGreater(paths['CARRY']['allocation_pct'], 0)
        self.assertLessEqual(paths['CARRY']['allocation_pct'], 35.0)
        self.assertGreaterEqual(decision['cash_pct'], 30.0)
        self.assertAlmostEqual(decision['allocated_pct'] + decision['cash_pct'], 100.0, places=2)

    def test_carry_live_is_blocked_even_when_paper_executor_is_ready(self):
        self.seed_history(bars=420, funding_rate='0.0002', extreme_funding=False)
        self._fix_mark_price()
        self.add_fresh_carry_metric()
        self._enable_carry_execution()
        decision = Orchestrator.evaluate(
            self.account, self.pair, mode='YOLO', trade_mode='LIVE', persist=False,
        )
        carry = next(p for p in decision['paths'] if p['path'] == 'CARRY')
        self.assertEqual(carry['status'], 'BLOCKED_LIVE', carry)
        self.assertEqual(carry['allocation_pct'], 0.0)

    def test_carry_only_mode_disables_directional_entries(self):
        self.seed_history(bars=420, funding_rate='0.0002', extreme_funding=False)
        self._fix_mark_price()
        self.add_fresh_carry_metric()
        self._enable_carry_execution()
        settings = SystemGlobalSettings.get_settings()
        settings.strategy_mode = 'CARRY_ONLY'
        settings.save()
        decision = Orchestrator.evaluate(
            self.account, self.pair, mode='YOLO', trade_mode='PAPER', persist=False,
        )
        paths = {p['path']: p for p in decision['paths']}
        self.assertEqual(paths['DIRECTIONAL']['status'], 'DISABLED', paths['DIRECTIONAL'])
        self.assertEqual(paths['CARRY']['status'], 'READY', paths['CARRY'])
        self.assertGreater(paths['CARRY']['allocation_pct'], 0)

    def test_allocation_respects_cash_buffer_and_gross_cap(self):
        self.seed_history(bars=420, funding_rate='0.0002', extreme_funding=False)
        self._fix_mark_price()
        settings = SystemGlobalSettings.get_settings()
        settings.yolo_cash_buffer_pct = Decimal('10')
        settings.yolo_max_gross_pct = Decimal('90')
        settings.yolo_max_path_pct = Decimal('90')
        settings.save()
        PathConfig.objects.filter(path='DIRECTIONAL').update(max_allocation_pct=Decimal('90'))
        decision = Orchestrator.evaluate(
            self.account, self.pair, mode='YOLO', trade_mode='PAPER', persist=False,
        )
        self.assertLessEqual(decision['allocated_pct'], 90.0)
        self.assertGreaterEqual(decision['cash_pct'], 10.0)
        self.assertAlmostEqual(decision['allocated_pct'] + decision['cash_pct'], 100.0, places=2)

    def test_expert_mode_is_advisory_and_keeps_cash(self):
        self.seed_history(bars=420, funding_rate='0.0002', extreme_funding=False)
        self._fix_mark_price()
        decision = Orchestrator.evaluate(
            self.account, self.pair, mode='EXPERT', trade_mode='PAPER', persist=False,
        )
        self.assertEqual(decision['cash_pct'], 100.0)
        self.assertEqual(decision['allocated_pct'], 0.0)
        self.assertFalse(decision['execution_allowed'])

    def test_decision_is_persisted_for_audit(self):
        self.seed_history(bars=420, funding_rate='0.0002', extreme_funding=False)
        self._fix_mark_price()
        decision = Orchestrator.evaluate(
            self.account, self.pair, mode='YOLO', trade_mode='PAPER', persist=True,
        )
        self.assertIn('id', decision)
        saved = OrchestratorDecision.objects.get(id=decision['id'])
        self.assertEqual(saved.account, self.account)
        self.assertEqual(saved.mode, 'YOLO')
        self.assertEqual(saved.pair, self.pair)
        self.assertEqual(len(saved.allocations), 3)
