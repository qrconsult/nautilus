import json
import unittest
from unittest.mock import Mock, patch

import requests

from apps.market_data import moves


NOW = 1_800_000_010
PAIR = 'ALT/USDT:USDT'
BTC = 'BTC/USDT:USDT'


class MovesTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(moves.time, 'time', return_value=NOW))
        self.enterContext(patch.object(requests.Session, 'get', side_effect=self.get))
        self.previous = {'ts': NOW - 60, 'quotes': {PAIR: {'bid': 100, 'oi': 1000}}}
        self.alt = dict(symbol='ALTUSDT', bid1Price='100.5', ask1Price='100.6',
                        bid1Size='3', ask1Size='2', turnover24h='500000', openInterest='1010')
        self.tickers = [self.alt, dict(self.alt, symbol='BTCUSDT', turnover24h='3000000000')]
        self.bars = [[str((NOW - 10 - i * 60) * 1000), '100', '101', '99', '100',
                      str([99999, 40][i] if i < 2 else 10), '4000'] for i in range(22)]
        self.trades = [dict(symbol='ALTUSDT', execId=str(i), time=str((NOW - i) * 1000),
                            price='100', size='1', side='Buy' if i < 15 else 'Sell')
                       for i in range(20)]
        self.book = dict(s='ALTUSDT', ts=NOW * 1000, b=[['100.5', '3'], ['100.2', '2'],
                         ['99', '1000']], a=[['100.6', '7']])
        self.results = {'tickers': {'list': self.tickers}, 'recent-trade': {'list': self.trades},
                        'kline': {'symbol': 'ALTUSDT', 'list': self.bars}, 'orderbook': self.book}
        self.server = NOW

    def get(self, url, *, params, timeout, **kwargs):
        self.assertTrue(url.startswith('https://api.bybit.com/v5/market/'))
        self.assertEqual(params['category'], 'linear')
        self.assertFalse(any('key' in key.lower() for key in params))
        response = Mock()
        result = self.results[url.split('/')[-1]]
        if isinstance(result, Exception):
            raise result
        response.json.return_value = dict(time=self.server * 1000, retCode=0, result=result)
        return response

    def scan(self):
        result = moves.scan({PAIR, BTC}, self.previous)
        json.dumps(result, allow_nan=False)
        return result

    def test_baseline_and_gap_keep_liquid_quotes(self):
        for previous in [{}, dict(self.previous, ts=NOW - 180), dict(self.previous, ts=NOW)]:
            result = moves.scan({BTC, PAIR}, previous)
            self.assertEqual(result['ts'], NOW)
            self.assertEqual(result['checked'], 0)
            self.assertEqual(result['alerts'], [])
            self.assertEqual(result['quotes'][BTC]['bid'], 100.5)
            self.assertEqual(result['quotes'][BTC]['ask_usd'], 201.2)

    def test_closed_volume_taker_flow_depth_and_stages(self):
        alert, = self.scan()['alerts']
        self.assertEqual(alert['symbol'], PAIR)
        self.assertEqual(alert['stage'], 'early')
        self.assertAlmostEqual(alert['depth_usd'], 501.9)
        for text in ['40', '10', '75%', '20', '0.10%', '+1.00%', '+0.50%']:
            self.assertIn(text, alert['reason'])
        self.previous['quotes'][PAIR]['bid'] = 98
        self.assertEqual(self.scan()['alerts'][0]['stage'], 'impulse')

    def test_open_candle_and_turnover_change_do_not_confirm(self):
        self.previous['quotes'][PAIR]['turnover'] = 1
        self.bars[1][5] = '10'
        self.assertEqual(self.scan()['alerts'], [])

    def test_missing_minute_rejected(self):
        del self.bars[4]
        self.assertEqual(self.scan()['alerts'], [])

    def test_conflicting_duplicate_candle_rejected(self):
        self.bars.append([*self.bars[1][:5], '80', '8000'])
        self.assertEqual(self.scan()['alerts'], [])

    def test_one_percent_boundary_and_exact_spread_limit(self):
        self.alt.update(bid1Price='101', ask1Price='101.303', turnover24h='20000000')
        self.book.update(b=[['101', '3']], a=[['101.303', '7']])
        self.assertEqual(self.scan()['alerts'][0]['stage'], 'impulse')
        self.alt['ask1Price'] = '101.30301'
        self.assertEqual(self.scan()['checked'], 0)

    def test_block_trades_and_duplicate_executions_not_counted(self):
        for trade in self.trades[:12]:
            trade['isBlockTrade'] = True
        self.trades.extend([self.trades[12]] * 25)
        self.assertEqual(self.scan()['alerts'], [])

    def test_oi_growth_can_shortlist_but_needs_buy_flow(self):
        self.previous['quotes'][PAIR]['bid'] = 100.4
        self.assertEqual(self.scan()['alerts'][0]['stage'], 'early')
        self.trades.clear()
        self.assertEqual(self.scan()['alerts'], [])

    def test_malformed_book_rejected(self):
        self.book['a'][0][1] = '0'
        self.assertEqual(self.scan()['alerts'], [])

    def test_sell_notional_overrides_buy_count(self):
        self.trades[-1]['size'] = '100'
        self.assertEqual(self.scan()['alerts'], [])

    def test_expired_trades_and_book(self):
        self.book['ts'] -= 60000
        self.assertEqual(self.scan()['alerts'], [])
        self.book['ts'] += 60000
        for trade in self.trades:
            trade['time'] = str((NOW - 90) * 1000)
        self.assertEqual(self.scan()['alerts'], [])

    def test_liquid_or_wide_spread_excluded_from_details(self):
        self.previous['quotes'][BTC] = {'bid': 98, 'oi': 1000}
        self.alt['ask1Price'] = '105'
        self.assertEqual(self.scan()['checked'], 0)

    def test_bad_ticker_isolated(self):
        self.alt['bid1Price'] = 'NaN'
        self.assertEqual(set(self.scan()['quotes']), {BTC})

    def test_stale_snapshot_or_timeout(self):
        self.server -= 100
        self.assertEqual(self.scan()['quotes'], {})
        self.server = NOW
        for endpoint in ['orderbook', 'tickers']:
            self.results[endpoint] = requests.Timeout()
            result = self.scan()
            self.assertEqual(result['errors'], 1)
            self.assertEqual(result['alerts'], [])

    def test_bounded_shortlist(self):
        symbols = set()
        for i in range(30):
            symbol = f'A{i}/USDT:USDT'
            self.tickers.append(dict(self.alt, symbol=f'A{i}USDT'))
            self.previous['quotes'][symbol] = {'bid': 100, 'oi': 1000}
            symbols.add(symbol)
        self.results['kline'] = requests.Timeout()
        result = moves.scan(symbols, self.previous)
        self.assertEqual(result['checked'], 6)
        self.assertEqual(result['errors'], 6)
