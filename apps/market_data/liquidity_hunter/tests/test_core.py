from datetime import datetime, timedelta, timezone
from decimal import Decimal

from django.test import SimpleTestCase


class LiquidityHunterCoreTests(SimpleTestCase):
    t0 = datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc)

    def book(self, bids=None, asks=None):
        from apps.market_data.liquidity_hunter.orderbook import NormalizedBook
        bids = bids or [['100', '2'], ['99', '3']]
        asks = asks or [['101', '1'], ['102', '4']]
        return NormalizedBook([[Decimal(p), Decimal(s)] for p, s in bids],
                              [[Decimal(p), Decimal(s)] for p, s in asks])

    def test_orderbook_metrics_and_liquidity_depletion(self):
        book = self.book()
        self.assertEqual(book.best_bid, Decimal('100'))
        self.assertEqual(book.best_ask, Decimal('101'))
        self.assertAlmostEqual(float(book.spread_bps), 99.5, places=1)
        self.assertGreater(book.depth_bid(50), 0)
        self.assertGreater(book.depth_ask(50), 0)
        self.assertAlmostEqual(book.mid, Decimal('100.5'))
        self.assertIsNotNone(book.microprice())
        self.assertIsNotNone(book.order_book_imbalance(50))
        self.assertIsNotNone(book.weighted_order_book_imbalance(0.01))
        previous = self.book(asks=[['101', '10']])
        self.assertGreater(book.depletion(previous, 'ask', 50), 0)
        self.assertLess(book.replenishment(previous, 'ask', 50), 0)

    def test_features_cover_windows_and_ofi(self):
        from apps.market_data.liquidity_hunter.features import compute_features
        from apps.market_data.market_stream import Trade, TradeFlow
        from apps.market_data.liquidity_hunter.orderbook import NormalizedBook
        flow = TradeFlow()
        for sec in range(0, 50, 5):
            flow.add(Trade(self.t0 + timedelta(seconds=sec), Decimal('100'),
                           Decimal('2'), 'Buy', f'b{sec}'))
        book = self.book()
        previous_books = {5: self.book(asks=[['101', '5']]), 30: self.book()}
        mid_history = [(self.t0 + timedelta(seconds=s), 100 + s * 0.01) for s in range(0, 60, 5)]
        features = compute_features(
            book, previous_books=previous_books, trade_flow=flow, mid_history=mid_history,
            quote_updates=[(100, 2, 101, 1), (100, 2, 101, 2), (100, 3, 101, 2)],
            now=self.t0 + timedelta(seconds=55),
        )
        self.assertIn('obi_50', features)
        self.assertIn('wobi', features)
        self.assertIn('depth_ratio_50', features)
        self.assertIn('depletion_ask_5s', features)
        self.assertIn('trade_imbalance_5s', features)
        self.assertIn('ofi', features)
        self.assertIn('nofi', features)
        self.assertIn('microprice_pressure', features)
        self.assertIn('realized_volatility_15m', features)

    def test_scores_use_versioned_weights_and_robust_z(self):
        from apps.market_data.liquidity_hunter.scoring import compute_scores, robust_zscore
        self.assertAlmostEqual(robust_zscore([1, 2, 3, 4, 5], 5, min_history=5), 2 / 1.4826, places=4)
        features = {
            'nofi': 0.8, 'trade_imbalance': 0.7, 'depletion_ask': 0.4,
            'obi': 0.6, 'microprice_pressure': 0.3, 'price_impact': 0.2,
            'replenishment_bid': 0.1, 'depletion_bid': 0.0, 'replenishment_ask': 0.0,
        }
        history = {k: [0.0] * 20 + [0.1, -0.1, 0.2] for k in features}
        result = compute_scores(features, history)
        self.assertGreater(result['long_score'], result['short_score'])
        self.assertIn('model_version', result)
        self.assertIn('score_diff', result)

    def test_detector_creates_side_and_handles_invalid_book(self):
        from apps.market_data.liquidity_hunter.detector import detect_event
        features = {
            'depletion_ask_5s': 0.5, 'depletion_bid_5s': 0.0,
            'trade_imbalance_30s': 0.5, 'ofi': 0.4, 'spread_bps': 10.0,
            'depth_bid_50': 100000.0, 'depth_ask_50': 100000.0,
        }
        scores = {'long_score': 2.0, 'short_score': -0.5, 'score_diff': 2.5}
        event = detect_event(features, scores, quality={'book_valid': True, 'book_age_seconds': 1})
        self.assertEqual(event['side'], 'LONG')
        self.assertIn(event['state'], ('OBSERVED', 'CONFIRMED'))
        invalid = detect_event(features, scores, quality={'book_valid': False, 'book_age_seconds': 1})
        self.assertEqual(invalid['state'], 'INVALID_DATA')
        stale = detect_event(features, scores, quality={'book_valid': True, 'book_age_seconds': 20})
        self.assertEqual(stale['state'], 'STALE_BOOK')

    def test_outcome_tracking_long_short_mfe_mae_and_horizon(self):
        from apps.market_data.liquidity_hunter.event_tracker import evaluate_outcomes
        points = [
            (self.t0 + timedelta(seconds=30), 102.0),
            (self.t0 + timedelta(seconds=45), 99.0),
            (self.t0 + timedelta(seconds=60), 105.0),
            (self.t0 + timedelta(seconds=180), 101.0),
            (self.t0 + timedelta(seconds=300), 108.0),
        ]
        rows = evaluate_outcomes(self.t0, 'LONG', 100.0, points)
        by_h = {row['horizon_seconds']: row for row in rows}
        self.assertAlmostEqual(by_h[60]['return_long'], 0.05)
        self.assertAlmostEqual(by_h[60]['mae_long'], -0.01, places=2)
        self.assertAlmostEqual(by_h[60]['mfe_long'], 0.05, places=2)
        self.assertIn('return_short', by_h[60])
        self.assertEqual(by_h[3600]['return_long'], None)

    def test_control_group_prefers_comparable_instrument(self):
        from apps.market_data.liquidity_hunter.control_group import select_control
        target = {'turnover': 5_000_000, 'spread_bps': 8, 'volatility_15m': 0.02, 'trend_15m': 0.01, 'regime': 'up'}
        candidates = {
            'A': {'turnover': 4_000_000, 'spread_bps': 9, 'volatility_15m': 0.021, 'trend_15m': 0.011, 'regime': 'up'},
            'B': {'turnover': 100_000_000, 'spread_bps': 1, 'volatility_15m': 0.1, 'trend_15m': -0.05, 'regime': 'down'},
        }
        self.assertEqual(select_control('TARGET', target, candidates), 'A')
        self.assertIsNone(select_control('TARGET', target, candidates, exclude={'A', 'B'}))

    def test_execution_simulator_delegates_to_orderbook_model(self):
        from apps.market_data.liquidity_hunter.execution_simulator import simulate_execution
        book = {'bids': [['99', '2']], 'asks': [['100', '2']],
                'received_at': self.t0, 'is_valid': True}
        result = simulate_execution(book, now=self.t0 + timedelta(seconds=1), fee_bps=0)
        self.assertEqual(result['execution_status'], 'EXECUTABLE')
