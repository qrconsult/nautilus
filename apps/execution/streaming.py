"""Realtime execution streams built on CCXT Pro WebSockets.

The REST scheduler is deliberately kept as the source of truth for candles,
funding and periodic reconciliation. This module adds a fast path for events
where a five-minute delay is unacceptable:

* public tickers -> PAPER stop/take-profit/trailing handling;
* private order updates -> exchange-side stop fills and local order state.

Safety rules:
- public price ticks never create orders;
- LIVE positions are never closed locally by a price tick. The exchange-side
  reduce-only stop is authoritative; the private order stream only mirrors its
  fill into the local database;
- the private stream requires API keys and refuses real-money accounts unless
  ``LIVE_TRADING_CONFIRM=YES`` is set (same guard as ExchangeGateway).

Docs: https://docs.ccxt.com/#/ccxt.pro
"""

import asyncio
import logging
import time
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from django.db.models import Q

from asgiref.sync import sync_to_async
from django.utils import timezone

from apps.core.models import SystemHeartbeat
from apps.exchanges.models import TradingPair
from apps.execution.exchange_gateway import real_trading_allowed
from apps.execution.models import Order, Position, ReconciliationEvent
from apps.execution.services import ExecutionEngine

logger = logging.getLogger(__name__)

HEARTBEAT_INTERVAL_SECONDS = 10
EMPTY_SYMBOL_RETRY_SECONDS = 5
CLOSE_ORDER_TYPES = {'STOP_MARKET', 'TAKE_PROFIT_MARKET'}


class StreamUnavailable(Exception):
    """Realtime stream cannot be started safely (missing ccxt.pro/keys/guard)."""


def _to_decimal(value):
    if value is None or value == '':
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def build_pro_exchange(account, require_credentials: bool = False):
    """Build a CCXT Pro exchange for public or private streaming.

    Public streams (tickers) do not need keys. Private streams (orders,
    positions, balance) do; real-money private streams also need the explicit
    LIVE_TRADING_CONFIRM guard.
    """
    try:
        import ccxt.pro as ccxtpro
    except ImportError as exc:  # pragma: no cover - dependency is installed in prod
        raise StreamUnavailable(
            "ccxt.pro недоступен. Установите актуальный пакет ccxt."
        ) from exc

    exchange_class = getattr(ccxtpro, account.exchange_id, None)
    if exchange_class is None:
        raise StreamUnavailable(f"Биржа '{account.exchange_id}' не поддерживается CCXT Pro.")

    if require_credentials:
        if not account.api_key or not account.api_secret:
            raise StreamUnavailable(
                f"У аккаунта '{account.name}' нет API-ключей для private user stream."
            )
        if not account.is_testnet and not real_trading_allowed():
            raise StreamUnavailable(
                "Private stream для реального аккаунта заблокирован: "
                "установите LIVE_TRADING_CONFIRM=YES."
            )

    config = {
        'enableRateLimit': True,
        'options': {'defaultType': 'swap'},
    }
    # Public ticker streams must not carry trading credentials. They are only
    # attached for the private order stream.
    if require_credentials:
        config['apiKey'] = account.api_key
        config['secret'] = account.api_secret
        if account.api_password:
            config['password'] = account.api_password

    exchange = exchange_class(config)
    if account.is_testnet:
        try:
            exchange.set_sandbox_mode(True)
        except Exception as exc:  # pragma: no cover - exchange-specific
            logger.warning("[%s] sandbox mode недоступен: %s", account.exchange_id, exc)
    return exchange


