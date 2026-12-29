from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings, UserTradingProfile
from apps.execution.models import TradeProposal, Position
from apps.strategies.models import RadarSnapshot
from apps.strategies.dsr import TRIALS_MULTIPLICITY
from apps.strategies.gate import ResearchGate
from apps.strategies.models import BacktestResult, SignalValidation
from apps.market_data.models import Candle, FundingHistory
from apps.strategies.backtest import BacktestEngine, Bar
from apps.strategies.resolver import _evaluate_candidates, evaluate_active_strategy
from apps.strategies.services import FundingOISqueezeStrategy, ModerateTrendStrategy, TripleSuperTrendStrategy
from apps.strategies.tests import ResearchTestBase


class SignalTestBase(ResearchTestBase):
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


class EligibilityTests(SignalTestBase):
    def test_watchlist_live_keeps_original_gate_despite_passing_12h_evidence(self):
        from apps.market_data.tasks import _signal_gate_timeframe
        self.settings.strategy_mode = 'WATCHLIST'
        self.settings.execution_mode = 'YOLO'
        strategy = ResearchGate.strategy_for_mode('WATCHLIST')
        self.assertEqual(strategy, 'trend_breakout')
        for tf, status in [('4h', 'FAILED'), ('12h', 'PASSED')]:
            BacktestResult.objects.create(
                pair=self.pair, strategy=strategy, timeframe=tf, engine_version=ResearchGate.ENGINE_VERSION,
                status=status, data_end=self.now, oos_trades=10, oos_net_return_pct=5,
                oos_max_drawdown_pct=5, is_oos_positive=status == 'PASSED',
                deflated_sharpe_multiplicity=0.9, deflated_sharpe_trials=TRIALS_MULTIPLICITY,
            )
        self.assertTrue(ResearchGate.evaluate(self.pair, self.settings, strategy=strategy, timeframe='12h').allowed)
        with (
            patch('apps.strategies.resolver._builtin_strategies', return_value=[(
                TripleSuperTrendStrategy(timeframe='12h'), 'Triple')]),
            patch('apps.strategies.services.DataQualityChecker.check_pair', return_value={'ok': True}),
            patch('apps.strategies.services.fetch_closed_candles_tuples',
                  return_value=[(self.now, 100, 101, 99, 100, 1)] * 220),
            patch('apps.strategies.backtest._ema', return_value=[99] * 220),
            patch('apps.strategies.backtest._supertrend', return_value=([99] * 220, [-1] * 219 + [1])),
        ):
            signal = evaluate_active_strategy(self.pair, self.account, self.settings)
            self.assertEqual(signal['action'], 'LONG')
            tf = _signal_gate_timeframe(signal, self.settings)
            self.assertFalse(ResearchGate.evaluate(self.pair, self.settings, strategy=strategy, timeframe=tf).allowed)
            self.assertEqual(tf, '4h')
            self.assertNotIn('params', signal)
            self.settings.execution_mode = 'SIGNALS'
            manual = evaluate_active_strategy(self.pair, self.account, self.settings)
            self.assertEqual((manual['timeframe'], manual['params']['max_hold_bars']), ('12h', 12))

    def test_nonmanual_fixed_strategy_retains_original_fallbacks(self):
        self.settings.execution_mode = 'HYBRID'
        with patch.object(FundingOISqueezeStrategy, 'analyze', return_value={'action': 'LONG'}):
            signal = evaluate_active_strategy(self.pair, self.account, self.settings,
                                              timeframe='12h', strategy_mode='FUNDING_SQUEEZE')
        self.assertEqual((signal['strategy'], signal['timeframe']), ('FUNDING_SQUEEZE', '12h'))
        self.assertNotIn('params', signal)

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
        blocked = ResearchGate.evaluate_result(stale, self.settings)
        self.assertFalse(blocked.allowed)
        self.assertIs(blocked.result, stale)
        self.assertIn("fail-closed", blocked.reason.lower())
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
        self.settings = SystemGlobalSettings(execution_mode='SIGNALS')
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
        self.settings.execution_mode = 'SIGNALS'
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


class DeskFixture(SignalTestBase):
    def setUp(self):
        super().setUp()
        UserTradingProfile.objects.create(user=self.user, has_completed_onboarding=True)
        self.client.force_login(self.user)
        self.settings.strategy_mode = 'WATCHLIST'
        self.settings.min_deflated_sharpe = 0.8
        self.settings.save()
        self.url = f'/signals/?account_id={self.account.pk}&radar_strategy=WATCHLIST&side_filter=LONG'
        self.signal.update(signal_at=(self.now - timedelta(hours=12)).isoformat(),
                           entry_price=100, stop_loss=95, take_profit=110, step_r=1, source='builtin')
        self.hour4 = dict(self.signal, timeframe='4h', signal_at=(self.now - timedelta(hours=4)).isoformat(),
                          params=dict(self.params, max_hold_bars=24))

    def card(self, **changes):
        return TradeProposal.objects.create(
            account=self.account, pair=self.pair, mode='MANUAL', side='LONG', size_usd=100,
            entry_price=100, stop_loss_price=95, take_profit_price=110, signal={**self.signal, **changes},
            expires_at=timezone.now() + timedelta(hours=1),
        )

    def radar(self, **changes):
        return RadarSnapshot.objects.create(account=self.account, pair=self.pair, strategy_mode='AUTO',
                                            scan_payload={**self.signal, **changes}, action='LONG')

