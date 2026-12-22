from datetime import timedelta
from unittest.mock import patch

from apps.accounts.models import SystemGlobalSettings
from apps.strategies.dsr import TRIALS_MULTIPLICITY
from apps.strategies.gate import ResearchGate
from apps.strategies.models import BacktestResult
from apps.strategies.resolver import _evaluate_candidates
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
                           max_funding_long=0.0008, min_funding_short=-0.0008, max_hold_bars=96)
        self.signal = dict(pair=self.pair.symbol, strategy='triple_supertrend', timeframe='12h',
                           action='LONG', params=self.params.copy())

    def result(self, **changes):
        params = changes.pop('params', self.params)
        fields = dict(pair=self.pair, strategy='triple_supertrend', timeframe='12h',
                      engine_version=ResearchGate.ENGINE_VERSION, status='PASSED', data_end=self.now,
                      is_oos_positive=True, oos_trades=10, oos_net_return_pct=5, oos_max_drawdown_pct=5,
                      deflated_sharpe_multiplicity=0.9, deflated_sharpe_trials=TRIALS_MULTIPLICITY,
                      params=params, folds=2, fold_results=[{'params': params}, {'params': params}])
        return BacktestResult.objects.create(**{**fields, **changes})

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
                self.assertFalse(self.classify(self.result(params={**self.params, 'step_r': 1.25})).allowed)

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
        self.signal.update(step_r=1.0, max_hold_bars=12)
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
        self.signal.update(source='studio', strategy='custom-id', params={'config_hash': 'abc', 'max_hold_bars': 48})
        result = self.result(strategy='studio_rules', params=self.signal['params'].copy())
        self.assertTrue(self.classify(result).allowed)
        self.signal['params']['config_hash'] = 'other'
        self.assertFalse(self.classify(result).allowed)
