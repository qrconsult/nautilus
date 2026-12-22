from datetime import datetime, timedelta, timezone
from decimal import Decimal

from django.test import SimpleTestCase


class PrePumpFeatureTests(SimpleTestCase):
    t0 = datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc)

    def trade(self, sec, price, size, side='Buy'):
        from apps.market_data.market_stream import Trade
        return Trade(self.t0 + timedelta(seconds=sec), Decimal(str(price)),
                     Decimal(str(size)), side, f'{sec}-{price}-{size}-{side}')

    def flow(self):
        from apps.market_data.market_stream import TradeFlow
        flow = TradeFlow()
        # 5m baseline: low activity at ~100, then recent 1m burst without price breakout.
        flow.add(self.trade(0, 100, 1, 'Buy'))
        flow.add(self.trade(120, 100, 1, 'Sell'))
        flow.add(self.trade(240, 100, 1, 'Buy'))
        flow.add(self.trade(295, 100, 2, 'Buy'))
        flow.add(self.trade(300, 100, 2, 'Buy'))
        flow.add(self.trade(305, 100, 2, 'Buy'))
        flow.add(self.trade(310, 100, 2, 'Buy'))
        flow.add(self.trade(315, 100, 2, 'Buy'))
        flow.add(self.trade(320, 100, 2, 'Buy'))
        return flow

    def book(self, bids, asks):
        return {'bids': bids, 'asks': asks, 'received_at': self.t0 + timedelta(seconds=320)}

    def test_features_include_flow_price_compression_and_book_metrics(self):
        from apps.market_data.pre_pump import compute_features
        now = self.t0 + timedelta(seconds=320)
        features = compute_features(
            self.flow(), self.book([['99', '2'], ['98', '2']], [['101', '2'], ['102', '2']]),
            previous_book=self.book([['99', '2'], ['98', '2']], [['101', '5'], ['102', '5']]),
            now=now,
        )
        self.assertGreater(features['volume_ratio'], 2)
        self.assertGreater(features['buy_volume_ratio'], 0.9)
        self.assertGreater(features['cvd_usd'], 0)
        self.assertAlmostEqual(features['price_change_pct'], 0.0)
        self.assertAlmostEqual(features['price_compression_pct'], 0.0)
        self.assertLess(features['order_book_imbalance'], 0)
        self.assertGreater(features['ask_depletion_pct'], 0)
        self.assertIsNotNone(features['spread_bps'])
        self.assertIn('1s', features['windows'])

    def test_empty_flow_and_missing_book_are_none_safe(self):
        from apps.market_data.pre_pump import compute_features
        from apps.market_data.market_stream import TradeFlow
        features = compute_features(TradeFlow(), None, None, now=self.t0)
        self.assertEqual(features['volume_ratio'], None)
        self.assertIsNone(features['order_book_imbalance'])
        self.assertIsNone(features['spread_bps'])

    def test_pre_pump_conditions_are_exposed_separately(self):
        from apps.market_data.pre_pump import compute_features, evaluate_pre_pump
        features = compute_features(
            self.flow(), self.book([['99', '2'], ['98', '2']], [['101', '2'], ['102', '2']]),
            previous_book=self.book([['99', '2'], ['98', '2']], [['101', '5'], ['102', '5']]),
            now=self.t0 + timedelta(seconds=320),
        )
        result = evaluate_pre_pump(features)
        self.assertEqual(result['algorithm'], 'PRE_PUMP_V1')
        self.assertEqual(result['model_version'], 'v1')
        self.assertIn('volume_ratio', result['conditions'])
        self.assertTrue(result['conditions']['volume_ratio'])
        self.assertIn('triggered', result)
