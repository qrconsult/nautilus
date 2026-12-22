from datetime import datetime, timedelta, timezone

from django.test import SimpleTestCase

from apps.strategies.backtest import Bar


class StudyTests(SimpleTestCase):
    def test_summary_keeps_losses_and_empty_cells(self):
        from .btc_eth_study import stats
        self.assertNotIn('passes_sample', stats([{'r': 1}] * 30))
        self.assertIsNone(stats([])['avg_r'])
        sample = stats([{'r': 2}, {'r': -1}, {'r': 0}])
        self.assertEqual((sample['n'], sample['wins'], sample['avg_r']), (3, 1, 1/3))

    def test_cutoff_uses_all_closed_bars_including_partial_month(self):
        from .btc_eth_study import history_bounds
        start = datetime(2024, 1, 1, tzinfo=timezone.utc)
        bars = [Bar(start + timedelta(hours=i), 1, 1, 1, 1, 1) for i in range(1000)]
        self.assertEqual(history_bounds(bars, '1h'), (start, start + timedelta(hours=700),
                                                     start + timedelta(hours=1000)))

    def test_cli_is_account_scoped(self):
        from django.core.management import get_commands, load_command_class
        self.assertIn('study_btc_eth', get_commands())
        command = load_command_class('apps.strategies', 'study_btc_eth')
        self.assertEqual(command.create_parser('manage.py', 'study_btc_eth').parse_args([]).account_id, 1)

    def test_strict_majority_positive_expectancy_and_minimum(self):
        from .btc_eth_study import qualifies
        self.assertFalse(qualifies([2] * 15 + [-1] * 15))
        self.assertFalse(qualifies([1] * 29))
        self.assertFalse(qualifies([1] * 20 + [-2] * 10))
        self.assertTrue(qualifies([1] * 16 + [-1] * 14))

    def test_closed_daily_context_ignores_intraday_spike(self):
        from .btc_eth_study import daily_context
        start = datetime(2023, 1, 1, tzinfo=timezone.utc)
        bars = [Bar(start + timedelta(days=i), 100, 100, 100, 100, 1) for i in range(90)]
        bars.append(Bar(start + timedelta(days=90), 100, 180, 100, 180, 1))
        ctx = daily_context(bars)
        self.assertEqual(ctx(bars[-1].ts + timedelta(hours=23), 'LONG'), ('flat', True, True, False))
        self.assertEqual(ctx(bars[-1].ts + timedelta(days=1), 'LONG'), ('up', False, False, False))
        self.assertEqual(ctx(bars[-1].ts + timedelta(days=1), 'SHORT'), ('up', True, True, False))
        with self.assertRaises(ValueError):
            daily_context(bars[:30] + bars[31:])

    def test_holdout_by_time_and_crossing_trade_removed(self):
        from .btc_eth_study import split_trades
        start = datetime(2024, 1, 1, tzinfo=timezone.utc)
        rows = [dict(entry_time=(start + timedelta(days=i)).isoformat(),
                     exit_time=(start + timedelta(days=i+1)).isoformat(), pnl=2, risk_usd=4,
                     side='LONG') for i in (1, 6, 7)]
        test = split_trades(rows, start + timedelta(days=7), '1h')
        self.assertEqual([(r['period'], r['r']) for r in test], [('early', .5), ('last30', .5)])
        self.assertEqual(split_trades(rows[1:2], start + timedelta(days=7, minutes=15), '1h'), [])
