"""Тесты аудита математики: DSR, бутстрэп по сделкам, проверка серий."""

import os
import tempfile

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

from apps.strategies.backtest import (
    BacktestEngine, _curve_returns, _deflated_sharpe, _metrics,
)
from apps.strategies.math_audit import (
    RESULT_KEYS, _percentile, bootstrap_trades, build_report, runs_test,
)
from apps.strategies.models import BacktestResult, SignalPlanLink
from apps.strategies.tests import ResearchTestBase


class DeflatedSharpeTests(SimpleTestCase):
    def _returns(self, n=40):
        # Чередование плюс-минус с медленным дрейфом вверх.
        return [0.01 if i % 3 else -0.005 for i in range(n)]

    def test_curve_returns_skips_non_positive_prev(self):
        curve = [(1, 100.0), (2, 110.0), (3, 0.0), (4, 0.0)]
        # Шаг 110 -> 0 даёт -100 %, шаг с нулевым prev пропускается.
        # Округление до 12 знаков гасит шум double: 110 / 100 - 1 = 0.10000000000000009.
        self.assertEqual([round(r, 12) for r in _curve_returns(curve)], [0.1, -1.0])

    def test_short_series_gives_zero(self):
        self.assertEqual(_deflated_sharpe([0.01] * 10, 16), 0.0)

    def _curve_from_returns(self, returns, start=100.0):
        equity = start
        curve = [(0, equity)]
        for r in returns:
            equity *= (1.0 + r)
            curve.append((len(curve), equity))
        return curve

    def test_golden_values_match_pre_refactor_formula(self):
        # Золотые значения посчитаны независимо по формуле из f359097,
        # то есть до выноса DSR в отдельную функцию.
        returns = _curve_returns(self._curve_from_returns(self._returns(40)))
        self.assertEqual(len(returns), 40)
        for trials, expected in ((1, 0.9997), (16, 0.9738), (776, 0.7874), (12416, 0.5764)):
            with self.subTest(trials=trials):
                self.assertAlmostEqual(_deflated_sharpe(returns, trials), expected, places=4)

    def test_constant_positive_returns_give_full_confidence(self):
        # Ветка std_r == 0 при mean_r > 0: разброса нет, направление верное.
        self.assertEqual(_deflated_sharpe([0.01] * 30, 1), 1.0)

    def test_matches_metrics_for_same_input(self):
        returns = self._returns()
        equity = 100.0
        curve = [(0, equity)]
        for r in returns:
            equity *= (1.0 + r)
            curve.append((len(curve), equity))
        expected = _metrics(curve, [], 100.0, '1d', trials=16)['deflated_sharpe']
        self.assertAlmostEqual(_deflated_sharpe(_curve_returns(curve), 16), expected, places=4)

    def test_more_trials_lowers_score(self):
        returns = self._returns()
        self.assertGreater(
            _deflated_sharpe(returns, 1),
            _deflated_sharpe(returns, 776),
        )


class PersistModeTests(ResearchTestBase):
    # Синтетика ResearchTestBase создаёт только часовые свечи, а trend_breakout
    # на ней не открывает ни одной сделки. Поэтому берём funding_squeeze с
    # явной сеткой из одного набора: так сделки гарантированы.
    GRID = [{
        'high_threshold': 0.0003, 'low_threshold': -1.0,
        'sl_pct': 0.01, 'tp_pct': 0.02, 'max_hold_bars': 1,
    }]

    def setUp(self):
        super().setUp()
        self.seed_history(bars=420)

    def _run(self, **kwargs):
        defaults = dict(
            strategy='funding_squeeze', train_days=7, test_days=2,
            step_days=2, min_train_bars=50, min_test_bars=10,
            persist=False, store_curves=True, grid=self.GRID,
        )
        defaults.update(kwargs)
        return BacktestEngine.run_walk_forward(self.pair, **defaults)

    def test_persist_false_creates_no_row_and_returns_dict(self):
        before = BacktestResult.objects.count()
        payload = self._run()
        self.assertIsInstance(payload, dict)
        self.assertEqual(BacktestResult.objects.count(), before)
        self.assertIn('combined_curve', payload)
        self.assertIn('combined_trades', payload)

    def test_trades_carry_risk_usd_and_stop_pct(self):
        payload = self._run()
        self.assertTrue(payload['combined_trades'], 'прогон должен дать хотя бы одну сделку')
        for trade in payload['combined_trades']:
            self.assertGreater(trade['risk_usd'], 0.0)
            self.assertGreater(trade['stop_pct'], 0.0)

    def test_insufficient_data_returns_dict_without_row(self):
        before = BacktestResult.objects.count()
        payload = self._run(train_days=3650, test_days=30, step_days=30)
        self.assertEqual(payload['status'], 'INSUFFICIENT')
        self.assertEqual(payload['combined_trades'], [])
        self.assertEqual(BacktestResult.objects.count(), before)


