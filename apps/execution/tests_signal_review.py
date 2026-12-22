from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command

from apps.accounts.models import SystemGlobalSettings
from apps.strategies.dsr import TRIALS_MULTIPLICITY
from apps.strategies.gate import ResearchGate
from apps.strategies.models import BacktestResult, SignalValidation
from apps.market_data.models import Candle, FundingHistory
from apps.strategies.backtest import BacktestEngine, Bar
from apps.strategies.resolver import _evaluate_candidates, evaluate_active_strategy
from apps.strategies.services import FundingOISqueezeStrategy, ModerateTrendStrategy, TripleSuperTrendStrategy
from apps.strategies.tests import ResearchTestBase


class EligibilityTests(ResearchTestBase):
    def setUp(self):
        super().setUp()
        self.settings = SystemGlobalSettings(
            require_research_approval=True, min_oos_trades=3, max_oos_drawdown_pct=25,
            min_deflated_sharpe=0, research_max_age_days=30,
        )
        self.params = dict(ema_trend=200, min_confirm=3, trend_filter=True, step_r=1.0,
                           max_funding_long=0.0008, min_funding_short=-0.0008, max_hold_bars=12)
        self.signal = dict(pair=self.pair.symbol, strategy='triple_supertrend', timeframe='12h',
                           action='LONG', params=self.params.copy())

    def result(self, **changes):
        params = changes.pop('params', self.params)
        fields = dict(pair=self.pair, strategy='triple_supertrend', timeframe='12h',
                      engine_version=ResearchGate.ENGINE_VERSION, status='PASSED', data_end=self.now,
                      oos_trades=10, oos_net_return_pct=5, oos_max_drawdown_pct=5,
                      deflated_sharpe_multiplicity=0.9, deflated_sharpe_trials=TRIALS_MULTIPLICITY,
                      params=params, folds=2, fold_results=[{'params': params}, {'params': params}])
        return SignalValidation.objects.create(**{**fields, **changes})

    def classify(self, result):
        from apps.execution.signal_review import classify_signal
        return classify_signal(self.pair, self.signal, result, self.settings)

    def test_supertrend_resolves_actual_timeframe_and_parameters(self):
        candles = [(self.now, 100, 101, 99, 100, 1)] * 220
        strategy = TripleSuperTrendStrategy(timeframe='12h', step_r=1.25)
        for direction, action in [(1, 'LONG'), (-1, 'SHORT')]:
            with (
                self.subTest(action=action),
                patch('apps.strategies.services.DataQualityChecker.check_pair', return_value={'ok': True}),
                patch('apps.strategies.services.fetch_closed_candles_tuples', return_value=candles),
                patch('apps.strategies.backtest._ema', return_value=[100 - direction] * 220),
                patch('apps.strategies.backtest._supertrend', return_value=(
                    [100 - direction] * 220, [-direction] * 219 + [direction])),
            ):
                signal = _evaluate_candidates([(strategy, 'Triple')], self.pair, self.account, 'ALL', None)[0]
                self.assertEqual(signal['action'], action)
                self.assertEqual(signal['timeframe'], '12h')
                self.assertEqual(signal['params']['step_r'], 1.25)
                self.signal = signal
                self.assertEqual(signal['params']['max_hold_bars'], 12)
                self.assertFalse(self.classify(self.result()).allowed)

    def test_fixed_strategies_report_hourly_inputs(self):
        funding = FundingOISqueezeStrategy()
        moderate = ModerateTrendStrategy()
        with patch.object(funding, 'analyze', return_value={'action': 'LONG'}), \
                patch.object(moderate, 'analyze', return_value={'action': 'SHORT'}):
            rows = _evaluate_candidates([(funding, ''), (moderate, '')], self.pair, self.account,
                                        'ALL', '12h', stop_at_actionable=False)
        self.assertEqual([row['timeframe'] for row in rows], ['1h', '1h'])
        self.assertEqual(rows[0]['strategy'], 'funding_squeeze')
        self.assertEqual(rows[0]['params']['sl_pct'], float(funding.stop_loss_pct))
        self.assertEqual(rows[1]['params']['atr_stop_mult'], moderate.DEFAULT_ATR_STOP_MULT)

    def test_exact_fresh_fixed_configuration(self):
        result = self.result()
        self.result(timeframe='4h', status='FAILED')
        decision = self.classify(result)
        self.assertTrue(decision.allowed, decision.reason)
        self.result(status='FAILED')
        self.assertFalse(self.classify(result).allowed)

    def test_missing_or_different_evidence(self):
        for changes in [dict(timeframe='4h'), dict(strategy='mean_reversion'), dict(params={}),
                        dict(params={**self.params, 'min_confirm': 2}),
                        dict(params={**self.params, 'step_r': 0.75}),
                        dict(params={**self.params, 'max_hold_bars': 48}), dict(fold_results=[]),
                        dict(fold_results=[{'params': {**self.params, 'step_r': 0.75}}, {'params': self.params}])]:
            with self.subTest(changes=changes):
                self.assertFalse(self.classify(self.result(**changes)).allowed)
        for key in ('min_confirm', 'step_r', 'max_hold_bars'):
            self.signal['params'] = {k: v for k, v in self.params.items() if k != key}
            self.assertFalse(self.classify(self.result(params=self.signal['params'])).allowed)

    def test_disabled_live_gate_does_not_supply_statistics(self):
        self.settings.require_research_approval = False
        self.assertFalse(self.classify(None).allowed)
        stale = self.result(data_end=self.now - timedelta(days=40))
        self.assertFalse(self.classify(stale).allowed)
        self.assertTrue(ResearchGate.evaluate_result(stale, self.settings).allowed)
        self.assertTrue(self.classify(self.result()).allowed)

    def test_signal_exit_overrides_must_match_snapshot(self):
        result = self.result()
        self.signal['step_r'] = 0.75
        self.assertFalse(self.classify(result).allowed)
        self.signal.update(step_r=1.0, max_hold_bars=13)
        self.assertFalse(self.classify(result).allowed)

    def test_foreign_pair_and_unspecified_parameters(self):
        result = self.result()
        self.signal['pair'] = 'ETH/USDT:USDT'
        self.assertFalse(self.classify(result).allowed)
        self.signal['pair'] = self.pair.symbol
        del self.signal['params']
        self.assertFalse(self.classify(result).allowed)

    @patch('apps.strategies.studio.StrategyStudioService.get_active_strategy', return_value={'config_hash': 'abc'})
    def test_studio_uses_recipe_hash_and_holding_limit(self, active):
        self.signal.update(source='studio', strategy='custom-id', params={'config_hash': 'abc', 'max_hold_bars': 12})
        result = self.result(strategy='studio_rules', params=self.signal['params'].copy())
        self.assertTrue(self.classify(result).allowed)
        self.signal['params']['config_hash'] = 'other'
        self.assertFalse(self.classify(result).allowed)

    def test_offline_breakout_from_closed_candles_to_classification(self):
        start = self.now - timedelta(days=40)
        bars = []
        for i in range(40 * 24):
            price = 100 * 1.005 ** i
            bars.append(Candle(pair=self.pair, timeframe='1h', timestamp=start + timedelta(hours=i),
                               open=price, high=price * 1.005, low=price * 0.999,
                               close=price * 1.004, volume=10))
        Candle.objects.bulk_create(bars)
        FundingHistory.objects.bulk_create([
            FundingHistory(pair=self.pair, timestamp=b.timestamp, rate=0, interval_hours=8, source='bybit')
            for b in bars[::8]
        ])
        self.settings = SystemGlobalSettings()
        self.signal = evaluate_active_strategy(self.pair, self.account, self.settings,
                                               timeframe='1h', strategy_mode='TREND_BREAKOUT')
        self.assertEqual(self.signal['action'], 'LONG')
        self.assertEqual(self.signal['params']['max_hold_bars'], 48)
        self.assertEqual(self.signal['params']['step_r'], 1.0)
        call_command('validate_signal', str(self.pair.pk), 'trend_breakout', '1h')
        result = SignalValidation.objects.get()
        self.assertEqual(result.params, self.signal['params'])
        self.assertEqual(result.params['atr_stop_mult'], 2.5)
        self.assertEqual(result.params['atr_tp_mult'], 5.0)
        self.assertFalse(BacktestResult.objects.exists())
        decision = self.classify(result)
        self.assertTrue(decision.allowed, decision.reason)
        self.signal['params']['atr_stop_mult'] = 2.0
        self.assertFalse(self.classify(result).allowed)
        self.signal['params']['atr_stop_mult'] = 2.5
        Candle.objects.filter(pk=bars[-2].pk).delete()
        call_command('validate_signal', str(self.pair.pk), 'trend_breakout', '1h')
        self.assertEqual(SignalValidation.objects.latest('pk').status, 'INSUFFICIENT')
        self.assertFalse(self.classify(result).allowed)

    def test_all_builtin_plans_come_from_resolver_instances(self):
        from apps.execution.signal_validation import _fixed_plan
        from apps.strategies.resolver import _builtin_strategies
        for instance, label in _builtin_strategies('ALL', self.pair.symbol, self.account, '12h'):
            key = getattr(instance, 'STRATEGY_KEY', 'triple_supertrend')
            with self.subTest(strategy=key):
                plan = _fixed_plan(self.pair, key, instance.timeframe)
                self.assertEqual(plan['max_hold_bars'], 48 if instance.timeframe == '1h' else 12)
                for param, value in instance.params.items():
                    self.assertEqual(plan[param], value)
                self.assertEqual(plan.get('step_r'), 1.0 if key in (
                    'triple_supertrend', 'trend_breakout', 'volatility_squeeze') else None)

    def test_manual_breakout_trails_on_following_bar_only(self):
        from apps.execution.signal_validation import ManualEngine
        bars = [Bar(self.now + timedelta(hours=i), 100, 100.1, 99.9, 100, 10) for i in range(50)]
        bars[1] = Bar(bars[1].ts, 100, 103.5, 99.9, 100, 10)
        with patch.object(ManualEngine, '_signal_breakout', return_value={
            'side': 1, 'stop_pct': 0.03, 'tp_pct': 0.06,
        }):
            trades = ManualEngine.simulate(bars, [], {'step_r': 1.0, 'max_hold_bars': 48},
                                           strategy='trend_breakout', timeframe='1h')['trades']
        self.assertEqual(trades[0]['exit_time'], bars[2].ts)
        self.assertEqual(trades[0]['reason'], 'stop')

    def test_manual_mean_reversion_keeps_fixed_target(self):
        from apps.execution.signal_validation import ManualEngine
        bars = [Bar(self.now + timedelta(hours=i), 100, 101, 99, 100, 10) for i in range(49)]
        with patch.object(ManualEngine, '_signal_mean_reversion', return_value={
            'side': 1, 'stop_pct': 0.03, 'tp_pct': 0.06,
        }):
            trades = ManualEngine.simulate(bars, [], {'max_hold_bars': 48}, strategy='mean_reversion',
                                           timeframe='1h', precomputed_indicators={'bb_mid': [99] * 49})['trades']
        self.assertEqual(trades[0]['reason'], 'max_hold')

    def test_manual_horizon_counts_entry_bar_and_skips_partial_windows(self):
        from apps.execution.signal_validation import ManualEngine
        bars = [Bar(self.now + timedelta(hours=12*i), 100, 101, 99, 100, 10) for i in range(15)]
        with patch.object(ManualEngine, '_signal_triple_supertrend', return_value={
            'side': 1, 'stop_pct': 0.03, 'tp_pct': 0.06, 'step_r': 1.0,
        }):
            trades = ManualEngine.simulate(bars, [], self.params, strategy='triple_supertrend',
                                           timeframe='12h')['trades']
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]['entry_time'], bars[1].ts)
        self.assertEqual(trades[0]['exit_time'], bars[12].ts)
        self.assertEqual(trades[0]['reason'], 'max_hold')

    def test_manual_and_standard_results_are_not_interchangeable(self):
        from apps.execution.signal_validation import ManualEngine
        with self.assertRaises(ValueError):
            ManualEngine.run_walk_forward(self.pair, persist=True)
        self.assertFalse(BacktestResult.objects.exists())
        manual = self.result()
        standard = BacktestResult.objects.create(pair=self.pair, strategy=manual.strategy,
                                                 timeframe=manual.timeframe, pk=manual.pk)
        self.assertFalse(self.classify(standard).allowed)
        self.signal['params']['max_hold_bars'] = 96
        self.assertFalse(self.classify(self.result(params=self.signal['params'])).allowed)

    def test_studio_fixed_plan_uses_effective_recipe_and_excludes_external_veto(self):
        from apps.execution.signal_validation import _fixed_plan
        from apps.strategies.studio import _sanitize_strategy
        cfg = _sanitize_strategy({'name': 'Manual', 'timeframe': '12h', 'rules': {}})
        with patch('apps.strategies.studio.StrategyStudioService.get_active_strategy', return_value=cfg), \
                patch('apps.strategies.studio.StrategyStudioService.evaluate_live', return_value={'action': 'LONG'}):
            plan = _fixed_plan(self.pair, 'studio_rules', '12h')
            self.signal = evaluate_active_strategy(self.pair, self.account, self.settings,
                                                   timeframe='12h', strategy_mode='STUDIO_ACTIVE')
            self.assertTrue(self.classify(self.result(strategy='studio_rules', params=plan)).allowed)
            cfg['rules']['alts_vwma']['enabled'] = True
            with self.assertRaises(ValueError):
                _fixed_plan(self.pair, 'studio_rules', '12h')
