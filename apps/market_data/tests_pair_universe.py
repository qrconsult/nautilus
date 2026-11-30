"""Каталог всех пар Bybit: спот и фьючерсы."""

from decimal import Decimal

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from unittest.mock import patch

from apps.exchanges.models import ExchangeAccount, TradingPair


MARKETS = [
    {
        'symbol': 'BTC/USDT', 'base': 'BTC', 'quote': 'USDT',
        'swap': False, 'spot': True, 'active': True, 'last': 60000.0,
    },
    {
        'symbol': 'BTC/USDT:USDT', 'base': 'BTC', 'quote': 'USDT',
        'swap': True, 'spot': False, 'active': True, 'last': 61000.0,
    },
    {
        'symbol': 'ETH/BTC', 'base': 'ETH', 'quote': 'BTC',
        'swap': False, 'spot': True, 'active': True, 'last': 0.05,
    },
    {
        'symbol': 'OLD/USDT', 'base': 'OLD', 'quote': 'USDT',
        'swap': False, 'spot': True, 'active': False, 'last': 1.0,
    },
]


class PairUniverseTests(TestCase):
    def setUp(self):
        user = User.objects.create_user(username='universe', password='secret')
        self.account = ExchangeAccount.objects.create(
            user=user, name='Bybit', exchange_id='bybit',
            balance_usdt=Decimal('1000.00'), is_testnet=True,
        )

    def test_sync_creates_spot_and_swap_and_is_idempotent(self):
        from apps.market_data.pair_universe import PairUniverseService

        first = PairUniverseService.sync(self.account, markets=MARKETS)
        self.assertEqual(first['created'], 2)
        self.assertEqual(first['skipped'], 2)
        self.assertEqual(
            set(TradingPair.objects.filter(exchange=self.account).values_list('symbol', flat=True)),
            {'BTC/USDT', 'BTC/USDT:USDT'},
        )

        second = PairUniverseService.sync(self.account, markets=MARKETS)
        self.assertEqual(second['created'], 0)
        self.assertEqual(TradingPair.objects.filter(exchange=self.account).count(), 2)

    def test_command_uses_collector_markets(self):
        with patch(
            'apps.market_data.pair_universe.CryptoCollector.fetch_markets',
            return_value=MARKETS,
        ) as mock_fetch:
            call_command('sync_pair_universe', '--account-id', str(self.account.id), verbosity=0)

        mock_fetch.assert_called_once()
        self.assertEqual(TradingPair.objects.filter(exchange=self.account).count(), 2)
