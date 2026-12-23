"""Robust z-score и версионируемые LONG/SHORT scores LIQUIDITY_HUNTER."""
from __future__ import annotations

from statistics import median

ALGORITHM = 'LIQUIDITY_HUNTER_V1'
MODEL_VERSION = 'v1'
MIN_HISTORY = 10
WEIGHTS_LONG = {
    'nofi': 0.20,
    'trade_imbalance': 0.20,
    'depletion_ask': 0.20,
    'obi': 0.15,
    'microprice_pressure': 0.10,
    'price_impact': 0.10,
    'replenishment_bid': 0.05,
}
WEIGHTS_SHORT = {
    'nofi': -0.20,
    'trade_imbalance': -0.20,
    'depletion_bid': 0.20,
    'obi': -0.15,
    'microprice_pressure': -0.10,
    'price_impact': -0.10,
    'replenishment_ask': 0.05,
}


def robust_zscore(history, value, *, min_history: int = MIN_HISTORY) -> float:
    rows = [float(x) for x in (history or []) if x is not None]
    if len(rows) < min_history or value is None:
        return 0.0
    med = median(rows)
    deviations = [abs(x - med) for x in rows]
    mad = median(deviations)
    scale = 1.4826 * mad
    if scale <= 0:
        mean_abs = sum(deviations) / len(deviations)
        scale = 1.4826 * mean_abs
    if scale <= 0:
        return 0.0
    z = (float(value) - med) / scale
    return max(-5.0, min(5.0, z))


def compute_scores(features: dict, history: dict | None = None, *,
                   weights_long: dict | None = None,
                   weights_short: dict | None = None,
                   model_version: str = MODEL_VERSION) -> dict:
    history = history or {}
    wl = weights_long or WEIGHTS_LONG
    ws = weights_short or WEIGHTS_SHORT
    keys = set(wl) | set(ws)
    z_scores = {
        key: robust_zscore(history.get(key, []), features.get(key))
        for key in sorted(keys)
    }
    long_score = sum(wl.get(key, 0.0) * z_scores.get(key, 0.0) for key in keys)
    short_score = sum(ws.get(key, 0.0) * z_scores.get(key, 0.0) for key in keys)
    long_confirm = sum(1 for key in wl if z_scores.get(key, 0.0) * (1 if wl[key] > 0 else -1) > 0)
    short_confirm = sum(1 for key in ws if z_scores.get(key, 0.0) * (1 if ws[key] > 0 else -1) > 0)
    return {
        'algorithm': ALGORITHM,
        'model_version': model_version,
        'long_score': long_score,
        'short_score': short_score,
        'score_diff': long_score - short_score,
        'z_scores': z_scores,
        'confirming_factors_long': long_confirm,
        'confirming_factors_short': short_confirm,
    }
