from datetime import datetime, timedelta, timezone
from decimal import Decimal

from django.test import SimpleTestCase


class OrderFlowTests(SimpleTestCase):
    t0 = datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc)

    def test_order_flow_features_and_conditions(self):
        from apps.market_data.market_stream import Trade, TradeFlow
        from apps.market_data.order_flow import compute_order_flow, evaluate_order_flow
        flow = TradeFlow()
        for sec in range(0, 55, 5):
            flow.add(Trade(self.t0 + timedelta(seconds=sec), Decimal('100'), Decimal('2'),
                           'Buy', f'b{sec}'))
        book = {'bids': [['99', '2'], ['98', '2']], 'asks': [['101', '2'], ['102', '2']],
                'received_at': self.t0 + timedelta(seconds=55)}
        previous = {'bids': [['99', '2'], ['98', '2']], 'asks': [['101', '5'], ['102', '5']]}
        features = compute_order_flow(flow, book, previous, self.t0 + timedelta(seconds=55))
        self.assertGreater(features['aggressive_buy_ratio'], 0.9)
        self.assertGreater(features['cvd_usd'], 0)
        self.assertGreater(features['buy_pressure_persistence'], 0)
        self.assertIsNotNone(features['order_book_imbalance'])
        result = evaluate_order_flow(features)
        self.assertEqual(result['algorithm'], 'ORDER_FLOW_V1')
        self.assertEqual(result['model_version'], 'v1')
        self.assertIn('conditions', result)
        self.assertIn('triggered', result)

    def test_empty_flow_is_safe(self):
        from apps.market_data.market_stream import TradeFlow
        from apps.market_data.order_flow import compute_order_flow
        features = compute_order_flow(TradeFlow(), None, None, self.t0)
        self.assertEqual(features['aggressive_buy_ratio'], 0.0)
        self.assertIsNone(features['order_book_imbalance'])
