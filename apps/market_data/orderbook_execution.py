"""Расчёт исполнимости условной позиции по снимку стакана.

Модуль чистый: не обращается к БД, бирже или торговым модулям и не создаёт
ордера. Вход — снимок стакана, выход — статус исполнения и метрики.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

EXECUTABLE = 'EXECUTABLE'
PARTIALLY_EXECUTABLE = 'PARTIALLY_EXECUTABLE'
NOT_EXECUTABLE = 'NOT_EXECUTABLE'
INVALID_BOOK = 'INVALID_BOOK'
STALE_BOOK = 'STALE_BOOK'
PENDING = 'PENDING'

EXECUTION_STATUSES = (
    EXECUTABLE, PARTIALLY_EXECUTABLE, NOT_EXECUTABLE,
    INVALID_BOOK, STALE_BOOK, PENDING,
)

_DEFAULT_NOTIONAL = Decimal('100')
_ZERO = Decimal('0')
_TOLERANCE = Decimal('0.00000001')


def _decimal(value) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError('invalid number') from exc
    if not number.is_finite():
        raise ValueError('non-finite number')
    return number


def _parse_time(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _levels(raw: Any, side: str) -> list[tuple[Decimal, Decimal]]:
    if not isinstance(raw, list):
        raise ValueError('levels must be a list')
    out: list[tuple[Decimal, Decimal]] = []
    previous = None
    for row in raw:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            raise ValueError('invalid level')
        price, size = _decimal(row[0]), _decimal(row[1])
        if price <= 0 or size <= 0:
            raise ValueError('non-positive level')
        if previous is not None:
            if side == 'asks' and price <= previous:
                raise ValueError('asks must be strictly ascending')
            if side == 'bids' and price >= previous:
                raise ValueError('bids must be strictly descending')
        previous = price
        out.append((price, size))
    return out


def best_ask_available(book: dict) -> Decimal | None:
    asks = book.get('asks') if isinstance(book, dict) else None
    if not asks:
        return None
    price, size = _decimal(asks[0][0]), _decimal(asks[0][1])
    return price * size


def best_bid_available(book: dict) -> Decimal | None:
    bids = book.get('bids') if isinstance(book, dict) else None
    if not bids:
        return None
    price, size = _decimal(bids[0][0]), _decimal(bids[0][1])
    return price * size


def _buy(asks: list[tuple[Decimal, Decimal]], notional: Decimal) -> tuple[Decimal, Decimal, Decimal, list, Decimal]:
    remaining = notional
    quantity = _ZERO
    cost = _ZERO
    used = []
    for price, size in asks:
        if remaining <= _TOLERANCE:
            break
        available = price * size
        spend = min(remaining, available)
        qty = spend / price
        quantity += qty
        cost += spend
        remaining -= spend
        used.append({'price': str(price), 'size': str(qty), 'value': str(spend)})
    vwap = cost / quantity if quantity else _ZERO
    return quantity, cost, vwap, used, remaining


def _sell(bids: list[tuple[Decimal, Decimal]], quantity: Decimal) -> tuple[Decimal, Decimal, Decimal, list, Decimal]:
    remaining = quantity
    sold = _ZERO
    proceeds = _ZERO
    used = []
    for price, size in bids:
        if remaining <= _TOLERANCE:
            break
        take = min(remaining, size)
        proceeds += take * price
        sold += take
        remaining -= take
        used.append({'price': str(price), 'size': str(take), 'value': str(take * price)})
    vwap = proceeds / sold if sold else _ZERO
    return sold, proceeds, vwap, used, remaining


def _result(status: str, notional: Decimal, funding: Decimal, invalid_reason: str = '',
            diagnostics: dict | None = None, **values) -> dict:
    out = {
        'execution_status': status,
        'notional_usd': notional,
        'quantity': None,
        'entry_vwap': None,
        'exit_vwap': None,
        'entry_available_usd': None,
        'exit_available_usd': None,
        'entry_slippage_bps': None,
        'exit_slippage_bps': None,
        'fees_usd': _ZERO,
        'funding_usd': funding,
        'net_pnl_usd': None,
        'invalid_reason': invalid_reason,
        'diagnostics': diagnostics or {},
    }
    out.update(values)
    return out


def evaluate_execution(
    book: dict | None,
    *,
    exit_book: dict | None = None,
    notional_usd: Any = _DEFAULT_NOTIONAL,
    fee_bps: Any = _ZERO,
    funding_usd: Any = _ZERO,
    now: Any = None,
    max_age_seconds: Any = 5,
) -> dict:
    """Оценить покупку на notional_usd и последующую продажу по стакану.

    Для EXECUTABLE требуется полное исполнение входа и полного количества на
    выходе. Неполный вход/пустой выход — NOT_EXECUTABLE; полный вход с
    неполным выходом — PARTIALLY_EXECUTABLE. Partial PnL не считается
    завершённым Net PnL.
    """
    notional = _decimal(notional_usd)
    if notional <= 0:
        raise ValueError('notional_usd must be positive')
    fee_rate = _decimal(fee_bps)
    funding = _decimal(funding_usd)
    max_age = _decimal(max_age_seconds)
    if fee_rate < 0 or max_age < 0:
        raise ValueError('fee_bps and max_age_seconds must be non-negative')
    if book is None:
        return _result(PENDING, notional, funding, 'no_book')
    if not isinstance(book, dict):
        return _result(INVALID_BOOK, notional, funding, 'book_not_object')
    if book.get('is_valid') is False or book.get('invalid_reason'):
        return _result(INVALID_BOOK, notional, funding,
                       str(book.get('invalid_reason') or 'book_marked_invalid'))
    now_dt = _parse_time(now) or datetime.now(timezone.utc)
    received = _parse_time(book.get('received_at') or book.get('exchange_timestamp'))
    if received is None:
        return _result(STALE_BOOK, notional, funding, 'missing_timestamp')
    age = Decimal(str((now_dt - received).total_seconds()))
    if age > max_age or age < -max_age:
        return _result(STALE_BOOK, notional, funding, 'stale_timestamp')
    try:
        bids = _levels(book.get('bids'), 'bids')
        asks = _levels(book.get('asks'), 'asks')
    except ValueError as exc:
        return _result(INVALID_BOOK, notional, funding, str(exc))
    if bids and asks and bids[0][0] >= asks[0][0]:
        return _result(INVALID_BOOK, notional, funding, 'crossed_book')

    entry_available = best_ask_available(book)
    exit_available = best_bid_available(book)
    entry_qty, entry_cost, entry_vwap, entry_used, remaining_usd = _buy(asks, notional)
    if remaining_usd > _TOLERANCE or entry_qty <= 0:
        return _result(
            NOT_EXECUTABLE, notional, funding, 'insufficient_entry_liquidity',
            {'entry_levels_used': entry_used, 'entry_remaining_usd': str(remaining_usd)},
            entry_available_usd=entry_available,
            entry_vwap=entry_vwap if entry_qty > 0 else None,
            exit_available_usd=exit_available,
        )
    best_ask = asks[0][0]
    entry_slippage = ((entry_vwap / best_ask - 1) * Decimal('10000')).quantize(Decimal('0.000001'))
    sell_source = exit_book if exit_book is not None else book
    try:
        exit_bids = _levels(sell_source.get('bids'), 'bids')
    except ValueError as exc:
        return _result(INVALID_BOOK, notional, funding, str(exc),
                       {'entry_levels_used': entry_used}, entry_vwap=entry_vwap,
                       entry_available_usd=entry_available, exit_available_usd=exit_available)
    if not exit_bids:
        return _result(
            NOT_EXECUTABLE, notional, funding, 'insufficient_exit_liquidity',
            {'entry_levels_used': entry_used},
            quantity=entry_qty, entry_vwap=entry_vwap,
            entry_available_usd=entry_available, exit_available_usd=exit_available,
        )
    sold_qty, proceeds, exit_vwap, exit_used, remaining_qty = _sell(exit_bids, entry_qty)
    best_bid = exit_bids[0][0]
    exit_slippage = (
        ((best_bid - exit_vwap) / best_bid * Decimal('10000')).quantize(Decimal('0.000001'))
        if sold_qty else _ZERO
    )
    fees = (notional + proceeds) * fee_rate / Decimal('10000')
    diagnostics = {
        'entry_levels_used': entry_used,
        'exit_levels_used': exit_used,
        'entry_remaining_usd': str(remaining_usd),
        'exit_remaining_quantity': str(remaining_qty),
        'best_ask': str(asks[0][0]),
        'best_bid': str(best_bid),
    }
    common = dict(
        quantity=entry_qty, entry_vwap=entry_vwap, exit_vwap=exit_vwap,
        entry_available_usd=entry_available, exit_available_usd=exit_available,
        entry_slippage_bps=entry_slippage, exit_slippage_bps=exit_slippage,
        fees_usd=fees,
    )
    if sold_qty <= 0:
        return _result(
            NOT_EXECUTABLE, notional, funding, 'insufficient_exit_liquidity',
            diagnostics, **common,
        )
    if remaining_qty > _TOLERANCE:
        return _result(
            PARTIALLY_EXECUTABLE, notional, funding, 'insufficient_exit_liquidity',
            diagnostics, **common,
        )
    net_pnl = proceeds - notional - fees - funding
    return _result(
        EXECUTABLE, notional, funding, '', diagnostics,
        net_pnl_usd=net_pnl, **common,
    )