class BootstrapTests(SimpleTestCase):
    def _trade(self, r):
        return {'pnl': r * 100.0, 'risk_usd': 100.0, 'return_pct': r * 100.0}

    def test_known_profit_factor_centred_on_itself(self):
        trades = [self._trade(2.0)] * 60 + [self._trade(-1.0)] * 40
        out = bootstrap_trades(trades, iterations=2000, seed=7)
        # PF = 120 / 40 = 3.0
        self.assertAlmostEqual(out['pf_p50'], 3.0, delta=0.35)
        # Нижний процентиль закрепляет уровень границы интервала: при подмене
        # процентиля минимумом или медианой значение уедет за пределы допуска.
        self.assertAlmostEqual(out['pf_p5'], 2.1667, delta=0.4)
        self.assertLess(out['pf_p5'], out['pf_p50'])
        self.assertLess(out['pf_p50'], out['pf_p95'])

    def test_percentile_interpolates_over_n_minus_1(self):
        # Индекс позиции — q * (n - 1), а не q * n. На четырёх значениях
        # это даёт 1,5 / 15,0 / 28,5 против 2,0 / 20,0 / 30,0 у q * n.
        values = [0.0, 10.0, 20.0, 30.0]
        self.assertAlmostEqual(_percentile(values, 0.05), 1.5, places=6)
        self.assertAlmostEqual(_percentile(values, 0.50), 15.0, places=6)
        self.assertAlmostEqual(_percentile(values, 0.95), 28.5, places=6)
        # Края и вырожденные случаи не должны падать.
        self.assertEqual(_percentile([], 0.5), 0.0)
        self.assertEqual(_percentile([7.0], 0.95), 7.0)

    def test_all_wins_caps_profit_factor(self):
        out = bootstrap_trades([self._trade(1.0)] * 30, iterations=200, seed=7)
        self.assertEqual(out['pf_p50'], 99.0)
        self.assertEqual(out['prob_pf_below_1'], 0.0)

    def test_all_losses_gives_zero_factor_and_ruin(self):
        # R=-3 при риске 1 % за 30 сделок даёт капитал 0,97^30 = 0,40,
        # то есть порог разорения 0,5 действительно пробит.
        out = bootstrap_trades([self._trade(-3.0)] * 30, iterations=200, seed=7)
        self.assertEqual(out['pf_p50'], 0.0)
        self.assertEqual(out['prob_ruin_50'], 1.0)
        # Просадка считается от пика 1.0 до 0,401: 59,90 % от пика.
        # Это закрепляет базу просадки и её единицу измерения — проценты от пика.
        self.assertAlmostEqual(out['dd_p95'], 59.90, delta=0.01)
        self.assertEqual(out['prob_dd_above_20'], 1.0)

    def test_ruin_threshold_sits_at_half_equity(self):
        # 0,98^34 = 0,5031 > 0,5 — разорения нет; 0,98^35 = 0,4931 <= 0,5 — есть.
        # Одинаковые сделки делают прогон детерминированным, поэтому пара
        # зажимает порог в узкий коридор (0,4931; 0,5031].
        above = bootstrap_trades([self._trade(-2.0)] * 34, iterations=50, seed=7)
        below = bootstrap_trades([self._trade(-2.0)] * 35, iterations=50, seed=7)
        self.assertEqual(above['prob_ruin_50'], 0.0)
        self.assertEqual(below['prob_ruin_50'], 1.0)

    def test_empty_and_single_trade_are_safe(self):
        empty = bootstrap_trades([])
        single = bootstrap_trades([self._trade(1.0)])
        self.assertEqual(empty['iterations'], 0)
        self.assertEqual(single['iterations'], 0)
        # Вызывающий не должен ловить KeyError на малой выборке.
        self.assertEqual(set(empty), set(RESULT_KEYS))
        self.assertEqual(set(single), set(RESULT_KEYS))

    def test_zero_risk_trade_is_ignored(self):
        trades = [self._trade(2.0)] * 20 + [self._trade(-1.0)] * 20
        trades.append({'pnl': 500.0, 'risk_usd': 0.0, 'return_pct': 5.0})
        out = bootstrap_trades(trades, iterations=200, seed=7)
        # Сделка без риска не делит на ноль и не попадает в выборку.
        self.assertEqual(out['sample'], 40)
        self.assertEqual(out['iterations'], 200)
        self.assertGreater(out['pf_p50'], 1.0)

    def test_losing_system_shows_high_ruin_probability(self):
        trades = [self._trade(1.0)] * 40 + [self._trade(-2.5)] * 60
        out = bootstrap_trades(trades, iterations=1000, seed=7)
        self.assertGreater(out['prob_pf_below_1'], 0.5)
        # На убыточной выборке разоряется почти каждая итерация; порог 0,5
        # отдельно закреплён тестом test_ruin_threshold_sits_at_half_equity.
        self.assertGreater(out['prob_ruin_50'], 0.9)


