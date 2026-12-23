from datetime import datetime, timezone
from decimal import Decimal

from django.test import TestCase

from apps.exchanges.models import ExchangeAccount


class LiquidityHunterModelTests(TestCase):
    def setUp(self):
        self.account = ExchangeAccount.objects.create(pk=1, name='LH', exchange_id='bybit')
        self.now = datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc)

    def test_event_and_book_feature_outcome_execution(self):
        from apps.market_data.liquidity_hunter.models import (
            LiquidityHunterBookSnapshot, LiquidityHunterEvent, LiquidityHunterExecution,
            LiquidityHunterFeatureSnapshot, LiquidityHunterOutcome, LiquidityHunterTrade,
        )
        event = LiquidityHunterEvent.objects.create(
            account=self.account, symbol='TEST/USDT:USDT', side='LONG',
            event_type='LIQUIDITY_DEPLETION', detected_at=self.now,
            long_score=2.1, short_score=-0.3, features={'obi': 0.4},
        )
        self.assertEqual(event.algorithm, 'LIQUIDITY_HUNTER_V1')
        self.assertEqual(event.model_version, 'v1')
        book = LiquidityHunterBookSnapshot.objects.create(
            event=event, account=self.account, symbol='TEST/USDT:USDT',
            received_at=self.now, exchange_timestamp=self.now, update_id=10, sequence=20,
            snapshot_type='RECONSTRUCTED', is_valid=True, bids=[['99', '2']],
            asks=[['101', '2']], best_bid=Decimal('99'), best_ask=Decimal('101'),
            spread_bps=Decimal('200'),
        )
        feature = LiquidityHunterFeatureSnapshot.objects.create(
            event=None, account=self.account, symbol='TEST/USDT:USDT',
            captured_at=self.now, features={'volume_ratio': 3.1}, quality={'valid': True},
        )
        self.assertIsNone(feature.event_id)
        outcome = LiquidityHunterOutcome.objects.create(
            event=event, horizon_seconds=60, return_long=0.01, mfe_long=0.02,
        )
        self.assertEqual(outcome.horizon_seconds, 60)
        execution = LiquidityHunterExecution.objects.create(
            event=event, execution_status='EXECUTABLE', entry_vwap=Decimal('100'),
            exit_vwap=Decimal('101'), net_pnl_usd=Decimal('0.9'),
        )
        self.assertEqual(execution.entry_vwap, Decimal('100'))
        self.assertEqual(book.event_id, event.pk)
        trade = LiquidityHunterTrade.objects.create(
            symbol='TESTUSDT', trade_id='t1', exchange_timestamp=self.now,
            received_at=self.now, price=Decimal('100'), quantity=Decimal('1'),
            quote_value=Decimal('100'), taker_side='Buy',
        )
        self.assertEqual(trade.quote_value, Decimal('100'))

    def test_collector_and_panel_helpers(self):
        from apps.market_data.liquidity_hunter.collector import build_subscriptions, normalize_ticker, parse_message
        from apps.market_data.liquidity_hunter.panel import summarize_events
        topics = build_subscriptions(['BTC/USDT:USDT'])
        self.assertIn('orderbook.50.BTCUSDT', topics)
        self.assertIn('publicTrade.BTCUSDT', topics)
        ticker = normalize_ticker({'symbol': 'BTCUSDT', 'lastPrice': '100', 'bid1Price': '99', 'ask1Price': '101'})
        self.assertEqual(ticker['best_bid'], 99.0)
        self.assertEqual(parse_message({'topic': 'publicTrade.BTCUSDT', 'data': []})['kind'], 'trades')
        self.assertEqual(summarize_events([])['total'], 0)