class OutcomeTests(DeskFixture):
    def setUp(self):
        super().setUp()
        self.start = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=10)
        self.hour = timedelta(hours=1)

    def idea(self, day=0, group='passed', **signal):
        from apps.execution.models import SignalIdea
        stamp = self.start + timedelta(days=day)
        idea = SignalIdea.objects.create(
            account=self.account, pair=self.pair, original_group=group, comparable=True,
            strategy='triple_supertrend', timeframe='12h', side='LONG', source='radar', source_id=1,
            signal_at=stamp - 12*self.hour, expires_at=stamp + 2*self.hour,
            signal=dict(self.signal, signal_at=(stamp - 12*self.hour).isoformat(), **signal),
        )
        idea.created_at = stamp
        idea.save(update_fields=['created_at'])
        return idea

    def bar(self, idea, offset=1, high=102, low=98, price=100):
        Candle.objects.create(pair=self.pair, timeframe='1h', timestamp=idea.created_at + offset*self.hour,
                              open=price, high=high, low=low, close=price, volume=1)

    def test_group_and_first_timely_verdict_once_per_idea(self):
        from django.contrib.auth import get_user_model
        from apps.execution.signal_review import summarize_ideas
        win, loss, gap, stale = [self.idea(i) for i in range(4)]
        self.bar(win, high=111)
        self.bar(loss, high=111, low=94)
        self.bar(gap, offset=2, high=111)
        self.bar(stale, price=101, high=111)
        loss.reviews.create(user=get_user_model().objects.create_user(username='other-reviewer'),
                            requested_at=loss.created_at, answered_at=loss.created_at, verdict='CONFIRM')
        for idea, minute, verdict in [(win, 1, 'NONE'), (win, 2, 'WAIT'), (win, 3, 'CONFIRM'),
                                      (loss, 60, 'REJECT'), (loss, 61, 'CONFIRM')]:
            idea.reviews.create(user=self.user, requested_at=idea.created_at, verdict=verdict,
                                answered_at=idea.created_at + timedelta(minutes=minute))
        with self.assertNumQueries(2):
            result = summarize_ideas([win, win, loss, gap, stale])
        stats = result['passed']
        self.assertEqual((stats['n'], stats['missing'], stats['unfilled']), (2, 1, 1))
        self.assertEqual(stats['win_rate'], 0.5)
        self.assertAlmostEqual(stats['mean_r'], (102.5 * .9995 * .9995 - 100.05 * 1.0005) / 5.05)
        self.assertEqual([result[k]['n'] for k in ('WAIT', 'CONFIRM', 'REJECT', 'unreviewed')], [1, 0, 0, 1])
        self.assertFalse(TradeProposal.objects.exists())
        self.assertFalse(Position.objects.exists())

    def test_net_r_summary(self):
        from apps.execution.signal_review import _idea_stats
        stats = _idea_stats([2, -1, 'missing', 'unfilled'])
        self.assertEqual(stats['n'], 2)
        self.assertEqual(stats['win_rate'], 0.5)
        self.assertEqual(stats['mean_r'], 0.5)

    def test_closed_bars_only_gap_expiry_and_incomplete_plan(self):
        from apps.execution.signal_review import summarize_ideas
        expired, gap, unsupported, pending = [self.idea(i) for i in range(4)]
        expired.expires_at = expired.created_at + self.hour
        unsupported.signal['entry_type'] = 'LIMIT'
        self.bar(expired, high=111)
        self.bar(gap)
        self.bar(gap, offset=3, high=111)
        self.bar(pending, high=111)
        stats = summarize_ideas([expired, gap, pending, unsupported], now=pending.created_at + self.hour)['passed']
        self.assertEqual([stats[k] for k in ('n', 'missing', 'unfilled', 'pending', 'excluded')], [0, 1, 1, 1, 1])
        self.assertIsNone(stats['mean_r'])

    def test_trailing_on_next_signal_period_and_desk_history(self):
        idea = self.idea(group='observed')
        self.bar(idea, high=106)
        for i in range(2, 13):
            self.bar(idea, i)
        self.bar(idea, 13, high=111)
        response = self.client.get(self.url)
        self.assertContains(response, 'Сравнение идей')
        stats = response.context['idea_stats']['observed']
        self.assertEqual(stats['n'], 1)
        self.assertEqual(stats['win_rate'], 0)
        # The next open gaps below the new stop (100.05), so the raw exit is 100.
        self.assertAlmostEqual(stats['mean_r'], (100 * .9995 * .9995 - 100.05 * 1.0005) / 5.05)

    def test_validated_studio_short_without_target_uses_saved_step_and_quarter_hour(self):
        from apps.execution.signal_review import summarize_ideas
        idea = self.idea()
        idea.strategy = 'custom'
        idea.side = 'SHORT'
        idea.timeframe = '1h'
        idea.signal.update(source='studio', strategy='custom', action='SHORT', timeframe='1h',
                           params={'config_hash': 'abc', 'max_hold_bars': 48}, stop_loss=105, take_profit=None)
        for i in range(1, 6):
            Candle.objects.create(pair=self.pair, timeframe='15m', timestamp=idea.created_at + i*self.hour/4,
                                  open=100, high=101, low=94, close=100, volume=1)
        stats = summarize_ideas([idea])['passed']
        self.assertEqual(stats['n'], 1)
        self.assertAlmostEqual(stats['mean_r'], (99.95 * .9995 - 100.05 * 1.0005) / 5.05)

    def test_radar_real_expiry_requires_finer_closed_history(self):
        from apps.execution.signal_review import build_signal_lists, summarize_ideas
        seen = self.start + timedelta(minutes=5)
        snap = self.radar(links=[dict(self.signal, timeframe=tf, params=dict(self.params, max_hold_bars=limit),
                                      signal_at=(self.start - timedelta(minutes=minutes)).isoformat())
                                 for tf, minutes, limit in [('1h', 60, 48), ('15m', 15, 96)]])
        snap.computed_at = seen
        with patch('django.utils.timezone.now', return_value=seen):
            rows = build_signal_lists(self.account, [], [snap], seen, settings=self.settings)['observed']
        hourly, quarter = [row['idea'] for row in rows]
        self.assertEqual(hourly.expires_at, self.start + self.hour)
        self.assertEqual(quarter.expires_at, self.start + self.hour / 4)
        self.bar(hourly, high=111)
        self.assertEqual(summarize_ideas([hourly, quarter])['observed']['missing'], 2)
        for minute, high, low in [(0, 101, 94), (15, 111, 99)]:
            Candle.objects.create(pair=self.pair, timeframe='15m', timestamp=self.start + timedelta(minutes=minute),
                                  open=100, high=high, low=low, close=100, volume=1)
        hourly.reviews.create(user=self.user, requested_at=seen, answered_at=self.start+self.hour/4, verdict='WAIT')
        before = summarize_ideas([hourly], now=self.start + timedelta(minutes=29))
        self.assertEqual(before['observed']['pending'], 1)
        result = summarize_ideas([hourly, quarter], now=self.start + timedelta(minutes=30))
        self.assertEqual(result['observed']['missing'], 1)
        self.assertEqual(result['observed']['win_rate'], 1)
        self.assertEqual(result['WAIT']['n'], 0)
        hourly.created_at = self.start + timedelta(minutes=45)
        self.assertEqual(summarize_ideas([hourly])['observed']['unfilled'], 1)

    def test_net_fees_use_each_actual_fill_notional(self):
        from apps.execution.signal_review import summarize_ideas
        long, short = self.idea(), self.idea(1, action='SHORT', stop_loss=105, take_profit=90)
        short.side = 'SHORT'
        self.bar(long, high=111)
        self.bar(short, low=89)
        for idea, entry, exit_px, sign in [(long, 100.05, 109.945, 1), (short, 99.95, 90.045, -1)]:
            expected = (sign * (exit_px - entry) - .0005 * (entry + exit_px)) / 5.05
            self.assertAlmostEqual(summarize_ideas([idea])['passed']['mean_r'], expected)

    def test_time_exit_counts_first_bar_and_stops_at_deadline(self):
        from apps.execution.signal_review import summarize_ideas
        idea = self.idea()
        for i in range(1, 145):
            self.bar(idea, i, price=101 if i == 144 else 100)
        self.bar(idea, 145, low=94)
        self.assertEqual(summarize_ideas([idea], now=idea.created_at+144*self.hour)['passed']['pending'], 1)
        self.assertEqual(summarize_ideas([idea])['passed']['win_rate'], 1)


