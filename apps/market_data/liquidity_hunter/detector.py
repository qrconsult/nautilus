"""Детектор событий LIQUIDITY_HUNTER и конечный автомат состояний."""
from __future__ import annotations

import uuid

OBSERVED = 'OBSERVED'
CONFIRMED = 'CONFIRMED'
ACTIVE = 'ACTIVE'
RESOLVED = 'RESOLVED'
INVALID_DATA = 'INVALID_DATA'
STALE_BOOK = 'STALE_BOOK'
INSUFFICIENT_LIQUIDITY = 'INSUFFICIENT_LIQUIDITY'
EXPIRED = 'EXPIRED'
CONFLICTING_FLOW = 'CONFLICTING_FLOW'
STATES = (
    OBSERVED, CONFIRMED, ACTIVE, RESOLVED, INVALID_DATA, STALE_BOOK,
    INSUFFICIENT_LIQUIDITY, EXPIRED, CONFLICTING_FLOW,
)
EVENT_TYPES = (
    'LIQUIDITY_DEPLETION', 'FLOW_CONFIRMATION', 'LIQUIDITY_ABSORPTION',
    'LIQUIDITY_REPLENISHMENT', 'LIQUIDITY_BREAKOUT', 'LIQUIDITY_REVERSAL',
)
DEFAULT_THRESHOLDS = {
    'long_score': 1.0,
    'short_score': 1.0,
    'depletion_ask': 0.1,
    'depletion_bid': 0.1,
    'trade_imbalance': 0.2,
    'ofi': 0.0,
    'spread_bps_max': 30.0,
    'min_depth_usd': 1000.0,
    'max_book_age_seconds': 5.0,
}


def detect_event(features: dict, scores: dict, *, quality: dict | None = None,
                 thresholds: dict | None = None, now=None) -> dict:
    limits = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    quality = quality or {}
    base = {
        'side': None, 'event_type': None, 'state': OBSERVED,
        'long_score': scores.get('long_score'), 'short_score': scores.get('short_score'),
        'score_diff': scores.get('score_diff'), 'confirming_factors': [], 'reason': '',
    }
    if quality.get('book_valid') is False:
        return {**base, 'state': INVALID_DATA, 'reason': quality.get('invalid_reason') or 'invalid_book'}
    age = quality.get('book_age_seconds')
    if age is not None and float(age) > limits['max_book_age_seconds']:
        return {**base, 'state': STALE_BOOK, 'reason': 'book_age_exceeded'}
    if quality.get('spread_bps') is not None and float(quality['spread_bps']) > limits['spread_bps_max']:
        return {**base, 'state': INSUFFICIENT_LIQUIDITY, 'reason': 'spread_too_wide'}
    if features.get('spread_bps') is not None and float(features['spread_bps']) > limits['spread_bps_max']:
        return {**base, 'state': INSUFFICIENT_LIQUIDITY, 'reason': 'spread_too_wide'}
    min_depth = min(
        float(features.get('depth_bid_50') or 0),
        float(features.get('depth_ask_50') or 0),
    )
    if min_depth < limits['min_depth_usd']:
        return {**base, 'state': INSUFFICIENT_LIQUIDITY, 'reason': 'insufficient_depth'}

    long_score = float(scores.get('long_score') or 0)
    short_score = float(scores.get('short_score') or 0)
    depletion_ask = features.get('depletion_ask_5s')
    depletion_bid = features.get('depletion_bid_5s')
    imbalance = features.get('trade_imbalance_30s')
    ofi = features.get('ofi')
    long_conditions = [
        long_score >= limits['long_score'],
        depletion_ask is not None and float(depletion_ask) >= limits['depletion_ask'],
        imbalance is not None and float(imbalance) > limits['trade_imbalance'],
        ofi is not None and float(ofi) > limits['ofi'],
    ]
    short_conditions = [
        short_score >= limits['short_score'],
        depletion_bid is not None and float(depletion_bid) >= limits['depletion_bid'],
        imbalance is not None and float(imbalance) < -limits['trade_imbalance'],
        ofi is not None and float(ofi) < -limits['ofi'],
    ]
    long_ok, short_ok = all(long_conditions), all(short_conditions)
    if long_ok and short_ok:
        return {**base, 'state': CONFLICTING_FLOW, 'reason': 'both_sides_qualified'}
    if long_ok:
        return {**base, 'side': 'LONG', 'event_type': 'LIQUIDITY_DEPLETION',
                'state': CONFIRMED, 'confirming_factors': ['LONG_SCORE', 'ASK_DEPLETION', 'TRADE_FLOW', 'OFI'],
                'reason': 'ask_depletion_with_buy_flow'}
    if short_ok:
        return {**base, 'side': 'SHORT', 'event_type': 'LIQUIDITY_DEPLETION',
                'state': CONFIRMED, 'confirming_factors': ['SHORT_SCORE', 'BID_DEPLETION', 'TRADE_FLOW', 'OFI'],
                'reason': 'bid_depletion_with_sell_flow'}
    if long_conditions[0] or short_conditions[0]:
        return {**base, 'side': 'LONG' if long_conditions[0] else 'SHORT',
                'event_type': 'FLOW_CONFIRMATION', 'state': OBSERVED,
                'reason': 'score_without_full_confirmation'}
    return base


class EventDetector:
    """Cooldown/эпизоды: одинаковые события рядом объединяются в один эпизод."""

    def __init__(self, *, cooldown_seconds: int = 60, thresholds: dict | None = None):
        self.cooldown_seconds = max(1, int(cooldown_seconds))
        self.thresholds = thresholds
        self._last_emit: dict[tuple, float] = {}

    def episode_id(self, symbol: str, side: str, now) -> str:
        bucket = int(now.timestamp() // self.cooldown_seconds)
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f'{symbol}:{side}:{bucket}'))

    def detect(self, symbol: str, features: dict, scores: dict, *, quality=None, now=None) -> dict:
        event = detect_event(features, scores, quality=quality, thresholds=self.thresholds, now=now)
        if event.get('side') and event.get('state') == CONFIRMED and now is not None:
            key = (symbol, event['side'])
            last = self._last_emit.get(key)
            if last is not None and now.timestamp() - last < self.cooldown_seconds:
                event['episode_duplicate'] = True
            else:
                self._last_emit[key] = now.timestamp()
                event['episode_duplicate'] = False
            event['episode_id'] = self.episode_id(symbol, event['side'], now)
        return event
