"""Обёртка симуляции исполнения LIQUIDITY_HUNTER над orderbook_execution."""
from __future__ import annotations

from ..orderbook_execution import evaluate_execution


def simulate_execution(book, *, exit_book=None, notional_usd=100, fee_bps=0,
                       funding_usd=0, now=None, max_age_seconds=5) -> dict:
    return evaluate_execution(
        book, exit_book=exit_book, notional_usd=notional_usd,
        fee_bps=fee_bps, funding_usd=funding_usd, now=now,
        max_age_seconds=max_age_seconds,
    )
