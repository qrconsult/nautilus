from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.test.utils import tag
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

    def test_fetch_funding_history_attaches_interval_from_bybit_market_metadata(self):
        ts_ms = int(timezone.now().timestamp() * 1000)

        class FakeExchange:
            def __init__(self, market_info):
                self.markets = {'BTC/USDT:USDT': {'info': market_info}}
                self.calls = 0

            def fetch_funding_rate_history(self, symbol, since=None, limit=1000, params=None):
                self.calls += 1
                if self.calls > 1:
                    return []
                return [{'timestamp': ts_ms, 'fundingRate': 0.0001, 'info': {}}]

        collector = CryptoCollector('bybit', self.account)
        for info, expected in (({'fundingInterval': 480}, 8), ({'fundingInterval': '240'}, 4)):
            ex = FakeExchange(info)
            with patch.object(CryptoCollector, '_public_exchange_for', return_value=(ex, 'bybit')):
                rows = collector.fetch_funding_history('BTC/USDT:USDT')
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].get('interval_hours'), expected)

    def test_fetch_funding_history_leaves_interval_unset_when_metadata_missing_or_invalid(self):
        ts_ms = int(timezone.now().timestamp() * 1000)

        class FakeExchange:
            def __init__(self, market_info):
                self.markets = {'BTC/USDT:USDT': {'info': market_info}}
                self.calls = 0

            def fetch_funding_rate_history(self, symbol, since=None, limit=1000, params=None):
                self.calls += 1
                if self.calls > 1:
                    return []
                return [{'timestamp': ts_ms, 'fundingRate': 0.0001, 'info': {}}]

        collector = CryptoCollector('bybit', self.account)
        for bad_info in ({}, {'fundingInterval': 45}, {'fundingInterval': None}, {'fundingInterval': True}):
            ex = FakeExchange(bad_info)
            with patch.object(CryptoCollector, '_public_exchange_for', return_value=(ex, 'bybit')):
                rows = collector.fetch_funding_history('BTC/USDT:USDT')
            self.assertEqual(len(rows), 1)
            self.assertNotIn('interval_hours', rows[0])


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


class CandleBatchWriteTests(TestCase):
    """Свечи пишутся пачкой: новые вставляются, существующие обновляются."""

    def setUp(self):
        self.user = User.objects.create_user('candle_user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit', balance_usdt=Decimal('1000'),
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT',
            base_asset='BTC', quote_asset='USDT',
        )
        self.base_ms = 1_700_000_000_000

    def _row(self, hours_offset, close, volume=10.0):
        return [self.base_ms + hours_offset * 3_600_000,
                100.0, 105.0, 99.0, close, volume]

    def test_batch_write_creates_and_updates_in_one_pass(self):
        from datetime import datetime, timezone as dt_timezone

        from apps.market_data.models import Candle

        older = datetime.fromtimestamp(self.base_ms / 1000, tz=dt_timezone.utc)
        middle = datetime.fromtimestamp((self.base_ms + 3_600_000) / 1000, tz=dt_timezone.utc)
        Candle.objects.create(
            pair=self.pair, timeframe='1h', timestamp=older,
            open=Decimal('1'), high=Decimal('1'), low=Decimal('1'),
            close=Decimal('1'), volume=Decimal('1'),
        )
        Candle.objects.create(
            pair=self.pair, timeframe='1h', timestamp=middle,
            open=Decimal('100'), high=Decimal('105'), low=Decimal('99'),
            close=Decimal('100'), volume=Decimal('10'),
        )

        rows = [
            self._row(0, 101.0, 11.0),
            self._row(1, 102.0, 12.0),
            self._row(2, 103.0, 13.0),
        ]

        class FakeExchange:
            def fetch_ohlcv(self, symbol, timeframe='1h', limit=30):
                return rows

        collector = CryptoCollector('bybit', self.account)
        with patch.object(CryptoCollector, '_load_markets', return_value={}), \
             patch.object(CryptoCollector, '_public_exchange_for',
                          return_value=(FakeExchange(), 'bybit')):
            saved = collector.fetch_and_save_candles('BTC/USDT:USDT', '1h', limit=3,
                                                     account=self.account)

        self.assertEqual(saved, 3)
        rows = {c.timestamp: c for c in Candle.objects.filter(pair=self.pair, timeframe='1h')}
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[older].close, Decimal('101'))
        self.assertEqual(rows[middle].close, Decimal('102'))
        newest = datetime.fromtimestamp((self.base_ms + 7_200_000) / 1000, tz=dt_timezone.utc)
        self.assertEqual(rows[newest].close, Decimal('103'))

    def test_batch_write_reports_zero_when_nothing_changed(self):
        from datetime import datetime, timezone as dt_timezone

        from apps.market_data.models import Candle

        stamp = datetime.fromtimestamp(self.base_ms / 1000, tz=dt_timezone.utc)
        Candle.objects.create(
            pair=self.pair, timeframe='1h', timestamp=stamp,
            open=Decimal('100'), high=Decimal('105'), low=Decimal('99'),
            close=Decimal('101'), volume=Decimal('11'),
        )

        base_ms = self.base_ms

        class FakeExchange:
            def fetch_ohlcv(self, symbol, timeframe='1h', limit=30):
                return [[base_ms, 100.0, 105.0, 99.0, 101.0, 11.0]]

        collector = CryptoCollector('bybit', self.account)
        with patch.object(CryptoCollector, '_load_markets', return_value={}), \
             patch.object(CryptoCollector, '_public_exchange_for',
                          return_value=(FakeExchange(), 'bybit')):
            saved = collector.fetch_and_save_candles('BTC/USDT:USDT', '1h', limit=1,
                                                     account=self.account)

        self.assertEqual(saved, 0)


class GhostPairCandleTests(TestCase):
    """Символ, которого нет в каталоге биржи, не должен дёргать запрос свечей."""

    def setUp(self):
        self.user = User.objects.create_user('ghost_user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Binance', exchange_id='binance', balance_usdt=Decimal('1000'),
        )

    @tag('network')
    def test_symbol_absent_from_catalog_is_skipped(self):
        from apps.market_data.models import Candle

        calls = []

        class FakeExchange:
            markets = {}

            def load_markets(self):
                return {}

            def fetch_ohlcv(self, symbol, timeframe='1h', limit=30):
                calls.append(symbol)
                return []

        collector = CryptoCollector('binance', self.account)
        with patch.object(CryptoCollector, '_public_exchange_for',
                          return_value=(FakeExchange(), 'binance')):
            saved = collector.fetch_and_save_candles('CSPR/USDT:USDT', '1h', limit=10,
                                                     account=self.account)

        self.assertEqual(saved, 0)
        self.assertEqual(calls, [])
        self.assertEqual(Candle.objects.count(), 0)

    @tag('network')
    def test_unreachable_catalog_does_not_block_collection(self):
        from apps.market_data.models import Candle

        class FakeExchange:
            @property
            def markets(self):
                raise RuntimeError('catalog unavailable')

            def fetch_ohlcv(self, symbol, timeframe='1h', limit=30):
                return [[1_700_000_000_000, 1.0, 2.0, 0.5, 1.5, 100.0]]

        collector = CryptoCollector('binance', self.account)
        with patch.object(CryptoCollector, '_public_exchange_for',
                          return_value=(FakeExchange(), 'binance')):
            saved = collector.fetch_and_save_candles('BTC/USDT:USDT', '1h', limit=1,
                                                     account=self.account)

        self.assertEqual(saved, 1)
        self.assertEqual(Candle.objects.count(), 1)



