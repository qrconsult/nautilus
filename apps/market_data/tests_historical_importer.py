from datetime import date, datetime, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import TestCase

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.historical_importer import HistoricalDataImporter
from apps.market_data.models import Candle


class DeepDailyImporterTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='deep-hist-user', password='x')
        self.account = ExchangeAccount.objects.create(
            user=self.user,
            name='Research BINANCE_VISION',
            exchange_id='binance',
            balance_usdt=Decimal('0'),
            is_testnet=False,
            is_active=True,
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT',
            exchange=self.account,
            base_asset='BTC',
            quote_asset='USDT',
            is_active=True,
        )

    def test_import_deep_daily_merges_yahoo_and_coinmetrics_without_overwriting_existing(self):
        # Existing 2022-01-01 Binance Futures candle must remain untouched
        existing_dt = datetime(2022, 1, 1, 0, 0, tzinfo=dt_timezone.utc)
        Candle.objects.create(
            pair=self.pair,
            timeframe='1d',
            timestamp=existing_dt,
            open=Decimal('46200'),
            high=Decimal('47900'),
            low=Decimal('46100'),
            close=Decimal('47700'),
            volume=Decimal('12345'),
        )

        # Yahoo returns 2014-09-17 and overlaps 2022-01-01 (which should be skipped)
        ts_2014 = int(datetime(2014, 9, 17, 0, 0, tzinfo=dt_timezone.utc).timestamp())
        ts_2022 = int(datetime(2022, 1, 1, 0, 0, tzinfo=dt_timezone.utc).timestamp())
        yahoo_payload = {
            'chart': {
                'result': [{
                    'timestamp': [ts_2014, ts_2022],
                    'indicators': {
                        'quote': [{
                            'open': [465.8, 99999.0],
                            'high': [468.1, 99999.0],
                            'low': [452.4, 99999.0],
                            'close': [457.3, 99999.0],
                            'volume': [21056800, 1.0],
                        }]
                    },
                }]
            }
        }

        # CoinMetrics has 2009 (below start_date=2012-01-01, filtered out),
        # 2012-01-02 (empty/valid backfill), 2014-09-17 (Yahoo OHLCV must win), and 2022-01-01 (skipped)
        cm_csv = (
            "time,PriceUSD\n"
            "2009-01-03,\n"
            "2010-08-15,0.07\n"
            "2012-01-02,5.20\n"
            "2014-09-17,450.00\n"
            "2022-01-01,47000.00\n"
        )

        def fake_get(url, **kwargs):
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            if 'finance.yahoo.com' in url:
                resp.status_code = 200
                resp.json.return_value = yahoo_payload
            elif 'coinmetrics' in url:
                resp.status_code = 200
                resp.text = cm_csv
            else:
                resp.status_code = 404
            return resp

        importer = HistoricalDataImporter()
        with patch.object(importer.session, 'get', side_effect=fake_get):
            res = importer.import_deep_daily_history(
                account=self.account,
                base_asset='BTC',
                start_date=date(2012, 1, 1),
                end_date=date(2022, 1, 2),
            )

        self.assertEqual(res['inserted'], 2)
        self.assertEqual(res['skipped_existing'], 1)

        # CoinMetrics backfilled 2012-01-02
        c_2012 = Candle.objects.get(pair=self.pair, timeframe='1d', timestamp=datetime(2012, 1, 2, 0, 0, tzinfo=dt_timezone.utc))
        self.assertEqual(c_2012.close, Decimal('5.20'))

        # Yahoo OHLCV preferred over CoinMetrics on 2014-09-17
        c_2014 = Candle.objects.get(pair=self.pair, timeframe='1d', timestamp=datetime(2014, 9, 17, 0, 0, tzinfo=dt_timezone.utc))
        self.assertEqual(c_2014.open, Decimal('465.8'))
        self.assertEqual(c_2014.close, Decimal('457.3'))

        # Binance Futures 2022-01-01 was NOT overwritten
        c_2022 = Candle.objects.get(pair=self.pair, timeframe='1d', timestamp=existing_dt)
        self.assertEqual(c_2022.close, Decimal('47700'))
        self.assertEqual(c_2022.volume, Decimal('12345'))