class MoveDeskTests(DeskFixture):
    def test_compare_only_btc_eth_plans(self):
        self.card()
        self.radar(**self.hour4)
        page = self.client.get(self.url + '&compare=study')
        self.assertContains(page, 'BTC и ETH')
        self.assertEqual(page.context['idea_stats']['observed']['total'], 1)
        self.assertEqual(self.client.get(self.url).context['idea_stats']['observed']['total'], 2)

    def test_radar_fragment(self):
        self.assertEqual(self.client.get('/signals/?account_id=999999&fragment=moves').status_code, 404)
        from apps.market_data.models import MoveScan
        MoveScan.objects.create(account=self.account, seen_at=timezone.now(), snapshot={
            'quotes': {'BTC/USDT:USDT': {}}, 'checked': 0, 'errors': 0,
        })
        page = self.client.get(self.url + '&fragment=moves')
        self.assertContains(page, 'Резкие движения')
        self.assertNotContains(page, 'id="signal-ideas"')


class AdvisorTests(DeskFixture):
    def setUp(self):
        super().setUp()
        self.prop = self.card()
        self.desk = self.url + '&tab=observed'
        self.idea = self.client.get(self.desk).context['active_cards'][0]['idea']
        self.review = f'/advisor/?account_id={self.account.pk}&idea_id={self.idea.pk}&tab=observed'
        self.config = self.enterContext(patch('apps.decision.advisor.NautilusAdvisorService.get_config',
                                              return_value={'backend': 'hermes_cli'}))
        self.provider = self.enterContext(patch('apps.decision.advisor._call_hermes_cli',
                                                return_value='WAIT\nДождитесь закрытия свечи.'))

    def send(self):
        return self.client.post(self.review, {'action': 'review_signal', 'entry_price': '987654'})

    def test_read_only_and_return(self):
        self.assertContains(self.client.get(self.desk), 'Проверить в Advisor')
        page = self.client.get(self.review + '&next=https://evil.invalid/')
        self.assertContains(page, f'/signals/?account_id={self.account.pk}&amp;tab=observed#idea-{self.idea.pk}')
        self.assertContains(page, 'Стоп 95')
        self.provider.assert_not_called()

    def test_return_tracks_current_desk_group_and_falls_back_to_list(self):
        self.result()
        for tab in ('passed', 'observed'):
            page = self.client.get(self.review)
            target = page.context['return_url']
            self.assertEqual(target, f'/signals/?account_id={self.account.pk}&tab={tab}#idea-{self.idea.pk}')
            self.assertContains(self.client.get(target), f'id="idea-{self.idea.pk}"')
            self.review = self.review.replace('tab=observed', 'tab=passed')
            self.result(status='FAILED')
        self.prop.delete()
        self.assertTrue(self.client.get(self.review).context['return_url'].endswith('#signal-ideas'))
        self.provider.assert_not_called()

    def test_access(self):
        from django.contrib.auth import get_user_model
        other = get_user_model().objects.create_user('other')
        UserTradingProfile.objects.create(user=other, has_completed_onboarding=True)
        self.client.force_login(other)
        self.assertEqual(self.client.get(self.review).status_code, 404)
        self.assertEqual(self.send().status_code, 404)
        self.provider.assert_not_called()

    def test_exact_repeat_and_price(self):
        from apps.market_data.models import DerivativesMetric
        from apps.exchanges.models import TradingPair
        pair = self.pair
        for i in range(13):
            self.pair = TradingPair.objects.create(exchange=self.account, symbol=f'ALT{i}/USDT:USDT',
                                                   base_asset=f'ALT{i}', min_notional=5)
            self.card(strategy=f'unrelated_{i}', pair=self.pair.symbol)
        self.pair = pair
        quote_at = timezone.now()
        DerivativesMetric.objects.create(pair=self.pair, timestamp=quote_at, mark_price=103,
                                         funding_rate=0, open_interest=1)
        self.assertEqual(self.send().status_code, 302)
        prompt = self.provider.call_args.args[0]
        self.assertIn('triple_supertrend', prompt)
        self.assertIn('"stop_loss": "95', prompt)
        self.assertNotIn('987654', prompt)
        self.assertNotIn('unrelated_', prompt)
        self.assertIn('"status": "missing"', prompt)
        self.assertContains(self.client.get(self.desk), 'Ждать')
        self.provider.return_value = 'CONFIRM\nПодтверждаю.'
        self.send()
        first, last = self.idea.reviews.order_by('requested_at')
        self.assertEqual(first.price, 103)
        self.assertEqual(first.price_at, quote_at)
        self.assertEqual(first.user, self.user)
        self.assertLessEqual(first.answered_at, last.requested_at)
        self.assertEqual(first.verdict, 'WAIT')
        self.assertEqual(last.verdict, 'CONFIRM')
        self.assertContains(self.client.get(self.desk), 'Подтверждает')
        self.assertContains(self.client.get(self.review), 'Дождитесь закрытия свечи.')
        self.assertEqual(self.provider.call_count, 2)
        self.assertFalse(Position.objects.exists())

    def test_expired_or_removed(self):
        self.prop.entry_price = 101
        self.prop.save()
        self.assertContains(self.client.get(self.review), 'Условия изменились')
        self.send()
        self.prop.delete()
        self.assertNotContains(self.client.get(self.review), 'value="review_signal"')
        self.send()
        self.idea.expires_at = self.now - timedelta(minutes=1)
        self.idea.save()
        self.assertContains(self.client.get(self.review), 'Срок истёк')
        self.send()
        self.provider.assert_not_called()

    def test_expiry_with_live_proposal(self):
        self.idea.expires_at = self.now - timedelta(minutes=1)
        self.idea.save()
        self.assertNotContains(self.send(), 'value="review_signal"')
        self.provider.assert_not_called()

    def test_provider_failure_and_unstructured_reply(self):
        self.provider.side_effect = [RuntimeError('secret'), 'Не советую REJECT', 'REJECT\nСтоп пробит.']
        for _ in range(3):
            self.assertEqual(self.send().status_code, 302)
        self.assertEqual(list(self.idea.reviews.order_by('pk').values_list('verdict', flat=True)),
                         ['NONE', 'NONE', 'REJECT'])
        page = self.client.get(self.review)
        self.assertNotContains(page, 'secret')
        self.assertContains(page, 'Нет заключения')

    def test_pifagor_closed_daily_only(self):
        stamp = (self.now.replace(hour=0) - timedelta(days=1)).isoformat()
        snap = self.radar(pifagor={'timeframe': '1d', 'last_candle_at': stamp, 'bars': 150,
                                  'safety_trade': {'zone': 'BUY_1'},
                                  'dca_pifagor': {'available_metrics': 3, 'total': 10}})
        self.assertEqual(self.send().status_code, 302)
        prompt = self.provider.call_args.args[0]
        for value in (stamp, 'BUY_1', '"available_metrics": 3', '"total": 10', 'BTC'):
            self.assertIn(value, prompt)
        RadarSnapshot.objects.filter(pk=snap.pk).update(computed_at=self.now - timedelta(hours=1))
        self.send()
        self.assertNotIn('BUY_1', self.provider.call_args.args[0])
        self.assertIn('"status": "stale"', self.provider.call_args.args[0])

    def test_radar_repricing_reviews_original_with_new_quote_but_blocks_new_params(self):
        snap = self.radar(**self.hour4)
        idea = self.client.get(self.desk).context['observed_radar'][0]['idea']
        self.review = f'/advisor/?account_id={self.account.pk}&idea_id={idea.pk}&tab=observed'
        snap.scan_payload.update(entry_price=104, stop_loss=99, take_profit=114)
        snap.mark_price = 104
        snap.save()
        self.assertEqual(self.client.get(self.desk).context['observed_radar'][0]['idea'].pk, idea.pk)
        page = self.client.get(self.review)
        self.assertContains(page, 'value="review_signal"')
        self.assertContains(page, 'Радар пересчитал уровни')
        self.assertAlmostEqual(page.context['snapshot']['change'], 4)
        snap.mark_price = 105
        snap.save()
        self.send()
        self.assertEqual(idea.reviews.get().price, 105)
        prompt = self.provider.call_args.args[0]
        for term in ('"entry_price": 100', '"stop_loss": 95', '"take_profit": 110', '"radar_repriced": true'):
            self.assertIn(term, prompt)
        snap.scan_payload['params']['min_confirm'] = 2
        snap.save()
        self.assertNotContains(self.send(), 'value="review_signal"')
        self.assertEqual(self.provider.call_count, 1)

    def test_radar_only_price_is_labelled_and_future_candle_excluded(self):
        self.prop.delete()
        snap = self.radar(timeframe='4h', signal_at=(self.now - timedelta(hours=4)).isoformat(),
                          pifagor={'timeframe': '1d', 'last_candle_at': self.now.isoformat(), 'bars': 150,
                                   'trader_01': {'zone': 'OVERBOUGHT'}})
        snap.mark_price = 104
        snap.save()
        page = self.client.get(self.desk)
        idea = page.context['observed_radar'][0]['idea']
        self.review = f'/advisor/?account_id={self.account.pk}&idea_id={idea.pk}&tab=observed'
        self.assertContains(page, f'idea_id={idea.pk}&amp;tab=observed')
        self.assertContains(self.client.get(self.review), 'Цена из снимка радара')
        self.send()
        self.assertNotIn('OVERBOUGHT', self.provider.call_args.args[0])
        self.assertEqual(idea.reviews.get().price, 104)
        self.assertIsNone(idea.reviews.get().price_at)
        self.assertEqual(idea.reviews.get().radar_snapshot_at, snap.computed_at)
        snap.delete()
        self.send()
        self.provider.assert_called_once()

    def test_stale_metric_and_future_prices_are_not_current_quotes(self):
        from apps.market_data.models import DerivativesMetric
        now = timezone.now()
        for minutes, value in ((-60, 123), (60, 456)):
            DerivativesMetric.objects.create(pair=self.pair, timestamp=now + timedelta(minutes=minutes),
                                             mark_price=value, funding_rate=0, open_interest=1)
        snap = self.radar()
        snap.mark_price = 104
        snap.save()
        self.send()
        review = self.idea.reviews.get()
        self.assertEqual((review.price, review.price_source), (104, 'radar'))
        prompt = self.provider.call_args.args[0]
        self.assertIn('"price_at": null', prompt)
        self.assertIn(f'"radar_snapshot_at": "{snap.computed_at.isoformat()}"', prompt)
        for minutes in (-60, 60):
            RadarSnapshot.objects.filter(pk=snap.pk).update(computed_at=now + timedelta(minutes=minutes))
            self.assertContains(self.client.get(self.review), 'Котировка устарела')
            self.send()
            latest = self.idea.reviews.latest('pk')
            self.assertIsNone(latest.price)
            self.assertIsNone(latest.price_at)
            self.assertIn('"price_status": "stale"', self.provider.call_args.args[0])
        DerivativesMetric.objects.filter(timestamp__lt=now).delete()
        self.send()
        self.assertIsNone(self.idea.reviews.latest('pk').price)
        self.assertIn('"price_status": "missing"', self.provider.call_args.args[0])

    def test_single_attempt_without_chat_context_or_model_discovery(self):
        from apps.decision.advisor import ProviderRetryableError
        self.config.return_value = {'backend': 'opencode_cli'}
        with patch('apps.decision.advisor._call_opencode_cli_once', side_effect=ProviderRetryableError()) as call:
            self.send()
            call.assert_called_once()
        self.config.return_value = {'backend': 'openai_compat', 'model': 'test'}
        with patch('apps.decision.advisor.requests.get') as discovery, \
                patch('apps.decision.llm_client.chat_completions_with_fallback', return_value='WAIT') as call:
            self.send()
            discovery.assert_not_called()
            call.assert_called_once()
            self.assertEqual(call.call_args.args[2], ['test'])
            self.assertNotIn('RAG', call.call_args.args[3][0]['content'])
            self.assertEqual(len(call.call_args.args[3]), 2)


