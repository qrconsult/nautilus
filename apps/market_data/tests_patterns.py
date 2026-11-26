import math

from django.test import TestCase

from apps.market_data.patterns import (
    compute_forecast_cone,
    detect_candlestick_patterns,
    detect_chart_patterns,
)


def _bar(t, o, h, l, c):
    return {'time': t, 'open': o, 'high': h, 'low': l, 'close': c}


class PatternsAndConeTests(TestCase):
    def test_detects_bullish_engulfing_and_hammer(self):
        candles = [
            _bar(1000, 100, 102, 99, 101),
            _bar(2000, 101, 102, 97, 98),      # bearish
            _bar(3000, 97.5, 104, 97, 103.5),  # bullish engulfing
            _bar(4000, 103, 103.5, 95, 102.5), # hammer pin-bar
        ]
        found = detect_candlestick_patterns(candles)
        names = [p['name'] for p in found]
        self.assertIn('bullish_engulfing', names)
        self.assertIn('hammer', names)

    def test_detects_symmetrical_triangle_from_converging_swings(self):
        # Construct deterministic converging oscillations (H1=120, L1=80, H2=112, L2=88, H3=106, L3=94)
        anchors = [100, 120, 80, 112, 88, 106, 94, 101]
        candles = []
        t = 1_700_000_000
        for idx in range(len(anchors) - 1):
            a, b = anchors[idx], anchors[idx + 1]
            steps = 8
            for s in range(steps):
                p = a + (b - a) * (s / steps)
                candles.append(_bar(t, p, p + 0.8, p - 0.8, p))
                t += 14400
        patterns = detect_chart_patterns(candles)
        self.assertTrue(len(patterns) >= 1)
        self.assertTrue(any('triangle' in p['name'] for p in patterns))
        first = patterns[0]
        self.assertIsNotNone(first['target_price'])
        self.assertIsNotNone(first['invalidation_price'])
        self.assertTrue(len(first['lines']) >= 1)

    def test_forecast_cone_computes_ordered_percentiles_without_lookahead(self):
        candles = []
        t = 1_700_000_000
        for i in range(260):
            price = 50000.0 + 3000.0 * math.sin(i / 6.0) + i * 15.0
            candles.append(_bar(t, price, price + 200, price - 200, price))
            t += 14400
        cone = compute_forecast_cone(None, candles, timeframe='4h')
        self.assertTrue(cone['available'])
        self.assertGreaterEqual(cone['sample_size'], 5)
        self.assertEqual(len(cone['points']), 4)  # 0h, 24h, 48h, 72h
        p48 = next(p for p in cone['points'] if p['horizon_h'] == 48)
        self.assertLessEqual(p48['p10'], p48['p25'])
        self.assertLessEqual(p48['p25'], p48['p50'])
        self.assertLessEqual(p48['p50'], p48['p75'])
        self.assertLessEqual(p48['p75'], p48['p90'])