class RunsTestTests(SimpleTestCase):
    def test_alternating_series_has_too_many_runs(self):
        wins = [i % 2 == 0 for i in range(100)]
        out = runs_test(wins)
        self.assertEqual(out['verdict'], 'too_many')
        # 100 серий из 100 наблюдений, ожидание 51, z около +9,85.
        self.assertEqual(out['runs'], 100)
        self.assertAlmostEqual(out['expected'], 51.0, places=6)
        self.assertAlmostEqual(out['z'], 9.8499, delta=0.001)
        self.assertLess(out['p_value'], 1e-20)

    def test_clustered_series_has_too_few_runs(self):
        wins = [True] * 50 + [False] * 50
        out = runs_test(wins)
        self.assertEqual(out['verdict'], 'too_few')
        # Две серии, ожидание 51, z около -9,85.
        self.assertEqual(out['runs'], 2)
        self.assertAlmostEqual(out['expected'], 51.0, places=6)
        self.assertAlmostEqual(out['z'], -9.8499, delta=0.001)

    def test_random_looking_series_is_normal(self):
        import random
        rng = random.Random(11)
        wins = [rng.random() < 0.5 for _ in range(400)]
        out = runs_test(wins)
        self.assertEqual(out['verdict'], 'normal')
        # Зерно фиксировано: 212 серий, ожидание 200,92, z около 1,11.
        self.assertEqual(out['runs'], 212)
        self.assertAlmostEqual(out['expected'], 200.92, delta=0.01)
        self.assertAlmostEqual(out['z'], 1.1098, delta=0.001)
        self.assertGreater(out['p_value'], 0.05)

    def test_short_series_is_insufficient(self):
        out = runs_test([True, False, True])
        self.assertEqual(out['verdict'], 'insufficient')
        self.assertEqual(out['runs'], 0)
        self.assertEqual(out['expected'], 0.0)
        self.assertEqual(out['z'], 0.0)
        self.assertEqual(out['p_value'], 0.0)


