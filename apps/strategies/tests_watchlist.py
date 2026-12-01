from decimal import Decimal

from django.db import IntegrityError
from django.test import TestCase

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.models import SignalPlanLink


class SignalPlanLinkModelTests(TestCase):
    def setUp(self):
        self.account = ExchangeAccount.objects.create(
            name='Research', exchange_id='binance',
            balance_usdt=Decimal('0'), is_testnet=False,
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC',
        )

    def test_duplicate_link_is_rejected(self):
        SignalPlanLink.objects.create(
            pair=self.pair, strategy='trend_breakout', timeframe='1d',
        )
        with self.assertRaises(IntegrityError):
            SignalPlanLink.objects.create(
                pair=self.pair, strategy='trend_breakout', timeframe='1d',
            )

    def test_ordering_puts_lower_priority_first(self):
        SignalPlanLink.objects.create(
            pair=self.pair, strategy='volatility_squeeze', timeframe='12h', priority=10,
        )
        SignalPlanLink.objects.create(
            pair=self.pair, strategy='trend_breakout', timeframe='1d', priority=0,
        )
        self.assertEqual(
            [link.strategy for link in SignalPlanLink.objects.all()],
            ['trend_breakout', 'volatility_squeeze'],
        )

    def test_account_is_research_only_by_default_false(self):
        self.assertFalse(self.account.research_only)