def resolve_stream_symbols(account, explicit=None) -> list[str]:
    """Symbols to subscribe to.

    Explicit ``--symbols`` wins. Otherwise open positions are watched; if there
    are none, active pairs are used so the stream can start before the first
    trade. Invalid/duplicate symbols are de-duplicated without hiding errors
    from CCXT (the runner reconnects and reports them).
    """
    if explicit:
        result = []
        for symbol in explicit:
            symbol = str(symbol).strip()
            if symbol and symbol not in result:
                result.append(symbol)
        return result

    open_symbols = list(
        Position.objects.filter(account=account, status='OPEN')
        .values_list('pair__symbol', flat=True)
    )
    if open_symbols:
        return sorted({s for s in open_symbols if s})

    return sorted(set(
        TradingPair.objects.filter(exchange=account, is_active=True)
        .order_by('symbol')
        .values_list('symbol', flat=True)
    ))


class RealtimeMonitor:
    """Pure(ish) event handlers shared by the async runners and tests."""

    @classmethod
    def open_symbols(cls, account, modes=None) -> list[str]:
        qs = Position.objects.filter(account=account, status='OPEN').select_related('pair')
        if modes:
            qs = qs.filter(mode__in=modes)
        return sorted({p.pair.symbol for p in qs if p.pair_id})

    @classmethod
    def handle_ticker(cls, account, ticker: dict) -> list[str]:
        """Process one public ticker.

        PAPER positions use the full local stop/TP/trailing engine. LIVE
        positions only get an updated mark price; their stop is already on the
        exchange and will be reconciled by the private order stream.
        """
        symbol = ticker.get('symbol')
        price = _to_decimal(
            ticker.get('last') or ticker.get('close') or ticker.get('mark')
        )
        if not symbol or price is None or price <= 0:
            return []

        open_qs = Position.objects.filter(
            account=account, status='OPEN', pair__symbol=symbol,
        )
        if not open_qs.exists():
            return []

        updates = []
        if open_qs.filter(mode__in=('PAPER', 'MANUAL')).exists():
            updates = ExecutionEngine.update_positions_trailing(
                account, {symbol: price}, modes={'PAPER', 'MANUAL'},
            )

        for pos in open_qs.filter(mode='LIVE'):
            if pos.side == 'LONG':
                pos.unrealized_pnl = (
                    (price - pos.entry_price) * pos.size
                    + Decimal(str(pos.funding_paid or 0))
                )
            else:
                pos.unrealized_pnl = (
                    (pos.entry_price - price) * pos.size
                    + Decimal(str(pos.funding_paid or 0))
                )
            pos.current_price = price
            pos.save(update_fields=['current_price', 'unrealized_pnl'])
        return updates

    @classmethod
    def handle_order_update(cls, account, raw_order: dict) -> list[str]:
        """Mirror one private order update into local state.

        The critical case is a filled exchange-side stop: the exchange has
        already closed the position, so finalization is called with
        ``exchange_already_closed=True``. The same update is idempotent.
        """
        if not isinstance(raw_order, dict):
            return []

        order = cls._find_local_order(account, raw_order)
        if order is None:
            return []

        new_status = _order_status(raw_order)
        # Never downgrade a terminal local status on a replayed/stale update.
        if new_status == 'NEW' and order.status != 'NEW':
            return []
        # A previously-filled close order is a no-op only when the position is
        # already closed. If a process died between marking the order and
        # finalizing the position, a retry must be able to finish the job.
        if (
            new_status == 'FILLED'
            and order.status == 'FILLED'
            and (order.position is None or order.position.status != 'OPEN')
        ):
            return []

        filled = _to_decimal(raw_order.get('filled'))
        average = _to_decimal(raw_order.get('average') or raw_order.get('price'))
        fee = _to_decimal((raw_order.get('fee') or {}).get('cost'))

        pos = order.position
        terminal_close_update = (
            new_status in ('FILLED', 'CANCELLED')
            and order.order_type in CLOSE_ORDER_TYPES
            and pos is not None
            and pos.status == 'OPEN'
        )
        if terminal_close_update and (
            filled is None or filled <= 0 or filled > Decimal(str(pos.size))
        ):
            ReconciliationEvent.objects.create(
                account=account,
                kind='RECONCILIATION_UNVERIFIED',
                severity='CRITICAL',
                symbol=pos.pair.symbol,
                message=(
                    f"User stream прислал {new_status} для {order.order_type} "
                    f"без корректного filled ({filled}); позиция оставлена открытой."
                ),
            )
            return []
        is_closing_fill = (
            new_status in ('FILLED', 'CANCELLED')
            and order.order_type in CLOSE_ORDER_TYPES
            and pos is not None
            and pos.status == 'OPEN'
            and filled is not None
            and filled > 0
        )
        if (
            new_status == 'FILLED'
            and order.status == 'FILLED'
            and pos is not None
            and pos.status == 'OPEN'
            and filled is not None
            and filled < Decimal(str(order.amount))
            and filled <= Decimal(str(order.filled_amount or 0))
        ):
            return []
        if is_closing_fill:
            if filled is None or filled <= 0 or filled > Decimal(str(pos.size)):
                ReconciliationEvent.objects.create(
                    account=account,
                    kind='RECONCILIATION_UNVERIFIED',
                    severity='CRITICAL',
                    symbol=pos.pair.symbol,
                    message=(
                        f"User stream прислал FILLED для {order.order_type} "
                        f"без корректного filled ({filled}); позиция оставлена открытой."
                    ),
                )
                return []
            exit_price = (
                average
                or _to_decimal(raw_order.get('stopPrice'))
                or pos.current_price
                or pos.entry_price
            )
            if filled < Decimal(str(pos.size)):
                pnl = ExecutionEngine._record_partial_live_close(
                    pos, order, filled, Decimal(str(exit_price)), fee,
                )
                ReconciliationEvent.objects.create(
                    account=account,
                    kind='STREAM_FILL',
                    severity='WARNING',
                    symbol=pos.pair.symbol,
                    message=(
                        f"User stream частично закрыл {filled} {pos.pair.symbol}; "
                        f"остаток {pos.size}, PnL {pnl}."
                    ),
                )
                return [f"{pos.pair.symbol}: partial exchange fill {filled}, remaining {pos.size}"]
            ExecutionEngine.finalize_close(
                pos,
                Decimal(str(exit_price)),
                reason=f"Exchange-side {order.order_type} fill",
                order_type=order.order_type,
                exchange_order_id=order.exchange_order_id or str(raw_order.get('id') or ''),
                exchange_already_closed=True,
                closing_order=order,
                exit_fee=fee,
            )
            # Prefer the exchange-reported values over locally estimated fees.
            if filled is not None:
                order.filled_amount = filled
            if average is not None:
                order.average_price = average
            if fee is not None:
                order.fee = fee
            order.save(update_fields=['filled_amount', 'average_price', 'fee'])

            ReconciliationEvent.objects.create(
                account=account,
                kind='STREAM_FILL',
                severity='WARNING',
                symbol=pos.pair.symbol,
                message=(
                    f"{order.order_type} филл {pos.side} {pos.pair.symbol} "
                    f"по {exit_price}; локальная позиция закрыта по данным user stream."
                ),
            )
            logger.warning(
                "Realtime user stream: %s %s closed by exchange order %s at %s",
                pos.side, pos.pair.symbol, order.exchange_order_id or raw_order.get('id'),
                exit_price,
            )
            return [f"{pos.side} {pos.pair.symbol}: exchange fill at {exit_price}"]

        # Non-closing update: mirror order state. A cancelled exchange stop while
        # the position is still open is a critical protection failure.
        order.status = new_status
        update_fields = ['status']
        if filled is not None:
            order.filled_amount = filled
            update_fields.append('filled_amount')
        if average is not None:
            order.average_price = average
            update_fields.append('average_price')
        if fee is not None:
            order.fee = fee
            update_fields.append('fee')
        order.save(update_fields=update_fields)

        if (
            new_status in ('CANCELLED', 'REJECTED')
            and order.order_type in CLOSE_ORDER_TYPES
            and pos is not None
            and pos.status == 'OPEN'
        ):
            recent = ReconciliationEvent.objects.filter(
                account=account,
                kind='STOP_FAILURE',
                symbol=pos.pair.symbol,
                resolved=False,
                created_at__gte=timezone.now() - timedelta(hours=1),
            ).exists()
            if not recent:
                ReconciliationEvent.objects.create(
                    account=account,
                    kind='STOP_FAILURE',
                    severity='CRITICAL',
                    symbol=pos.pair.symbol,
                    message=(
                        f"Биржевой {order.order_type} {order.exchange_order_id or order.id} "
                        f"перешёл в {new_status}, а позиция ещё открыта. "
                        f"Требуется немедленная проверка защиты."
                    ),
                )
            logger.critical(
                "Realtime user stream: protective order %s for %s is %s while position is OPEN",
                order.exchange_order_id or order.id, pos.pair.symbol, new_status,
            )
            return [f"{pos.pair.symbol}: protective order {new_status} — position still open"]
        return []

    @staticmethod
    def _find_local_order(account, raw_order: dict):
        exchange_id = str(raw_order.get('id') or '')
        client_id = raw_order.get('clientOrderId') or raw_order.get('client_order_id')
        base = Order.objects.select_related('position__pair', 'position__account').filter(
            Q(position__account=account) | Q(account=account),
        )
        order = None
        if exchange_id:
            order = base.filter(exchange_order_id=exchange_id).first()
        if order is None and client_id:
            order = base.filter(client_order_id=str(client_id)).first()
        return order


