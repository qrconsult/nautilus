from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import FundingHistory
from apps.market_data.services import CryptoCollector


class FundingBackfillTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('funding_user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit', balance_usdt=Decimal('1000'),
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT', base_asset='BTC', quote_asset='USDT',
        )

    def test_backfill_funding_creates_history_rows(self):
        now = timezone.now()
        rows = [
            {
                'timestamp': int((now - timezone.timedelta(hours=8 * i)).timestamp() * 1000),
                'fundingRate': 0.0001,
            }
            for i in range(60)
        ]
        collector = CryptoCollector('bybit', self.account)
        with patch.object(CryptoCollector, 'fetch_funding_history', return_value=rows):
            n = collector.backfill_funding_for_pair(self.pair, days=30)
        self.assertGreaterEqual(n, 60)
        self.assertTrue(FundingHistory.objects.filter(pair=self.pair).exists())
        self.assertEqual(FundingHistory.objects.filter(pair=self.pair).count(), n)


class SpotPairDerivativesTests(TestCase):
    """Спотовые пары не должны дёргать funding/OI: у спота их не существует."""

    def setUp(self):
        self.user = User.objects.create_user('spot_user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit', balance_usdt=Decimal('1000'),
        )
        self.spot_pair = TradingPair.objects.create(
            exchange=self.account, symbol='XLM/USDT', base_asset='XLM', quote_asset='USDT',
        )

    def test_is_derivative_distinguishes_swap_from_spot(self):
        collector = CryptoCollector('bybit', self.account)
        markets = {
            'BTC/USDT:USDT': {'swap': True, 'spot': False, 'active': True},
            'XLM/USDT': {'swap': False, 'spot': True, 'active': True},
        }
        with patch.object(CryptoCollector, '_load_markets', return_value=markets):
            self.assertTrue(collector.is_derivative('BTC/USDT:USDT'))
            self.assertFalse(collector.is_derivative('XLM/USDT'))

    def test_is_derivative_falls_back_to_symbol_suffix(self):
        collector = CryptoCollector('bybit', self.account)
        with patch.object(CryptoCollector, '_load_markets', return_value={}):
            self.assertTrue(collector.is_derivative('BTC/USDT:USDT'))
            self.assertFalse(collector.is_derivative('XLM/USDT'))

    def test_spot_pair_skips_funding_open_interest_and_backfill(self):
        calls = []

        class FakeExchange:
            def fetch_funding_rate(self, symbol):
                calls.append('funding_rate')
                raise AssertionError('funding rate не должен запрашиваться для спота')

            def fetch_open_interest(self, symbol):
                calls.append('open_interest')
                raise AssertionError('open interest не должен запрашиваться для спота')

            def fetch_ticker(self, symbol):
                calls.append('ticker')
                return {'last': 0.1234}

        markets = {'XLM/USDT': {'swap': False, 'spot': True, 'active': True}}
        collector = CryptoCollector('bybit', self.account)
        with patch.object(CryptoCollector, '_load_markets', return_value=markets), \
             patch.object(CryptoCollector, '_public_exchange_for',
                          return_value=(FakeExchange(), 'bybit')), \
             patch.object(CryptoCollector, 'fetch_funding_history') as history:
            metric = collector.fetch_and_save_derivatives('XLM/USDT', self.account)

        self.assertIsNotNone(metric)
        self.assertEqual(metric.mark_price, Decimal('0.1234'))
        self.assertEqual(metric.funding_rate, Decimal('0.0'))
        self.assertEqual(metric.open_interest, Decimal('0.0'))
        self.assertNotIn('funding_rate', calls)
        self.assertNotIn('open_interest', calls)
        history.assert_not_called()

    def test_derivative_pair_still_collects_funding_and_open_interest(self):
        calls = []

        class FakeExchange:
            def fetch_funding_rate(self, symbol):
                calls.append('funding_rate')
                return {'fundingRate': 0.0001, 'markPrice': 60000.0}

            def fetch_open_interest(self, symbol):
                calls.append('open_interest')
                return {'openInterestAmount': 10.0, 'openInterestValue': 600000.0}

        markets = {'BTC/USDT:USDT': {'swap': True, 'spot': False, 'active': True}}
        collector = CryptoCollector('bybit', self.account)
        with patch.object(CryptoCollector, '_load_markets', return_value=markets), \
             patch.object(CryptoCollector, '_public_exchange_for',
                          return_value=(FakeExchange(), 'bybit')), \
             patch.object(CryptoCollector, 'fetch_spot_price', return_value=None), \
             patch.object(CryptoCollector, 'backfill_funding_for_pair'):
            metric = collector.fetch_and_save_derivatives('BTC/USDT:USDT', self.account)

        self.assertIn('funding_rate', calls)
        self.assertIn('open_interest', calls)
        self.assertEqual(metric.funding_rate, Decimal('0.0001'))
        self.assertEqual(metric.open_interest_usd, Decimal('600000.0'))


class BackfillFundingCommandTests(TestCase):
    """Часовая задача backfill_funding не должна трогать спот и чужие символы."""

    def setUp(self):
        self.user = User.objects.create_user('cmd_user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit', balance_usdt=Decimal('1000'),
        )
        TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT', base_asset='BTC', quote_asset='USDT',
        )
        TradingPair.objects.create(
            exchange=self.account, symbol='XLM/USDT', base_asset='XLM', quote_asset='USDT',
        )

    def test_backfill_funding_skips_spot_and_missing_markets(self):
        from apps.market_data.management.commands.run_scheduler import backfill_funding

        requested = []

        class FakeCollector:
            def __init__(self, exchange_id, account):
                self.exchange_id = exchange_id

            def get_market(self, symbol):
                return None if symbol.startswith('GONE') else {'swap': True}

            def backfill_funding_for_pair(self, pair, days=30):
                requested.append(pair.symbol)
                return 1

        with patch('apps.market_data.services.CryptoCollector', FakeCollector):
            backfill_funding()

        self.assertEqual(requested, ['BTC/USDT:USDT'])


