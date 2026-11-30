"""Арифметика вердикта массового walk-forward: тесты без базы."""

from django.test import SimpleTestCase

from apps.strategies.walkforward_report import (
    MAX_PROFIT_FACTOR,
    aggregate,
    is_counted,
    median_or_none,
    passes_criterion,
    pooled_profit_factor,
    render_markdown,
)


def _row(**kw):
    base = {
        'symbol': 'BTC/USDT:USDT', 'strategy': 'trend_breakout', 'timeframe': '1h',
        'status': 'PASSED', 'trades': 100, 'profit_factor': 1.3,
        'oos_net_return_pct': 5.0, 'oos_max_drawdown_pct': 10.0,
        'gross_win_pct': 10.0, 'gross_loss_pct': -5.0, 'folds': 10,
    }
    base.update(kw)
    return base


class PooledProfitFactorTests(SimpleTestCase):
    def test_pooled_by_trades_not_average_of_pairs(self):
        rows = [
            {'gross_win_pct': 300.0, 'gross_loss_pct': -100.0},   # PF 3,0
            {'gross_win_pct': 10.0, 'gross_loss_pct': -100.0},    # PF 0,1
        ]
        self.assertAlmostEqual(pooled_profit_factor(rows), 310 / 200)

    def test_no_losses_gives_max(self):
        self.assertEqual(
            pooled_profit_factor([{'gross_win_pct': 5.0, 'gross_loss_pct': 0.0}]),
            MAX_PROFIT_FACTOR,
        )

    def test_empty_is_zero(self):
        self.assertEqual(pooled_profit_factor([]), 0.0)

    def test_missing_keys_do_not_crash(self):
        self.assertEqual(pooled_profit_factor([{}]), 0.0)


class MedianTests(SimpleTestCase):
    def test_median_odd_and_even(self):
        self.assertEqual(median_or_none([1, 3, 2]), 2)
        self.assertEqual(median_or_none([1, 2, 3, 10]), 2.5)

    def test_median_skips_none_and_empty(self):
        self.assertIsNone(median_or_none([]))
        self.assertEqual(median_or_none([None, 4, 6]), 5.0)


class CriterionTests(SimpleTestCase):
    def test_boundary_values(self):
        self.assertTrue(passes_criterion(_row()))
        self.assertFalse(passes_criterion(_row(trades=99)))
        self.assertFalse(passes_criterion(_row(profit_factor=1.2)))  # строго больше
        self.assertFalse(passes_criterion(_row(oos_max_drawdown_pct=20.1)))
        self.assertTrue(passes_criterion(_row(oos_max_drawdown_pct=20.0)))

    def test_failed_status_still_counts(self):
        # FAILED значит «OOS в минус», но сделки и PF у такой связки есть.
        self.assertTrue(passes_criterion(_row(status='FAILED', trades=150)))

    def test_insufficient_and_error_never_pass(self):
        for status in ('INSUFFICIENT', 'ERROR'):
            self.assertFalse(is_counted(_row(status=status)))
            self.assertFalse(passes_criterion(_row(status=status)))


class AggregateTests(SimpleTestCase):
    def test_groups_by_strategy_and_timeframe(self):
        rows = [
            _row(trades=60, gross_win_pct=10.0, gross_loss_pct=-5.0,
                 profit_factor=2.0, oos_net_return_pct=5.0,
                 oos_max_drawdown_pct=10.0),
            _row(status='FAILED', trades=40, gross_win_pct=5.0, gross_loss_pct=-10.0,
                 profit_factor=0.5, oos_net_return_pct=-3.0,
                 oos_max_drawdown_pct=30.0),
            _row(timeframe='4h', trades=10, gross_win_pct=1.0, gross_loss_pct=-1.0,
                 profit_factor=1.0, oos_net_return_pct=0.0, oos_max_drawdown_pct=5.0),
        ]
        out = {(a['strategy'], a['timeframe']): a for a in aggregate(rows)}
        hour = out[('trend_breakout', '1h')]
        self.assertEqual(hour['trades'], 100)
        self.assertAlmostEqual(hour['profit_factor'], 15.0 / 15.0)
        self.assertEqual(hour['worst_dd_pct'], 30.0)
        self.assertEqual(hour['median_dd_pct'], 20.0)
        self.assertEqual(hour['connections'], 2)
        self.assertEqual(hour['positive_connections'], 1)
        self.assertEqual(hour['passed_connections'], 0)
        self.assertFalse(hour['verdict'])
        self.assertEqual(out[('trend_breakout', '4h')]['trades'], 10)

    def test_insufficient_excluded_from_stats(self):
        rows = [_row(status='INSUFFICIENT', trades=0, gross_win_pct=0.0,
                     gross_loss_pct=0.0, profit_factor=0.0)]
        self.assertEqual(aggregate(rows), [])

    def test_verdict_needs_trades_pf_and_drawdown(self):
        good = [_row(trades=120, profit_factor=1.5, oos_max_drawdown_pct=12.0)]
        self.assertTrue(aggregate(good)[0]['verdict'])
        few = [_row(trades=90, profit_factor=1.5, oos_max_drawdown_pct=12.0)]
        self.assertFalse(aggregate(few)[0]['verdict'])
        risky = [_row(trades=200, profit_factor=1.5, oos_max_drawdown_pct=25.0)]
        self.assertFalse(aggregate(risky)[0]['verdict'])


class RenderMarkdownTests(SimpleTestCase):
    def test_contains_verdict_and_comma_decimals(self):
        rows = [_row(trades=150, profit_factor=1.35, oos_net_return_pct=12.5)]
        text = render_markdown(rows, {
            'date': '2026-12-01', 'git_hash': 'abc123', 'database': 'db.sqlite3',
            'pairs': 1, 'duration_sec': 61, 'windows': {'1h': (180, 60, 60)},
        })
        self.assertIn('## Вердикт по критерию', text)
        self.assertIn('1,35', text)
        self.assertIn('прошло', text)
        self.assertNotIn('足够', text)

    def test_no_pass_message(self):
        rows = [_row(trades=10, profit_factor=0.4)]
        text = render_markdown(rows, {'windows': {}})
        self.assertIn('Ни одна связка критерий не прошла', text)

    def test_skipped_section_lists_reason(self):
        rows = [_row(status='INSUFFICIENT', trades=0,
                     failure_reason='Недостаточно свечей: 5 < 300.')]
        text = render_markdown(rows, {'windows': {}})
        self.assertIn('## Не хватило данных или ошибка', text)
        self.assertIn('Недостаточно свечей', text)
