"""Признаки ORDER_FLOW_V1: агрессивный поток, CVD и ликвидность.

Чистый наблюдательный модуль. Не создаёт ордеров и не вызывает торговые
модули. Результат — признаки и отдельные условия для статистической проверки.
"""
from __future__ import annotations

from datetime import timedelta

from .market_stream import TradeFlow
from .pre_pump import WINDOWS, _book_metrics

ALGORITHM = 'ORDER_FLOW_V1'
MODEL_VERSION = 'v1'
DEFAULT_THRESHOLDS = {
    'aggressive_buy_ratio': 0.65,
    'cvd_usd_positive': True,
    'persistence_windows': 2,
    'order_book_imbalance_positive': True,
    'ask_depletion_pct_positive': True,
}


def compute_order_flow(trade_flow, book: dict | None, previous_book: dict | None, now) -> dict:
    stats = {
        name: trade_flow.stats(timedelta(seconds=seconds), now)
        for name, seconds in WINDOWS.items()
    }
    current = stats['1m']
    windows_with_buy_pressure = sum(
        1 for item in stats.values() if item['buy_ratio'] >= 0.5
    )
    features = {
        'aggressive_buy_ratio': current['buy_ratio'],
        'cvd_usd': current['cvd_usd'],
        'trade_imbalance': current['buy_usd'] - current['sell_usd'],
        'buy_pressure_persistence': windows_with_buy_pressure,
        'trade_count_1m': current['trades'],
        'volume_usd_1m': current['volume_usd'],
        'windows': stats,
    }
    features.update(_book_metrics(book, previous_book))
    return features


def evaluate_order_flow(features: dict, thresholds: dict | None = None,
                        min_conditions: int = 3) -> dict:
    limits = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    conditions = {
        'aggressive_buy_ratio': (features.get('aggressive_buy_ratio') is not None
                                 and features['aggressive_buy_ratio'] >= limits['aggressive_buy_ratio']),
        'cvd_positive': (features.get('cvd_usd') is not None
                         and features['cvd_usd'] > 0),
        'buy_pressure_persistence': (features.get('buy_pressure_persistence') is not None
                                     and features['buy_pressure_persistence'] >= limits['persistence_windows']),
        'book_imbalance_positive': (features.get('order_book_imbalance') is not None
                                    and features['order_book_imbalance'] > 0),
        'ask_depletion_positive': (features.get('ask_depletion_pct') is not None
                                   and features['ask_depletion_pct'] > 0),
    }
    return {
        'algorithm': ALGORITHM, 'model_version': MODEL_VERSION,
        'conditions': conditions,
        'matched_conditions': sum(conditions.values()),
        'min_conditions': min_conditions,
        'triggered': sum(conditions.values()) >= min_conditions,
    }
