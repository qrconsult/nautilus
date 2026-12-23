"""Подбор контрольной монеты для событий LIQUIDITY_HUNTER."""
from __future__ import annotations

from math import log


def _distance(target: dict, candidate: dict) -> float:
    score = 0.0
    if target.get('turnover') and candidate.get('turnover'):
        score += abs(log(candidate['turnover'] / target['turnover']))
    for key, weight in (('spread_bps', 1.0), ('volatility_15m', 5.0), ('trend_15m', 2.0)):
        a, b = target.get(key), candidate.get(key)
        if a is not None and b is not None:
            score += weight * abs(float(a) - float(b))
    if target.get('regime') and candidate.get('regime') and target['regime'] != candidate['regime']:
        score += 1.0
    return score


def select_control(target_symbol: str, target: dict, candidates: dict,
                   *, exclude: set | None = None) -> str | None:
    excluded = set(exclude or ()) | {target_symbol}
    options = [
        (_distance(target, data), symbol)
        for symbol, data in (candidates or {}).items()
        if symbol not in excluded and isinstance(data, dict)
    ]
    return min(options)[1] if options else None
