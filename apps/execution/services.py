import logging
import uuid
from datetime import timedelta
from decimal import Decimal, ROUND_DOWN

from django.db import transaction
from django.utils import timezone

from apps.risk.services import RiskManager
from apps.execution.models import Position, Order, ReconciliationEvent
from apps.execution.exchange_gateway import ExchangeGateway, ExchangeGatewayError

logger = logging.getLogger(__name__)


class PartialLiveCloseError(ExchangeGatewayError):
    """The exchange closed part of a LIVE position and the remainder is still open."""


class ExecutionEngine:
    """
    Движок исполнения: Paper Trading и Live Trading (через CCXT-шлюз).

    Возможности:
    - открытие позиции с обязательным стопом (LIVE: реальные биржевые ордера);
    - Take-Profit, Breakeven, Trailing-Stop;
    - учет комиссий, реализованного PnL и баланса аккаунта;
    - синхронизация защитного стопа LIVE-позиции при трейлинге;
    - reconciliation закрытых на бирже позиций.
    """

    TAKER_FEE_PCT = Decimal('0.0005')  # 0.05% Taker Fee
    # PAPER fills are not free: market entry/exit crosses the spread. 5 bp per
    # side is a deliberately conservative default, not a backtest assumption.
    PAPER_SLIPPAGE_PCT = Decimal('0.0005')
    BREAKEVEN_TRIGGER_PCT = Decimal('0.015')  # +1.5% хода -> перенос в безубыток
    TRAILING_STEP_PCT = Decimal('0.010')      # 1% трейлинг от максимума

    @staticmethod
    def _new_client_order_id() -> str:
        # Bybit orderLinkId <= 36 символов; префикс 'cc' (2) + 30 hex = 32.
        return f"cc{uuid.uuid4().hex[:30]}"

    @classmethod
    def calculate_position_size(
        cls,
        account,
        pair,
        entry_price: Decimal,
        stop_price: Decimal,
        policy=None,
        capital_pct: Decimal = Decimal('100'),
    ) -> Decimal:
        """
        Risk-based sizing: размер notional = риск в $ / расстояние до стопа.

        Ограничивается:
        - max_position_pct от баланса (notional cap);
        - max_leverage от баланса;
        - минимальным notional пары.
        Возвращает 0, если после ограничений размер ниже минимума биржи.
        """
        policy = policy or RiskManager.get_active_policy()
        entry_price = Decimal(str(entry_price))
        stop_price = Decimal(str(stop_price))
        balance = Decimal(str(account.balance_usdt or '0'))
        if balance <= 0 or entry_price <= 0 or stop_price <= 0:
            return Decimal('0')
        stop_distance = abs(entry_price - stop_price) / entry_price
        if stop_distance <= 0:
            return Decimal('0')

        allocation_pct = max(Decimal('0'), min(Decimal('100'), Decimal(str(capital_pct))))
        capital = balance * allocation_pct / Decimal('100')
        risk_pct = Decimal(str(policy.max_risk_per_trade_pct)) / Decimal('100')
        risk_budget = capital * risk_pct
        size_usd = risk_budget / stop_distance

        notional_cap = capital * Decimal(str(policy.max_position_pct)) / Decimal('100')
        leverage_cap = capital * Decimal(str(policy.max_leverage))
        size_usd = min(size_usd, notional_cap, leverage_cap)

        min_notional = Decimal(str(pair.min_notional or 0))
        if size_usd < min_notional:
            return Decimal('0')
        return size_usd.quantize(Decimal('0.01'), rounding=ROUND_DOWN)

    # ---------- Открытие позиции ----------

    @classmethod
    def open_position(
        cls,
        account,
        pair,
        side: str,
        size_usd: Decimal,
        entry_price: Decimal,
        stop_loss_price: Decimal,
        take_profit_price: Decimal = None,
        mode: str = 'PAPER',
        trailing_step_r: Decimal | float | None = None,
        strategy_name: str = '',
        leverage: int = 1,
        require_reduce_only_stop: bool = False,
    ) -> Position:
        if mode not in ('PAPER', 'LIVE', 'MANUAL'):
            raise ValueError(f"Неизвестный режим исполнения: {mode}")
        if pair is None:
            raise ValueError("Не указана торговая пара")

        size_usd = Decimal(str(size_usd))
        entry_price = Decimal(str(entry_price))
        stop_loss_price = Decimal(str(stop_loss_price))
        if take_profit_price is not None:
            take_profit_price = Decimal(str(take_profit_price))
        step_r_dec = Decimal(str(trailing_step_r)) if trailing_step_r not in (None, '') else None
        risk_policy = RiskManager.get_active_policy()
        safe_leverage = max(1, min(int(leverage or 1), int(getattr(risk_policy, 'max_leverage', 1) or 1)))

        min_notional = Decimal(str(pair.min_notional or 0))
        if size_usd < min_notional:
            raise ValueError(
                f"Размер позиции ${size_usd} меньше минимального notional ${min_notional} для {pair.symbol}"
            )

        is_safe, reason = RiskManager.validate_new_position(
            account, pair, side, size_usd,
            entry_price=entry_price, stop_price=stop_loss_price,
            require_reduce_only_stop=require_reduce_only_stop,
            mode=mode,
        )
        if not is_safe:
            raise ValueError(f"Отказ Risk Manager: {reason}")

        if mode == 'MANUAL':
            return cls._open_manual(
                account, pair, side, size_usd, entry_price, stop_loss_price,
                take_profit_price, trailing_step_r=step_r_dec, strategy_name=strategy_name,
                leverage=safe_leverage,
            )
        if mode == 'PAPER':
            return cls._open_paper(
                account, pair, side, size_usd, entry_price, stop_loss_price,
                take_profit_price, trailing_step_r=step_r_dec, strategy_name=strategy_name,
                leverage=safe_leverage,
            )
        return cls._open_live(
            account, pair, side, size_usd, entry_price, stop_loss_price, take_profit_price,
            leverage=safe_leverage,
            require_reduce_only_stop=require_reduce_only_stop,
            initial_stop_price=stop_loss_price,
            trailing_step_r=step_r_dec,
            strategy_name=strategy_name or '',
        )

    @classmethod
    def _open_manual(
        cls,
        account,
        pair,
        side,
        size_usd,
        entry_price,
        stop_loss_price,
        take_profit_price,
        trailing_step_r=None,
        strategy_name='',
        leverage: int = 1,
    ) -> Position:
        """Открывает локальный трекинг ручной сделки (без API-запросов на биржу)."""
        size_base = size_usd / entry_price
        fee = size_usd * cls.TAKER_FEE_PCT

        position = Position.objects.create(
            account=account,
            pair=pair,
            mode='MANUAL',
            side=side,
            status='OPEN',
            entry_price=entry_price,
            current_price=entry_price,
            size=size_base,
            leverage=leverage,
            stop_loss_price=stop_loss_price,
            initial_stop_price=stop_loss_price,
            trailing_step_r=trailing_step_r,
            strategy_name=strategy_name or '',
            take_profit_price=take_profit_price,
            unrealized_pnl=-fee,
        )

        Order.objects.create(
            position=position,
            order_type='MARKET',
            side=side,
            status='FILLED',
            price=entry_price,
            amount=size_base,
            filled_amount=size_base,
            average_price=entry_price,
            fee=fee,
        )
        Order.objects.create(
            position=position,
            order_type='STOP_MARKET',
            side='SHORT' if side == 'LONG' else 'LONG',
            status='NEW',
            price=stop_loss_price,
            amount=size_base,
        )
        logger.info(
            f"✅ [MANUAL] Взята ручная позиция {side} {pair.symbol}: Вход={entry_price}, "
            f"Стоп={stop_loss_price}, step_r={trailing_step_r}"
        )
        return position

    @classmethod
    def close_manual_position(cls, pos: Position, exit_price: Decimal | None = None, reason: str = "Ручное закрытие") -> Decimal:
        """Фиксирует закрытие ручной сделки в журнале без запросов к приватному API."""
        if pos.mode != 'MANUAL':
            raise ValueError(f"close_manual_position применим только к MANUAL-позициям (текущий режим: {pos.mode})")
        price = Decimal(str(exit_price)) if exit_price is not None else Decimal(str(pos.current_price or pos.entry_price))
        cls.finalize_close(
            pos, price, reason, order_type='MARKET', apply_slippage=False,
        )
        return price

    @classmethod
    def _open_paper(
        cls,
        account,
        pair,
        side,
        size_usd,
        entry_price,
        stop_loss_price,
        take_profit_price,
        trailing_step_r=None,
        strategy_name='',
        leverage: int = 1,
    ) -> Position:
        slip = cls.PAPER_SLIPPAGE_PCT
        fill_price = (
            entry_price * (Decimal('1') + slip) if side == 'LONG'
            else entry_price * (Decimal('1') - slip)
        )
        if fill_price <= 0:
            fill_price = entry_price
        size_base = size_usd / fill_price
        fee = size_usd * cls.TAKER_FEE_PCT

        position = Position.objects.create(
            account=account,
            pair=pair,
            mode='PAPER',
            side=side,
            status='OPEN',
            entry_price=fill_price,
            current_price=fill_price,
            size=size_base,
            leverage=leverage,
            stop_loss_price=stop_loss_price,
            initial_stop_price=stop_loss_price,
            trailing_step_r=trailing_step_r,
            strategy_name=strategy_name or '',
            take_profit_price=take_profit_price,
            unrealized_pnl=-fee,
        )

        Order.objects.create(
            position=position,
            order_type='MARKET',
            side=side,
            status='FILLED',
            price=fill_price,
            amount=size_base,
            filled_amount=size_base,
            average_price=fill_price,
            fee=fee,
        )
        Order.objects.create(
            position=position,
            order_type='STOP_MARKET',
            side='SHORT' if side == 'LONG' else 'LONG',
            status='NEW',
            price=stop_loss_price,
            amount=size_base,
        )

        logger.info(
            f"✅ [PAPER] Открыта позиция {side} {pair.symbol}: Вход={fill_price}, Стоп={stop_loss_price}"
        )
        return position

    @classmethod
    def _open_live(
        cls,
        account,
        pair,
        side,
        size_usd,
        entry_price,
        stop_loss_price,
        take_profit_price,
        leverage: int = 1,
        require_reduce_only_stop: bool = False,
        initial_stop_price: Decimal | None = None,
        trailing_step_r: Decimal | None = None,
        strategy_name: str = '',
    ) -> Position:
        from apps.exchanges.models import ExchangeAccount

        # Short atomic critical section: lock the account row, re-validate risk,
        # re-check unresolved_entry, prepare the gateway/amount, and persist the
        # entry Order. The lock and the entry Order are committed BEFORE the
        # gateway submit call so that on submit/timeout/unverified errors the
        # unresolved Order survives in the DB and blocks retries (fail-closed
        # invariant).
        with transaction.atomic():
            # Serialize LIVE entries per account: lock the account row so
            # that concurrent requests cannot both pass the unresolved_entry
            # check and submit two real entry orders.
            locked_account = ExchangeAccount.objects.select_for_update().get(pk=account.pk)

            # Re-validate risk AFTER acquiring the lock: a waiting request
            # must not use stale pre-lock risk state (balance, open
            # positions, realized PnL, cooldown).
            is_safe, reason = RiskManager.validate_new_position(
                locked_account, pair, side, size_usd,
                entry_price=entry_price, stop_price=stop_loss_price,
                require_reduce_only_stop=require_reduce_only_stop,
                mode='LIVE',
            )
            if not is_safe:
                raise ValueError(f"Отказ Risk Manager (post-lock): {reason}")

            # Re-check unresolved_entry AFTER lock acquisition so a
            # concurrent entry that committed while we waited is seen.
            # Block either side on the same pair/account until reconciled.
            unresolved_entry = Order.objects.filter(
                account=locked_account,
                symbol=pair.symbol,
                position__isnull=True,
                order_type='MARKET',
                status__in=('NEW', 'FILLED'),
            ).order_by('-created_at').first()
            if unresolved_entry:
                raise ExchangeGatewayError(
                    f"Для {pair.symbol} уже есть входной ордер {unresolved_entry.client_order_id} "
                    "без локальной позиции. Повторный вход заблокирован до reconciliation."
                )

            gateway = ExchangeGateway(locked_account)

            # На деривативах плечо должно быть выставлено ДО ордера: иначе ордер
            # уйдёт с биржевым плечом по умолчанию и риск будет не тем, что расчитан.
            if ':' in str(pair.symbol or '') and int(leverage or 1) > 1:
                from apps.execution.leverage import LeverageService

                if not LeverageService.apply_to_gateway(gateway, pair, leverage):
                    raise ValueError(
                        f"Биржа не поддерживает установку плеча для {pair.symbol}: "
                        f"запрошено {int(leverage)}x."
                    )

            amount = gateway.amount_to_precision(pair.symbol, size_usd / entry_price)
            if amount <= 0:
                raise ValueError(f"Объем позиции после округления равен нулю ({pair.symbol})")
            if amount * entry_price < Decimal(str(pair.min_notional or 0)):
                raise ValueError(
                    f"После округления notional ${amount * entry_price:.2f} меньше минимума "
                    f"${pair.min_notional} для {pair.symbol}. Увеличьте размер или выберите другой инструмент."
                )

            entry_client_id = cls._new_client_order_id()
            entry_order = Order.objects.create(
                account=locked_account,
                symbol=pair.symbol,
                client_order_id=entry_client_id,
                order_type='MARKET',
                side=side,
                status='NEW',
                amount=amount,
            )
        # --- transaction committed: entry Order (status NEW) is now persisted ---

        # Gateway submit OUTSIDE any transaction: on failure the entry Order
        # (status NEW, position__isnull=True) remains in the DB and the
        # unresolved_entry check blocks retries until reconciliation.
        try:
            fill = gateway.open_market_order(
                pair.symbol, side, amount, client_order_id=entry_client_id,
            )
        except ExchangeGatewayError as submit_error:
            # Таймаут/сеть: ордер мог исполниться. Проверяем по clientOrderId,
            # чтобы ретрай не открыл вторую позицию.
            found = gateway.fetch_order_by_client_id(pair.symbol, entry_client_id)
            if not found or str(found.get('status', '')).lower() not in (
                'closed', 'filled', 'canceled', 'cancelled',
            ):
                ReconciliationEvent.objects.create(
                    account=locked_account, kind='RECONCILIATION_UNVERIFIED', severity='CRITICAL',
                    symbol=pair.symbol,
                    message=(
                        f"Не удалось подтвердить результат LIVE-входа {entry_client_id}; "
                        f"повторная отправка заблокирована. Ошибка: {submit_error}"
                    ),
                )
                raise ExchangeGatewayError(
                    f"Результат LIVE-входа {entry_client_id} не подтверждён; "
                    "проверьте биржу и выполните reconciliation."
                ) from submit_error
            fill = gateway._extract_fill(
                found,
                fallback_price=Decimal(str(found.get('average') or found.get('price') or entry_price)),
                symbol=pair.symbol,
            )

        actual_entry = fill.get('price') or gateway.fetch_price(pair.symbol)
        filled_amount = Decimal(str(fill.get('filled') or 0))
        if filled_amount <= 0 or filled_amount > amount:
            ReconciliationEvent.objects.create(
                account=locked_account, kind='RECONCILIATION_UNVERIFIED', severity='CRITICAL',
                symbol=pair.symbol,
                message=f"Некорректный fill входного ордера {entry_client_id}: {filled_amount} из {amount}.",
            )
            raise ExchangeGatewayError(
                f"Биржа подтвердила некорректный объём исполнения {filled_amount} для {pair.symbol}."
            )
        entry_fee = fill.get('fee')
        if entry_fee is None:
            entry_fee = actual_entry * filled_amount * cls.TAKER_FEE_PCT
        entry_order.exchange_order_id = str(fill.get('id') or '')
        entry_order.status = 'FILLED'
        entry_order.price = actual_entry
        entry_order.filled_amount = filled_amount
        entry_order.average_price = actual_entry
        entry_order.fee = entry_fee
        entry_order.save(update_fields=[
            'exchange_order_id', 'status', 'price', 'filled_amount', 'average_price', 'fee',
        ])

        def emergency_close(reason: str):
            ec_client_id = cls._new_client_order_id()
            ec_order = Order.objects.create(
                account=locked_account,
                symbol=pair.symbol,
                client_order_id=ec_client_id,
                order_type='MARKET',
                side='SHORT' if side == 'LONG' else 'LONG',
                status='NEW',
                amount=filled_amount,
            )
            try:
                try:
                    close_fill = gateway.close_market_order(
                        pair.symbol, side, filled_amount,
                        client_order_id=ec_client_id,
                    )
                except ExchangeGatewayError:
                    found_ec = gateway.fetch_order_by_client_id(pair.symbol, ec_client_id)
                    if not found_ec or str(found_ec.get('status') or '').lower() not in (
                        'closed', 'filled',
                    ):
                        raise
                    close_fill = gateway._extract_fill(found_ec, symbol=pair.symbol)
                ec_filled = Decimal(str(close_fill.get('filled') or 0))
                ec_fee = close_fill.get('fee')
                ec_order.exchange_order_id = str(close_fill.get('id') or '')
                ec_order.filled_amount = ec_filled
                ec_order.average_price = close_fill.get('price')
                ec_order.fee = Decimal(str(ec_fee)) if ec_fee is not None else Decimal('0')
                if ec_filled == filled_amount:
                    ec_order.status = 'FILLED'
                ec_order.save(update_fields=[
                    'exchange_order_id', 'filled_amount', 'average_price', 'fee', 'status',
                ])
                if ec_filled == filled_amount:
                    entry_order.status = 'REJECTED'
                    entry_order.save(update_fields=['status'])
                    return True
                close_error = ExchangeGatewayError(
                    f"Биржа аварийно закрыла {ec_filled} из {filled_amount} {pair.symbol}."
                )
                raise close_error
            except ExchangeGatewayError as close_error:
                logger.critical(
                    f"🚨 АВАРИЯ: позиция {side} {pair.symbol} не закрыта после '{reason}': {close_error}"
                )
                ReconciliationEvent.objects.create(
                    account=locked_account, kind='RECONCILIATION_ERROR', severity='CRITICAL',
                    symbol=pair.symbol,
                    message=(
                        f"Не удалось аварийно закрыть вход {entry_client_id} "
                        f"(emergency_close={ec_client_id}) после '{reason}': {close_error}"
                    ),
                )
                return False

        # После фактического филла стоп должен оставаться с правильной стороны
        if side == 'LONG' and stop_loss_price >= actual_entry:
            emergency_close("проскальзывание за стоп")
            raise ValueError(
                f"Проскальзывание: фактический вход {actual_entry} пересёк стоп {stop_loss_price}. Позиция закрыта/не открыта."
            )
        if side == 'SHORT' and stop_loss_price <= actual_entry:
            emergency_close("проскальзывание за стоп")
            raise ValueError(
                f"Проскальзывание: фактический вход {actual_entry} пересёк стоп {stop_loss_price}. Позиция закрыта/не открыта."
            )

        # Защитный стоп на бирже. Если не выставился — аварийно закрываем позицию.
        actual_stop = gateway.price_to_precision(
            pair.symbol, stop_loss_price,
            price_tick=pair.price_tick,
            round_up=side == 'LONG',
        )
        if (side == 'LONG' and actual_stop >= actual_entry) or (
            side == 'SHORT' and actual_stop <= actual_entry
        ):
            emergency_close("округление стопа пересекло фактический вход")
            raise ValueError(
                f"Стоп {actual_stop} после округления оказался за фактическим входом {actual_entry}."
            )
        stop_client_id = cls._new_client_order_id()
        stop_db_order = Order.objects.create(
            position=None,
            account=locked_account,
            symbol=pair.symbol,
            client_order_id=stop_client_id,
            order_type='STOP_MARKET',
            side='SHORT' if side == 'LONG' else 'LONG',
            status='NEW',
            price=actual_stop,
            amount=filled_amount,
        )
        try:
            stop_order = gateway.place_stop_order(
                pair.symbol, side, filled_amount, actual_stop,
                client_order_id=stop_client_id, price_tick=pair.price_tick,
            )
        except ExchangeGatewayError as e:
            found_stop = gateway.fetch_order_by_client_id(pair.symbol, stop_client_id)
            if (
                found_stop
                and found_stop.get('id')
                and str(found_stop.get('status') or '').lower() in (
                    'open', 'new', 'created', 'untriggered',
                )
            ):
                stop_order = {
                    'id': found_stop.get('id'),
                    'price': found_stop.get('stopPrice') or actual_stop,
                    'raw': found_stop,
                }
            else:
                stop_db_order.status = 'REJECTED'
                stop_db_order.save(update_fields=['status'])
                logger.critical(f"🚨 Не удалось выставить стоп для {pair.symbol}, аварийное закрытие: {e}")
                emergency_close("не выставился защитный стоп")
                ReconciliationEvent.objects.create(
                    account=locked_account, kind='STOP_FAILURE', severity='CRITICAL',
                    symbol=pair.symbol, message=f"Защитный стоп не выставлен: {e}",
                )
                raise ValueError(f"Защитный стоп не выставлен, вход отменен: {e}")

        actual_stop = Decimal(str(stop_order.get('price') or actual_stop))
        stop_oid = str(stop_order.get('id') or '')

        try:
            with transaction.atomic():
                position = Position.objects.create(
                    account=locked_account,
                    pair=pair,
                    mode='LIVE',
                    side=side,
                    status='OPEN',
                    entry_price=actual_entry,
                    current_price=actual_entry,
                    size=filled_amount,
                    leverage=leverage,
                    stop_loss_price=actual_stop,
                    initial_stop_price=(
                        initial_stop_price if initial_stop_price is not None else actual_stop
                    ),
                    trailing_step_r=trailing_step_r,
                    strategy_name=strategy_name or '',
                    take_profit_price=take_profit_price,
                    unrealized_pnl=-entry_fee,
                )
                entry_order.position = position
                entry_order.amount = amount
                entry_order.save(update_fields=['position', 'amount'])
                stop_db_order.position = position
                stop_db_order.exchange_order_id = stop_oid
                stop_db_order.price = actual_stop
                stop_db_order.save(update_fields=['position', 'exchange_order_id', 'price'])
        except Exception as db_error:
            # Позиция уже на бирже, но локально не записана — это orphan.
            # Сначала пробуем отменить уже выставленный защитный стоп-ордер,
            # затем аварийно закрываем позицию.
            logger.critical(f"🚨 Ошибка записи LIVE-позиции {pair.symbol}: {db_error}. Аварийное закрытие.")
            if stop_oid:
                try:
                    cancelled = gateway.cancel_order(pair.symbol, stop_oid)
                    if cancelled:
                        stop_db_order.status = 'CANCELLED'
                        stop_db_order.save(update_fields=['status'])
                    else:
                        ReconciliationEvent.objects.create(
                            account=locked_account, kind='STOP_FAILURE', severity='CRITICAL',
                            symbol=pair.symbol,
                            message=(
                                f"Ошибка записи позиции в БД: не удалось отменить биржевой стоп "
                                f"exchange_order_id={stop_oid}, client_order_id={stop_client_id}."
                            ),
                        )
                except Exception as cancel_err:
                    ReconciliationEvent.objects.create(
                        account=locked_account, kind='STOP_FAILURE', severity='CRITICAL',
                        symbol=pair.symbol,
                        message=(
                            f"Ошибка записи позиции в БД: сбой отмены биржевого стопа "
                            f"exchange_order_id={stop_oid}, client_order_id={stop_client_id}: {cancel_err}"
                        ),
                    )
            emergency_close("ошибка записи в БД")
            ReconciliationEvent.objects.create(
                account=locked_account, kind='RECONCILIATION_ERROR', severity='CRITICAL',
                symbol=pair.symbol,
                message=f"Ошибка записи позиции в БД, выполнено аварийное закрытие: {db_error}",
            )
            raise

        logger.warning(
            f"✅ [LIVE {locked_account.exchange_id.upper()}] Открыта позиция {side} {pair.symbol}: "
            f"Вход={actual_entry}, Стоп={actual_stop}, Объем={filled_amount}"
        )
        # Pass the caller's original `account` object (not `locked_account`)
        # so that after sync the caller's in-memory object reflects the
        # synchronized balance. The gateway only needs API credentials,
        # which are identical on both objects.
        cls.sync_live_balance(account)
        return position

    # ---------- Сопровождение позиций ----------

    @classmethod
    def _record_partial_live_close(
        cls, pos: Position, order: Order, filled: Decimal,
        exit_price: Decimal, exit_fee: Decimal | None,
    ) -> Decimal:
        """Realize a partial exchange fill and resize the protected remainder.

        Only local DB writes execute inside ``transaction.atomic()``; network
        calls (balance sync, stop replacement) run strictly AFTER commit so a
        stop/API failure can never roll back an already executed exchange fill.
        """
        old_size = Decimal(str(pos.size))
        filled = Decimal(str(filled))
        if filled <= 0 or filled >= old_size:
            raise ValueError("Для partial close нужен fill больше нуля и меньше остатка позиции.")
        exit_price = Decimal(str(exit_price))
        if exit_fee is None:
            exit_fee = exit_price * filled * cls.TAKER_FEE_PCT
        else:
            exit_fee = Decimal(str(exit_fee))

        with transaction.atomic():
            Position.objects.select_for_update().filter(pk=pos.pk).first()
            ratio = filled / old_size
            entry_order = pos.orders.filter(order_type='MARKET', side=pos.side).order_by('created_at').first()
            total_entry_fee = Decimal(str(entry_order.fee or 0)) if entry_order else (
                Decimal(str(pos.entry_price)) * old_size * cls.TAKER_FEE_PCT
            )
            allocated_entry_fee = total_entry_fee * ratio
            if entry_order:
                entry_order.fee = max(Decimal('0'), total_entry_fee - allocated_entry_fee)
                entry_order.save(update_fields=['fee'])

            if pos.side == 'LONG':
                gross = (exit_price - Decimal(str(pos.entry_price))) * filled
            else:
                gross = (Decimal(str(pos.entry_price)) - exit_price) * filled
            funding_paid = Decimal(str(pos.funding_paid or 0))
            allocated_funding = funding_paid * ratio
            net_pnl = gross - allocated_entry_fee - exit_fee + allocated_funding

            order.status = 'FILLED'
            order.filled_amount = filled
            order.average_price = exit_price
            order.fee = exit_fee
            order.save(update_fields=['status', 'filled_amount', 'average_price', 'fee'])

            pos.size = old_size - filled
            pos.funding_paid = funding_paid - allocated_funding
            pos.realized_pnl = Decimal(str(pos.realized_pnl or 0)) + net_pnl
            mark = Decimal(str(pos.current_price or pos.entry_price))
            if pos.side == 'LONG':
                remaining_gross = (mark - Decimal(str(pos.entry_price))) * pos.size
            else:
                remaining_gross = (Decimal(str(pos.entry_price)) - mark) * pos.size
            remaining_entry_fee = total_entry_fee - allocated_entry_fee
            pos.unrealized_pnl = remaining_gross - remaining_entry_fee + pos.funding_paid
            pos.save(update_fields=['size', 'funding_paid', 'realized_pnl', 'unrealized_pnl'])

            account = pos.account
            account.balance_usdt = Decimal(str(account.balance_usdt or 0)) + net_pnl
            account.save(update_fields=['balance_usdt'])

        # Post-commit external network calls: failures must NOT roll back the fill.
        if pos.mode == 'LIVE':
            cls.sync_live_balance(account)

        try:
            # Replace the exchange stop with one sized to the remaining contracts.
            cls._set_stop(pos, Decimal(str(pos.stop_loss_price)))
        except Exception as stop_err:
            logger.critical(
                f"🚨 Частичное закрытие {pos.pair.symbol} зафиксировано, но перенос стопа не удался: {stop_err}"
            )
            ReconciliationEvent.objects.create(
                account=pos.account, kind='STOP_FAILURE', severity='CRITICAL',
                symbol=pos.pair.symbol,
                message=f"Частичное закрытие зафиксировано, но перенос стопа не удался: {stop_err}",
            )
        return net_pnl

    @classmethod
    def _close_live_position(cls, pos: Position, reason: str, gateway=None) -> Decimal:
        """
        Рыночное закрытие LIVE-позиции с подтверждением филла.
        Локальная запись финализируется только после успешного close.
        """
        gateway = gateway or ExchangeGateway(pos.account)
        close_side = 'SHORT' if pos.side == 'LONG' else 'LONG'

        # Short atomic section: serialize concurrent closes on the Position row
        # and persist/reuse the NEW close_order BEFORE any network call.
        with transaction.atomic():
            locked_pos = Position.objects.select_for_update().select_related('pair', 'account').get(pk=pos.pk)
            if locked_pos.status != 'OPEN':
                raise ExchangeGatewayError(
                    f"Позиция {locked_pos.pair.symbol} уже закрыта (status={locked_pos.status})."
                )
            existing = Order.objects.filter(
                position=locked_pos,
                order_type='MARKET',
                side=close_side,
                status='NEW',
            ).order_by('-id').first()
            if existing is not None:
                close_order = existing
                was_existing = True
            else:
                close_client_id = cls._new_client_order_id()
                close_order = Order.objects.create(
                    position=locked_pos,
                    account=locked_pos.account,
                    symbol=locked_pos.pair.symbol,
                    client_order_id=close_client_id,
                    order_type='MARKET',
                    side=close_side,
                    status='NEW',
                    amount=locked_pos.size,
                )
                was_existing = False

        if was_existing:
            found = gateway.fetch_order_by_client_id(locked_pos.pair.symbol, close_order.client_order_id)
            if not found:
                raise ExchangeGatewayError(
                    f"Не удалось проверить ранее отправленное закрытие {close_order.client_order_id}; "
                    "повторная отправка заблокирована во избежание дубля."
                )
            fill = gateway._extract_fill(found, symbol=locked_pos.pair.symbol)
        else:
            close_client_id = close_order.client_order_id
            try:
                fill = gateway.close_market_order(
                    locked_pos.pair.symbol, locked_pos.side, locked_pos.size,
                    client_order_id=close_client_id,
                )
            except ExchangeGatewayError:
                found = gateway.fetch_order_by_client_id(locked_pos.pair.symbol, close_client_id)
                if not found or str(found.get('status') or '').lower() not in (
                    'closed', 'filled', 'canceled', 'cancelled', 'expired',
                ):
                    raise
                fill = gateway._extract_fill(found, symbol=locked_pos.pair.symbol)
        close_order.exchange_order_id = str(fill.get('id') or '')
        close_order.filled_amount = Decimal(str(fill.get('filled') or 0))
        close_order.average_price = fill.get('price')
        close_order.fee = Decimal(str(fill['fee'])) if fill.get('fee') is not None else Decimal('0')
        if close_order.filled_amount == Decimal(str(pos.size)):
            close_order.status = 'FILLED'
        close_order.save(update_fields=[
            'exchange_order_id', 'filled_amount', 'average_price', 'fee', 'status',
        ])
        filled_amount = Decimal(str(fill.get('filled') or 0))
        if filled_amount != Decimal(str(pos.size)):
            if 0 < filled_amount < Decimal(str(pos.size)):
                exit_price = Decimal(str(fill.get('price') or pos.current_price or pos.entry_price))
                self_pnl = cls._record_partial_live_close(
                    pos, close_order, filled_amount, exit_price, fill.get('fee'),
                )
                ReconciliationEvent.objects.create(
                    account=pos.account, kind='STREAM_FILL', severity='WARNING',
                    symbol=pos.pair.symbol,
                    message=(
                        f"Частично закрыто {filled_amount} из {pos.size + filled_amount} "
                        f"{pos.pair.symbol} по {exit_price}; остаток {pos.size}. "
                        f"Реализованный PnL: {self_pnl}."
                    ),
                )
                raise PartialLiveCloseError(
                    f"Биржа частично закрыла {filled_amount}; позиция открыта с остатком {pos.size}."
                )
            raise ExchangeGatewayError(
                f"Биржа закрыла {filled_amount} из {pos.size} {pos.pair.symbol}; "
                "позиция оставлена открытой для сверки."
            )
        exit_price = fill.get('price') or pos.current_price or pos.entry_price
        cls.finalize_close(
            pos, Decimal(str(exit_price)), reason, order_type='MARKET',
            exchange_order_id=str(fill.get('id') or ''),
            exchange_already_closed=True,
            closing_order=close_order,
            exit_fee=fill.get('fee'),
        )
        return Decimal(str(exit_price))

    @classmethod
    def update_positions_trailing(
        cls, account, current_prices: dict, modes: set[str] | None = None,
    ) -> list[str]:
        """
        Сопровождение открытых позиций:
        - Take-Profit: закрытие при достижении цели;
        - Stop-Loss: закрытие при пробое стопа;
        - Breakeven: при +1.5% стоп переносится на цену входа;
        - Trailing: далее стоп тянется на 1% за ценой;
        - LIVE: защитный стоп переносится и на бирже.

        ``modes`` позволяет ограничить обработку, например только PAPER.
        Так realtime-поток не пытается локально закрывать LIVE-позицию:
        на бирже уже стоит reduce-only стоп, а его филл приходит в user stream.
        """
        updates = []
        open_positions = Position.objects.filter(account=account, status='OPEN')
        if modes:
            open_positions = open_positions.filter(mode__in=modes)

        for pos in open_positions:
            sym = pos.pair.symbol
            if sym not in current_prices:
                continue

            cur_price = Decimal(str(current_prices[sym]))
            pos.current_price = cur_price

            # Funding-выплаты по пересечённым расчётным моментам биржи
            cls.accrue_funding(pos)
            funding_total = Decimal(str(pos.funding_paid or 0))
            step_r = Decimal(str(pos.trailing_step_r)) if pos.trailing_step_r else None
            init_stop = pos.initial_stop_price or pos.stop_loss_price
            risk_dist = abs(pos.entry_price - init_stop) if init_stop else Decimal('0')

            if pos.side == 'LONG':
                pnl_pct = (cur_price - pos.entry_price) / pos.entry_price
                pos.unrealized_pnl = (cur_price - pos.entry_price) * pos.size + funding_total

                if pos.stop_loss_price and cur_price <= pos.stop_loss_price:
                    if pos.mode == 'LIVE':
                        try:
                            cls._close_live_position(pos, "Stop-Loss")
                        except PartialLiveCloseError as e:
                            updates.append(str(e))
                            continue
                        except Exception as e:
                            logger.critical(f"🚨 LIVE stop {sym}: закрытие на бирже не удалось: {e}")
                            cls._record_stop_failure(pos, f"Локальный стоп сработал, но close не удался: {e}")
                            continue
                    else:
                        hit_stop = pos.stop_loss_price
                        cls.finalize_close(
                            pos, cur_price, "Stop-Loss", order_type='STOP_MARKET',
                            apply_slippage=(pos.mode != 'MANUAL'),
                        )
                        if pos.mode == 'MANUAL':
                            from apps.decision.telegram import TelegramNotifier
                            TelegramNotifier.send_position_alert(
                                pos, 'STOP_HIT',
                                f"Цена коснулась стопа ${hit_stop:,.4f}. Проверьте закрытие на бирже.",
                                cur_price=cur_price,
                            )
                    updates.append(f"Позиция LONG {sym} закрыта по стопу на {cur_price}")
                    continue
                if pos.take_profit_price and cur_price >= pos.take_profit_price:
                    if pos.mode == 'LIVE':
                        try:
                            cls._close_live_position(pos, "Take-Profit")
                        except PartialLiveCloseError as e:
                            updates.append(str(e))
                            continue
                        except Exception as e:
                            logger.critical(f"🚨 LIVE TP {sym}: закрытие на бирже не удалось: {e}")
                            cls._record_stop_failure(pos, f"Take-Profit сработал, но close не удался: {e}")
                            continue
                    else:
                        hit_tp = pos.take_profit_price
                        cls.finalize_close(
                            pos, hit_tp, "Take-Profit",
                            order_type='TAKE_PROFIT_MARKET',
                            apply_slippage=(pos.mode != 'MANUAL'),
                        )
                        if pos.mode == 'MANUAL':
                            from apps.decision.telegram import TelegramNotifier
                            TelegramNotifier.send_position_alert(
                                pos, 'TP_HIT',
                                f"Цена достигла цели ${hit_tp:,.4f}. Проверьте фиксацию прибыли.",
                                cur_price=cur_price,
                            )
                    updates.append(f"Позиция LONG {sym} закрыта по тейк-профиту на {pos.take_profit_price}")
                    continue

                new_stop = pos.stop_loss_price
                step_msg = None
                if step_r and step_r > 0 and risk_dist > 0:
                    r_now = (cur_price - pos.entry_price) / risk_dist
                    if r_now >= step_r:
                        steps = int(r_now // step_r)
                        stepped_stop = pos.entry_price + Decimal(steps - 1) * step_r * risk_dist
                        if not new_stop or stepped_stop > new_stop:
                            new_stop = stepped_stop
                            lock_r = Decimal(steps - 1) * step_r
                            lock_lbl = "БЕЗУБЫТОК (0R)" if lock_r == 0 else f"+{lock_r:g}R"
                            step_msg = (
                                f"Цена прошла +{float(r_now):.2f}R → "
                                f"передвиньте стоп-лосс в {lock_lbl}: ${float(new_stop):,.4f}"
                            )
                            updates.append(f"LONG {sym}: ступенчатый трейлинг → стоп {new_stop:.4f} ({lock_lbl})")
                else:
                    if pnl_pct >= cls.BREAKEVEN_TRIGGER_PCT and (not new_stop or new_stop < pos.entry_price):
                        new_stop = pos.entry_price
                        updates.append(f"LONG {sym}: Стоп перенесен в БЕЗУБЫТОК на {new_stop}")
                    trailing_level = cur_price * (Decimal('1.0') - cls.TRAILING_STEP_PCT)
                    if new_stop and trailing_level > new_stop:
                        new_stop = trailing_level
                        updates.append(f"LONG {sym}: Трейлинг-стоп подтянут до {new_stop:.4f}")

                if new_stop and new_stop > (pos.stop_loss_price or Decimal('0')):
                    if cls._set_stop(pos, new_stop):
                        updates.append(f"LONG {sym}: защитный стоп обновлен до {new_stop:.4f}")
                        if pos.mode == 'MANUAL':
                            from apps.decision.telegram import TelegramNotifier
                            TelegramNotifier.send_position_alert(
                                pos, 'TRAILING_STEP',
                                step_msg or f"Передвиньте стоп-лосс до ${float(new_stop):,.4f}",
                                cur_price=cur_price, new_stop=new_stop,
                            )

            elif pos.side == 'SHORT':
                pnl_pct = (pos.entry_price - cur_price) / pos.entry_price
                pos.unrealized_pnl = (pos.entry_price - cur_price) * pos.size + funding_total

                if pos.stop_loss_price and cur_price >= pos.stop_loss_price:
                    if pos.mode == 'LIVE':
                        try:
                            cls._close_live_position(pos, "Stop-Loss")
                        except PartialLiveCloseError as e:
                            updates.append(str(e))
                            continue
                        except Exception as e:
                            logger.critical(f"🚨 LIVE stop {sym}: закрытие на бирже не удалось: {e}")
                            cls._record_stop_failure(pos, f"Локальный стоп сработал, но close не удался: {e}")
                            continue
                    else:
                        hit_stop = pos.stop_loss_price
                        cls.finalize_close(
                            pos, cur_price, "Stop-Loss", order_type='STOP_MARKET',
                            apply_slippage=(pos.mode != 'MANUAL'),
                        )
                        if pos.mode == 'MANUAL':
                            from apps.decision.telegram import TelegramNotifier
                            TelegramNotifier.send_position_alert(
                                pos, 'STOP_HIT',
                                f"Цена коснулась стопа ${hit_stop:,.4f}. Проверьте закрытие на бирже.",
                                cur_price=cur_price,
                            )
                    updates.append(f"Позиция SHORT {sym} закрыта по стопу на {cur_price}")
                    continue
                if pos.take_profit_price and cur_price <= pos.take_profit_price:
                    if pos.mode == 'LIVE':
                        try:
                            cls._close_live_position(pos, "Take-Profit")
                        except PartialLiveCloseError as e:
                            updates.append(str(e))
                            continue
                        except Exception as e:
                            logger.critical(f"🚨 LIVE TP {sym}: закрытие на бирже не удалось: {e}")
                            cls._record_stop_failure(pos, f"Take-Profit сработал, но close не удался: {e}")
                            continue
                    else:
                        hit_tp = pos.take_profit_price
                        cls.finalize_close(
                            pos, hit_tp, "Take-Profit",
                            order_type='TAKE_PROFIT_MARKET',
                            apply_slippage=(pos.mode != 'MANUAL'),
                        )
                        if pos.mode == 'MANUAL':
                            from apps.decision.telegram import TelegramNotifier
                            TelegramNotifier.send_position_alert(
                                pos, 'TP_HIT',
                                f"Цена достигла цели ${hit_tp:,.4f}. Проверьте фиксацию прибыли.",
                                cur_price=cur_price,
                            )
                    updates.append(f"Позиция SHORT {sym} закрыта по тейк-профиту на {pos.take_profit_price}")
                    continue

                new_stop = pos.stop_loss_price
                step_msg = None
                if step_r and step_r > 0 and risk_dist > 0:
                    r_now = (pos.entry_price - cur_price) / risk_dist
                    if r_now >= step_r:
                        steps = int(r_now // step_r)
                        stepped_stop = pos.entry_price - Decimal(steps - 1) * step_r * risk_dist
                        if not new_stop or stepped_stop < new_stop:
                            new_stop = stepped_stop
                            lock_r = Decimal(steps - 1) * step_r
                            lock_lbl = "БЕЗУБЫТОК (0R)" if lock_r == 0 else f"+{lock_r:g}R"
                            step_msg = (
                                f"Цена прошла +{float(r_now):.2f}R → "
                                f"передвиньте стоп-лосс в {lock_lbl}: ${float(new_stop):,.4f}"
                            )
                            updates.append(f"SHORT {sym}: ступенчатый трейлинг → стоп {new_stop:.4f} ({lock_lbl})")
                else:
                    if pnl_pct >= cls.BREAKEVEN_TRIGGER_PCT and (not new_stop or new_stop > pos.entry_price):
                        new_stop = pos.entry_price
                        updates.append(f"SHORT {sym}: Стоп перенесен в БЕЗУБЫТОК на {new_stop}")
                    trailing_level = cur_price * (Decimal('1.0') + cls.TRAILING_STEP_PCT)
                    if new_stop and trailing_level < new_stop:
                        new_stop = trailing_level
                        updates.append(f"SHORT {sym}: Трейлинг-стоп подтянут до {new_stop:.4f}")

                if new_stop and (pos.stop_loss_price is None or new_stop < pos.stop_loss_price):
                    if cls._set_stop(pos, new_stop):
                        updates.append(f"SHORT {sym}: защитный стоп обновлен до {new_stop:.4f}")
                        if pos.mode == 'MANUAL':
                            from apps.decision.telegram import TelegramNotifier
                            TelegramNotifier.send_position_alert(
                                pos, 'TRAILING_STEP',
                                step_msg or f"Передвиньте стоп-лосс до ${float(new_stop):,.4f}",
                                cur_price=cur_price, new_stop=new_stop,
                            )

            pos.save()

        return updates

    @classmethod
    def _set_stop(cls, pos: Position, new_stop: Decimal) -> bool:
        """
        Обновляет стоп. Для LIVE сначала выставляет новый биржевой стоп,
        и только после успеха отменяет старый (без «голого» окна).

        Если старый стоп отменить не удалось — отменяем новый и оставляем
        старый, чтобы на бирже не оказалось двух конкурирующих стопов.
        """
        if pos.mode == 'LIVE':
            new_client_id = cls._new_client_order_id()
            try:
                gateway = ExchangeGateway(pos.account)
                new_order = gateway.place_stop_order(
                    pos.pair.symbol, pos.side, pos.size, new_stop,
                    client_order_id=new_client_id, price_tick=pos.pair.price_tick,
                )
            except Exception as e:
                logger.error(f"Не удалось перенести биржевой стоп {pos.pair.symbol}: {e}")
                ReconciliationEvent.objects.create(
                    account=pos.account, kind='STOP_FAILURE', severity='CRITICAL',
                    symbol=pos.pair.symbol,
                    message=f"Не удалось выставить новый стоп {new_stop}: {e}",
                )
                return False

            actual_new_stop = Decimal(str(new_order.get('price') or new_stop))

            old_order = Order.objects.filter(
                position=pos, order_type='STOP_MARKET', status='NEW',
            ).exclude(exchange_order_id=str(new_order.get('id'))).first()
            if old_order and old_order.exchange_order_id:
                if not gateway.cancel_order(pos.pair.symbol, old_order.exchange_order_id):
                    # Два стопа одновременно опасны: откатываем новый.
                    gateway.cancel_order(pos.pair.symbol, str(new_order.get('id')))
                    ReconciliationEvent.objects.create(
                        account=pos.account, kind='STOP_FAILURE', severity='CRITICAL',
                        symbol=pos.pair.symbol,
                        message=(
                            f"Не удалось отменить старый стоп {old_order.exchange_order_id}; "
                            f"новый стоп отменён, оставлен старый на {old_order.price}."
                        ),
                    )
                    return False

            if old_order:
                old_order.client_order_id = new_client_id
                old_order.price = actual_new_stop
                old_order.exchange_order_id = str(new_order.get('id') or '')
                old_order.save(update_fields=['client_order_id', 'price', 'exchange_order_id'])
            else:
                Order.objects.create(
                    position=pos, client_order_id=new_client_id,
                    account=pos.account, symbol=pos.pair.symbol,
                    exchange_order_id=str(new_order.get('id') or ''),
                    order_type='STOP_MARKET', side='SHORT' if pos.side == 'LONG' else 'LONG',
                    status='NEW', price=actual_new_stop, amount=pos.size,
                )

            pos.stop_loss_price = actual_new_stop
        else:
            pos.stop_loss_price = new_stop
        return True

    @staticmethod
    def _record_stop_failure(pos: Position, message: str) -> None:
        ReconciliationEvent.objects.create(
            account=pos.account, kind='STOP_FAILURE', severity='CRITICAL',
            symbol=pos.pair.symbol, message=message,
        )

    # ---------- Funding ----------

    @classmethod
    def accrue_funding(cls, pos: Position, now=None) -> Decimal:
        """
        Начисляет funding-выплаты по всем расчётным моментам биржи,
        которые позиция пережила с момента последнего начисления.

        Экономика перпетуала:
        - LONG платит при положительном funding и получает при отрицательном;
        - SHORT — наоборот.
        Ставка берётся из последнего снимка DerivativesMetric до момента расчёта.
        """
        from apps.market_data.models import DerivativesMetric

        now = now or timezone.now()
        if not pos.last_funding_at:
            pos.last_funding_at = pos.opened_at or now

        boundaries = DerivativesMetric.objects.filter(
            pair=pos.pair,
            next_funding_time__isnull=False,
            next_funding_time__gt=pos.last_funding_at,
            next_funding_time__lte=now,
        ).order_by('next_funding_time')

        total = Decimal('0')
        last_boundary = pos.last_funding_at
        seen = set()
        for metric in boundaries:
            boundary = metric.next_funding_time
            key = boundary.timestamp()
            if key in seen:
                continue
            seen.add(key)

            rate_metric = (
                DerivativesMetric.objects
                .filter(pair=pos.pair, timestamp__lte=boundary)
                .order_by('-timestamp')
                .first()
            ) or metric
            rate = Decimal(str(rate_metric.funding_rate or 0))
            notional = Decimal(str(pos.size)) * Decimal(str(pos.current_price or pos.entry_price))
            payment = -notional * rate if pos.side == 'LONG' else notional * rate

            total += payment
            last_boundary = boundary

        if total != 0:
            pos.funding_paid = Decimal(str(pos.funding_paid or 0)) + total
            pos.unrealized_pnl = Decimal(str(pos.unrealized_pnl or 0)) + total
            logger.info(f"Funding {pos.pair.symbol}: начислено ${total:.4f} (накоплено ${pos.funding_paid:.4f})")

        pos.last_funding_at = last_boundary
        return total

    # ---------- Закрытие позиции ----------

    @classmethod
    def finalize_close(cls, pos: Position, exit_price: Decimal, reason: str,
                       order_type: str = 'STOP_MARKET', exchange_order_id: str | None = None,
                       exchange_already_closed: bool = False,
                       closing_order: Order | None = None,
                       exit_fee: Decimal | None = None,
                       apply_slippage: bool = False) -> None:
        """
        Фиксирует закрытие позиции: комиссии входа и выхода, funding-выплаты,
        реализованный PnL, обновление баланса аккаунта, закрывающий ордер
        и отмену активных стопов. Для LIVE — синхронизация баланса с биржей.

        LIVE-позиция не может быть закрыта только локально: вызывающий код
        обязан сначала подтвердить close на бирже (exchange_already_closed=True).

        ``closing_order`` — уже существующий локальный ордер (например, стоп,
        филл которого пришёл через user data stream). Он помечается FILLED
        вместо создания дубликата закрывающего ордера.

        ``exit_fee`` — фактическая комиссия выхода; ``None`` означает оценку
        по TAKER_FEE_PCT. Комиссия входа берётся из фактического MARKET-ордера,
        если биржа её вернула, иначе оценивается.

        ``apply_slippage`` — для PAPER-выхода ухудшает цену на
        PAPER_SLIPPAGE_PCT (LONG продаёт ниже, SHORT покупает выше). Для LIVE
        slippage уже содержится в фактической цене филла.
        """
        if pos.mode == 'LIVE' and not exchange_already_closed:
            raise RuntimeError(
                f"LIVE-позиция {pos.pair.symbol}: finalize_close без подтверждения закрытия на бирже запрещён"
            )
        cls.accrue_funding(pos)

        exit_price = Decimal(str(exit_price))
        if apply_slippage and pos.mode == 'PAPER':
            slip = cls.PAPER_SLIPPAGE_PCT
            exit_price = (
                exit_price * (Decimal('1') - slip) if pos.side == 'LONG'
                else exit_price * (Decimal('1') + slip)
            )
        entry_price = Decimal(str(pos.entry_price))
        size = Decimal(str(pos.size))

        if pos.side == 'LONG':
            gross = (exit_price - entry_price) * size
        else:
            gross = (entry_price - exit_price) * size

        entry_fee = entry_price * size * cls.TAKER_FEE_PCT
        entry_order = pos.orders.filter(
            order_type='MARKET', status='FILLED',
        ).order_by('created_at').first()
        if entry_order and entry_order.fee is not None:
            # LIVE entry can fill at a different fee than the configured taker
            # estimate. Prefer the exchange-reported fee when it exists.
            entry_fee = Decimal(str(entry_order.fee))
        if exit_fee is None:
            exit_fee = exit_price * size * cls.TAKER_FEE_PCT
        else:
            exit_fee = Decimal(str(exit_fee))
        funding = Decimal(str(pos.funding_paid or 0))
        net_pnl = gross - entry_fee - exit_fee + funding

        # Отменяем активные защитные ордера позиции. Ордер, которым реально
        # закрылась позиция, уже не активен и не должен попасть в отмену.
        active_orders = Order.objects.filter(position=pos, status='NEW')
        if closing_order is not None:
            active_orders = active_orders.exclude(pk=closing_order.pk)
        if pos.mode == 'LIVE':
            orders_list = list(active_orders)
            cancelled_pks = []
            try:
                gateway = ExchangeGateway(pos.account)
            except Exception as e:
                logger.warning(f"Не удалось инициализировать шлюз для отмены ордеров {pos.pair.symbol}: {e}")
                ReconciliationEvent.objects.create(
                    account=pos.account, kind='RECONCILIATION_ERROR', severity='CRITICAL',
                    symbol=pos.pair.symbol,
                    message=f"Закрытие позиции: шлюз недоступен для отмены ордеров: {e}",
                )
                gateway = None
            for order in orders_list:
                if not order.exchange_order_id:
                    cancelled_pks.append(order.pk)
                    continue
                if gateway is None:
                    continue
                try:
                    ok = gateway.cancel_order(pos.pair.symbol, order.exchange_order_id)
                    if ok:
                        cancelled_pks.append(order.pk)
                    else:
                        ReconciliationEvent.objects.create(
                            account=pos.account, kind='RECONCILIATION_ERROR', severity='CRITICAL',
                            symbol=pos.pair.symbol,
                            message=(
                                f"Закрытие позиции: не удалось отменить биржевой ордер "
                                f"{order.exchange_order_id}; ордер оставлен NEW."
                            ),
                        )
                except Exception as e:
                    logger.warning(f"Не удалось отменить биржевой ордер {order.exchange_order_id}: {e}")
                    ReconciliationEvent.objects.create(
                        account=pos.account, kind='RECONCILIATION_ERROR', severity='CRITICAL',
                        symbol=pos.pair.symbol,
                        message=(
                            f"Закрытие позиции: ошибка отмены биржевого ордера "
                            f"{order.exchange_order_id}; ордер оставлен NEW: {e}"
                        ),
                    )
            if cancelled_pks:
                Order.objects.filter(pk__in=cancelled_pks).update(status='CANCELLED')
        else:
            active_orders.update(status='CANCELLED')

        pos.status = 'CLOSED'
        pos.exit_price = exit_price
        pos.closed_at = timezone.now()
        pos.realized_pnl = Decimal(str(pos.realized_pnl or 0)) + net_pnl
        pos.unrealized_pnl = Decimal('0.0')
        pos.save()

        if closing_order is not None:
            closing_order.status = 'FILLED'
            closing_order.filled_amount = size
            closing_order.average_price = exit_price
            closing_order.fee = exit_fee
            closing_order.save(update_fields=[
                'status', 'filled_amount', 'average_price', 'fee',
            ])
        else:
            Order.objects.create(
                position=pos,
                exchange_order_id=exchange_order_id or '',
                order_type=order_type,
                side='SHORT' if pos.side == 'LONG' else 'LONG',
                status='FILLED',
                price=exit_price,
                amount=size,
                filled_amount=size,
                average_price=exit_price,
                fee=exit_fee,
            )

        account = pos.account
        account.balance_usdt = Decimal(str(account.balance_usdt or '0')) + net_pnl
        account.save(update_fields=['balance_usdt'])

        if pos.mode == 'LIVE':
            cls.sync_live_balance(account)

        logger.warning(
            f"🔒 Закрыта позиция [{pos.mode}] {pos.side} {pos.pair.symbol} ({reason}) по {exit_price}. "
            f"PnL: ${net_pnl:.2f} (комиссии ${entry_fee + exit_fee:.2f}, funding ${funding:.2f})"
        )

    @classmethod
    def sync_live_balance(cls, account) -> None:
        """Подтягивает реальный USDT-баланс с биржи в локальное зеркало."""
        try:
            gateway = ExchangeGateway(account)
            balance = gateway.fetch_balance_usdt()
            if balance is not None:
                account.balance_usdt = balance
                account.save(update_fields=['balance_usdt'])
        except Exception as e:
            logger.warning(f"Не удалось синхронизировать баланс {account.name}: {e}")

    # ---------- Reconciliation ----------

    @staticmethod
    def _symbol_matches(exchange_symbol: str, local_symbol: str) -> bool:
        return str(exchange_symbol or '').strip().upper() == str(local_symbol or '').strip().upper()

    @staticmethod
    def _event_once(account, kind: str, severity: str, symbol: str, message: str,
                    hours: int = 1) -> None:
        """Не спамит одинаковыми событиями каждый цикл reconciliation."""
        recent = ReconciliationEvent.objects.filter(
            account=account, kind=kind, symbol=symbol, resolved=False,
            created_at__gte=timezone.now() - timedelta(hours=hours),
        ).exists()
        if not recent:
            ReconciliationEvent.objects.create(
                account=account, kind=kind, severity=severity,
                symbol=symbol, message=message,
            )

    @staticmethod
    def _exchange_client_id(order: dict) -> str:
        info = order.get('info') or {}
        return str(
            order.get('clientOrderId')
            or info.get('orderLinkId')
            or info.get('clientOrderId')
            or info.get('clOrdId')
            or info.get('clientOid')
            or ''
        )

    @staticmethod
    def _is_stop_order(order: dict) -> bool:
        order_type = str(order.get('type') or '').lower()
        info = order.get('info') or {}
        stop_type = str(info.get('stopOrderType') or '').lower()
        # A take-profit trigger is not a protective stop. Adopting it would
        # leave the position without downside protection.
        if (
            'take_profit' in order_type
            or 'takeprofit' in order_type
            or 'take_profit' in stop_type
            or 'takeprofit' in stop_type
        ):
            return False
        if 'stop' in order_type or 'conditional' in order_type:
            return True
        return bool(
            order.get('stopPrice')
            or info.get('triggerPrice')
            or info.get('stopPrice')
            or info.get('stopOrderType')
        )

    @staticmethod
    def _trade_fee(trade: dict) -> Decimal | None:
        fee = trade.get('fee') or {}
        if fee.get('cost') is not None:
            return Decimal(str(fee['cost']))
        fees = trade.get('fees') or []
        if fees and all(item.get('cost') is not None for item in fees):
            return sum((Decimal(str(item['cost'])) for item in fees), Decimal('0'))
        return None

    @classmethod
    def _find_closing_fill(cls, pos: Position, gateway) -> tuple[dict | None, str]:
        """
        Ищет независимое подтверждение закрытия: личные филлы, затем статус
        биржевого стопа. Пустой список позиций сам по себе — не подтверждение.
        """
        since = int((pos.opened_at - timedelta(minutes=5)).timestamp() * 1000)
        trades = gateway.fetch_my_trades(pos.pair.symbol, since=since, limit=100)

        matches = []
        if trades is not None:
            closing_side = 'sell' if pos.side == 'LONG' else 'buy'
            for trade in trades:
                if str(trade.get('side') or '').lower() != closing_side:
                    continue
                price = trade.get('average') or trade.get('price')
                amount = trade.get('amount')
                if price is None or amount is None:
                    continue
                matches.append(trade)

        if matches:
            quantity = sum((Decimal(str(t.get('amount') or 0)) for t in matches), Decimal('0'))
            if quantity > 0:
                notional = sum(
                    (Decimal(str(t.get('average') or t.get('price'))) * Decimal(str(t.get('amount') or 0))
                     for t in matches),
                    Decimal('0'),
                )
                price = notional / quantity
            else:
                price = Decimal(str(matches[-1].get('average') or matches[-1].get('price')))

            fees = [cls._trade_fee(t) for t in matches]
            fee = None if any(f is None for f in fees) else sum(fees, Decimal('0'))
            return {
                'price': price,
                'fee': fee,
                'id': str(matches[-1].get('id') or ''),
                'source': 'fills',
            }, ''

        # Fallback: биржевой стоп-ордер мог быть исполнен, даже если fills API
        # не отдал сделку (например, из-за задержки или ограничений истории).
        for order in pos.orders.filter(order_type='STOP_MARKET').exclude(
            exchange_order_id__in=['', None],
        ):
            remote = gateway.fetch_order(
                order.exchange_order_id, pos.pair.symbol, stop=True,
            )
            if not remote:
                continue
            status = str(remote.get('status') or '').lower()
            if status not in ('closed', 'filled'):
                continue
            price = (
                remote.get('average')
                or remote.get('price')
                or remote.get('stopPrice')
                or order.price
            )
            if price is None:
                continue
            fee = cls._trade_fee(remote)
            return {
                'price': Decimal(str(price)),
                'fee': fee,
                'id': str(remote.get('id') or order.exchange_order_id or ''),
                'source': 'stop_order',
            }, ''

        if trades is None:
            return None, 'fills API недоступен, исполненный стоп не найден'
        return None, 'нет закрывающего филла или исполненного стопа'

    @classmethod
    def _ensure_exchange_stop(cls, pos: Position, gateway, updates: list[str]) -> None:
        """
        Проверяет, что у LIVE-позиции реально есть reduce-only стоп на бирже.
        Если стоп исчез (отменён вручную/биржей), выставляет его заново.
        """
        if not pos.stop_loss_price:
            cls._event_once(
                pos.account, 'STOP_FAILURE', 'CRITICAL', pos.pair.symbol,
                'У LIVE-позиции нет stop_loss_price; защита не может быть проверена.',
            )
            return

        open_orders = gateway.fetch_open_orders(pos.pair.symbol)
        if open_orders is None:
            cls._event_once(
                pos.account, 'RECONCILIATION_UNVERIFIED', 'WARNING', pos.pair.symbol,
                'fetch_open_orders недоступен; наличие защитного стопа не подтверждено.',
            )
            return

        local_stops = list(
            Order.objects.filter(position=pos, order_type='STOP_MARKET', status='NEW')
        )
        for exchange_order in open_orders:
            exchange_id = str(exchange_order.get('id') or '')
            client_id = cls._exchange_client_id(exchange_order)
            for local in local_stops:
                if (
                    exchange_id
                    and local.exchange_order_id
                    and exchange_id == str(local.exchange_order_id)
                ) or (
                    client_id
                    and local.client_order_id
                    and client_id == str(local.client_order_id)
                ):
                    return

        # На бирже может быть стоп, которого нет в локальной БД (например,
        # после сбоя записи). Лучше принять его, чем выставить второй.
        closing_side = 'sell' if pos.side == 'LONG' else 'buy'
        exchange_stop = next(
            (
                order for order in open_orders
                if cls._is_stop_order(order)
                and str(order.get('side') or '').lower() == closing_side
            ),
            None,
        )
        if exchange_stop:
            exchange_id = str(exchange_stop.get('id') or '')
            if exchange_id:
                price = (
                    exchange_stop.get('stopPrice')
                    or exchange_stop.get('price')
                    or pos.stop_loss_price
                )
                client_id = cls._exchange_client_id(exchange_stop) or None
                existing = Order.objects.filter(exchange_order_id=exchange_id).first()
                if existing is None and client_id:
                    existing = Order.objects.filter(client_order_id=client_id).first()
                if existing:
                    changed = []
                    if existing.status != 'NEW':
                        existing.status = 'NEW'
                        changed.append('status')
                    if existing.position_id != pos.id:
                        existing.position = pos
                        changed.append('position')
                    if existing.exchange_order_id != exchange_id:
                        existing.exchange_order_id = exchange_id
                        changed.append('exchange_order_id')
                    if existing.price != Decimal(str(price)):
                        existing.price = Decimal(str(price))
                        changed.append('price')
                    if changed:
                        existing.save(update_fields=changed)
                else:
                    Order.objects.create(
                        position=pos,
                        client_order_id=client_id,
                        exchange_order_id=exchange_id,
                        order_type='STOP_MARKET',
                        side='SHORT' if pos.side == 'LONG' else 'LONG',
                        status='NEW',
                        price=Decimal(str(price)),
                        amount=Decimal(str(exchange_stop.get('amount') or pos.size)),
                    )
                cls._event_once(
                    pos.account, 'STOP_RESTORED', 'INFO', pos.pair.symbol,
                    f'Найден биржевой стоп {exchange_id} на {price}; '
                    f'локальная запись восстановлена.',
                )
                updates.append(f"{pos.side} {pos.pair.symbol}: принят существующий биржевой стоп")
            return

        # Стоп отсутствует в open orders. Перед выставлением нового проверяем
        # статус старого напрямую: биржа могла не включить его в список, но
        # ордер всё ещё активен. Это защищает от двух конкурирующих стопов.
        remote_status = {}
        unverified = False
        terminal_statuses = ('closed', 'filled', 'canceled', 'cancelled', 'rejected', 'expired')
        for old in local_stops:
            if not old.exchange_order_id:
                continue
            remote = gateway.fetch_order(
                old.exchange_order_id, pos.pair.symbol, stop=True,
            )
            remote_status[old.pk] = remote
            if remote is None:
                # The stop is absent from open orders, but the exchange did not
                # give us its status. Do not place a second stop blindly.
                unverified = True
                continue
            status = str(remote.get('status') or '').lower()
            if status in ('open', 'new', 'created', 'triggered'):
                return
            if status not in terminal_statuses:
                unverified = True

        if unverified:
            cls._event_once(
                pos.account, 'STOP_FAILURE', 'CRITICAL', pos.pair.symbol,
                'Стоп отсутствует в open orders, но его статус не подтверждён; '
                'новый стоп не выставлен, чтобы не создать дубль. Проверьте биржу.',
            )
            updates.append(
                f"🚨 {pos.side} {pos.pair.symbol}: статус стопа не подтверждён, новый не выставлен"
            )
            return

        # Старые локальные записи закрываем, затем выставляем новый стоп.
        for old in local_stops:
            remote = remote_status.get(old.pk)
            status = str((remote or {}).get('status') or '').lower()
            if status in ('closed', 'filled'):
                old.status = 'FILLED'
                old.filled_amount = old.amount
                old.average_price = Decimal(str(
                    remote.get('average') or remote.get('price') or old.price or 0
                ))
                old.save(update_fields=['status', 'filled_amount', 'average_price'])
            else:
                old.status = 'CANCELLED'
                old.save(update_fields=['status'])

        new_client_id = cls._new_client_order_id()
        try:
            new_order = gateway.place_stop_order(
                pos.pair.symbol, pos.side, pos.size, pos.stop_loss_price,
                client_order_id=new_client_id, price_tick=pos.pair.price_tick,
            )
        except Exception as e:
            cls._event_once(
                pos.account, 'STOP_FAILURE', 'CRITICAL', pos.pair.symbol,
                f'Защитный стоп отсутствует, восстановить не удалось: {e}',
            )
            updates.append(f"🚨 {pos.side} {pos.pair.symbol}: стоп отсутствует, восстановление не удалось")
            return

        Order.objects.create(
            position=pos,
            account=pos.account,
            symbol=pos.pair.symbol,
            client_order_id=new_client_id,
            exchange_order_id=str(new_order.get('id') or ''),
            order_type='STOP_MARKET',
            side='SHORT' if pos.side == 'LONG' else 'LONG',
            status='NEW',
            price=pos.stop_loss_price,
            amount=pos.size,
        )
        ReconciliationEvent.objects.create(
            account=pos.account, kind='STOP_RESTORED', severity='INFO',
            symbol=pos.pair.symbol,
            message=(
                f'Защитный стоп отсутствовал на бирже; восстановлен на '
                f'{pos.stop_loss_price} (exchange id {new_order.get("id")}).'
            ),
        )
        updates.append(f"{pos.side} {pos.pair.symbol}: защитный стоп восстановлен")

    @classmethod
    def reconcile_live_positions(cls, account, current_prices: dict) -> list[str]:
        """
        Сверяет LIVE-позиции с биржей по трём источникам:
        позиции, открытые ордера (защитный стоп) и личные филлы.

        - локальная позиция исчезла с биржи → закрываем только при независимом
          подтверждении (филл или исполненный стоп), иначе CRITICAL-событие;
        - на бирже есть позиция без локальной записи → CRITICAL ORPHAN_POSITION;
        - у локальной позиции нет биржевого стопа → восстанавливаем его;
        - API недоступен → НИЧЕГО не меняем локально (fail-safe).
        """
        updates = []
        live_positions = list(
            Position.objects.filter(account=account, status='OPEN', mode='LIVE').select_related('pair')
        )
        try:
            gateway = ExchangeGateway(account)
        except Exception as e:
            logger.warning(f"Reconciliation недоступен для {account.name}: {e}")
            return updates

        exchange_positions = gateway.fetch_open_positions()
        if exchange_positions is None:
            # Не пустой список, а именно ошибка API: локальные позиции не трогаем.
            logger.warning(f"Reconciliation {account.name}: fetch_positions недоступен, пропуск цикла")
            return updates

        for pos in live_positions:
            try:
                match = next(
                    (p for p in exchange_positions
                     if cls._symbol_matches(str(p.get('symbol') or ''), pos.pair.symbol)),
                    None,
                )
                if match:
                    cls._ensure_exchange_stop(pos, gateway, updates)
                    continue

                closing, why = cls._find_closing_fill(pos, gateway)
                if closing is None:
                    message = (
                        f"Локальная {pos.side}-позиция отсутствует на бирже, но закрытие "
                        f"не подтверждено: {why}. Локальная запись оставлена OPEN; "
                        f"требуется ручная проверка."
                    )
                    cls._event_once(
                        account, 'RECONCILIATION_UNVERIFIED', 'CRITICAL',
                        pos.pair.symbol, message,
                    )
                    logger.critical(f"🚨 UNVERIFIED CLOSE {account.name} {pos.pair.symbol}: {message}")
                    updates.append(f"🚨 {pos.side} {pos.pair.symbol}: закрытие не подтверждено")
                    continue

                price = closing['price']
                cls.finalize_close(
                    pos, price,
                    reason="Exchange-side close (SL/TP)",
                    order_type='STOP_MARKET',
                    exchange_order_id=closing.get('id') or None,
                    exchange_already_closed=True,
                    exit_fee=closing.get('fee'),
                )
                ReconciliationEvent.objects.create(
                    account=account, kind='PHANTOM_CLOSE', severity='WARNING',
                    symbol=pos.pair.symbol,
                    message=(
                        f"Локальная {pos.side}-позиция отсутствует на бирже; закрытие "
                        f"подтверждено ({closing.get('source')}) по {price}."
                    ),
                )
                updates.append(
                    f"{pos.side} {pos.pair.symbol}: закрыта на бирже, локальная запись синхронизирована"
                )
            except Exception as e:
                logger.warning(f"Reconciliation {pos.pair.symbol}: {e}")
                ReconciliationEvent.objects.create(
                    account=account, kind='RECONCILIATION_ERROR', severity='WARNING',
                    symbol=pos.pair.symbol, message=f"Ошибка сверки: {e}",
                )

        # Orphan: на бирже есть позиция, которой нет в локальной БД.
        local_bases = {p.pair.symbol.split('/')[0].upper() for p in live_positions}
        for ep in exchange_positions:
            ep_symbol = str(ep.get('symbol') or '')
            base = ep_symbol.split('/')[0].upper()
            if base in local_bases:
                continue
            recent = ReconciliationEvent.objects.filter(
                account=account, kind='ORPHAN_POSITION', symbol=ep_symbol,
                resolved=False, created_at__gte=timezone.now() - timedelta(hours=1),
            ).exists()
            if not recent:
                message = (
                    f"На бирже обнаружена позиция {ep_symbol} без локальной записи "
                    f"(contracts={ep.get('contracts')}, side={ep.get('side')}). "
                    f"Требуется ручная проверка; автоматическое закрытие не выполняется."
                )
                ReconciliationEvent.objects.create(
                    account=account, kind='ORPHAN_POSITION', severity='CRITICAL',
                    symbol=ep_symbol, message=message,
                )
                logger.critical(f"🚨 ORPHAN POSITION {account.name} {ep_symbol}: {message}")
                updates.append(f"🚨 ORPHAN: {ep_symbol} есть на бирже, но нет в БД")
        return updates
