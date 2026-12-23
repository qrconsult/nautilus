"""Подготовка данных LIQUIDITY_HUNTER для интерфейса/отчётов."""
from __future__ import annotations


def summarize_events(events) -> dict:
    rows = list(events or [])
    return {
        'total': len(rows),
        'long': sum(1 for e in rows if getattr(e, 'side', None) == 'LONG'),
        'short': sum(1 for e in rows if getattr(e, 'side', None) == 'SHORT'),
        'active': sum(1 for e in rows if getattr(e, 'state', None) == 'ACTIVE'),
        'by_state': {
            state: sum(1 for e in rows if getattr(e, 'state', None) == state)
            for state in sorted({getattr(e, 'state', '') for e in rows if getattr(e, 'state', None)})
        },
    }


def event_row(event) -> dict:
    return {
        'event_id': str(event.event_id),
        'symbol': event.symbol,
        'side': event.side,
        'event_type': event.event_type,
        'state': event.state,
        'detected_at': event.detected_at.isoformat() if event.detected_at else None,
        'long_score': event.long_score,
        'short_score': event.short_score,
    }
