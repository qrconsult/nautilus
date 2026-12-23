"""Нормализация стакана и метрики ликвидности LIQUIDITY_HUNTER."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from math import exp


class BookError(ValueError):
    pass


def _dec(value) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise BookError('invalid number') from exc
    if not number.is_finite():
        raise BookError('non-finite number')
    return number


class NormalizedBook:
    """Снимок стакана с уровнями, отсортированными от лучшей цены."""

    def __init__(self, bids, asks):
        self.bids = self._normalize(bids, descending=True)
        self.asks = self._normalize(asks, descending=False)
        if self.bids and self.asks and self.bids[0][0] >= self.asks[0][0]:
            raise BookError('crossed book')

    @staticmethod
    def _normalize(rows, *, descending: bool):
        out = []
        for row in rows or []:
            if not isinstance(row, (list, tuple)) or len(row) < 2:
                raise BookError('invalid level')
            price, size = _dec(row[0]), _dec(row[1])
            if price <= 0 or size <= 0:
                raise BookError('non-positive level')
            out.append((price, size))
        out.sort(key=lambda item: item[0], reverse=descending)
        return out

    @classmethod
    def from_dict(cls, book: dict):
        if not isinstance(book, dict):
            raise BookError('book must be a dict')
        return cls(book.get('bids') or [], book.get('asks') or [])

    @property
    def best_bid(self) -> Decimal | None:
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self) -> Decimal | None:
        return self.asks[0][0] if self.asks else None

    @property
    def mid(self) -> Decimal | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return (self.best_bid + self.best_ask) / 2

    @property
    def spread(self) -> Decimal | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return self.best_ask - self.best_bid

    @property
    def spread_bps(self) -> Decimal | None:
        mid = self.mid
        if not mid or mid <= 0 or self.spread is None:
            return None
        return self.spread / mid * 10000

    def _within(self, rows, side: str, bps: float):
        if side == 'bid':
            best = self.best_bid
            if best is None:
                return []
            threshold = self.mid * (1 - Decimal(str(bps)) / Decimal('10000'))
            return [(p, q) for p, q in rows if p >= threshold]
        best = self.best_ask
        if best is None:
            return []
        threshold = self.mid * (1 + Decimal(str(bps)) / Decimal('10000'))
        return [(p, q) for p, q in rows if p <= threshold]

    def depth_bid(self, bps: float = 50) -> Decimal:
        return sum((price * size for price, size in self._within(self.bids, 'bid', bps)), Decimal('0'))

    def depth_ask(self, bps: float = 50) -> Decimal:
        return sum((price * size for price, size in self._within(self.asks, 'ask', bps)), Decimal('0'))

    def depth_ratio(self, bps: float = 50) -> float:
        ask = self.depth_ask(bps)
        if ask <= 0:
            return float('inf') if self.depth_bid(bps) > 0 else 1.0
        return float(self.depth_bid(bps) / ask)

    def order_book_imbalance(self, bps: float = 50) -> float:
        bids = sum((price * size for price, size in self._within(self.bids, 'bid', bps)), Decimal('0'))
        asks = sum((price * size for price, size in self._within(self.asks, 'ask', bps)), Decimal('0'))
        total = bids + asks
        return float((bids - asks) / total) if total else 0.0

    def weighted_order_book_imbalance(self, lam: float = 0.01) -> float:
        mid = self.mid
        if not mid or mid <= 0:
            return 0.0
        def weighted(rows):
            total = Decimal('0')
            for price, size in rows:
                distance_bps = float(abs(price - mid) / mid * 10000)
                total += price * size * Decimal(str(exp(-float(lam) * distance_bps)))
            return total
        bids, asks = weighted(self.bids), weighted(self.asks)
        total = bids + asks
        return float((bids - asks) / total) if total else 0.0

    def microprice(self) -> Decimal | None:
        if not self.bids or not self.asks:
            return None
        bid_qty, ask_qty = self.bids[0][1], self.asks[0][1]
        denom = bid_qty + ask_qty
        if denom <= 0:
            return None
        return (self.best_ask * bid_qty + self.best_bid * ask_qty) / denom

    def microprice_pressure(self) -> float | None:
        mid = self.mid
        micro = self.microprice()
        if not mid or micro is None:
            return None
        return float((micro - mid) / mid)

    def depletion(self, previous: 'NormalizedBook', side: str, bps: float = 50) -> float | None:
        if previous is None:
            return None
        old = previous.depth_bid(bps) if side == 'bid' else previous.depth_ask(bps)
        new = self.depth_bid(bps) if side == 'bid' else self.depth_ask(bps)
        if old <= 0:
            return None
        return float((old - new) / old)

    def replenishment(self, previous: 'NormalizedBook', side: str, bps: float = 50) -> float | None:
        if previous is None:
            return None
        old = previous.depth_bid(bps) if side == 'bid' else previous.depth_ask(bps)
        new = self.depth_bid(bps) if side == 'bid' else self.depth_ask(bps)
        if old <= 0:
            return None
        return float((new - old) / old)

    def to_execution_book(self, *, received_at, exchange_timestamp=None,
                          sequence=None, update_id=None, is_valid=True,
                          invalid_reason='') -> dict:
        return {
            'bids': [[str(p), str(q)] for p, q in self.bids],
            'asks': [[str(p), str(q)] for p, q in self.asks],
            'received_at': received_at,
            'exchange_timestamp': exchange_timestamp,
            'sequence': sequence,
            'update_id': update_id,
            'snapshot_type': 'RECONSTRUCTED',
            'is_valid': is_valid,
            'invalid_reason': invalid_reason,
        }


def order_flow_imbalance(quotes: list[tuple]) -> tuple[float, float | None]:
    """OFI и NOFI по последовательности (bid_price, bid_size, ask_price, ask_size)."""
    if len(quotes) < 2:
        return 0.0, None
    ofi = 0.0
    gross = 0.0
    previous = None
    for quote in quotes:
        if not isinstance(quote, (tuple, list)) or len(quote) != 4:
            continue
        pb, qb, pa, qa = [float(v) for v in quote]
        if previous is not None:
            ppb, pqb, ppa, pqa = previous
            if pb > ppb:
                eb = qb
            elif pb == ppb:
                eb = qb - pqb
            else:
                eb = -pqb
            if pa < ppa:
                ea = -qa
            elif pa == ppa:
                ea = -(qa - pqa)
            else:
                ea = pqa
            ofi += eb + ea
            gross += abs(eb) + abs(ea)
        previous = (pb, qb, pa, qa)
    return ofi, (ofi / gross if gross > 0 else None)