class DeskTests(DeskFixture):
    @patch('apps.strategies.snapshots.RadarSnapshotService.refresh_for_account', side_effect=AssertionError)
    def test_empty_watchlist_reads_all_fresh_cached_timeframes_without_scan(self, refresh):
        self.radar(evals_by_tf={'12h': self.signal, '4h': self.hour4})
        main = self.client.get(self.url)
        self.assertContains(main, 'Прошли проверку (0)')
        self.assertContains(main, 'Наблюдение (2)')
        self.assertContains(main, 'Нет подтверждённых карточек')
        from apps.execution.models import SignalIdea
        self.assertEqual(SignalIdea.objects.count(), 2)
        page = self.client.get(self.url + '&tab=observed')
        self.assertContains(page, 'Вне рабочего набора')
        self.assertNotContains(page, 'value="take_signal"')
        self.assertNotContains(page, 'value="materialize_')
        self.assertNotContains(page, 'value="skip_signal"')
        self.assertEqual(TradeProposal.objects.count(), 0)
        self.assertFalse(Position.objects.exists())

    def test_card_wins_duplicate_and_first_snapshot_survives_reclassification(self):
        self.result()
        self.result(deflated_sharpe_multiplicity=0.12)
        self.radar(entry_price=102, evals_by_tf={'4h': self.hour4})
        prop = self.card()
        page = self.client.get(self.url + '&tab=observed')
        self.assertContains(page, 'Deflated Sharpe 0.1200 &lt; 0.8000')
        self.assertNotContains(page, 'value="take_signal"')
        observed = page.context['observed']
        self.assertEqual(len(observed), 2)
        idea = observed[0]['idea']
        self.assertEqual(idea.source, 'proposal')
        self.assertEqual(float(idea.signal['entry_price']), 100)
        self.assertTrue(idea.comparable)
        self.client.post(self.url, {'action': 'take_signal', 'proposal_id': prop.pk})
        self.assertFalse(Position.objects.exists())
        self.result()
        page = self.client.get(self.url)
        self.assertContains(page, 'value="take_signal"')
        self.assertContains(page, 'Что сделать на бирже вручную:')
        self.assertEqual(page.context['passed'][0]['idea'].pk, idea.pk)
        idea.refresh_from_db()
        self.assertEqual(idea.original_group, 'observed')
        self.assertIn('0.1200', idea.reason)

    def test_missing_timestamp_is_stable_and_expired_sources_are_excluded(self):
        prop = self.card(signal_at=None)
        snap = self.radar()
        RadarSnapshot.objects.filter(pk=snap.pk).update(computed_at=timezone.now() - timedelta(hours=1))
        for _ in range(2):
            page = self.client.get(self.url + '&tab=observed')
            self.assertContains(page, 'Наблюдение (1)')
        from apps.execution.models import SignalIdea
        idea = SignalIdea.objects.get()
        self.assertIsNone(idea.signal_at)
        self.assertFalse(idea.comparable)
        self.client.post(self.url, {'action': 'take_signal', 'proposal_id': prop.pk, 'actual_entry_price': '100'})
        self.assertFalse(Position.objects.exists())
        TradeProposal.objects.filter(pk=prop.pk).update(expires_at=timezone.now())
        self.assertContains(self.client.get(self.url), 'Наблюдение (0)')

    def test_bulk_and_single_materialization_do_not_convert_observations(self):
        self.radar()
        with patch('apps.execution.views.evaluate_active_strategy_multitf', return_value=self.signal), \
                patch('apps.execution.views.TelegramNotifier.send_signal_alert'):
            for action in ('materialize_all_radar_signals', 'materialize_radar_signal'):
                response = self.client.post(self.url + '&tab=observed', dict(
                    action=action, radar_strategy='AUTO', symbol=self.pair.symbol))
                self.assertEqual(TradeProposal.objects.count(), 0)
                self.assertIn('tab=observed', response['Location'])

    def test_manual_writer_retains_actual_plan(self):
        from apps.market_data.tasks import _create_manual_signal_proposal
        self.result()
        prop, _, _ = _create_manual_signal_proposal(self.account, self.pair, self.signal)
        self.assertEqual(prop.signal.get('params'), self.params)
        self.assertEqual(prop.signal.get('source'), 'builtin')
        self.assertContains(self.client.get(self.url), 'Прошли проверку (1)')

    @patch('apps.execution.views.CryptoCollector')
    def test_overview_rechecks_manual_card_against_latest_validation(self, collector):
        prop = self.card()
        self.result()
        self.assertContains(self.client.get(self.url), 'value="take_signal"')
        self.result(status='FAILED')
        body = dict(action='confirm_proposal', account_id=self.account.pk, proposal_id=prop.pk)
        self.client.post('/overview/', body)
        prop.refresh_from_db()
        self.assertEqual(prop.status, 'PENDING')
        self.assertFalse(Position.objects.exists())
        self.result()
        self.client.post('/overview/', body)
        prop.refresh_from_db()
        self.assertEqual(prop.status, 'CONFIRMED')
        self.assertEqual(prop.position.mode, 'MANUAL')

    def test_terminal_cannot_take_observed_manual_proposal(self):
        prop = self.card()
        for mode in ('MANUAL', 'PAPER'):
            response = self.client.post('/api/terminal/action/', dict(
                action='take_signal', account_id=self.account.pk, proposal_id=prop.pk, mode=mode,
            ), content_type='application/json')
            self.assertEqual(response.status_code, 400)
            self.assertFalse(Position.objects.exists())

    def test_observed_manual_card_can_be_skipped_only(self):
        prop = self.card()
        url = self.url + '&tab=observed'
        page = self.client.get(url)
        self.assertContains(page, 'value="skip_signal"', count=1)
        self.assertNotContains(page, 'value="take_signal"')
        self.assertNotContains(page, 'name="actual_entry_price"')
        response = self.client.post(url, dict(action='skip_signal', proposal_id=prop.pk))
        self.assertIn('tab=observed', response['Location'])
        prop.refresh_from_db()
        self.assertEqual(prop.status, 'REJECTED')
        self.assertFalse(Position.objects.exists())

    def test_periodic_price_refresh_is_opt_in_and_manages_manual_positions(self):
        from decimal import Decimal
        from types import SimpleNamespace
        for tab in ('passed', 'observed'):
            page = self.client.get(self.url + '&tab=' + tab)
            self.assertContains(page, 'id="autoRotateToggle"')
            self.assertNotContains(page, 'id="autoRotateToggle" checked')
            self.assertContains(page, 'readJsonStorage(refreshKey, false)')
            self.assertContains(page, 'writeJsonStorage(refreshKey, autoToggle.checked)')
            self.assertContains(page, 'if (autoToggle.checked) pollLive(true)')
        prices = {self.pair.symbol: Decimal('105')}
        with patch('apps.execution.views.CryptoCollector') as collector, \
                patch('apps.execution.views.ExecutionEngine.update_positions_trailing') as trailing, \
                patch('apps.execution.views.rotate_stale_proposals', return_value=[]) as rotate:
            collector.return_value.fetch_and_save_derivatives.return_value = SimpleNamespace(mark_price=Decimal('105'))
            response = self.client.get(f'/api/signals/live/?account_id={self.account.pk}&refresh=1')
        self.assertEqual(response.status_code, 200)
        trailing.assert_called_once_with(self.account, prices, modes={'MANUAL'})
        rotate.assert_called_once_with(self.account, current_prices=prices)

    def test_unverified_card_cannot_be_taken_by_direct_post_before_first_get(self):
        prop = self.card()
        prop.signal = {'strategy': 'triple_supertrend', 'timeframe': '12h'}
        prop.save(update_fields=['signal'])
        self.client.post(self.url, {'action': 'take_signal', 'proposal_id': prop.pk, 'actual_entry_price': '100'})
        self.assertFalse(Position.objects.exists())

    def test_missing_target_is_not_a_complete_fixed_exit(self):
        self.result()
        prop = self.card()
        TradeProposal.objects.filter(pk=prop.pk).update(take_profit_price=None)
        page = self.client.get(self.url + '&tab=observed')
        self.assertFalse(page.context['passed'])
        self.assertFalse(page.context['observed'][0]['idea'].comparable)

    def test_empty_tab_does_not_load_macro_analogs_per_card(self):
        prop = self.card()
        with patch('apps.execution.views._analog_plain_cached') as analog:
            page = self.client.get(self.url)
        self.assertEqual(page.context['active_cards'], [])
        analog.assert_not_called()
        with patch('apps.execution.views._analog_plain_cached', return_value='Похожие недели'):
            self.assertContains(self.client.get(self.url + f'&tab=observed&analog={prop.pk}'), 'Похожие недели')

    def test_live_poll_detects_cache_changes_without_exchange_refresh(self):
        self.radar()
        page = self.client.get(self.url + '&tab=observed')
        self.assertContains(page, 'pollLive(false)')
        endpoint = f'/api/signals/live/?account_id={self.account.pk}&refresh=0'
        with patch('apps.execution.views.CryptoCollector', side_effect=AssertionError):
            before = self.client.get(endpoint).json()['review_version']
            self.assertEqual(before, page.context['review_version'])
            self.result()
            self.assertNotEqual(before, self.client.get(endpoint).json()['review_version'])

    def test_watchlist_wrapper_is_not_an_extra_signal(self):
        RadarSnapshot.objects.create(account=self.account, pair=self.pair, strategy_mode='WATCHLIST',
                                     scan_payload={'action': 'LONG', 'timeframe': '12h', 'links': [self.signal]})
        self.assertEqual(len(self.client.get(self.url).context['observed']), 1)

    def test_changed_terms_do_not_pass_as_the_immutable_idea(self):
        self.result()
        prop = self.card()
        self.assertEqual(len(self.client.get(self.url).context['passed']), 1)
        TradeProposal.objects.filter(pk=prop.pk).update(entry_price=101)
        page = self.client.get(self.url)
        self.assertEqual(len(page.context['passed']), 0)
        self.assertEqual(float(page.context['observed'][0]['idea'].signal['entry_price']), 100)

    def test_batch_refresh_uses_constant_queries_and_excludes_expired_candles(self):
        from apps.execution.signal_review import build_signal_lists
        self.result()
        snap = self.radar(evals_by_tf={'4h': self.hour4, '1h': dict(self.signal, timeframe='1h')})
        now = timezone.now()
        rows = build_signal_lists(self.account, [], [snap], now, settings=self.settings)
        self.assertEqual(len(rows['observed']), 2)
        snap.scan_payload['entry_price'] = 105
        with self.assertNumQueries(3):
            refreshed = build_signal_lists(self.account, [], [snap], now, settings=self.settings)
        self.assertEqual(refreshed['observed'][0]['idea'].signal['entry_price'], 100)

    def test_manual_scan_captures_closed_bar_and_effective_horizon(self):
        from apps.strategies.services import TrendBreakoutStrategy
        stamp = self.now - timedelta(hours=4)
        Candle.objects.create(pair=self.pair, timeframe='4h', timestamp=stamp, open=100,
                              high=101, low=99, close=100, volume=1)
        raw = dict(action='LONG', strategy='trend_breakout', entry_price=100, stop_loss=95,
                   step_r=1, timeframe='4h', params=TrendBreakoutStrategy(timeframe='4h').params)
        with patch('apps.execution.views.CryptoCollector') as collector, \
                patch('apps.execution.views.TelegramNotifier.send_signal_alert'), \
                patch.object(TrendBreakoutStrategy, 'analyze', return_value=raw), \
                patch('apps.strategies.snapshots.RadarSnapshotService.refresh_for_account'):
            collector.return_value.fetch_and_save_derivatives.return_value = None
            self.client.post(self.url, dict(action='scan_now', scan_strategy='TREND_BREAKOUT', scan_timeframe='4h'))
        signal = TradeProposal.objects.get().signal
        self.assertEqual(signal['signal_at'], stamp.isoformat())
        self.assertEqual(signal['params']['max_hold_bars'], 24)
