"""Нормализация и агрегация публичных сделок для LIQUIDITY_HUNTER."""
from __future__ import annotations

from datetime import timedelta

from ..market_stream import Trade, TradeFlow, parse_public_trades

FLOW_WINDOWS = (5, 15, 30, 60)


def flow_features(flow: TradeFlow, now) -> dict:
    result = {'windows': {}}
    for seconds in FLOW_WINDOWS:
        stats = flow.stats(timedelta(seconds=seconds), now)
        result['windows'][f'{seconds}s'] = stats
        buy = stats['buy_usd']
        sell = stats['sell_usd']
        total = buy + sell
        result[f'trade_imbalance_{seconds}s'] = (buy - sell) / total if total else 0.0
        result[f'buy_trades_{seconds}s'] = stats['buy_trades']
        result[f'sell_trades_{seconds}s'] = stats['sell_trades']
        result[f'avg_trade_usd_{seconds}s'] = stats['avg_trade_usd']
        result[f'median_trade_usd_{seconds}s'] = stats['median_trade_usd']
        result[f'large_trade_share_{seconds}s'] = stats['large_trade_share']
        result[f'trades_per_second_{seconds}s'] = stats['trades'] / seconds
    return result


__all__ = ['Trade', 'TradeFlow', 'parse_public_trades', 'flow_features', 'FLOW_WINDOWS']
