from unittest.mock import patch

from django.test import SimpleTestCase

from apps.strategies.arbitrage import CrossExchangeArbitrageScanner


class ArbitrageScannerTests(SimpleTestCase):
    def test_scan_computes_price_and_funding_spreads(self):
        mock_snaps = {
            'bybit': {
                'exchange': 'bybit',
                'error': None,
                'quotes': {
                    'BTC/USDT:USDT': {'bid': 90000.0, 'ask': 90010.0, 'last': 90005.0, 'funding_rate': 0.0001},
                },
            },
            'binance': {
                'exchange': 'binance',
                'error': None,
                'quotes': {
                    'BTC/USDT:USDT': {'bid': 90280.0, 'ask': 90290.0, 'last': 90285.0, 'funding_rate': 0.0006},
                },
            },
        }

        with patch(
            'apps.strategies.arbitrage._fetch_exchange_snapshot',
            side_effect=lambda ex, syms: mock_snaps[ex],
        ):
            res = CrossExchangeArbitrageScanner.scan(
                exchanges=['bybit', 'binance'],
                symbols=['BTC/USDT:USDT'],
                notional_usd=1000.0,
                fee_round_trip_pct=0.10,
            )

        self.assertEqual(len(res['price_opportunities']), 1)
        p = res['price_opportunities'][0]
        self.assertEqual(p['buy_exchange'], 'bybit')
        self.assertEqual(p['sell_exchange'], 'binance')
        self.assertGreater(p['gross_spread_pct'], 0.25)
        self.assertTrue(p['actionable'])
        self.assertGreater(p['est_profit_usd'], 1.5)

        self.assertEqual(len(res['funding_opportunities']), 1)
        f = res['funding_opportunities'][0]
        self.assertEqual(f['long_exchange'], 'bybit')
        self.assertEqual(f['short_exchange'], 'binance')
        self.assertAlmostEqual(f['funding_diff_pct'], 0.05, places=4)
        self.assertTrue(f['actionable'])

    def test_scan_isolates_failing_exchange(self):
        def _fake(ex, syms):
            if ex == 'broken':
                return {'exchange': 'broken', 'quotes': {}, 'error': 'timeout'}
            if ex == 'binance':
                return {
                    'exchange': ex,
                    'error': None,
                    'quotes': {'ETH/USDT:USDT': {'bid': 3005.0, 'ask': 3006.0, 'last': 3005.5, 'funding_rate': 0.0}},
                }
            return {
                'exchange': ex,
                'error': None,
                'quotes': {'ETH/USDT:USDT': {'bid': 3000.0, 'ask': 3001.0, 'last': 3000.5, 'funding_rate': 0.0}},
            }

        with patch('apps.strategies.arbitrage._fetch_exchange_snapshot', side_effect=_fake):
            res = CrossExchangeArbitrageScanner.scan(
                exchanges=['bybit', 'binance', 'broken'],
                symbols=['ETH/USDT:USDT'],
            )
        self.assertIn('broken', res['exchange_errors'])
        self.assertEqual(len(res['price_opportunities']), 1)
