from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import UserTradingProfile
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.indicators import ALLOWED_INDICATORS, compute_chart_payload, indicator_snapshot
from apps.market_data.models import Candle, DerivativesMetric, FundingHistory
from apps.market_data.quality import DataQualityChecker
from apps.strategies.backtest import Bar, _supertrend, _wavetrend


class FundingQualityTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='quality_user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit', balance_usdt=Decimal('1000'),
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT', base_asset='BTC',
            quote_asset='USDT', is_active=True,
        )
        self.now = timezone.now().replace(minute=0, second=0, microsecond=0)
        objs = []
        for i in range(100):
            ts = self.now - timedelta(hours=100 - i)
            objs.append(Candle(
                pair=self.pair, timeframe='1h', timestamp=ts,
                open=100, high=102, low=99, close=101, volume=1000,
            ))
        Candle.objects.bulk_create(objs)

    def test_no_funding_is_warning_not_error(self):
        result = DataQualityChecker.check_pair(self.pair, '1h', 100)
        sev = {i['code']: i['severity'] for i in result['issues']}
        self.assertEqual(sev.get('NO_FUNDING'), 'WARN')
        self.assertTrue(result['ok'])

    def test_stale_funding_is_error(self):
        FundingHistory.objects.create(
            pair=self.pair, timestamp=timezone.now() - timedelta(hours=100),
            rate=Decimal('0.0001'), interval_hours=8,
        )
        result = DataQualityChecker.check_pair(self.pair, '1h', 100)
        sev = {i['code']: i['severity'] for i in result['issues']}
        self.assertEqual(sev.get('STALE_FUNDING'), 'ERROR')
        self.assertFalse(result['ok'])


class IndicatorsServiceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='ind_trader', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user,
            name='Bybit Keyless',
            exchange_id='bybit',
            balance_usdt=Decimal('1000.0'),
            is_testnet=False,
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT',
            exchange=self.account,
            base_asset='BTC',
            quote_asset='USDT',
            is_active=True,
        )
        self.now = timezone.now().replace(minute=0, second=0, microsecond=0)

    def _seed_candles(self, count: int, timeframe: str = '4h', step_hours: int = 4):
        start = self.now - timedelta(hours=step_hours * (count + 2))
        objs = []
        price = 50000.0
        for i in range(count):
            ts = start + timedelta(hours=step_hours * i)
            drift = 120.0 if (i % 7) < 4 else -85.0
            o = price
            c = max(1000.0, price + drift)
            h = max(o, c) + 90.0
            l = min(o, c) - 80.0
            v = 100.0 + (i % 10) * 15.0
            objs.append(
                Candle(
                    pair=self.pair,
                    timeframe=timeframe,
                    timestamp=ts,
                    open=Decimal(f"{o:.2f}"),
                    high=Decimal(f"{h:.2f}"),
                    low=Decimal(f"{l:.2f}"),
                    close=Decimal(f"{c:.2f}"),
                    volume=Decimal(f"{v:.2f}"),
                )
            )
            price = c
        Candle.objects.bulk_create(objs)
        return objs

    def test_all_nine_indicators_and_strictly_ascending_timestamps(self):
        self._seed_candles(250, timeframe='4h', step_hours=4)
        payload = compute_chart_payload(
            self.pair,
            timeframe='4h',
            indicator_keys=ALLOWED_INDICATORS,
            limit=350,
            fetch_if_missing=False,
            now=self.now,
        )

        self.assertEqual(payload['symbol'], 'BTC/USDT:USDT')
        self.assertEqual(payload['timeframe'], '4h')
        self.assertEqual(len(payload['candles']), 250)

        times = [c['time'] for c in payload['candles']]
        self.assertEqual(times, sorted(set(times)))
        self.assertEqual(payload['last_bar_ts'], times[-1])

        expected_overlays = {
            'ema20', 'ema50', 'ema200',
            'st_1', 'st_2', 'st_3',
            'bb_upper', 'bb_mid', 'bb_lower',
            'dc_upper', 'dc_lower',
            'alts_upper', 'alts_lower', 'alts_vwma',
            'st_long1', 'st_short1', 'st_long2', 'st_short2', 'st_sma12',
            't01_u1', 't01_l1', 't01_u2', 't01_l2', 't01_vwma',
        }
        self.assertEqual(set(payload['overlays'].keys()), expected_overlays)
        self.assertEqual(set(payload['subpanes'].keys()), {'rsi14', 'wt1', 'wt2', 'volume'})

        for key, pts in payload['overlays'].items():
            self.assertGreater(len(pts), 0, f"overlay {key} should be non-empty")
            pt_times = [p['time'] for p in pts]
            self.assertEqual(pt_times, sorted(set(pt_times)))
        for st_key in ('st_1', 'st_2', 'st_3'):
            self.assertIn(payload['overlays'][st_key][-1]['color'], ('#26a69a', '#ef5350'))
        self.assertEqual(len(payload['subpanes']['volume']), 250)

    def test_excludes_forming_candle_and_returns_live_mark_price(self):
        self._seed_candles(230, timeframe='4h', step_hours=4)
        forming_ts = self.now - timedelta(minutes=15)
        Candle.objects.create(
            pair=self.pair,
            timeframe='4h',
            timestamp=forming_ts,
            open=Decimal('99000.00'),
            high=Decimal('99999.00'),
            low=Decimal('98000.00'),
            close=Decimal('99500.00'),
            volume=Decimal('500.00'),
        )
        DerivativesMetric.objects.create(
            pair=self.pair,
            timestamp=self.now,
            mark_price=Decimal('99432.50'),
            funding_rate=Decimal('0.0001'),
            open_interest=Decimal('100.00'),
            open_interest_usd=Decimal('10000000'),
        )

        payload = compute_chart_payload(
            self.pair,
            timeframe='4h',
            indicator_keys=('ema200', 'triple_supertrend'),
            fetch_if_missing=False,
            now=self.now,
        )

        self.assertEqual(len(payload['candles']), 230)
        self.assertNotIn(int(forming_ts.timestamp()), [c['time'] for c in payload['candles']])
        self.assertAlmostEqual(payload['mark_price'], 99432.50, places=2)

    def test_triple_supertrend_and_wavetrend_match_backtest_math(self):
        self._seed_candles(230, timeframe='4h', step_hours=4)
        payload = compute_chart_payload(
            self.pair,
            timeframe='4h',
            indicator_keys=('triple_supertrend', 'wavetrend'),
            fetch_if_missing=False,
            now=self.now,
        )
        bars = [
            Bar(c['time'], c['open'], c['high'], c['low'], c['close'], c['volume'])
            for c in payload['candles']
        ]
        b1, _ = _supertrend(bars, 10, 1.0)
        b2, _ = _supertrend(bars, 11, 2.0)
        b3, _ = _supertrend(bars, 12, 3.0)
        wt1, wt2 = _wavetrend(bars, n1=10, n2=21)

        self.assertAlmostEqual(payload['overlays']['st_1'][-1]['value'], round(b1[-1], 6), places=6)
        self.assertAlmostEqual(payload['overlays']['st_2'][-1]['value'], round(b2[-1], 6), places=6)
        self.assertAlmostEqual(payload['overlays']['st_3'][-1]['value'], round(b3[-1], 6), places=6)
        self.assertAlmostEqual(payload['subpanes']['wt1'][-1]['value'], round(wt1[-1], 6), places=6)
        self.assertAlmostEqual(payload['subpanes']['wt2'][-1]['value'], round(wt2[-1], 6), places=6)

    def test_insufficient_candles_returns_gracefully(self):
        self._seed_candles(15, timeframe='4h', step_hours=4)
        payload = compute_chart_payload(
            self.pair,
            timeframe='4h',
            indicator_keys=('ema200', 'triple_supertrend', 'bollinger', 'rsi14', 'wavetrend', 'volume'),
            fetch_if_missing=False,
            now=self.now,
        )
        self.assertEqual(len(payload['candles']), 15)
        self.assertEqual(payload['overlays']['ema200'], [])
        self.assertEqual(payload['overlays']['bb_mid'], [])
        self.assertEqual(payload['subpanes']['wt1'], [])
        self.assertEqual(len(payload['subpanes']['volume']), 15)

    def test_invalid_timeframe_and_unknown_indicators(self):
        with self.assertRaises(ValueError):
            compute_chart_payload(self.pair, timeframe='3m', fetch_if_missing=False, now=self.now)

        self._seed_candles(30, timeframe='1h', step_hours=1)
        payload = compute_chart_payload(
            self.pair,
            timeframe='1h',
            indicator_keys=('ema20', 'nonexistent_ind', '__proto__'),
            fetch_if_missing=False,
            now=self.now,
        )
        self.assertEqual(set(payload['overlays'].keys()), {'ema20'})
        self.assertEqual(payload['subpanes'], {})

    def test_user_profile_terminal_preferences_defaults_and_sanitization(self):
        profile = UserTradingProfile.objects.create(user=self.user)
        prefs = profile.get_terminal_preferences()
        self.assertEqual(prefs['timeframe'], '4h')
        self.assertEqual(prefs['trade_mode'], 'MANUAL')
        self.assertEqual(prefs['indicators'], ['ema200', 'triple_supertrend', 'volume'])

        profile.terminal_preferences = {
            'timeframe': '99m',
            'trade_mode': 'PAPER',
            'chart_engine': 'tradingview',
            'indicators': ['ema20', 'bogus', 'ema20', 'rsi14'],
        }
        profile.save()
        clean = profile.get_terminal_preferences()
        self.assertEqual(clean['timeframe'], '4h')
        self.assertEqual(clean['trade_mode'], 'PAPER')
        self.assertEqual(clean['chart_engine'], 'tradingview')
        self.assertEqual(clean['indicators'], ['ema20', 'rsi14'])


class IndicatorSnapshotTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='snapshot_user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user,
            name='Bybit Snapshot',
            exchange_id='bybit',
            balance_usdt=Decimal('1000.0'),
            is_testnet=False,
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT',
            exchange=self.account,
            base_asset='BTC',
            quote_asset='USDT',
            is_active=True,
        )
        # Пара без истории: снимок по ней обязан вернуть пустой ряд.
        self.bare_pair = TradingPair.objects.create(
            symbol='NEW/USDT:USDT',
            exchange=self.account,
            base_asset='NEW',
            quote_asset='USDT',
            is_active=True,
        )
        self.last_ts = timezone.now() - timedelta(hours=3)
        # Отсечка now - 1h приходится ровно на последнюю свечу.
        self.now = self.last_ts + timedelta(hours=1)
        anchor = self.last_ts - timedelta(hours=259)
        objs = []
        for i in range(260):
            ts = anchor + timedelta(hours=i)
            objs.append(Candle(
                pair=self.pair,
                timeframe='1h',
                timestamp=ts,
                open=150,
                high=150 * 1.01,
                low=150 * 0.99,
                close=150,
                volume=1,
            ))
        Candle.objects.bulk_create(objs)

    def _add_candle(self, close, timestamp):
        return Candle.objects.create(
            pair=self.pair,
            timeframe='1h',
            timestamp=timestamp,
            open=close,
            high=close * 1.01,
            low=close * 0.99,
            close=close,
            volume=1,
        )

    def test_snapshot_ignores_candles_after_cutoff(self):
        before = indicator_snapshot(self.pair, '1h', now=self.now)
        self._add_candle(close=9999, timestamp=self.now)
        after = indicator_snapshot(self.pair, '1h', now=self.now)
        self.assertEqual(before, after)
        self.assertEqual(after['close'], 150.0)
        self.assertIsNotNone(after['ema200'])
        self.assertEqual(after['bars'], 260)

    def test_candle_exactly_at_cutoff_is_included(self):
        # Свеча ровно на closed_candle_cutoff уже закрыта и входит в выборку.
        later = self.last_ts + timedelta(hours=2)
        self._add_candle(close=777, timestamp=self.last_ts + timedelta(hours=1))
        snap = indicator_snapshot(self.pair, '1h', now=later)
        self.assertEqual(snap['bars'], 261)
        self.assertEqual(snap['close'], 777.0)

    def test_snapshot_without_enough_candles_returns_empty(self):
        snap = indicator_snapshot(self.bare_pair, '1h')
        self.assertEqual(snap, {
            'close': None, 'ema200': None, 'ema50': None, 'rsi14': None,
            'supertrend': [None, None, None], 'atr_pct': None,
            'bars': 0, 'last_candle_at': None,
        })

    def test_short_history_leaves_long_periods_empty(self):
        short_pair = TradingPair.objects.create(
            symbol='SHORT/USDT:USDT',
            exchange=self.account,
            base_asset='SHORT',
            quote_asset='USDT',
            is_active=True,
        )
        anchor = self.last_ts - timedelta(hours=99)
        objs = []
        for i in range(100):
            objs.append(Candle(
                pair=short_pair,
                timeframe='1h',
                timestamp=anchor + timedelta(hours=i),
                open=100,
                high=101,
                low=99,
                close=100,
                volume=1,
            ))
        Candle.objects.bulk_create(objs)
        snap = indicator_snapshot(short_pair, '1h', now=self.now)
        self.assertIsNotNone(snap['ema50'])
        self.assertIsNone(snap['ema200'])
        self.assertEqual(snap['bars'], 100)
