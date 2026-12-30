import logging
import math
from decimal import Decimal

from django.db.models import Q, Sum
from django.utils import timezone

from apps.risk.models import RiskSettings
from apps.execution.models import Position, Order
from apps.market_data.models import Candle

logger = logging.getLogger(__name__)

ZERO = Decimal('0')


class RiskManager:
    """
    Независимый страж риска. Проверяет все условия ПЕРЕД открытием позиции:

    1. Валидность направления и обязательный стоп корректной стороны.
    2. Лимит количества открытых позиций.
    3. Лимит плеча (размер позиции к балансу).
    4. Риск на сделку: (|entry - stop| / entry) * size <= balance * max_risk_per_trade_pct%.
    5. Дневная просадка (realized PnL за сегодня).
    6. Общая просадка (realized PnL за все время).
    7. Cooldown после убыточной сделки.
    """

    @classmethod
    def get_active_policy(cls) -> RiskSettings:
        policy = RiskSettings.objects.filter(is_active=True).first()
        if not policy:
            policy = RiskSettings.objects.create(name="Default Auto Policy")
        return policy

    @classmethod
    def _realized_pnl(cls, account, since=None) -> Decimal:
        from apps.strategies.models import CarryPosition

        directional = Position.objects.filter(account=account, status='CLOSED')
        carry = CarryPosition.objects.filter(account=account, status='CLOSED')
        if since is not None:
            directional = directional.filter(closed_at__gte=since)
            carry = carry.filter(closed_at__gte=since)
        total = ZERO
        for qs in (directional, carry):
            value = qs.aggregate(total=Sum('realized_pnl'))['total']
            total += value or ZERO
        return total

    @classmethod
    def _return_series(cls, pair, lookback: int = 120) -> dict:
        rows = list(
            Candle.objects
            .filter(pair=pair, timeframe='1h')
            .order_by('-timestamp')
            .values_list('timestamp', 'close')[:lookback]
        )
        rows.reverse()
        out = {}
        for previous, current in zip(rows, rows[1:]):
            if previous[1] and previous[1] > 0:
                out[current[0]] = float(current[1] / previous[1]) - 1.0
        return out

    @classmethod
    def _return_correlation(cls, pair_a, pair_b, lookback: int = 120,
                            min_points: int = 30):
        if pair_a.pk == pair_b.pk:
            return 1.0
        a = cls._return_series(pair_a, lookback=lookback)
        b = cls._return_series(pair_b, lookback=lookback)
        common = sorted(set(a) & set(b))
        if len(common) < min_points:
            return None
        xs = [a[ts] for ts in common]
        ys = [b[ts] for ts in common]
        mean_x = sum(xs) / len(xs)
        mean_y = sum(ys) / len(ys)
        cov = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
        var_x = sum((x - mean_x) ** 2 for x in xs)
        var_y = sum((y - mean_y) ** 2 for y in ys)
        if var_x <= 0 or var_y <= 0:
            return None
        return cov / math.sqrt(var_x * var_y)

    @classmethod
    def validate_new_position(
        cls,
        account,
        pair,
        side: str,
        desired_size_usd: Decimal,
        entry_price: Decimal = None,
        stop_price: Decimal = None,
        require_reduce_only_stop: bool = False,
        mode: str = '',
    ) -> tuple[bool, str]:
        policy = cls.get_active_policy()

        # 0. Базовая валидация входа
        if getattr(account, 'kill_switch_active', False):
            return False, "Торговля остановлена аварийным Kill Switch для этого аккаунта."
        if side not in ('LONG', 'SHORT'):
            return False, f"Недопустимое направление: {side}"
        if desired_size_usd is None or Decimal(str(desired_size_usd)) <= 0:
            return False, "Размер позиции должен быть положительным"
        if pair is None or pair.exchange_id != getattr(account, 'id', None):
            return False, "Пара не принадлежит выбранной бирже"
        if entry_price is None or stop_price is None:
            return False, "Стоп-лосс обязателен: вход без стопа запрещен"
        entry_price = Decimal(str(entry_price))
        stop_price = Decimal(str(stop_price))
        if entry_price <= 0 or stop_price <= 0:
            return False, "Цены входа и стопа должны быть положительными"
        if side == 'LONG' and stop_price >= entry_price:
            return False, "Для LONG стоп должен быть ниже цены входа"
        if side == 'SHORT' and stop_price <= entry_price:
            return False, "Для SHORT стоп должен быть выше цены входа"
        if require_reduce_only_stop and str(mode or '').upper() == 'LIVE' and not getattr(account, 'api_key', ''):
            return False, (
                "Для стратегии усреднения в режиме LIVE обязателен биржевой reduceOnly стоп-ордер "
                "(отсутствует API-ключ аккаунта)"
            )

        balance = Decimal(str(account.balance_usdt or '0'))
        if balance <= 0:
            return False, "Insufficient balance"

        desired_size_usd = Decimal(str(desired_size_usd))
        open_positions = list(Position.objects.filter(account=account, status='OPEN'))

        # 1. Open-position count limit (includes unresolved NEW entry orders)
        unresolved_entries = Order.objects.filter(
            account=account, position__isnull=True, order_type='MARKET', status='NEW',
        ).count()
        if len(open_positions) + unresolved_entries >= policy.max_open_positions:
            return False, (
                f"Too many open positions: {len(open_positions)} open + "
                f"{unresolved_entries} pending >= {policy.max_open_positions}"
            )

        # 2. Leverage limit
        max_lev = Decimal(str(policy.max_leverage))
        if desired_size_usd > (balance * max_lev):
            return False, f"Order notional ${desired_size_usd} exceeds leverage limit x{policy.max_leverage}"

        # 2b. Aggregate gross exposure limit
        current_notional = sum(
            (p.size * (p.current_price or p.entry_price) for p in open_positions),
            Decimal('0'),
        )
        gross_cap = balance * Decimal(str(policy.max_gross_exposure_pct)) / Decimal('100')
        if current_notional + desired_size_usd > gross_cap:
            return False, (
                f"Gross exposure limit: open ${current_notional:.2f} + new ${desired_size_usd:.2f} "
                f"> ${gross_cap:.2f} ({policy.max_gross_exposure_pct}% of balance)"
            )

        # 2c. Correlation / same-side cluster limit
        correlated_cap_pct = Decimal(str(policy.max_correlated_exposure_pct or 100))
        if correlated_cap_pct < Decimal('100') and open_positions:
            threshold = Decimal(str(policy.correlation_threshold or '0.70'))
            correlated_notional = Decimal('0')
            for position in open_positions:
                correlation = cls._return_correlation(pair, position.pair)
                if correlation is None:
                    # Missing history fails conservatively for same-side exposure.
                    effective = Decimal('1') if position.side == side else Decimal('0')
                else:
                    sign = Decimal('1') if position.side == side else Decimal('-1')
                    effective = Decimal(str(correlation)) * sign
                if effective >= threshold:
                    correlated_notional += position.size * (position.current_price or position.entry_price)

            correlated_cap = balance * correlated_cap_pct / Decimal('100')
            if correlated_notional + desired_size_usd > correlated_cap:
                return False, (
                    f"Correlation exposure limit: open ${correlated_notional:.2f} + new "
                    f"${desired_size_usd:.2f} > ${correlated_cap:.2f} "
                    f"({policy.max_correlated_exposure_pct}% of balance)"
                )

        # 3. Риск на сделку от депозита (через расстояние до стопа)
        risk_pct = Decimal(str(policy.max_risk_per_trade_pct))
        risk_usd = desired_size_usd * abs(entry_price - stop_price) / entry_price
        max_allowed_risk = balance * (risk_pct / Decimal('100.0'))
        if risk_usd > max_allowed_risk:
            return False, (
                f"Риск сделки ${risk_usd:.2f} превышает лимит ${max_allowed_risk:.2f} "
                f"({policy.max_risk_per_trade_pct}% от ${balance:.2f})"
            )

        # 4. Дневная просадка (realized + floating unrealized loss)
        open_unrealized_loss = sum(
            (Decimal(str(p.unrealized_pnl or 0)) for p in open_positions if Decimal(str(p.unrealized_pnl or 0)) < ZERO),
            ZERO,
        )
        day_start = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        daily_pnl = cls._realized_pnl(account, since=day_start)
        max_daily_loss = balance * Decimal(str(policy.max_daily_drawdown_pct)) / Decimal('100.0')
        if daily_pnl + open_unrealized_loss <= -max_daily_loss:
            return False, (
                f"Достигнут дневной лимит просадки: PnL ${daily_pnl + open_unrealized_loss:.2f} "
                f"(realized ${daily_pnl:.2f}, unrealized loss ${open_unrealized_loss:.2f}, "
                f"лимит -${max_daily_loss:.2f}, {policy.max_daily_drawdown_pct}%)"
            )

        # 5. Общая просадка (realized + floating unrealized loss)
        total_pnl = cls._realized_pnl(account)
        max_total_loss = balance * Decimal(str(policy.max_total_drawdown_pct)) / Decimal('100.0')
        if total_pnl + open_unrealized_loss <= -max_total_loss:
            return False, (
                f"Достигнут общий лимит просадки: PnL ${total_pnl + open_unrealized_loss:.2f} "
                f"(realized ${total_pnl:.2f}, unrealized loss ${open_unrealized_loss:.2f}, "
                f"лимит -${max_total_loss:.2f}, {policy.max_total_drawdown_pct}%)"
            )

        # 6. Cooldown после убыточной сделки
        cooldown_minutes = int(policy.cooldown_after_loss_minutes or 0)
        if cooldown_minutes > 0:
            from apps.strategies.models import CarryPosition

            last_directional = Position.objects.filter(
                account=account, status='CLOSED', realized_pnl__lt=0,
            ).order_by('-closed_at').first()
            last_carry = CarryPosition.objects.filter(
                account=account, status='CLOSED', realized_pnl__lt=0,
            ).order_by('-closed_at').first()
            candidates = [
                pos for pos in (last_directional, last_carry)
                if pos is not None and pos.closed_at is not None
            ]
            last_loss = max(candidates, key=lambda pos: pos.closed_at, default=None)
            if last_loss and last_loss.closed_at:
                elapsed = (timezone.now() - last_loss.closed_at).total_seconds() / 60.0
                if elapsed < cooldown_minutes:
                    return False, (
                        f"Cooldown после убытка: прошло {elapsed:.0f} мин из {cooldown_minutes} "
                        f"(последний убыток ${last_loss.realized_pnl:.2f})"
                    )

        return True, "Риск одобрен"

    @classmethod
    def execute_kill_switch(cls, account) -> dict:
        """
        🔴 KILL SWITCH:
        - LIVE-позиции закрываются рыночными reduceOnly-ордерами НА БИРЖЕ;
        - Paper-позиции закрываются по текущей цене локально;
        - биржевые и локальные активные ордера отменяются;
        - PnL и комиссии фиксируются, баланс пересчитывается.
        """
        from apps.execution.models import ReconciliationEvent
        from apps.execution.services import ExecutionEngine, PartialLiveCloseError
        from apps.execution.exchange_gateway import ExchangeGateway

        # Persist halt flag immediately so scheduler and RiskManager block new entries.
        account.kill_switch_active = True
        account.save(update_fields=['kill_switch_active'])

        results = {
            "closed_positions": 0, "cancelled_orders": 0,
            "closed_carry_positions": 0, "errors": [],
        }
        gateway = None
        open_positions = list(Position.objects.filter(account=account, status='OPEN'))

        # Carry positions have two legs and must be closed together. PAPER is
        # local; LIVE is refused until a paired-leg live executor exists.
        try:
            from apps.strategies.carry_execution import CarryEngine
            carry_result = CarryEngine.close_all(account, reason="KILL SWITCH")
            results["closed_carry_positions"] = carry_result.get("closed", 0)
            results["errors"].extend(carry_result.get("errors", []))
        except Exception as e:
            results["errors"].append(f"Carry kill switch: {e}")
            logger.error(f"KILL SWITCH: carry close failed: {e}")

        if any(p.mode == 'LIVE' for p in open_positions):
            try:
                gateway = ExchangeGateway(account)
            except Exception as e:
                results["errors"].append(f"LIVE-шлюз недоступен, биржевые позиции не закрыты: {e}")
                logger.error(f"KILL SWITCH: {e}")

        for pos in open_positions:
            try:
                exit_price = pos.current_price or pos.entry_price
                if pos.mode == 'LIVE' and gateway:
                    ExecutionEngine._close_live_position(pos, 'KILL SWITCH', gateway=gateway)
                    results['closed_positions'] += 1
                    continue
                if pos.mode == 'LIVE':
                    raise RuntimeError('LIVE gateway unavailable; position remains open for reconciliation.')
                ExecutionEngine.finalize_close(
                    pos, Decimal(str(exit_price)),
                    reason="KILL SWITCH", order_type='MARKET',
                    apply_slippage=(pos.mode == 'PAPER'),
                )
                results["closed_positions"] += 1
            except PartialLiveCloseError as e:
                results['errors'].append(f"{pos.pair.symbol}: {e}")
                logger.error(f"KILL SWITCH: partial LIVE close for {pos.pair.symbol}: {e}")
            except Exception as e:
                results["errors"].append(f"{pos.pair.symbol}: {e}")
                logger.error(f"KILL SWITCH: не удалось закрыть {pos.pair.symbol}: {e}")

        # Отмена активных ордеров (сначала на бирже, затем локально только при подтверждении)
        pending_orders = list(Order.objects.filter(
            Q(position__account=account) | Q(account=account), status='NEW',
        ).exclude(position__status='OPEN', order_type='STOP_MARKET').select_related('position__pair'))

        needs_gw_for_orders = (
            bool(getattr(account, 'api_key', ''))
            and bool(getattr(account, 'api_secret', ''))
            and (
                any(o.exchange_order_id for o in pending_orders)
                or any(o.position_id is None and o.client_order_id for o in pending_orders)
            )
        )
        if gateway is None and needs_gw_for_orders:
            try:
                gateway = ExchangeGateway(account)
            except Exception as e:
                results["errors"].append(f"LIVE-шлюз недоступен для отмены ордеров: {e}")
                logger.error(f"KILL SWITCH: gateway init for orders failed: {e}")

        cancelled_exchange_ids: set[str] = set()
        for order in pending_orders:
            symbol = order.position.pair.symbol if order.position_id else order.symbol
            exchange_oid = str(order.exchange_order_id or '')

            # For orphan/unlinked entry orders, verify they did not execute on exchange before cancelling.
            if order.position_id is None and order.client_order_id:
                if gateway is not None:
                    try:
                        found = gateway.fetch_order_by_client_id(symbol, order.client_order_id)
                    except Exception as e:
                        results["errors"].append(f"verify {order.client_order_id}: {e}")
                        continue
                    if isinstance(found, dict):
                        f_status = str(found.get('status') or '').lower()
                        try:
                            f_filled = float(found.get('filled') or 0)
                        except (TypeError, ValueError):
                            f_filled = 0.0
                        if f_status in ('closed', 'filled') or f_filled > 0:
                            ReconciliationEvent.objects.create(
                                account=account, kind='ORPHAN_POSITION', severity='CRITICAL',
                                symbol=symbol or '',
                                message=(
                                    f"KILL SWITCH: входной ордер {order.client_order_id} без локальной "
                                    f"позиции оказался исполнен на бирже (status={f_status}, filled={f_filled})."
                                ),
                            )
                            results["errors"].append(
                                f"Входной ордер {order.client_order_id} исполнен на бирже — не отменён локально."
                            )
                            continue
                        if not exchange_oid and found.get('id'):
                            exchange_oid = str(found['id'])
                elif getattr(account, 'api_key', '') and getattr(account, 'api_secret', ''):
                    results["errors"].append(
                        f"LIVE-шлюз недоступен: статус входного ордера {order.client_order_id} не проверен."
                    )
                    continue

            if exchange_oid and symbol:
                if gateway is None:
                    results["errors"].append(
                        f"LIVE-шлюз недоступен: ордер {exchange_oid} не отменён."
                    )
                    continue
                try:
                    ok = gateway.cancel_order(symbol, exchange_oid)
                except Exception as e:
                    results["errors"].append(f"cancel {exchange_oid}: {e}")
                    continue
                if not ok:
                    results["errors"].append(
                        f"cancel {exchange_oid}: биржа не подтвердила отмену; ордер оставлен NEW."
                    )
                    continue
                cancelled_exchange_ids.add(exchange_oid)

            order.status = 'CANCELLED'
            order.save(update_fields=['status'])
            results["cancelled_orders"] += 1

        # Exchange-side sweep of remaining open orders (excluding protected stops on open positions).
        if gateway is not None:
            try:
                remote_open = gateway.fetch_open_orders()
            except Exception as e:
                remote_open = None
                results["errors"].append(f"Sweep fetch_open_orders error: {e}")
            if remote_open is None:
                results["errors"].append("Не удалось получить открытые ордера на бирже для sweep.")
            elif isinstance(remote_open, (list, tuple)):
                protected_stop_ids = set(
                    Order.objects.filter(
                        position__account=account,
                        position__status='OPEN',
                        order_type='STOP_MARKET',
                        status='NEW',
                    ).exclude(exchange_order_id__in=['', None]).values_list('exchange_order_id', flat=True)
                )
                for ro in remote_open:
                    if not isinstance(ro, dict):
                        continue
                    oid = str(ro.get('id') or '')
                    if not oid or oid in protected_stop_ids or oid in cancelled_exchange_ids:
                        continue
                    ro_symbol = str(ro.get('symbol') or '')
                    try:
                        ok = gateway.cancel_order(ro_symbol, oid)
                    except Exception as e:
                        results["errors"].append(f"sweep cancel {oid}: {e}")
                        continue
                    if ok:
                        cancelled_exchange_ids.add(oid)
                        results["cancelled_orders"] += 1
                    else:
                        results["errors"].append(f"sweep cancel {oid}: биржа не подтвердила отмену.")

        logger.warning(f"🚨 KILL SWITCH сработал для {account}: {results}")
        return results
