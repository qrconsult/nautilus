"""Публичный источник Bybit V5 для LIQUIDITY_HUNTER (без сети в тестах)."""
from __future__ import annotations

from decimal import Decimal

from ..market_stream import parse_public_trades

WS_URL = 'wss://stream.bybit.com/v5/public/linear'


def build_subscriptions(symbols) -> list[str]:
    topics = []
    for symbol in sorted(set(symbols)):
        if not symbol:
            continue
        code = str(symbol).replace('/', '').replace(':USDT', '')
        topics.extend([f'orderbook.50.{code}', f'publicTrade.{code}', f'tickers.{code}'])
    return topics


def normalize_ticker(row: dict) -> dict:
    if not isinstance(row, dict) or not row.get('symbol'):
        raise ValueError('invalid ticker row')
    def dec(key):
        value = row.get(key)
        return float(Decimal(str(value))) if value not in (None, '') else None
    return {
        'symbol': str(row['symbol']),
        'last_price': dec('lastPrice'),
        'mark_price': dec('markPrice'),
        'index_price': dec('indexPrice'),
        'turnover_24h': dec('turnover24h'),
        'volume_24h': dec('volume24h'),
        'open_interest': dec('openInterest'),
        'funding_rate': dec('fundingRate'),
        'best_bid': dec('bid1Price'),
        'best_ask': dec('ask1Price'),
    }


def parse_message(message: dict) -> dict:
    topic = str(message.get('topic') or '') if isinstance(message, dict) else ''
    if topic.startswith('publicTrade.'):
        return {'kind': 'trades', 'rows': parse_public_trades(message)}
    if topic.startswith('orderbook.'):
        return {'kind': 'orderbook', 'message': message}
    if topic.startswith('tickers.'):
        return {'kind': 'ticker', 'message': message}
    return {'kind': 'unknown', 'message': message}
