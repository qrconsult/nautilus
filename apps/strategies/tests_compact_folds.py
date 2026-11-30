"""Компактное хранение фолдов: массовый прогон не должен писать сотни МБ."""

from django.test import SimpleTestCase

from apps.strategies.backtest import BacktestEngine, _compact_folds, _gross_split
from apps.strategies.tests import ResearchTestBase


class GrossSplitTests(SimpleTestCase):
    def test_splits_wins_and_losses(self):
        trades = [{'return_pct': 2.0}, {'return_pct': -1.0}, {'return_pct': 0.0}]
        self.assertEqual(_gross_split(trades), (2.0, -1.0))

    def test_empty_trades(self):
        self.assertEqual(_gross_split([]), (0.0, 0.0))


class CompactFoldsTests(SimpleTestCase):
    def test_drops_curve_and_trade_list_keeps_metrics(self):
        folds = [{
            'train_start': 'a', 'train_end': 'b', 'test_start': 'c', 'test_end': 'd',
            'params': {'x': 1}, 'trials': 16, 'oos_net_return_pct': 3.5,
            'oos_max_drawdown_pct': 7.0, 'oos_sharpe': 0.4, 'oos_trades': 12,
            'oos_deflated_sharpe': 0.8, 'confidence': 'OOS',
            'oos_gross_win_pct': 10.0, 'oos_gross_loss_pct': -6.5,
            'oos_curve': [['ts', 1.0]], 'oos_trade_list': [{'return_pct': 1.0}],
        }]
        compact = _compact_folds(folds)
        self.assertNotIn('oos_curve', compact[0])
        self.assertNotIn('oos_trade_list', compact[0])
        self.assertEqual(compact[0]['oos_trades'], 12)
        self.assertEqual(compact[0]['oos_gross_win_pct'], 10.0)
        self.assertEqual(compact[0]['params'], {'x': 1})


class CompactFoldStorageTests(ResearchTestBase):
    def test_store_curves_false_drops_curve_and_trades(self):
        self.seed_history(bars=420)
        result = BacktestEngine.run_walk_forward(
            self.pair, strategy='funding_squeeze', train_days=7, test_days=2,
            step_days=2, min_train_bars=50, min_test_bars=10,
            store_curves=False,
        )
        self.assertGreater(result.folds, 0)
        self.assertGreater(result.oos_trades, 0)
        for fold in result.fold_results:
            self.assertNotIn('oos_curve', fold)
            self.assertNotIn('oos_trade_list', fold)
            self.assertIn('oos_gross_win_pct', fold)
            self.assertIn('oos_gross_loss_pct', fold)
        self.assertIn('profit_factor', result.metrics)

    def test_default_keeps_curves(self):
        self.seed_history(bars=420)
        result = BacktestEngine.run_walk_forward(
            self.pair, strategy='trend_breakout', train_days=7, test_days=2,
            step_days=2, min_train_bars=50, min_test_bars=10,
        )
        self.assertIn('oos_curve', result.fold_results[0])
        self.assertIn('oos_gross_win_pct', result.fold_results[0])

