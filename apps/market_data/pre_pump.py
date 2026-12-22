"""Признаки PRE_PUMP_V1: активность до заметного движения цены.

Модуль чистый и наблюдательный: не пишет события и не принимает торговых
решений. Все признаки сохраняются отдельно, чтобы сочетания можно было
проверять статистически на накопленных данных.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal, InvalidOperation

ALGORITHM = 'PRE_PUMP_V1'
MODEL_VERSION = 'v1'
WINDOWS = {
    '1s': 1, '10s': 10, '30s': 30, '1m': 60, '5m': 300,
}
DEFAULT_THRESHOLDS = {
    'volume_ratio': 3.0,
    'buy_volume_ratio': 0.65,
    'cvd_usd_positive': True,
    'price_change_pct_abs': 0.3,
    'order_book_imbalance_positive': True,
    'ask_depletion_pct_positive': True,
    'bid_depth_stability_pct': 80.0,
    'spread_bps_max': 30.0,
}


def _levels(raw):
    if not isinstance(raw, list):
        return None
    out = []
    try:
        for row in raw:
            if not isinstance(row, (list, tuple)) or len(row) < 2:
                return None
            price, size = Decimal(str(row[0])), Decimal(str(row[1]))
            if price <= 0 or size <= 0 or not price.is_finite() or not size.is_finite():
                return None
            out.append((price, size))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return out


def _side_depth(levels, *, side: str) -> tuple[Decimal, Decimal, Decimal] | None:
    levels = _levels(levels)
    if not levels:
        return None
    if side == 'bids':
        levels.sort(key=lambda x: x[0], reverse=True)
        best = levels[0][0]
        threshold = best * Decimal('0.995')
        within = [x for x in levels if x[0] >= threshold]
        spread_price = best
    else:
        levels.sort(key=lambda x: x[0])
        best = levels[0][0]
        threshold = best * Decimal('1.005')
        within = [x for x in levels if x[0] <= threshold]
        spread_price = best
    depth = sum(price * size for price, size in within)
    return best, depth, spread_price


def _book_metrics(book, previous_book) -> dict:
    if not isinstance(book, dict):
        return {
            'best_bid': None, 'best_ask': None, 'spread_bps': None,
            'bid_depth_usd': None, 'ask_depth_usd': None,
            'order_book_imbalance': None, 'ask_depletion_pct': None,
            'bid_depth_stability_pct': None, 'spread_change_bps': None,
        }
    bids = _side_depth(book.get('bids'), side='bids')
    asks = _side_depth(book.get('asks'), side='asks')
    if not bids or not asks:
        return {
            'best_bid': None, 'best_ask': None, 'spread_bps': None,
            'bid_depth_usd': None, 'ask_depth_usd': None,
            'order_book_imbalance': None, 'ask_depletion_pct': None,
            'bid_depth_stability_pct': None, 'spread_change_bps': None,
        }
    best_bid, bid_depth, _ = bids
    best_ask, ask_depth, _ = asks
    spread_bps = float((best_ask - best_bid) / ((best_ask + best_bid) / 2) * 10000)
    imbalance = float((bid_depth - ask_depth) / (bid_depth + ask_depth)) if (bid_depth + ask_depth) else None
    result = {
        'best_bid': float(best_bid), 'best_ask': float(best_ask),
        'spread_bps': spread_bps, 'bid_depth_usd': float(bid_depth),
        'ask_depth_usd': float(ask_depth), 'order_book_imbalance': imbalance,
        'ask_depletion_pct': None, 'bid_depth_stability_pct': None,
        'spread_change_bps': None,
    }
    if isinstance(previous_book, dict):
        prev_bids = _side_depth(previous_book.get('bids'), side='bids')
        prev_asks = _side_depth(previous_book.get('asks'), side='asks')
        if prev_bids and prev_asks:
            _, prev_bid_depth, _ = prev_bids
            _, prev_ask_depth, _ = prev_asks
            if prev_ask_depth > 0:
                result['ask_depletion_pct'] = float((prev_ask_depth - ask_depth) / prev_ask_depth * 100)
            if prev_bid_depth > 0:
                stability = 100 - abs(float((bid_depth - prev_bid_depth) / prev_bid_depth * 100))
                result['bid_depth_stability_pct'] = max(0.0, stability)
            prev_spread = None
            if prev_bids[0] > 0 and prev_asks[0] > 0:
                prev_spread = float((prev_asks[0] - prev_bids[0]) /
                                    ((prev_asks[0] + prev_bids[0]) / 2) * 10000)
            if prev_spread is not None:
                result['spread_change_bps'] = abs(spread_bps - prev_spread)
    return result


def compute_features(trade_flow, book: dict | None, previous_book: dict | None,
                     now) -> dict:
    stats = {
        name: trade_flow.stats(timedelta(seconds=seconds), now)
        for name, seconds in WINDOWS.items()
    }
    current = stats['1m']
    baseline = stats['5m']
    baseline_minute_volume = baseline['volume_usd'] / 5.0
    volume_ratio = (current['volume_usd'] / baseline_minute_volume
                    if baseline_minute_volume > 0 else None)
    baseline_trade_rate = baseline['trades'] / 5.0
    trade_frequency_ratio = (current['trades'] / baseline_trade_rate
                             if baseline_trade_rate > 0 else None)
    last_price = current['last_price']
    compression = None
    if last_price and current['high_price'] is not None and current['low_price'] is not None:
        compression = (current['high_price'] - current['low_price']) / last_price * 100
    features = {
        'volume_ratio': volume_ratio,
        'buy_volume_ratio': current['buy_ratio'],
        'cvd_usd': current['cvd_usd'],
        'trade_frequency_ratio': trade_frequency_ratio,
        'price_change_pct': current['price_change_pct'],
        'price_compression_pct': compression,
        'trade_count_1m': current['trades'],
        'volume_usd_1m': current['volume_usd'],
        'volume_usd_5m': baseline['volume_usd'],
        'windows': stats,
    }
    features.update(_book_metrics(book, previous_book))
    return features


def evaluate_pre_pump(features: dict, thresholds: dict | None = None,
                      min_conditions: int = 4) -> dict:
    limits = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    conditions = {
        'volume_ratio': (features.get('volume_ratio') is not None
                         and features['volume_ratio'] >= limits['volume_ratio']),
        'buy_volume_ratio': (features.get('buy_volume_ratio') is not None
                             and features['buy_volume_ratio'] >= limits['buy_volume_ratio']),
        'cvd_positive': (features.get('cvd_usd') is not None
                         and features['cvd_usd'] > 0),
        'price_compression': (features.get('price_change_pct') is not None
                              and abs(features['price_change_pct']) <= limits['price_change_pct_abs']),
        'book_imbalance_positive': (features.get('order_book_imbalance') is not None
                                    and features['order_book_imbalance'] > 0),
        'ask_depletion_positive': (features.get('ask_depletion_pct') is not None
                                   and features['ask_depletion_pct'] > 0),
        'bid_depth_stable': (features.get('bid_depth_stability_pct') is not None
                             and features['bid_depth_stability_pct'] >= limits['bid_depth_stability_pct']),
        'spread_ok': (features.get('spread_bps') is not None
                      and features['spread_bps'] <= limits['spread_bps_max']),
    }
    return {
        'algorithm': ALGORITHM, 'model_version': MODEL_VERSION,
        'conditions': conditions,
        'matched_conditions': sum(conditions.values()),
        'min_conditions': min_conditions,
        'triggered': sum(conditions.values()) >= min_conditions,
    }
