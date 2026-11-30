"""Применение плеча к биржевому ордеру."""

from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from apps.exchanges.models import ExchangeAccount, TradingPair


class FakeGateway:
    def __init__(self, supported=True):
        self.calls = []
        self.supported = supported

    def set_leverage(self, symbol, leverage):
        self.calls.append((symbol, leverage))
        return True


class FakeNoLeverageGateway:
    def __init__(self):
        self.calls = []


class LeverageGatewayTests(TestCase):
    def setUp(self):
        user = User.objects.create_user(username='levgw', password='secret')
        account = ExchangeAccount.objects.create(
            user=user, name='Bybit', exchange_id='bybit',
            balance_usdt=Decimal('1000.00'), is_testnet=True,
        )
        self.spot = TradingPair.objects.create(
            exchange=account, symbol='BTC/USDT', base_asset='BTC', quote_asset='USDT',
        )
        self.swap = TradingPair.objects.create(
            exchange=account, symbol='BTC/USDT:USDT', base_asset='BTC', quote_asset='USDT',
        )

    def test_spot_never_sets_leverage(self):
        from apps.execution.leverage import LeverageService

        gateway = FakeGateway()
        result = LeverageService.apply_to_gateway(gateway, self.spot, leverage=2)
        self.assertFalse(result)
        self.assertEqual(gateway.calls, [])

    def test_futures_sets_leverage(self):
        from apps.execution.leverage import LeverageService

        gateway = FakeGateway()
        result = LeverageService.apply_to_gateway(gateway, self.swap, leverage=2)
        self.assertTrue(result)
        self.assertEqual(gateway.calls, [('BTC/USDT:USDT', 2)])

    def test_unsupported_gateway_returns_false(self):
        from apps.execution.leverage import LeverageService

        result = LeverageService.apply_to_gateway(
            FakeNoLeverageGateway(), self.swap, leverage=2,
        )
        self.assertFalse(result)
