"""Наблюдение outcomes после события LIQUIDITY_HUNTER."""
from __future__ import annotations

from datetime import timedelta

HORIZONS = (60, 180, 300, 900, 1800, 3600)
EPSILON = 1e-6


def evaluate_outcomes(entry_ts, side: str, entry_price: float, points: list[tuple],
                      horizons=HORIZONS) -> list[dict]:
    """points: [(datetime, mid_price), ...]. Возвращает метрики по горизонтам."""
    if side not in ('LONG', 'SHORT') or not entry_price or entry_price <= 0:
        raise ValueError('invalid event side or entry price')
    ordered = sorted((ts, float(price)) for ts, price in points if price is not None)
    rows = []
    for seconds in horizons:
        end = entry_ts + timedelta(seconds=seconds)
        window = [(ts, price) for ts, price in ordered if entry_ts <= ts <= end]
        if not window or window[-1][0].timestamp() < end.timestamp() - EPSILON:
            rows.append({
                'horizon_seconds': seconds, 'return_long': None, 'return_short': None,
                'mfe_long': None, 'mae_long': None, 'mfe_short': None, 'mae_short': None,
                'time_to_mfe_seconds': None, 'time_to_mae_seconds': None,
                'realized': None,
            })
            continue
        last_price = window[-1][1]
        long_values = [(price - entry_price) / entry_price for _, price in window]
        short_values = [(entry_price - price) / entry_price for _, price in window]
        long_mfe = max(long_values)
        long_mae = min(long_values)
        short_mfe = max(short_values)
        short_mae = min(short_values)
        long_mfe_ts = window[long_values.index(long_mfe)][0]
        long_mae_ts = window[long_values.index(long_mae)][0]
        short_mfe_ts = window[short_values.index(short_mfe)][0]
        short_mae_ts = window[short_values.index(short_mae)][0]
        return_long = (last_price - entry_price) / entry_price
        return_short = (entry_price - last_price) / entry_price
        rows.append({
            'horizon_seconds': seconds,
            'return_long': return_long,
            'return_short': return_short,
            'mfe_long': long_mfe,
            'mae_long': long_mae,
            'mfe_short': short_mfe,
            'mae_short': short_mae,
            'time_to_mfe_seconds': (long_mfe_ts - entry_ts).total_seconds(),
            'time_to_mae_seconds': (long_mae_ts - entry_ts).total_seconds(),
            'time_to_mfe_short_seconds': (short_mfe_ts - entry_ts).total_seconds(),
            'time_to_mae_short_seconds': (short_mae_ts - entry_ts).total_seconds(),
            'realized': return_long if side == 'LONG' else return_short,
        })
    return rows
