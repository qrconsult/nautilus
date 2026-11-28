from datetime import timedelta
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.strategies.arbitrage import (
    CrossExchangeArbitrageScanner,
    _fetch_exchange_snapshot,
)
from apps.strategies.models import ArbScan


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

    def test_funding_apr_uses_actual_interval_and_marks_exchange_source(self):
        payload = {'BTC/USDT:USDT': {
            'bid': 1, 'ask': 1, 'last': 1, 'funding_rate': 0.0001, 'interval_hours': 4,
        }}
        result = CrossExchangeArbitrageScanner._funding_rows(
            {'binance': payload, 'okx': payload}, ['BTC/USDT:USDT'],
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['interval_hours'], 4)
        self.assertEqual(result[0]['interval_source'], 'exchange')

    def test_funding_apr_formula_scales_with_interval(self):
        long_side = {'BTC/USDT:USDT': {
            'bid': 1, 'ask': 1, 'last': 1, 'funding_rate': 0.0001, 'interval_hours': 4,
        }}
        short_side = {'BTC/USDT:USDT': {
            'bid': 1, 'ask': 1, 'last': 1, 'funding_rate': 0.0002, 'interval_hours': 4,
        }}
        result = CrossExchangeArbitrageScanner._funding_rows(
            {'binance': long_side, 'okx': short_side}, ['BTC/USDT:USDT'], fee_pct=0.0,
        )
        # diff 0.01% per 4h -> 0.01 * (24/4) * 365 = 21.9% APR before fees.
        self.assertAlmostEqual(result[0]['gross_apr_pct'], 21.9, places=2)
        self.assertAlmostEqual(result[0]['net_apr_pct'], 21.9, places=2)

    def test_funding_apr_falls_back_to_8h_and_marks_fallback(self):
        payload = {'BTC/USDT:USDT': {
            'bid': 1, 'ask': 1, 'last': 1, 'funding_rate': 0.0001, 'interval_hours': None,
        }}
        result = CrossExchangeArbitrageScanner._funding_rows(
            {'binance': payload, 'okx': payload}, ['BTC/USDT:USDT'],
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['interval_hours'], 8)
        self.assertEqual(result[0]['interval_source'], 'fallback_8h')
        self.assertEqual(result[0]['gross_apr_pct'], 0.0)

    def test_snapshot_survives_interval_metadata_errors(self):
        class _FaultyClient:
            has = {'fetchFundingRates': True}

            def fetch_tickers(self, symbols):
                return {
                    'BTC/USDT:USDT': {
                        'bid': 100.0, 'ask': 101.0, 'last': 100.5,
                        'info': {'fundingRate': '0.0001'},
                    },
                }

            def load_markets(self):
                raise RuntimeError('markets endpoint unavailable')

            def fetch_funding_rates(self, symbols):
                raise RuntimeError('funding endpoint unavailable')

        with patch(
            'apps.strategies.arbitrage._make_public_client',
            return_value=_FaultyClient(),
        ):
            snap = _fetch_exchange_snapshot('binance', ['BTC/USDT:USDT'])

        self.assertIsNone(snap['error'])
        quote = snap['quotes']['BTC/USDT:USDT']
        self.assertIsNone(quote['interval_hours'])
        self.assertAlmostEqual(quote['funding_rate'], 0.0001)

    def test_snapshot_reads_interval_from_market_info(self):
        class _ClientWithInterval:
            has = {'fetchFundingRates': False}

            def fetch_tickers(self, symbols):
                return {'BTC/USDT:USDT': {'bid': 100.0, 'ask': 101.0, 'last': 100.5}}

            def load_markets(self):
                return {'BTC/USDT:USDT': {'info': {'fundingIntervalHour': '4h'}}}

        with patch(
            'apps.strategies.arbitrage._make_public_client',
            return_value=_ClientWithInterval(),
        ):
            snap = _fetch_exchange_snapshot('binance', ['BTC/USDT:USDT'])

        self.assertEqual(snap['quotes']['BTC/USDT:USDT']['interval_hours'], 4)

    def test_actionable_requires_both_spread_pct_and_usd_profit(self):
        snaps = {
            'bybit': {'exchange': 'bybit', 'error': None, 'quotes': {
                'BTC/USDT:USDT': {'bid': 90000.0, 'ask': 90010.0, 'last': 90005.0, 'funding_rate': 0.0001},
            }},
            'binance': {'exchange': 'binance', 'error': None, 'quotes': {
                'BTC/USDT:USDT': {'bid': 90280.0, 'ask': 90290.0, 'last': 90285.0, 'funding_rate': 0.0006},
            }},
        }
        with patch(
            'apps.strategies.arbitrage._fetch_exchange_snapshot',
            side_effect=lambda ex, syms: snaps[ex],
        ):
            res = CrossExchangeArbitrageScanner.scan(
                exchanges=['bybit', 'binance'],
                symbols=['BTC/USDT:USDT'],
                fee_round_trip_pct=0.10,
                settings={
                    'arb_min_net_spread_pct': 0.15,
                    'arb_min_profit_usd': 100.0,
                    'arb_fee_round_trip_pct': 0.05,
                },
            )
        price = res['price_opportunities'][0]
        self.assertAlmostEqual(price['net_spread_pct'], 0.25, places=2)
        self.assertFalse(price['actionable'])

        with patch(
            'apps.strategies.arbitrage._fetch_exchange_snapshot',
            side_effect=lambda ex, syms: snaps[ex],
        ):
            res = CrossExchangeArbitrageScanner.scan(
                exchanges=['bybit', 'binance'],
                symbols=['BTC/USDT:USDT'],
                settings={
                    'arb_min_net_spread_pct': 0.15,
                    'arb_min_profit_usd': 1.0,
                    'arb_fee_round_trip_pct': 0.10,
                },
            )
        self.assertTrue(res['price_opportunities'][0]['actionable'])


class ArbScanPersistenceTests(TestCase):
    def test_get_cached_scan_reads_latest_persisted_scan(self):
        ArbScan.objects.create(
            quotes_count=6,
            payload_json={'scanned_at': '12:00:00 UTC', 'price_opportunities': []},
            exchange_errors={'bybit': 'timeout'},
        )
        cached = CrossExchangeArbitrageScanner.get_cached_scan(max_age_sec=300)
        self.assertIsNotNone(cached)
        self.assertEqual(cached['scanned_at'], '12:00:00 UTC')
        self.assertEqual(cached['exchange_errors'], {'bybit': 'timeout'})

    def test_get_cached_scan_rejects_stale_scan(self):
        row = ArbScan.objects.create(
            quotes_count=6,
            payload_json={'scanned_at': '12:00:00 UTC'},
            exchange_errors={},
        )
        ArbScan.objects.filter(pk=row.pk).update(
            created_at=timezone.now() - timedelta(hours=1),
        )
        self.assertIsNone(CrossExchangeArbitrageScanner.get_cached_scan(max_age_sec=300))
