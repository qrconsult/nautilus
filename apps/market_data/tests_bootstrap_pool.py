from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.bootstrap_pool import activate_liquid_pool, get_pair_market_snapshot
from apps.market_data.models import Candle, DerivativesMetric


class BootstrapPoolTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('u_pool', password='pw')
        self.acc = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit', balance_usdt=Decimal('1000'),
        )
        self.pair = TradingPair.objects.create(
            exchange=self.acc, symbol='BTC/USDT:USDT', base_asset='BTC', quote_asset='USDT', is_active=False,
        )

    def test_snapshot_handles_empty_data_gracefully(self):
        snap = get_pair_market_snapshot(self.pair)
        self.assertIsNone(snap['mark_price'])
        self.assertIsNone(snap['change_24h_pct'])
        self.assertFalse(snap['has_candles'])

    def test_snapshot_computes_24h_change_from_candles(self):
        now = timezone.now()
        Candle.objects.create(
            pair=self.pair, timeframe='4h', timestamp=now - timedelta(hours=24),
            open=60000, high=60500, low=59500, close=60000, volume=100,
        )
        Candle.objects.create(
            pair=self.pair, timeframe='4h', timestamp=now,
            open=60000, high=63500, low=60000, close=63000, volume=150,
        )
        DerivativesMetric.objects.create(
            pair=self.pair, timestamp=now, mark_price=Decimal('63000'),
            funding_rate=Decimal('0.0001'), open_interest=Decimal('1000000'),
        )
        snap = get_pair_market_snapshot(self.pair)
        self.assertAlmostEqual(snap['change_24h_pct'], 5.0, places=1)
        self.assertEqual(snap['open_interest_usd'], 1000000.0)
        self.assertTrue(snap['has_candles'])

    def test_activate_liquid_pool_activates_pairs_with_candles(self):
        Candle.objects.create(
            pair=self.pair, timeframe='4h', timestamp=timezone.now(),
            open=60000, high=61000, low=59000, close=60500, volume=50,
        )
        activated = activate_liquid_pool(self.acc, limit=6)
        self.assertTrue(any(p.symbol == 'BTC/USDT:USDT' and p.is_active for p in activated))
