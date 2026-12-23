"""Потоковые примитивы рыночных данных Bybit: стакан и лента сделок.

Модуль не открывает сетевых соединений и ничего не пишет в БД. Он принимает
разобранные сообщения WebSocket, проверяет последовательность стакана и
считает признаки по окнам сделок.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from statistics import median


def _decimal(value) -> Decimal:
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError('non-finite number')
    return number


def _ms_to_dt(value) -> datetime | None:
    if value is None or value == '':
        return None
    return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc)


def _parse_levels(raw, *, delta: bool) -> dict[Decimal, Decimal]:
    if not isinstance(raw, list):
        raise ValueError('levels must be a list')
    levels: dict[Decimal, Decimal] = {}
    for row in raw:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            raise ValueError('invalid level')
        price, size = _decimal(row[0]), _decimal(row[1])
        if price <= 0 or size < 0 or (not delta and size == 0):
            raise ValueError('invalid level size')
        if size == 0:
            levels[price] = Decimal('0')
        else:
            levels[price] = size
    return levels


class LocalOrderBook:
    """Локальная реконструкция стакана из snapshot/delta сообщений."""

    def __init__(self, symbol: str):
        self.symbol = symbol
        self.bids: dict[Decimal, Decimal] = {}
        self.asks: dict[Decimal, Decimal] = {}
        self.update_id: int | None = None
        self.sequence: int | None = None
        self.exchange_timestamp: datetime | None = None
        self.received_at: datetime | None = None
        self.is_valid = False
        self.invalid_reason = ''
        self.snapshot_type = 'WS_SNAPSHOT'

    def _invalidate(self, reason: str) -> bool:
        self.is_valid = False
        self.invalid_reason = reason
        return False

    def apply_message(self, message: dict, received_at: datetime | None = None) -> bool:
        received_at = received_at or datetime.now(timezone.utc)
        if not isinstance(message, dict) or not isinstance(message.get('data'), dict):
            return self._invalidate('invalid_message')
        topic = str(message.get('topic') or '')
        if topic and not topic.endswith('.' + self.symbol):
            return self._invalidate('wrong_symbol')
        data = message['data']
        if str(data.get('s') or '') != self.symbol:
            return self._invalidate('wrong_symbol')
        kind = str(message.get('type') or '')
        try:
            exchange_ts = _ms_to_dt(data.get('cts') or message.get('ts'))
            if kind == 'snapshot':
                return self._apply_snapshot(data, exchange_ts, received_at)
            if kind == 'delta':
                return self._apply_delta(data, exchange_ts, received_at)
            return self._invalidate('unknown_message_type')
        except (ValueError, InvalidOperation, TypeError, KeyError):
            return self._invalidate('invalid_levels')

    def _apply_snapshot(self, data: dict, exchange_ts: datetime | None, received_at: datetime) -> bool:
        bids = _parse_levels(data.get('b'), delta=False)
        asks = _parse_levels(data.get('a'), delta=False)
        self.bids = bids
        self.asks = asks
        self.update_id = int(data['u'])
        self.sequence = int(data['seq']) if data.get('seq') is not None else None
        self.exchange_timestamp = exchange_ts
        self.received_at = received_at
        self.snapshot_type = 'WS_SNAPSHOT'
        self.is_valid = True
        self.invalid_reason = ''
        return True

    def _apply_delta(self, data: dict, exchange_ts: datetime | None, received_at: datetime) -> bool:
        if not self.is_valid or self.update_id is None:
            return self._invalidate('missing_snapshot')
        update_id = int(data['u'])
        sequence = int(data['seq']) if data.get('seq') is not None else None
        if update_id == 1:
            return self._invalidate('snapshot_required')
        if update_id < self.update_id:
            return self._invalidate('out_of_order_update')
        if update_id == self.update_id:
            return False
        if sequence is not None and self.sequence is not None and sequence < self.sequence:
            return self._invalidate('out_of_order_sequence')
        bids = _parse_levels(data.get('b', []), delta=True)
        asks = _parse_levels(data.get('a', []), delta=True)
        for price, size in bids.items():
            if size == 0:
                self.bids.pop(price, None)
            else:
                self.bids[price] = size
        for price, size in asks.items():
            if size == 0:
                self.asks.pop(price, None)
            else:
                self.asks[price] = size
        self.update_id = update_id
        self.sequence = sequence if sequence is not None else self.sequence
        self.exchange_timestamp = exchange_ts
        self.received_at = received_at
        self.snapshot_type = 'RECONSTRUCTED'
        return True

    def snapshot(self) -> dict:
        return {
            'bids': [[str(price), str(size)] for price, size in sorted(self.bids.items(), reverse=True)],
            'asks': [[str(price), str(size)] for price, size in sorted(self.asks.items())],
            'exchange_timestamp': self.exchange_timestamp,
            'received_at': self.received_at,
            'sequence': self.sequence,
            'update_id': self.update_id,
            'snapshot_type': self.snapshot_type,
            'is_valid': self.is_valid,
            'invalid_reason': self.invalid_reason,
        }


@dataclass(frozen=True)
class Trade:
    ts: datetime
    price: Decimal
    size: Decimal
    side: str
    trade_id: str = ''


class TradeFlow:
    """Окно агрессивных сделок с дедупликацией и CVD."""

    def __init__(self, max_age: timedelta = timedelta(minutes=10)):
        self.max_age = max_age
        self._trades: deque[Trade] = deque()
        self._seen: dict[str, datetime] = {}

    def add(self, trade: Trade) -> bool:
        if trade.side not in ('Buy', 'Sell'):
            raise ValueError('trade side must be Buy or Sell')
        if trade.price <= 0 or trade.size <= 0:
            raise ValueError('trade price and size must be positive')
        if trade.ts.tzinfo is None:
            raise ValueError('trade timestamp must be timezone-aware')
        if trade.trade_id and trade.trade_id in self._seen:
            return False
        self._trades.append(trade)
        if trade.trade_id:
            self._seen[trade.trade_id] = trade.ts
        self._prune(trade.ts)
        return True

    def _prune(self, latest: datetime) -> None:
        cutoff = latest - self.max_age
        while self._trades and self._trades[0].ts < cutoff:
            old = self._trades.popleft()
            if old.trade_id and self._seen.get(old.trade_id) == old.ts:
                self._seen.pop(old.trade_id, None)
        if len(self._seen) > 1000:
            self._seen = {key: ts for key, ts in self._seen.items() if ts >= cutoff}

    def stats(self, window: timedelta, now: datetime) -> dict:
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        start = now - window
        rows = [t for t in self._trades if start < t.ts <= now]
        if not rows:
            return {
                'trades': 0, 'volume_usd': 0.0, 'buy_usd': 0.0, 'sell_usd': 0.0,
                'buy_ratio': 0.0, 'cvd_usd': 0.0, 'vwap': 0.0,
                'price_change_pct': 0.0, 'first_price': None, 'last_price': None,
                'high_price': None, 'low_price': None, 'total_size': 0.0,
                'buy_trades': 0, 'sell_trades': 0, 'avg_trade_usd': 0.0,
                'median_trade_usd': 0.0, 'large_trade_share': 0.0,
            }
        buy_usd = sell_usd = volume = total_size = 0.0
        for t in rows:
            value = float(t.price * t.size)
            volume += value
            total_size += float(t.size)
            if t.side == 'Buy':
                buy_usd += value
            else:
                sell_usd += value
        first_price = float(rows[0].price)
        last_price = float(rows[-1].price)
        values = [float(t.price * t.size) for t in rows]
        return {
            'trades': len(rows),
            'volume_usd': volume,
            'buy_usd': buy_usd,
            'sell_usd': sell_usd,
            'buy_ratio': buy_usd / volume if volume else 0.0,
            'cvd_usd': buy_usd - sell_usd,
            'vwap': volume / total_size if total_size else 0.0,
            'price_change_pct': (last_price / first_price - 1) * 100 if first_price else 0.0,
            'first_price': first_price,
            'last_price': last_price,
            'high_price': max(float(t.price) for t in rows),
            'low_price': min(float(t.price) for t in rows),
            'total_size': total_size,
            'buy_trades': sum(1 for t in rows if t.side == 'Buy'),
            'sell_trades': sum(1 for t in rows if t.side == 'Sell'),
            'avg_trade_usd': volume / len(rows) if rows else 0.0,
            'median_trade_usd': median(values) if values else 0.0,
            'large_trade_share': sum(1 for v in values if v >= 1000) / len(values) if values else 0.0,
        }


def parse_public_trades(message: dict) -> list[dict]:
    if not isinstance(message, dict) or not str(message.get('topic') or '').startswith('publicTrade.'):
        return []
    rows = message.get('data')
    if not isinstance(rows, list):
        return []
    parsed = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        try:
            stamp = _ms_to_dt(row.get('T') or row.get('ts'))
            price = _decimal(row.get('p'))
            size = _decimal(row.get('v'))
            side = str(row.get('S') or '')
            if stamp is None or price <= 0 or size <= 0 or side not in ('Buy', 'Sell'):
                continue
            trade_id = str(row.get('i') or row.get('execId') or row.get('exec_id') or
                           f"{row.get('T')}-{side}-{price}-{size}-{index}")
            parsed.append({'ts': stamp, 'price': price, 'size': size,
                           'side': side, 'trade_id': trade_id})
        except (ValueError, InvalidOperation, TypeError, KeyError):
            continue
    return parsed