class AuditCommandTests(ResearchTestBase):
    def setUp(self):
        super().setUp()
        self.seed_history(bars=420)
        SignalPlanLink.objects.create(
            pair=self.pair, strategy='funding_squeeze', timeframe='1h',
            priority=0,
        )

    def test_report_contains_header_and_all_rows(self):
        rows = [{
            'symbol': 'BTC/USDT:USDT', 'strategy': 'trend_breakout', 'timeframe': '1d',
            'trades': 199, 'status': 'PASSED',
            'dsr_grid': 0.9993, 'dsr_campaign': 0.95, 'dsr_combos': 0.9,
            'pf_p5': 1.1, 'pf_p50': 1.33, 'pf_p95': 1.6, 'dd_p95': 22.0,
            'prob_pf_below_1': 0.01, 'prob_dd_above_20': 0.08, 'prob_ruin_50': 0.0,
            'runs_verdict': 'normal', 'note': '',
        }]
        text = build_report(rows, {'trials_campaign': 776, 'iterations': 1000})
        self.assertIn('BTC/USDT:USDT', text)
        self.assertIn('776', text)
        self.assertIn('нижняя граница', text)

    def test_report_survives_empty_rows(self):
        self.assertIn('Нет данных', build_report([], {'trials_campaign': 776}))

    def test_command_runs_with_limit_without_writing_results(self):
        before = BacktestResult.objects.count()
        out_path = os.path.join(tempfile.gettempdir(), 'audit_test.md')
        call_command('audit_math', '--limit', '1', '--iterations', '50',
                     '--out', out_path)
        # Аудит не должен оставлять строку в базе: иначе он сам сдвинет гейт.
        self.assertEqual(BacktestResult.objects.count(), before)
        # И должен действительно записать отчёт, а не просто не упасть.
        with open(out_path, encoding='utf-8') as fh:
            written = fh.read()
        self.assertIn('BTC/USDT:USDT', written)

    def test_non_positive_numeric_options_are_rejected(self):
        # --out в отдельном каталоге: сработавшая защита не должна оставить
        # файл в docs/ даже если прогон успел начаться.
        out_path = os.path.join(tempfile.mkdtemp(), 'audit_guard.md')
        cases = (
            ('--iterations', '0'),
            ('--trials-campaign', '0'),
            ('--trials-combos', '-1'),
        )
        for option, value in cases:
            with self.subTest(option=option):
                with self.assertRaises(CommandError):
                    call_command('audit_math', '--limit', '1', option, value,
                                 '--out', out_path)
        # Проверка стоит до прогона, поэтому отчёта нет вовсе.
        self.assertFalse(os.path.exists(out_path))

    def test_stdout_reconfigure_does_not_break_the_run(self):
        # В раннере sys.stdout может не иметь reconfigure: команда обязана
        # отработать и в этом случае, а не упасть на проверке возможностей.
        out_path = os.path.join(tempfile.mkdtemp(), 'audit_reconfigure.md')
        call_command('audit_math', '--limit', '1', '--iterations', '50',
                     '--out', out_path)
        self.assertTrue(os.path.exists(out_path))
        self.assertGreater(os.path.getsize(out_path), 0)

    def test_report_states_pf_unit_and_risk_assumption(self):
        # Без этих двух фраз отчёт читается как прямое продолжение таблицы
        # кампании, хотя PF там в R, а просадка посчитана при риске 1 %.
        rows = [{
            'symbol': 'BTC/USDT:USDT', 'strategy': 'trend_breakout', 'timeframe': '1d',
            'trades': 199, 'status': 'PASSED',
            'dsr_grid': 0.9993, 'dsr_campaign': 0.9682, 'dsr_combos': 0.8761,
            'pf_p5': 1.66, 'pf_p50': 2.17, 'pf_p95': 2.79, 'dd_p95': 15.82,
            'prob_pf_below_1': 0.0, 'prob_dd_above_20': 0.005, 'prob_ruin_50': 0.0,
            'runs_verdict': 'normal', 'note': '',
        }]
        text = build_report(rows, {'trials_campaign': 776, 'risk_pct': 1.0})
        # Единица профит-фактора названа явно и отличается от return_pct.
        self.assertIn('pnl / risk_usd', text)
        self.assertIn('return_pct', text)
        # Допущение о риске стоит в заголовке и в оговорках.
        self.assertIn('Риск на сделку в прогоне и симуляции: 1 %', text)
        self.assertIn('при риске 1 % на сделку', text)
        # Разорение определено по итоговому капиталу, а не по касанию уровня.
        self.assertIn('ИТОГОВЫЙ капитал', text)

    def test_report_header_shows_risk_pct_option(self):
        out_path = os.path.join(tempfile.mkdtemp(), 'audit_risk.md')
        call_command('audit_math', '--limit', '1', '--iterations', '20',
                     '--risk-pct', '2.5', '--out', out_path)
        with open(out_path, encoding='utf-8') as fh:
            written = fh.read()
        # Заголовок обязан показывать именно то число, что пришло из опции:
        # иначе отчёт описывал бы прогон не тем допущением.
        self.assertIn('Риск на сделку в прогоне и симуляции: 2.5 %', written)

    def test_report_orders_dsr_columns_by_trial_count(self):
        # Проводка числа испытаний. На синтетике из seed_history кривая
        # короткая и DSR равен нулю при любом N, поэтому порядок колонок
        # ничего не докажет. Вместо этого запоминаем, с какими N функция
        # действительно вызывалась: перепутанные аргументы дали бы другие числа.
        from unittest import mock

        from apps.strategies.management.commands import audit_math as module
        from apps.strategies.backtest import _deflated_sharpe as real

        seen = []

        def spy(returns, trials):
            seen.append(trials)
            return real(returns, trials)

        out_path = os.path.join(tempfile.mkdtemp(), 'audit_order.md')
        with mock.patch.object(module, '_deflated_sharpe', side_effect=spy):
            call_command('audit_math', '--limit', '1', '--iterations', '20',
                         '--trials-campaign', '7', '--trials-combos', '5000',
                         '--out', out_path)
        # Кампанийное и комбинационное число испытаний дошли до расчёта
        # именно в этом порядке: перестановка аргументов на месте вызова
        # дала бы [5000, 7] и провалила бы сравнение.
        self.assertEqual(seen[-2:], [7, 5000])
        # Бутстрэп посчитался по сделкам, а не вернул пустой результат.
        with open(out_path, encoding='utf-8') as fh:
            written = fh.read()
        self.assertIn('Пересборок бутстрэпа: 20', written)
