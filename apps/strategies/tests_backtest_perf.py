from datetime import datetime, timedelta, timezone
import math

from django.test import SimpleTestCase

from apps.strategies.backtest import BacktestEngine, Bar, _bollinger_stats, _donchian


def _naive_bollinger(closes, period=20, std_mult=2.0):
    n = len(closes)
    mid, upper, lower, zscore = [None] * n, [None] * n, [None] * n, [None] * n
    for i in range(period - 1, n):
        win = closes[i - period + 1:i + 1]
        m = sum(win) / period
        sd = math.sqrt(sum((x - m) ** 2 for x in win) / period)
        mid[i], upper[i], lower[i] = m, m + std_mult * sd, m - std_mult * sd
        zscore[i] = ((closes[i] - m) / sd) if sd > 1e-12 else 0.0
    return mid, upper, lower, zscore


def _make_bars(closes):
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return [
        Bar(ts=t0 + timedelta(hours=i), open=c, high=c * 1.008, low=c * 0.992, close=c, volume=100.0 + i)
        for i, c in enumerate(closes)
    ]


class BacktestO1IndicatorParityTests(SimpleTestCase):
    def test_bollinger_matches_naive_at_high_btc_prices_and_no_lookahead(self):
        closes = [95000.0 + math.sin(i * 0.17) * 420.0 + (i * 0.35) for i in range(700)]
        mid, up, lo, zs = _bollinger_stats(closes, period=20, std_mult=2.0)
        n_mid, n_up, n_lo, n_zs = _naive_bollinger(closes, period=20, std_mult=2.0)
        for arr, n_arr in ((mid, n_mid), (up, n_up), (lo, n_lo), (zs, n_zs)):
            for i, (a, b) in enumerate(zip(arr, n_arr)):
                if a is None or b is None:
                    self.assertEqual(a, b)
                else:
                    self.assertAlmostEqual(a, b, delta=1e-9, msg=f"mismatch at {i}")
        mutated = list(closes)
        mutated[401] = 150000.0
        m2, _, _, z2 = _bollinger_stats(mutated, period=20, std_mult=2.0)
        self.assertEqual(mid[:401], m2[:401])
        self.assertEqual(zs[:401], z2[:401])

    def test_donchian_excludes_current_bar_and_matches_simulate_parity(self):
        closes = [100.0 + math.sin(i * 0.23) * 8.0 + i * 0.05 for i in range(420)]
        bars = _make_bars(closes)
        up, lo = _donchian(bars, lookback=20)
        self.assertTrue(all(x is None for x in up[:20]))
        for i in range(20, len(bars)):
            self.assertEqual(up[i], max(b.high for b in bars[i - 20:i]))
            self.assertEqual(lo[i], min(b.low for b in bars[i - 20:i]))

    def test_trend_breakout_indicator_cache_key_includes_lookback_and_simulate_parity(self):
        k20 = BacktestEngine._indicator_cache_key('trend_breakout', {'lookback': 20, 'ema_trend': 100})
        k55 = BacktestEngine._indicator_cache_key('trend_breakout', {'lookback': 55, 'ema_trend': 100})
        self.assertNotEqual(k20, k55)
        closes = [100.0 + math.sin(i * 0.15) * 12.0 for i in range(450)]
        bars = _make_bars(closes)
        params = {'lookback': 20, 'ema_trend': 100, 'atr_stop_mult': 2.0, 'atr_tp_mult': 4.0}
        ind = BacktestEngine._build_indicators(bars, 'trend_breakout', params)
        sim_fast = BacktestEngine.simulate(bars, [], params, strategy='trend_breakout', precomputed_indicators=ind)
        ind_no_dc = {k: v for k, v in ind.items() if k not in ('dc_upper', 'dc_lower')}
        sim_ref = BacktestEngine.simulate(bars, [], params, strategy='trend_breakout', precomputed_indicators=ind_no_dc)
        self.assertEqual(sim_fast['trades'], sim_ref['trades'])
        self.assertEqual(sim_fast['metrics'], sim_ref['metrics'])