def _order_status(raw_order: dict) -> str:
    status = str(raw_order.get('status') or '').lower()
    if status in ('closed', 'filled'):
        return 'FILLED'
    if status in ('canceled', 'cancelled', 'expired'):
        return 'CANCELLED'
    if status == 'rejected':
        return 'REJECTED'
    return 'NEW'


async def _touch_heartbeat(name: str, state: str, details: dict):
    await sync_to_async(SystemHeartbeat.objects.update_or_create)(
        name=name,
        defaults={
            'last_seen': timezone.now(),
            'details': {'state': state, **details},
        },
    )


def _iter_tickers(tickers):
    if isinstance(tickers, dict):
        return tickers.values()
    return tickers or []


def _iter_orders(orders):
    if isinstance(orders, dict):
        return [orders]
    return orders or []


async def run_price_stream(
    account,
    symbols=None,
    min_interval: float = 1.0,
    reconnect_delay: float = 5.0,
):
    """Watch public tickers and drive PAPER stop/trailing logic."""
    heartbeat_name = f"price_stream:{account.id}"
    exchange = None
    last_heartbeat = 0.0
    last_tick: dict[str, float] = {}
    last_symbol = None
    ticks = 0

    try:
        while True:
            try:
                if exchange is None:
                    exchange = build_pro_exchange(account)
                    await exchange.load_markets()

                watch_symbols = await sync_to_async(resolve_stream_symbols)(account, symbols)
                if not watch_symbols:
                    await _touch_heartbeat(
                        heartbeat_name, 'waiting',
                        {'mode': 'price', 'reason': 'no symbols'},
                    )
                    await asyncio.sleep(EMPTY_SYMBOL_RETRY_SECONDS)
                    continue

                tickers = await exchange.watch_tickers(watch_symbols)
                now = time.monotonic()
                for ticker in _iter_tickers(tickers):
                    symbol = ticker.get('symbol')
                    if not symbol:
                        continue
                    if now - last_tick.get(symbol, 0.0) < min_interval:
                        continue
                    last_tick[symbol] = now
                    last_symbol = symbol
                    updates = await sync_to_async(RealtimeMonitor.handle_ticker)(account, ticker)
                    ticks += 1
                    for update in updates:
                        logger.info("[Realtime PAPER] %s", update)

                if now - last_heartbeat >= HEARTBEAT_INTERVAL_SECONDS:
                    last_heartbeat = now
                    await _touch_heartbeat(
                        heartbeat_name, 'ok',
                        {
                            'mode': 'price',
                            'symbols': len(watch_symbols),
                            'ticks': ticks,
                            'last_symbol': last_symbol,
                        },
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("Price stream error: %s", exc)
                await _touch_heartbeat(
                    heartbeat_name, 'reconnecting',
                    {'mode': 'price', 'error': str(exc)[:500]},
                )
                if exchange is not None:
                    try:
                        await exchange.close()
                    except Exception:
                        pass
                    exchange = None
                await asyncio.sleep(reconnect_delay)
    finally:
        if exchange is not None:
            try:
                await exchange.close()
            except Exception:
                pass
        await _touch_heartbeat(heartbeat_name, 'stopped', {'mode': 'price', 'ticks': ticks})


async def run_user_stream(
    account,
    symbols=None,
    reconnect_delay: float = 5.0,
):
    """Watch private order updates and mirror exchange-side stop fills."""
    heartbeat_name = f"user_stream:{account.id}"
    exchange = build_pro_exchange(account, require_credentials=True)
    last_heartbeat = 0.0
    events = 0

    try:
        await exchange.load_markets()
        while True:
            try:
                watch_symbols = await sync_to_async(resolve_stream_symbols)(account, symbols)
                # Bybit/Binance support watching all orders; fall back to one
                # symbol when the exchange requires it.
                if len(watch_symbols) == 1:
                    orders = await exchange.watch_orders(watch_symbols[0])
                else:
                    orders = await exchange.watch_orders()

                for raw_order in _iter_orders(orders):
                    updates = await sync_to_async(RealtimeMonitor.handle_order_update)(
                        account, raw_order,
                    )
                    events += len(updates)
                    for update in updates:
                        logger.warning("[Realtime USER] %s", update)

                now = time.monotonic()
                if now - last_heartbeat >= HEARTBEAT_INTERVAL_SECONDS:
                    last_heartbeat = now
                    await _touch_heartbeat(
                        heartbeat_name, 'ok',
                        {'mode': 'user', 'events': events, 'symbols': len(watch_symbols)},
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("User stream error: %s", exc)
                await _touch_heartbeat(
                    heartbeat_name, 'reconnecting',
                    {'mode': 'user', 'error': str(exc)[:500]},
                )
                try:
                    await exchange.close()
                except Exception:
                    pass
                await asyncio.sleep(reconnect_delay)
                exchange = build_pro_exchange(account, require_credentials=True)
                await exchange.load_markets()
    finally:
        try:
            await exchange.close()
        except Exception:
            pass
        await _touch_heartbeat(heartbeat_name, 'stopped', {'mode': 'user', 'events': events})


async def run_streams(
    account,
    mode: str = 'both',
    symbols=None,
    min_interval: float = 1.0,
    duration: float = 0.0,
    reconnect_delay: float = 5.0,
):
    """Run price and/or user streams for one account."""
    mode = (mode or 'both').lower()
    if mode not in ('price', 'user', 'both'):
        raise StreamUnavailable("mode должен быть price, user или both")

    tasks = []
    if mode in ('price', 'both'):
        tasks.append(asyncio.create_task(run_price_stream(
            account, symbols=symbols, min_interval=min_interval,
            reconnect_delay=reconnect_delay,
        )))

    if mode in ('user', 'both'):
        if not account.api_key or not account.api_secret:
            if mode == 'user':
                raise StreamUnavailable(
                    f"У аккаунта '{account.name}' нет API-ключей для --mode user."
                )
            logger.warning(
                "User stream пропущен: у аккаунта '%s' нет API-ключей. "
                "Запускаю только public price stream.",
                account.name,
            )
        else:
            tasks.append(asyncio.create_task(run_user_stream(
                account, symbols=symbols, reconnect_delay=reconnect_delay,
            )))

    if not tasks:
        raise StreamUnavailable("Не выбрано ни одного доступного потока.")

    try:
        if duration and duration > 0:
            done, pending = await asyncio.wait(tasks, timeout=duration)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                exc = task.exception()
                if exc:
                    raise exc
        else:
            await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
