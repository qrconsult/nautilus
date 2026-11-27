import tempfile
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from pathlib import Path

from django.contrib.auth.models import User
from django.test import TestCase

from apps.decision.historical_stats import HistoricalStatsService
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.historical_importer import (
    COIN_PRESETS,
    HistoricalDataImporter,
    normalize_base_asset,
    parse_binance_funding_rows,
    parse_binance_klines_rows,
    parse_binance_metrics_rows,
)
from apps.market_data.models import Candle, DerivativesMetric, FundingHistory, OpenInterestHistory
from apps.strategies.backtest import BacktestEngine, Bar, FundingPoint, OIPoint
from apps.strategies.models import StrategyParams
from apps.strategies.services import FundingOISqueezeStrategy


class HistoricalImporterTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='hist_user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Research BINANCE_VISION', exchange_id='binance',
            is_testnet=False, is_active=True, balance_usdt=0,
        )

    def test_normalize_aliases_and_presets(self):
        self.assertEqual(normalize_base_asset('SOLANA'), 'SOL')
        self.assertEqual(normalize_base_asset('CASPER'), 'CSPR')
        self.assertEqual(normalize_base_asset('BTC/USDT:USDT'), 'BTC')
        self.assertEqual(normalize_base_asset('XRPUSDT'), 'XRP')
        for coin in ('BTC', 'ETH', 'XRP', 'XLM', 'XMR', 'LTC', 'HBAR', 'KAS', 'SOL', 'CSPR', 'ADA', 'ALGO', 'QNT', 'IOTA', 'XDC', 'VET'):
            self.assertIn(coin, COIN_PRESETS['all_core'])

    def test_binance_parsers_and_hourly_oi_downsample(self):
        kline_rows = [
            ['open_time', 'open', 'high', 'low', 'close', 'volume'],
            ['1704067200000', '42000', '42500', '41900', '42400', '150.5'],
            ['1704070800000', '42400', '42600', '42300', '42550', '98.2'],
        ]
        parsed_k = parse_binance_klines_rows(kline_rows)
        self.assertEqual(len(parsed_k), 2)
        self.assertEqual(parsed_k[0][4], Decimal('42400'))

        funding_rows = [
            ['calc_time', 'funding_interval_hours', 'last_funding_rate'],
            ['1704067200000', '8', '0.00045'],
        ]
        parsed_f = parse_binance_funding_rows(funding_rows)
        self.assertEqual(len(parsed_f), 1)
        self.assertEqual(parsed_f[0][1], Decimal('0.00045'))
        self.assertEqual(parsed_f[0][2], 8)

        # Two 5-minute OI rows in the same hour -> downsampled to the latest snapshot of that hour
        metrics_rows = [
            ['create_time', 'symbol', 'sum_open_interest', 'sum_open_interest_value'],
            ['2024-01-01 00:05:00', 'BTCUSDT', '100000', '4200000000'],
            ['2024-01-01 00:55:00', 'BTCUSDT', '105000', '4410000000'],
            ['2024-01-01 01:05:00', 'BTCUSDT', '106000', '4450000000'],
        ]
        parsed_oi = parse_binance_metrics_rows(metrics_rows)
        self.assertEqual(len(parsed_oi), 2)
        self.assertEqual(parsed_oi[0][2], Decimal('4410000000'))

    def test_import_local_csv_resamples_1m_to_1h(self):
        csv_text = (
            "timestamp,open,high,low,close,volume\n"
            "2024-01-01 00:00:00,100,102,99,101,10\n"
            "2024-01-01 00:30:00,101,105,100,104,15\n"
            "2024-01-01 01:00:00,104,106,103,105,20\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir) / 'btc_1m.csv'
            p.write_text(csv_text, encoding='utf-8')
            importer = HistoricalDataImporter()
            res = importer.import_local_csv(self.account, 'BTC', p, timeframe='1h')
            self.assertEqual(res['raw_rows'], 3)
            self.assertEqual(res['candles'], 2)

            # Re-importing is idempotent
            importer.import_local_csv(self.account, 'BTC', p, timeframe='1h')
            candles = list(Candle.objects.filter(pair__symbol='BTC/USDT:USDT', timeframe='1h').order_by('timestamp'))
            self.assertEqual(len(candles), 2)
            self.assertEqual(candles[0].open, Decimal('100'))
            self.assertEqual(candles[0].high, Decimal('105'))
            self.assertEqual(candles[0].low, Decimal('99'))
            self.assertEqual(candles[0].close, Decimal('104'))
            self.assertEqual(candles[0].volume, Decimal('25'))


class OpenInterestFilterTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='oi_user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='OI Test', exchange_id='bybit',
            is_testnet=True, is_active=True, balance_usdt=1000,
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account,
            base_asset='BTC', quote_asset='USDT', is_active=True,
        )

    def _seed_recent_candles(self, count=130):
        now_h = datetime.now(tz=dt_timezone.utc).replace(minute=0, second=0, microsecond=0)
        start = now_h - timedelta(hours=count)
        Candle.objects.bulk_create([
            Candle(
                pair=self.pair, timeframe='1h', timestamp=start + timedelta(hours=i),
                open=Decimal('50000'), high=Decimal('50200'), low=Decimal('49800'),
                close=Decimal('50100'), volume=Decimal('100'),
            )
            for i in range(count)
        ])

    def test_live_strategy_oi_filter_blocks_low_oi_and_passes_high_oi(self):
        self._seed_recent_candles()
        now = datetime.now(tz=dt_timezone.utc)
        StrategyParams.objects.create(
            pair=self.pair,
            high_funding_threshold=Decimal('0.0003'),
            low_funding_threshold=Decimal('-0.0002'),
            min_oi_change_24h_pct=Decimal('5.0'),
            is_active=True,
        )
        # 24h ago OI = 100M, now OI = 101M (+1% < 5% -> HOLD)
        OpenInterestHistory.objects.create(
            pair=self.pair, timestamp=now - timedelta(hours=24),
            open_interest=Decimal('2000'), open_interest_usd=Decimal('100000000'),
        )
        DerivativesMetric.objects.create(
            pair=self.pair, timestamp=now,
            funding_rate=Decimal('0.0005'), open_interest=Decimal('2020'),
            open_interest_usd=Decimal('101000000'), mark_price=Decimal('50100'),
        )

        strat = FundingOISqueezeStrategy.from_db('BTC/USDT:USDT', account=self.account)
        res_blocked = strat.analyze('BTC/USDT:USDT', account=self.account)
        self.assertEqual(res_blocked['action'], 'HOLD')
        self.assertAlmostEqual(res_blocked['metrics']['oi_change_24h_pct'], 1.0, places=1)

        # Now OI jumps to 108M (+8% >= 5% -> SHORT)
        DerivativesMetric.objects.create(
            pair=self.pair, timestamp=now + timedelta(minutes=1),
            funding_rate=Decimal('0.0005'), open_interest=Decimal('2160'),
            open_interest_usd=Decimal('108000000'), mark_price=Decimal('50100'),
        )
        res_pass = strat.analyze('BTC/USDT:USDT', account=self.account)
        self.assertEqual(res_pass['action'], 'SHORT')
        self.assertAlmostEqual(res_pass['metrics']['oi_change_24h_pct'], 8.0, places=1)

    def test_backtest_simulate_respects_min_oi_change(self):
        t0 = datetime(2024, 1, 1, 0, 0, tzinfo=dt_timezone.utc)
        bars = [
            Bar(t0 + timedelta(hours=i), 100.0, 101.0, 99.0, 100.0, 10.0)
            for i in range(60)
        ]
        funding = [FundingPoint(t0 + timedelta(hours=i * 8), 0.0006, 8) for i in range(8)]
        # Flat OI (0% change)
        oi_flat = [OIPoint(t0 + timedelta(hours=i), 1_000_000.0) for i in range(60)]
        # Expanding OI (+10% after hour 24)
        oi_grow = [
            OIPoint(t0 + timedelta(hours=i), 1_000_000.0 if i < 26 else 1_100_000.0)
            for i in range(60)
        ]

        params = {
            'high_threshold': 0.0003,
            'low_threshold': -0.0002,
            'sl_pct': 0.02,
            'tp_pct': 0.04,
            'min_oi_change_24h_pct': 5.0,
        }
        sim_flat = BacktestEngine.simulate(bars, funding, params, strategy='funding_squeeze', oi=oi_flat)
        sim_grow = BacktestEngine.simulate(bars, funding, params, strategy='funding_squeeze', oi=oi_grow)
        self.assertEqual(len(sim_flat['trades']), 0)
        self.assertGreater(len(sim_grow['trades']), 0)


class HistoricalStatsServiceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='stats_user', password='pw')
        self.research_acc = ExchangeAccount.objects.create(
            user=self.user, name='Research BINANCE_VISION', exchange_id='binance',
            is_testnet=False, is_active=True, balance_usdt=0,
        )
        self.live_acc = ExchangeAccount.objects.create(
            user=self.user, name='Live Bybit', exchange_id='bybit',
            is_testnet=True, is_active=True, balance_usdt=1000,
        )
        self.research_pair = TradingPair.objects.create(
            symbol='ETH/USDT:USDT', exchange=self.research_acc,
            base_asset='ETH', quote_asset='USDT', is_active=True,
        )
        self.live_pair = TradingPair.objects.create(
            symbol='ETH/USDT:USDT', exchange=self.live_acc,
            base_asset='ETH', quote_asset='USDT', is_active=True,
        )

    def test_computes_base_rates_from_deepest_pair(self):
        t0 = datetime(2024, 1, 1, 0, 0, tzinfo=dt_timezone.utc)
        # 300 hourly bars with gentle downtrend so SHORT on high funding wins consistently
        candles = []
        funding = []
        price = 3000.0
        for i in range(300):
            ts = t0 + timedelta(hours=i)
            next_price = price * 0.999
            candles.append(Candle(
                pair=self.research_pair, timeframe='1h', timestamp=ts,
                open=Decimal(f"{price:.2f}"), high=Decimal(f"{price * 1.002:.2f}"),
                low=Decimal(f"{next_price * 0.998:.2f}"), close=Decimal(f"{next_price:.2f}"),
                volume=Decimal('500'),
            ))
            if i % 8 == 0:
                funding.append(FundingHistory(
                    pair=self.research_pair, timestamp=ts,
                    rate=Decimal('0.0005'), interval_hours=8, source='binance_vision',
                ))
            price = next_price
        Candle.objects.bulk_create(candles)
        FundingHistory.objects.bulk_create(funding)

        # Pass live_pair (which has 0 candles) — service should automatically use research_pair!
        stats = HistoricalStatsService.compute_setup_base_rates(
            self.live_pair, action='SHORT', funding_rate_pct=0.05, timeframe='1h', horizon_hours=24,
        )
        self.assertTrue(stats['available'])
        self.assertGreaterEqual(stats['sample_size'], 5)
        self.assertGreater(stats['win_rate_pct'], 80.0)
        self.assertIn('Историческая статистика', stats['summary_line'])
