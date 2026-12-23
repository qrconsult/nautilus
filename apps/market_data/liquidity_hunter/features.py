"""Расчёт признаков LIQUIDITY_HUNTER по стакану и потоку сделок."""
from __future__ import annotations

from datetime import timedelta
from math import log, sqrt

from .orderbook import NormalizedBook, order_flow_imbalance
from .trades import flow_features


def _value_at(points, target):
    best = None
    for ts, value in points:
        if ts <= target:
            best = value
        else:
            break
    return best


def _realized_volatility(points, now, minutes: int):
    start = now - timedelta(minutes=minutes)
    rows = [value for ts, value in points if start <= ts <= now]
    if len(rows) < 3:
        return None
    returns = []
    for prev, cur in zip(rows, rows[1:]):
        if prev > 0 and cur > 0:
            returns.append(log(cur / prev))
    return sqrt(sum(r * r for r in returns)) if returns else None


def compute_features(book: NormalizedBook, *, previous_books=None,
                     trade_flow=None, mid_history=None, quote_updates=None,
                     now=None, lam: float = 0.01) -> dict:
    features = {
        'spread': float(book.spread) if book.spread is not None else None,
        'spread_bps': float(book.spread_bps) if book.spread_bps is not None else None,
        'best_bid': float(book.best_bid) if book.best_bid is not None else None,
        'best_ask': float(book.best_ask) if book.best_ask is not None else None,
        'mid': float(book.mid) if book.mid is not None else None,
        'microprice': float(book.microprice()) if book.microprice() is not None else None,
        'microprice_pressure': book.microprice_pressure(),
        'wobi': book.weighted_order_book_imbalance(lam),
    }
    for bps in (5, 10, 25, 50):
        bid_depth = book.depth_bid(bps)
        ask_depth = book.depth_ask(bps)
        features[f'depth_bid_{bps}'] = float(bid_depth)
        features[f'depth_ask_{bps}'] = float(ask_depth)
        features[f'depth_total_{bps}'] = float(bid_depth + ask_depth)
        features[f'depth_ratio_{bps}'] = book.depth_ratio(bps)
        features[f'obi_{bps}'] = book.order_book_imbalance(bps)
    features['obi'] = features['obi_50']
    previous_books = previous_books or {}
    for lag in (1, 5, 10, 30):
        previous = previous_books.get(lag) or previous_books.get(float(lag))
        features[f'depletion_ask_{lag}s'] = book.depletion(previous, 'ask', 50) if previous else None
        features[f'depletion_bid_{lag}s'] = book.depletion(previous, 'bid', 50) if previous else None
        features[f'replenishment_ask_{lag}s'] = book.replenishment(previous, 'ask', 50) if previous else None
        features[f'replenishment_bid_{lag}s'] = book.replenishment(previous, 'bid', 50) if previous else None
    features['depletion_ask'] = features['depletion_ask_5s']
    features['depletion_bid'] = features['depletion_bid_5s']
    features['replenishment_ask'] = features['replenishment_ask_5s']
    features['replenishment_bid'] = features['replenishment_bid_5s']
    if trade_flow is not None:
        features.update(flow_features(trade_flow, now))
    else:
        features['trade_imbalance_30s'] = 0.0
        features['windows'] = {}
    features['trade_imbalance'] = features.get('trade_imbalance_30s', 0.0)
    ofi, nofi = order_flow_imbalance(quote_updates or [])
    features['ofi'] = ofi
    features['nofi'] = nofi
    points = sorted(mid_history or [], key=lambda row: row[0])
    for seconds in (5, 15, 30):
        if not points or now is None:
            features[f'price_impact_{seconds}s'] = None
            continue
        current = _value_at(points, now)
        previous = _value_at(points, now - timedelta(seconds=seconds))
        features[f'price_impact_{seconds}s'] = (
            (current - previous) / previous if current is not None and previous else None
        )
    features['price_impact'] = features.get('price_impact_15s')
    if now is not None:
        for minutes in (1, 5, 15):
            features[f'realized_volatility_{minutes}m'] = _realized_volatility(points, now, minutes)
        features['realized_volatility_15m'] = features.get('realized_volatility_15m')
        features.setdefault('realized_volatility_15m', None)
    else:
        for minutes in (1, 5, 15):
            features[f'realized_volatility_{minutes}m'] = None
    return features
