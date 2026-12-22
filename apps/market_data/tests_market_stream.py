from datetime import datetime, timedelta, timezone
from decimal import Decimal

from django.test import SimpleTestCase


class LocalOrderBookTests(SimpleTestCase):
    t0 = datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc)

    def snapshot(self, **overrides):
        payload = {
            'topic': 'orderbook.50.BTCUSDT', 'type': 'snapshot',
            'ts': int(self.t0.timestamp() * 1000),
            'data': {
                's': 'BTCUSDT', 'b': [['100', '2'], ['99', '3']],
                'a': [['101', '4'], ['102', '5']],
                'u': 10, 'seq': 1000, 'cts': int(self.t0.timestamp() * 1000),
            },
        }
        payload['data'].update(overrides)
        return payload

    def delta(self, **overrides):
        payload = self.snapshot()
        payload['type'] = 'delta'
        payload['data'].update(overrides)
        return payload

    def test_snapshot_and_delta_update_delete_insert(self):
        from apps.market_data.market_stream import LocalOrderBook
        book = LocalOrderBook('BTCUSDT')
        self.assertTrue(book.apply_message(self.snapshot(), self.t0))
        book.apply_message(self.delta(b=[['100', '0'], ['100.5', '1.5']], a=[['101', '6']], u=11, seq=1001),
                           self.t0 + timedelta(seconds=1))
        snap = book.snapshot()
        self.assertTrue(snap['is_valid'])
        self.assertEqual(snap['bids'], [['100.5', '1.5'], ['99', '3']])
        self.assertEqual(snap['asks'], [['101', '6'], ['102', '5']])
        self.assertEqual(snap['update_id'], 11)
        self.assertEqual(snap['sequence'], 1001)
        self.assertEqual(snap['snapshot_type'], 'RECONSTRUCTED')

    def test_bad_sequence_and_missing_snapshot_mark_invalid(self):
        from apps.market_data.market_stream import LocalOrderBook
        book = LocalOrderBook('BTCUSDT')
        self.assertFalse(book.apply_message(self.delta(u=11), self.t0))
        self.assertFalse(book.is_valid)
        self.assertIn('snapshot', book.invalid_reason)

        book.apply_message(self.snapshot(), self.t0)
        self.assertFalse(book.apply_message(self.delta(u=9, seq=999), self.t0 + timedelta(seconds=1)))
        self.assertFalse(book.is_valid)
        self.assertIn('out_of_order', book.invalid_reason)

    def test_duplicate_update_is_ignored_without_invalidating(self):
        from apps.market_data.market_stream import LocalOrderBook
        book = LocalOrderBook('BTCUSDT')
        book.apply_message(self.snapshot(), self.t0)
        self.assertFalse(book.apply_message(self.delta(u=10, seq=1000), self.t0 + timedelta(seconds=1)))
        self.assertTrue(book.is_valid)

    def test_wrong_topic_or_invalid_levels_are_rejected(self):
        from apps.market_data.market_stream import LocalOrderBook
        book = LocalOrderBook('BTCUSDT')
        self.assertFalse(book.apply_message(self.snapshot(s='ETHUSDT'), self.t0))
        self.assertFalse(book.is_valid)
        self.assertFalse(book.apply_message(self.snapshot(b=[['bad', '1']]), self.t0))
        self.assertFalse(book.is_valid)

    def test_resnapshot_after_invalid_restores_book(self):
        from apps.market_data.market_stream import LocalOrderBook
        book = LocalOrderBook('BTCUSDT')
        book.apply_message(self.snapshot(), self.t0)
        book.apply_message(self.delta(u=9, seq=999), self.t0 + timedelta(seconds=1))
        self.assertFalse(book.is_valid)
        self.assertTrue(book.apply_message(self.snapshot(u=20, seq=1010), self.t0 + timedelta(seconds=2)))
        self.assertTrue(book.is_valid)
        self.assertEqual(book.update_id, 20)
        self.assertEqual(book.sequence, 1010)


class TradeFlowTests(SimpleTestCase):
    t0 = datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc)

    def trade(self, sec, price, size, side='Buy', trade_id=None):
        from apps.market_data.market_stream import Trade
        return Trade(
            ts=self.t0 + timedelta(seconds=sec), price=Decimal(str(price)),
            size=Decimal(str(size)), side=side, trade_id=trade_id or f'{sec}-{price}-{size}-{side}',
        )

    def test_windows_buy_ratio_cvd_and_price_change(self):
        from apps.market_data.market_stream import TradeFlow
        flow = TradeFlow()
        flow.add(self.trade(0, 100, 1, 'Buy'))
        flow.add(self.trade(2, 101, 2, 'Sell'))
        flow.add(self.trade(5, 102, 1, 'Buy'))
        stats = flow.stats(timedelta(seconds=5), self.t0 + timedelta(seconds=6))
        self.assertEqual(stats['trades'], 2)
        self.assertAlmostEqual(stats['buy_ratio'], 102 / 304, places=6)
        self.assertAlmostEqual(stats['cvd_usd'], -100.0, places=4)
        self.assertAlmostEqual(stats['price_change_pct'], (102 / 101 - 1) * 100, places=4)

    def test_duplicate_trade_id_ignored(self):
        from apps.market_data.market_stream import TradeFlow
        flow = TradeFlow()
        self.assertTrue(flow.add(self.trade(0, 100, 1, trade_id='same')))
        self.assertFalse(flow.add(self.trade(1, 101, 1, trade_id='same')))
        self.assertEqual(flow.stats(timedelta(minutes=1), self.t0 + timedelta(seconds=2))['trades'], 1)

    def test_parse_bybit_public_trade(self):
        from apps.market_data.market_stream import parse_public_trades
        message = {
            'topic': 'publicTrade.BTCUSDT',
            'data': [{'T': int(self.t0.timestamp() * 1000), 's': 'BTCUSDT',
                      'S': 'Buy', 'p': '100.5', 'v': '2', 'i': 'trade-1'}],
        }
        rows = parse_public_trades(message)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['side'], 'Buy')
        self.assertEqual(rows[0]['price'], Decimal('100.5'))
        self.assertEqual(rows[0]['trade_id'], 'trade-1')
