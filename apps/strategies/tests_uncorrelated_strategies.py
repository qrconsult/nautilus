import math
from datetime import datetime, timedelta, timezone as dt_timezone

from django.test import TestCase

from apps.strategies.backtest import (
    BacktestEngine,
    Bar,
    FundingPoint,
    _adx,
    _bollinger_stats,
)
from apps.strategies.cross_sectional import AssetSeries, CrossSectionalMomentumEngine


class UncorrelatedStrategiesTests(TestCase):
    def test_adx_and_bollinger_zscore(self):
        t0 = datetime(2024, 1, 1, tzinfo=dt_timezone.utc)
        # Strong linear uptrend -> ADX should be high (> 40)
        trend_bars = [
            Bar(t0 + timedelta(hours=4 * i), 100 + i * 2.0, 102 + i * 2.0, 99 + i * 2.0, 101 + i * 2.0, 100.0)
            for i in range(60)
        ]
        adx_trend = _adx(trend_bars, 14)
        self.assertIsNotNone(adx_trend[-1])
        self.assertGreater(adx_trend[-1], 40.0)

        # Flat oscillating market -> ADX low, Z-score responds to deviation
        flat_bars = [
            Bar(
                t0 + timedelta(hours=4 * i),
                100.0 + math.sin(i * 0.7) * 1.5,
                102.0 + math.sin(i * 0.7) * 1.5,
                98.0 + math.sin(i * 0.7) * 1.5,
                100.0 + math.sin(i * 0.7) * 1.5,
                100.0,
            )
            for i in range(60)
        ]
        adx_flat = _adx(flat_bars, 14)
        self.assertIsNotNone(adx_flat[-1])
        self.assertLess(adx_flat[-1], 30.0)

        closes = [100.0] * 19 + [110.0]
        mid, upper, lower, z = _bollinger_stats(closes, 20, 2.0)
        self.assertGreater(z[-1], 3.0)
        self.assertGreater(upper[-1], mid[-1])
        self.assertLess(lower[-1], mid[-1])

    def test_mean_reversion_trades_choppy_market(self):
        t0 = datetime(2024, 1, 1, tzinfo=dt_timezone.utc)
        bars = []
        # Sideways range with occasional sharp dips & rebounds
        for i in range(120):
            base = 100.0 + (math.sin(i * 0.6) * 1.2)
            if i in (50, 85):
                close = 93.0
                low = 92.5
                high = 98.0
            elif i in (51, 86):
                close = 99.5
                low = 93.0
                high = 100.5
            else:
                close = base
                low = base - 1.0
                high = base + 1.0
            bars.append(Bar(t0 + timedelta(hours=4 * i), base, high, low, close, 100.0))

        funding = [FundingPoint(t0, 0.0001, 8)]
        params = {
            'bb_period': 20, 'bb_std': 2.0, 'max_adx': 35.0,
            'z_entry': 1.8, 'rsi_low': 40.0, 'rsi_high': 60.0,
            'atr_stop_mult': 2.0, 'atr_tp_mult': 2.0,
            'max_hold_bars': 24,
        }
        sim = BacktestEngine.simulate(bars, funding, params, strategy='mean_reversion', timeframe='4h')
        self.assertGreater(len(sim['trades']), 0)

    def test_volatility_squeeze_triggers_on_breakout(self):
        t0 = datetime(2024, 1, 1, tzinfo=dt_timezone.utc)
        bars = []
        # Wide volatility first (raises ATR/KC), then tight compression (BB inside KC), then breakout up
        for i in range(80):
            if i < 25:
                o, h, l, c, v = 100.0, 106.0, 94.0, 100.0 + ((-1) ** i) * 3.0, 100.0
            elif i < 45:
                o, h, l, c, v = 100.0, 100.8, 99.2, 100.0 + ((-1) ** i) * 0.2, 80.0
            elif i == 45:
                o, h, l, c, v = 100.2, 105.0, 100.0, 104.5, 300.0
            else:
                price = 104.5 + (i - 45) * 0.8
                o, h, l, c, v = price, price + 1.0, price - 0.5, price + 0.6, 120.0
            bars.append(Bar(t0 + timedelta(hours=4 * i), o, h, l, c, v))

        funding = [FundingPoint(t0, 0.0001, 8)]
        params = {
            'bb_period': 20, 'bb_std': 2.0, 'kc_mult': 1.5,
            'min_squeeze_bars': 3, 'vol_mult': 1.2,
            'atr_stop_mult': 2.0, 'atr_tp_mult': 4.5, 'step_r': 1.0,
        }
        sim = BacktestEngine.simulate(bars, funding, params, strategy='volatility_squeeze', timeframe='4h')
        self.assertGreater(len(sim['trades']), 0)
        self.assertEqual(sim['trades'][0]['side'], 'LONG')

    def test_cross_sectional_momentum_profits_from_dispersion(self):
        t0 = datetime(2024, 1, 1, tzinfo=dt_timezone.utc)
        ts = [t0 + timedelta(days=i) for i in range(90)]
        # 3 strong uptrending winners, 3 downtrending losers
        slopes = {
            'WIN1/USDT:USDT': 0.015,
            'WIN2/USDT:USDT': 0.012,
            'WIN3/USDT:USDT': 0.010,
            'LOS1/USDT:USDT': -0.010,
            'LOS2/USDT:USDT': -0.012,
            'LOS3/USDT:USDT': -0.015,
        }
        universe = {}
        for sym, slope in slopes.items():
            prices = [100.0 * ((1.0 + slope) ** i) for i in range(90)]
            universe[sym] = AssetSeries(
                symbol=sym, ts=ts, opens=prices, closes=prices,
                funding_ts=[t0], funding_rates=[0.0001],
            )
        res = CrossSectionalMomentumEngine.simulate(
            universe, lookback_bars=14, rebalance_bars=7, top_k=2, gross_leverage=1.0,
        )
        m = res['metrics']
        self.assertGreater(m['periods'], 5)
        self.assertGreater(m['net_return_pct'], 20.0)
        self.assertGreater(m['sharpe'], 2.0)
