"""Тесты аудита математики: DSR, бутстрэп по сделкам, проверка серий."""

from django.test import SimpleTestCase

from apps.strategies.backtest import _curve_returns, _deflated_sharpe, _metrics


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
