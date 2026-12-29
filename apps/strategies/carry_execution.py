"""Paired-leg carry execution (PAPER + LIVE).

The strategy is delta-neutral:

* buy the spot leg (BTC/USDT or ETH/USDT);
* short the same base quantity on the USDT perpetual;
* collect funding on the perpetual while the basis stays sane;
* close both legs together.

LIVE execution requires:
1. ``SystemGlobalSettings.carry_execution_enabled = True``
2. ``PathConfig(path='CARRY').live_ready = True`` (stays False by default until testnet verification)
3. API keys on ``ExchangeAccount`` + ``LIVE_TRADING_CONFIRM=YES`` for non-testnet accounts.

Leg-risk safety:
* On open: buy spot first, then short exact net-filled quantity on perp. If perp
  fails, immediately unwind spot. If unwind also fails, record ``status='UNHEDGED'``
  so the discrepancy is never hidden.
* On close: close short perp first (``reduceOnly=True``) to remove liquidation risk,
  then sell spot. If spot sell fails, record ``status='UNHEDGED'`` instead of CLOSED.
* Reconciliation verifies both legs (perp short size + spot base balance) and flags
  any missing/mismatched leg as ``UNHEDGED``.
"""

import logging
from datetime import date, datetime, timezone as dt_timezone
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError
from django.db.models import Sum
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import TradingPair
from apps.execution.exchange_gateway import ExchangeGateway, ExchangeGatewayError
from apps.execution.models import Position, ReconciliationEvent
from apps.market_data.derivatives_admission import load_admitted_derivatives
from apps.market_data.funding_admission import load_admitted_funding
from apps.risk.services import RiskManager
from apps.strategies.carry import CarryAnalyzer
from apps.strategies.models import (
    CarryFundingPayment,
    CarryPosition,
    PathConfig,
)

logger = logging.getLogger(__name__)

ZERO = Decimal('0')
TAKER_FEE = Decimal('0.0005')
SLIPPAGE = Decimal('0.0002')
MAX_HARD_LEVERAGE = Decimal('2')
MAX_PERP_ADVERSE_PCT = Decimal('25')
SUPPORTED_BASES = {'BTC', 'ETH'}
LEG_MISMATCH_TOLERANCE = Decimal('0.03')  # 3% max drift between spot and perp legs


class CarryError(Exception):
    """Carry cannot be opened, marked or closed safely."""


def _d(value) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return ZERO


def _json_safe(value):
    """Convert analysis payloads to JSON-native types for model snapshots."""
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


class CarryEngine:
    """Paper execution for the conditional carry path.

    The engine deliberately refuses to open when any input is missing or stale:
    no spot price, no funding history, stale quotes, negative current funding,
    excessive basis, too little margin buffer, or a disabled path. Missing data
    is a reason to stay in cash, not a reason to guess.
    """

    @staticmethod
    def spot_symbol(pair) -> str:
        symbol = str(pair.symbol)
        parts = symbol.split('/')
        if len(parts) < 2:
            return symbol
        return f"{parts[0]}/{parts[1].split(':')[0]}"

    @classmethod
    def _latest_metric(cls, pair, now=None):
        ref = now or timezone.now()
        now_utc = ref.astimezone(dt_timezone.utc) if getattr(ref, 'tzinfo', None) else ref.replace(tzinfo=dt_timezone.utc)
        try:
            d_res = load_admitted_derivatives(
                pair,
                evaluation_time=now_utc,
                lookback=5,
                max_age_minutes=24 * 60.0,
            )
        except Exception:
            return None
        if not d_res.trusted or d_res.latest_point is None:
            return None
        return d_res.latest_point

    @classmethod
    def _prices(cls, pair, now, spot_price=None, perp_price=None):
        metric = cls._latest_metric(pair, now=now)
        if metric is None:
            raise CarryError(f"Нет доверенного DerivativesMetric для {pair.symbol}.")
        settings = SystemGlobalSettings.get_settings()
        max_age = int(settings.carry_max_price_age_minutes or 30)
        age_minutes = (now - metric.event_timestamp).total_seconds() / 60.0
        if age_minutes > max_age:
            raise CarryError(
                f"Котировки {pair.symbol} устарели: {age_minutes:.1f} мин "
                f"(лимит {max_age})."
            )
        spot = _d(spot_price if spot_price is not None else metric.spot_price)
        perp = _d(perp_price if perp_price is not None else metric.mark_price)
        if spot <= 0:
            raise CarryError(
                f"Нет spot-цены для {pair.symbol}. Carry не открывается вслепую."
            )
        if perp <= 0:
            raise CarryError(f"Нет perp-цены для {pair.symbol}.")
        return spot, perp, metric, age_minutes

    @classmethod
    def _leverage(cls, pair, settings) -> Decimal:
        configured = _d(settings.carry_max_leverage)
        exchange_max = _d(pair.max_leverage or 1)
        leverage = min(configured, exchange_max, MAX_HARD_LEVERAGE)
        return max(Decimal('1'), leverage)

    @classmethod
    def _split_pct(cls, account, pair, capital_pct, settings) -> Decimal:
        balance = _d(getattr(account, 'balance_usdt', 0))
        capital = balance * _d(capital_pct) / Decimal('100')
        if capital <= 0:
            return Decimal('50')
        leverage = cls._leverage(pair, settings)
        buffer = min(Decimal('90'), max(ZERO, _d(settings.carry_margin_buffer_pct)))
        deployable = capital * (Decimal('1') - buffer / Decimal('100'))
        perp_notional = deployable * leverage / (Decimal('1') + leverage)
        return (perp_notional / capital * Decimal('100')).quantize(Decimal('0.01'))

    @classmethod
    def analyze_pair(
        cls, account, pair, capital_pct=Decimal('100'), now=None,
        spot_price=None, perp_price=None,
    ) -> dict:
        """Carry analysis with basis and data-freshness checks.

        ``CarryAnalyzer`` answers "does funding pay after fees?" This wrapper
        adds the execution-critical questions: is basis sane, is current
        funding still positive, and are quotes fresh enough to trade?
        """
        now = now or timezone.now()
        settings = SystemGlobalSettings.get_settings()
        if ':' not in str(pair.symbol):
            return {
                'pair': pair.symbol,
                'error': 'Carry требует perpetual-пару (например BTC/USDT:USDT).',
                'is_actionable': False,
            }
        if str(pair.base_asset).upper() not in SUPPORTED_BASES:
            return {
                'pair': pair.symbol,
                'error': 'Carry разрешён только для BTC и ETH.',
                'is_actionable': False,
            }
        try:
            spot, perp, metric, age_minutes = cls._prices(
                pair, now, spot_price=spot_price, perp_price=perp_price,
            )
        except CarryError as exc:
            return {
                'pair': pair.symbol,
                'error': str(exc),
                'is_actionable': False,
            }

        basis_pct = (perp / spot - Decimal('1')) * Decimal('100')
        split = cls._split_pct(account, pair, capital_pct, settings)
        result = CarryAnalyzer.analyze_pair(
            pair,
            now=now,
            capital_split_pct=float(split),
            min_net_apr_pct=float(settings.carry_min_net_apr_pct),
        )
        result.update({
            'spot_price': float(spot),
            'perp_price': float(perp),
            'basis_pct': round(float(basis_pct), 6),
            'price_age_minutes': round(age_minutes, 2),
            'capital_split_pct': float(split),
        })
        if result.get('error'):
            return result

        reasons = []
        current_funding = _d(metric.funding_rate)
        if current_funding <= 0:
            reasons.append(f"Текущий funding {current_funding * 100:.4f}% <= 0.")
        max_basis = _d(settings.carry_max_basis_pct)
        if basis_pct < 0:
            reasons.append(
                f"Perp торгуется ниже spot (basis {basis_pct:.4f}%) — "
                f"short-perp carry теряет на схождении."
            )
        elif basis_pct > max_basis:
            reasons.append(
                f"Basis {basis_pct:.4f}% выше лимита {max_basis:.4f}%."
            )
        negative_share = _d(result.get('negative_funding_share_pct'))
        if negative_share > Decimal('25'):
            reasons.append(
                f"Отрицательный funding в {negative_share:.1f}% расчётов — "
                f"нестабильная carry-среда."
            )
        if not result.get('is_actionable'):
            reasons.append(result.get('note') or 'Carry ниже порога.')

        result['carry_reason'] = ' '.join(r for r in reasons if r)
        result['is_actionable'] = not reasons
        return result

    @classmethod
    def _gross_exposure(cls, account) -> Decimal:
        directional = ZERO
        for pos in Position.objects.filter(account=account, status='OPEN'):
            directional += _d(pos.size) * _d(pos.current_price or pos.entry_price)
        carry = ZERO
        for pos in CarryPosition.objects.filter(account=account, status='OPEN'):
            carry += (
                _d(pos.spot_qty) * _d(pos.spot_current_price or pos.spot_entry_price)
                + _d(pos.perp_qty) * _d(pos.perp_current_price or pos.perp_entry_price)
            )
        return directional + carry

    @classmethod
    def open_paper(
        cls, account, pair, capital_pct=Decimal('10'), now=None,
        spot_price=None, perp_price=None,
    ) -> CarryPosition:
        now = now or timezone.now()
        settings = SystemGlobalSettings.get_settings()

        if not settings.carry_execution_enabled:
            raise CarryError(
                "Carry execution выключен в SystemGlobalSettings.carry_execution_enabled."
            )
        config = PathConfig.objects.filter(path='CARRY').first()
        if config is None or not config.is_enabled or not config.execution_ready:
            raise CarryError("Carry path не включён или не готов к исполнению.")
        if pair is None or pair.exchange_id != getattr(account, 'id', None):
            raise CarryError("Пара не принадлежит выбранному аккаунту.")
        if str(pair.base_asset).upper() not in SUPPORTED_BASES:
            raise CarryError("Carry разрешён только для BTC и ETH.")
        if ':' not in str(pair.symbol):
            raise CarryError("Carry требует perpetual-пару (например BTC/USDT:USDT).")

        if CarryPosition.objects.filter(
            account=account, pair=pair, status__in=['OPEN', 'UNHEDGED'],
        ).exists():
            raise CarryError(
                f"По {pair.symbol} уже есть открытая или незахеджированная carry-позиция."
            )
        if Position.objects.filter(account=account, pair=pair, status='OPEN').exists():
            raise CarryError(
                f"По {pair.symbol} уже есть directional-позиция; "
                f"не смешиваем carry и направленный риск на одной паре."
            )
        open_count = CarryPosition.objects.filter(
            account=account, status__in=['OPEN', 'UNHEDGED'],
        ).count()
        if open_count >= int(settings.carry_max_positions or 0):
            raise CarryError(
                f"Лимит carry-позиций: {open_count} >= {settings.carry_max_positions}."
            )

        balance = _d(account.balance_usdt)
        if balance <= 0:
            raise CarryError("Нулевой баланс аккаунта.")
        capital_pct = max(ZERO, min(Decimal('100'), _d(capital_pct)))
        capital = balance * capital_pct / Decimal('100')
        if capital <= 0:
            raise CarryError("Нулевой капитал для carry.")

        spot, perp, metric, _ = cls._prices(
            pair, now, spot_price=spot_price, perp_price=perp_price,
        )
        analysis = cls.analyze_pair(
            account, pair, capital_pct=capital_pct, now=now,
            spot_price=spot, perp_price=perp,
        )
        if not analysis.get('is_actionable'):
            raise CarryError(
                analysis.get('carry_reason')
                or analysis.get('error')
                or 'Carry не прошёл проверку.'
            )

        leverage = cls._leverage(pair, settings)
        buffer_pct = min(Decimal('90'), max(ZERO, _d(settings.carry_margin_buffer_pct)))
        deployable = capital * (Decimal('1') - buffer_pct / Decimal('100'))
        notional_per_leg = deployable * leverage / (Decimal('1') + leverage)
        if notional_per_leg <= 0:
            raise CarryError("После буфера маржи не осталось капитала на ноги.")

        # Conservative paper fills: buy spot at ask+slippage, sell perp at bid-slippage.
        spot_fill = spot * (Decimal('1') + SLIPPAGE)
        perp_fill = perp * (Decimal('1') - SLIPPAGE)
        qty = min(notional_per_leg / spot_fill, notional_per_leg / perp_fill)
        qty = qty.quantize(Decimal('0.00000001'))
        if qty <= 0:
            raise CarryError("Размер carry-позиции после округления равен нулю.")

        spot_notional = qty * spot_fill
        perp_notional = qty * perp_fill
        if spot_notional < _d(pair.min_notional) or perp_notional < _d(pair.min_notional):
            raise CarryError(
                f"Notional ниже минимума {pair.min_notional} "
                f"(spot ${spot_notional:.2f}, perp ${perp_notional:.2f})."
            )

        entry_basis = (perp_fill / spot_fill - Decimal('1')) * Decimal('100')
        max_basis = _d(settings.carry_max_basis_pct)
        if entry_basis < 0 or entry_basis > max_basis:
            raise CarryError(
                f"Basis после slippage {entry_basis:.4f}% вне допустимого диапазона "
                f"0..{max_basis:.4f}%."
            )

        policy = RiskManager.get_active_policy()
        gross_cap = balance * _d(policy.max_gross_exposure_pct) / Decimal('100')
        new_gross = spot_notional + perp_notional
        if cls._gross_exposure(account) + new_gross > gross_cap:
            raise CarryError(
                f"Gross exposure limit: open ${cls._gross_exposure(account):.2f} + "
                f"${new_gross:.2f} > ${gross_cap:.2f}."
            )

        entry_fees = (spot_notional + perp_notional) * TAKER_FEE
        pos = CarryPosition.objects.create(
            account=account,
            pair=pair,
            mode='PAPER',
            status='OPEN',
            spot_symbol=cls.spot_symbol(pair),
            perp_symbol=pair.symbol,
            spot_qty=qty,
            perp_qty=qty,
            spot_entry_price=spot_fill,
            perp_entry_price=perp_fill,
            spot_current_price=spot_fill,
            perp_current_price=perp_fill,
            capital_usd=capital,
            leverage=leverage,
            entry_basis_pct=entry_basis,
            current_basis_pct=entry_basis,
            entry_fees=entry_fees,
            fees_paid=entry_fees,
            unrealized_pnl=-entry_fees,
            net_apr_at_entry=_d(analysis.get('net_apr_pct')),
            last_funding_at=now,
            snapshot={
                'analysis': _json_safe(analysis),
                'spot_price': str(spot),
                'perp_price': str(perp),
                'spot_fill': str(spot_fill),
                'perp_fill': str(perp_fill),
                'buffer_pct': str(buffer_pct),
            },
        )
        logger.info(
            "Carry PAPER opened %s: spot %.8f @ %s, perp %.8f @ %s, "
            "basis %.4f%%, fees $%.4f",
            pair.symbol, qty, spot_fill, qty, perp_fill, entry_basis, entry_fees,
        )
        return pos

    @staticmethod
    def _fee_in_usdt(fill: dict, base_asset: str, notional_usd: Decimal, fallback_price: Decimal) -> Decimal:
        fee = fill.get('fee')
        if fee is None:
            return notional_usd * TAKER_FEE
        fee_d = _d(fee)
        if fee_d < 0:
            fee_d = ZERO
        currency = str(fill.get('fee_currency') or '').upper()
        if currency and currency == str(base_asset or '').upper():
            price = _d(fill.get('price') or fallback_price)
            return fee_d * price if price > 0 else notional_usd * TAKER_FEE
        return fee_d

    @staticmethod
    def _net_spot_qty(fill: dict, base_asset: str) -> Decimal:
        """Фактически зачисленное на спот количество базового актива (за вычетом комиссии в base)."""
        filled = _d(fill.get('filled'))
        currency = str(fill.get('fee_currency') or '').upper()
        if currency and currency == str(base_asset or '').upper() and fill.get('fee') is not None:
            net = filled - _d(fill['fee'])
            if net > 0:
                return net
        return filled

    @staticmethod
    def _sync_live_balance(account, gateway=None) -> None:
        try:
            if gateway is not None:
                live_usdt = gateway.fetch_balance_usdt()
                if live_usdt is not None:
                    account.balance_usdt = live_usdt
                    account.save(update_fields=['balance_usdt'])
                return
            from apps.execution.services import ExecutionEngine
            ExecutionEngine.sync_live_balance(account)
        except Exception as exc:
            logger.warning("Carry LIVE: не удалось синхронизировать баланс %s: %s", account.name, exc)

    @classmethod
    def _authorize_live(cls, account, pair, settings) -> None:
        """Fail-closed LIVE authorization gate for Carry execution.

        Enforces, before any gateway construction or exchange/network/order call:

        1. ``SystemGlobalSettings.allow_live_trading=True`` — global LIVE switch.
        2. Account is active and not ``research_only``.
        3. Owner profile exists with ``trading_mode='LIVE'``; if the account has
           no owner (user=NULL, legacy/shared), fail closed for LIVE.
        4. ``can_switch_trading_mode(owner)`` passes.
        5. ResearchGate allows the Carry LIVE request via a dedicated,
           non-directional Carry evidence key.

        ResearchGate semantics: CARRY_ONLY is documented as "Только Carry Radar
        (без directional-входов)" — a delta-neutral spot+perp strategy with no
        directional entries. It must NEVER be authorized by a directional
        strategy approval (e.g. 'funding_squeeze'). We therefore evaluate
        ResearchGate with a dedicated Carry evidence key `'carry_radar'` that
        no directional backtest engine produces. Until an operator defines and
        wires a Carry-specific backtest strategy into the backtest engine and
        produces passing BacktestResult rows under this key, the gate fails
        closed. Operator decision needed: define a Carry backtest strategy.

        Raises CarryError on any failure. PAPER mode is unaffected.
        """
        # 1. Global LIVE switch.
        if not settings.allow_live_trading:
            raise CarryError(
                "LIVE carry заблокирован: SystemGlobalSettings.allow_live_trading=False. "
                "Включите глобальное разрешение на LIVE-торговлю."
            )

        # 2. Account state.
        if not getattr(account, 'is_active', False):
            raise CarryError(
                f"LIVE carry заблокирован: аккаунт '{account.name}' неактивен (is_active=False)."
            )
        if getattr(account, 'research_only', False):
            raise CarryError(
                f"LIVE carry заблокирован: аккаунт '{account.name}' помечен research_only=True. "
                "LIVE для исследовательских аккаунтов запрещён."
            )

        # 3. Owner profile must exist and be in LIVE mode. Fail closed if owner absent.
        owner = getattr(account, 'user', None)
        if owner is None:
            raise CarryError(
                "LIVE carry заблокирован: у аккаунта нет владельца (user=NULL). "
                "LIVE требует привязанный профиль пользователя."
            )
        from apps.accounts.models import UserTradingProfile
        profile = UserTradingProfile.objects.filter(user=owner).first()
        if profile is None or profile.trading_mode != 'LIVE':
            raise CarryError(
                f"LIVE carry заблокирован: профиль владельца '{owner.username}' "
                f"не в режиме LIVE (trading_mode={getattr(profile, 'trading_mode', None)})."
            )

        # 4. can_switch_trading_mode(owner) must pass.
        from apps.accounts.views import can_switch_trading_mode
        if not can_switch_trading_mode(owner):
            raise CarryError(
                f"LIVE carry заблокирован: can_switch_trading_mode('{owner.username}')=False. "
                "Смена торгового режима недоступна для этого пользователя."
            )

        # 5. ResearchGate must allow the Carry LIVE request.
        # CARRY_ONLY is non-directional ("Только Carry Radar, без
        # directional-входов"). It must NOT be authorized by any directional
        # strategy approval (e.g. 'funding_squeeze'). Use a dedicated Carry
        # evidence key: no directional backtest engine produces results under
        # this key, so the gate fails closed until a dedicated Carry backtest
        # exists. Operator decision needed: define a Carry backtest strategy.
        from apps.strategies.gate import ResearchGate
        gate = ResearchGate.evaluate(
            pair, settings,
            strategy='carry_radar',
        )
        if not gate.allowed:
            raise CarryError(f"LIVE carry заблокирован ResearchGate: {gate.reason}")

    @classmethod
    def open_live(
        cls, account, pair, capital_pct=Decimal('10'), now=None, gateway=None,
    ) -> CarryPosition:
        """
        Боевое (Testnet / Real) парное открытие Carry:
        1. Fail-closed LIVE authorization gate (_authorize_live): глобальный
           allow_live_trading, активный не-research аккаунт, владелец с
           trading_mode=LIVE и can_switch_trading_mode, ResearchGate.
        2. Проверка PathConfig.CARRY.live_ready и ExchangeGateway (ключи + LIVE_TRADING_CONFIRM).
        3. Запрос свежих биржевых котировок spot и perp + перепроверка basis/APR.
        4. Установка плеча (<= 2x) и выравнивание объёма под шаг обеих ног.
        5. Нога 1: BUY MARKET на споте.
        6. Нога 2: SELL SHORT MARKET на перпе ровно на чистый заполненный объём спота.
        7. Защита от leg-risk: при отказе перпа немедленно откатываем спот;
           если откат тоже упал — фиксируем status='UNHEDGED' и пишем ReconciliationEvent.
        """
        now = now or timezone.now()
        settings = SystemGlobalSettings.get_settings()

        # Fail-closed LIVE authorization gate. Must pass before any gateway
        # construction or exchange/network/order call.
        cls._authorize_live(account, pair, settings)

        if not settings.carry_execution_enabled:
            raise CarryError(
                "Carry execution выключен в SystemGlobalSettings.carry_execution_enabled."
            )
        config = PathConfig.objects.filter(path='CARRY').first()
        if config is None or not config.is_enabled or not config.live_ready:
            raise CarryError(
                "LIVE carry заблокирован: PathConfig(CARRY).live_ready=False. "
                "Проверьте контур на Testnet и включите флаг live_ready."
            )
        if pair is None or pair.exchange_id != getattr(account, 'id', None):
            raise CarryError("Пара не принадлежит выбранному аккаунту.")
        if str(pair.base_asset).upper() not in SUPPORTED_BASES:
            raise CarryError("Carry разрешён только для BTC и ETH.")
        if ':' not in str(pair.symbol):
            raise CarryError("Carry требует perpetual-пару (например BTC/USDT:USDT).")

        if CarryPosition.objects.filter(
            account=account, pair=pair, status__in=['OPEN', 'UNHEDGED'],
        ).exists():
            raise CarryError(
                f"По {pair.symbol} уже есть открытая или незахеджированная carry-позиция."
            )
        if Position.objects.filter(account=account, pair=pair, status='OPEN').exists():
            raise CarryError(
                f"По {pair.symbol} уже есть directional-позиция; "
                f"не смешиваем carry и направленный риск на одной паре."
            )
        open_count = CarryPosition.objects.filter(
            account=account, status__in=['OPEN', 'UNHEDGED'],
        ).count()
        if open_count >= int(settings.carry_max_positions or 0):
            raise CarryError(
                f"Лимит carry-позиций: {open_count} >= {settings.carry_max_positions}."
            )

        try:
            gw = gateway or ExchangeGateway(account)
        except ExchangeGatewayError as exc:
            raise CarryError(f"LIVE carry шлюз недоступен: {exc}")

        spot_sym = cls.spot_symbol(pair)
        try:
            spot = gw.fetch_spot_price(spot_sym)
            perp = gw.fetch_price(pair.symbol)
        except ExchangeGatewayError as exc:
            raise CarryError(f"LIVE carry: не удалось получить живые котировки: {exc}")

        balance = _d(account.balance_usdt)
        live_balance = gw.fetch_balance_usdt()
        if live_balance is not None:
            if live_balance <= 0:
                raise CarryError("LIVE carry: нулевой USDT-баланс на бирже.")
            balance = min(balance, live_balance) if balance > 0 else live_balance
        if balance <= 0:
            raise CarryError("Нулевой баланс аккаунта.")

        capital_pct = max(ZERO, min(Decimal('100'), _d(capital_pct)))
        capital = balance * capital_pct / Decimal('100')
        if capital <= 0:
            raise CarryError("Нулевой капитал для carry.")

        analysis = cls.analyze_pair(
            account, pair, capital_pct=capital_pct, now=now,
            spot_price=spot, perp_price=perp,
        )
        if not analysis.get('is_actionable'):
            raise CarryError(
                analysis.get('carry_reason')
                or analysis.get('error')
                or 'Carry не прошёл проверку по живым котировкам.'
            )

        leverage = cls._leverage(pair, settings)
        buffer_pct = min(Decimal('90'), max(ZERO, _d(settings.carry_margin_buffer_pct)))
        deployable = capital * (Decimal('1') - buffer_pct / Decimal('100'))
        notional_per_leg = deployable * leverage / (Decimal('1') + leverage)
        if notional_per_leg <= 0:
            raise CarryError("После буфера маржи не осталось капитала на ноги.")

        raw_qty = min(notional_per_leg / spot, notional_per_leg / perp)
        try:
            qty = gw.align_carry_quantity(spot_sym, pair.symbol, raw_qty)
        except ExchangeGatewayError as exc:
            raise CarryError(f"LIVE carry: ошибка точности объёма: {exc}")
        if qty <= 0:
            raise CarryError("Размер carry-позиции после округления под биржу равен нулю.")

        est_spot_notional = qty * spot
        est_perp_notional = qty * perp
        if est_spot_notional < _d(pair.min_notional) or est_perp_notional < _d(pair.min_notional):
            raise CarryError(
                f"Notional ниже минимума {pair.min_notional} "
                f"(spot ${est_spot_notional:.2f}, perp ${est_perp_notional:.2f})."
            )

        policy = RiskManager.get_active_policy()
        gross_cap = balance * _d(policy.max_gross_exposure_pct) / Decimal('100')
        new_gross = est_spot_notional + est_perp_notional
        if cls._gross_exposure(account) + new_gross > gross_cap:
            raise CarryError(
                f"Gross exposure limit: open ${cls._gross_exposure(account):.2f} + "
                f"${new_gross:.2f} > ${gross_cap:.2f}."
            )

        try:
            gw.set_leverage(pair.symbol, leverage)
        except ExchangeGatewayError as exc:
            raise CarryError(f"LIVE carry: {exc}")

        cid = f"carry-{account.id}-{pair.id}-{int(now.timestamp() * 1000)}"

        # --- Leg 1: Spot BUY ---
        try:
            spot_fill = gw.open_spot_market_buy(
                spot_sym, qty, price_hint=spot, client_order_id=f"{cid}-sp",
            )
        except ExchangeGatewayError as exc:
            raise CarryError(f"LIVE carry: отказ spot-ноги {spot_sym}: {exc}")

        spot_order_id = str(spot_fill.get('id') or '')
        spot_entry = _d(spot_fill.get('price') or spot)
        net_spot_qty = cls._net_spot_qty(spot_fill, pair.base_asset)
        if net_spot_qty <= 0:
            raise CarryError("LIVE carry: биржа вернула нулевой объём исполнения spot.")

        try:
            perp_qty = gw.amount_to_precision(pair.symbol, net_spot_qty)
            if perp_qty <= 0:
                raise ExchangeGatewayError("perp_qty после округления равен 0")
            # --- Leg 2: Perp SHORT ---
            perp_fill = gw.open_market_order(
                pair.symbol, 'SHORT', perp_qty, client_order_id=f"{cid}-pp",
            )
        except ExchangeGatewayError as perp_exc:
            # LEG RISK: spot уже куплен, perp не открылся -> аварийно продаём spot!
            logger.error(
                "🚨 LIVE carry LEG RISK %s: spot куплен (%.8f, id=%s), но perp упал (%s). "
                "Запуск аварийного unwind spot...",
                pair.symbol, net_spot_qty, spot_order_id, perp_exc,
            )
            try:
                unwind_qty = gw.spot_amount_to_precision(spot_sym, net_spot_qty)
                unwind_fill = gw.close_spot_market_sell(
                    spot_sym, unwind_qty, client_order_id=f"{cid}-uw",
                )
                logger.warning(
                    "✅ LIVE carry unwind spot выполнен %s: qty=%.8f, id=%s",
                    spot_sym, unwind_qty, unwind_fill.get('id'),
                )
                cls._sync_live_balance(account, gateway=gw)
                raise CarryError(
                    f"LIVE carry: perp-нога отклонена ({perp_exc}); "
                    f"spot-нога аварийно закрыта (unwind OK, id={unwind_fill.get('id')})."
                )
            except CarryError:
                raise
            except Exception as uw_exc:
                note = (
                    f"CRITICAL LEG RISK: spot куплен ({net_spot_qty} {pair.base_asset}, "
                    f"order={spot_order_id}), perp отклонён ({perp_exc}), "
                    f"аварийный unwind spot УПАЛ ({uw_exc}). Требуется ручное закрытие spot!"
                )
                logger.critical("🚨 %s", note)
                CarryPosition.objects.create(
                    account=account,
                    pair=pair,
                    mode='LIVE',
                    status='UNHEDGED',
                    spot_symbol=spot_sym,
                    perp_symbol=pair.symbol,
                    spot_qty=net_spot_qty,
                    perp_qty=ZERO,
                    spot_entry_price=spot_entry,
                    perp_entry_price=perp,
                    spot_current_price=spot_entry,
                    perp_current_price=perp,
                    spot_entry_order_id=spot_order_id,
                    capital_usd=capital,
                    leverage=leverage,
                    entry_basis_pct=(perp / spot_entry - Decimal('1')) * Decimal('100'),
                    current_basis_pct=(perp / spot_entry - Decimal('1')) * Decimal('100'),
                    net_apr_at_entry=_d(analysis.get('net_apr_pct')),
                    last_funding_at=now,
                    last_reconciled_at=now,
                    reconciliation_note=note,
                    snapshot={'analysis': _json_safe(analysis), 'leg_error': str(perp_exc)},
                )
                ReconciliationEvent.objects.create(
                    account=account,
                    symbol=pair.symbol,
                    kind='UNVERIFIED_CLOSE',
                    severity='CRITICAL',
                    message=note,
                )
                raise CarryError(note)

        perp_order_id = str(perp_fill.get('id') or '')
        perp_entry = _d(perp_fill.get('price') or perp)
        filled_perp_qty = _d(perp_fill.get('filled') or perp_qty)

        spot_notional = net_spot_qty * spot_entry
        perp_notional = filled_perp_qty * perp_entry
        spot_fee_usd = cls._fee_in_usdt(spot_fill, pair.base_asset, spot_notional, spot_entry)
        perp_fee_usd = cls._fee_in_usdt(perp_fill, pair.base_asset, perp_notional, perp_entry)
        entry_fees = spot_fee_usd + perp_fee_usd
        entry_basis = (perp_entry / spot_entry - Decimal('1')) * Decimal('100')

        max_leg = max(net_spot_qty, filled_perp_qty)
        mismatch_ratio = (
            abs(net_spot_qty - filled_perp_qty) / max_leg if max_leg > 0 else ZERO
        )
        status = 'OPEN'
        reconcile_note = 'OPENED_BOTH_LEGS'
        if mismatch_ratio > LEG_MISMATCH_TOLERANCE:
            status = 'UNHEDGED'
            reconcile_note = (
                f"LEG MISMATCH при входе ({mismatch_ratio * 100:.2f}%): "
                f"spot={net_spot_qty}, perp={filled_perp_qty}. Требуется проверка."
            )
            logger.critical("🚨 LIVE carry %s: %s", pair.symbol, reconcile_note)
            ReconciliationEvent.objects.create(
                account=account,
                symbol=pair.symbol,
                kind='UNVERIFIED_CLOSE',
                severity='CRITICAL',
                message=reconcile_note,
            )

        pos = CarryPosition.objects.create(
            account=account,
            pair=pair,
            mode='LIVE',
            status=status,
            spot_symbol=spot_sym,
            perp_symbol=pair.symbol,
            spot_qty=net_spot_qty,
            perp_qty=filled_perp_qty,
            spot_entry_price=spot_entry,
            perp_entry_price=perp_entry,
            spot_current_price=spot_entry,
            perp_current_price=perp_entry,
            spot_entry_order_id=spot_order_id,
            perp_entry_order_id=perp_order_id,
            capital_usd=capital,
            leverage=leverage,
            entry_basis_pct=entry_basis,
            current_basis_pct=entry_basis,
            entry_fees=entry_fees,
            fees_paid=entry_fees,
            unrealized_pnl=-entry_fees,
            net_apr_at_entry=_d(analysis.get('net_apr_pct')),
            last_funding_at=now,
            last_reconciled_at=now,
            reconciliation_note=reconcile_note,
            snapshot={
                'analysis': _json_safe(analysis),
                'spot_price': str(spot),
                'perp_price': str(perp),
                'spot_fill': str(spot_entry),
                'perp_fill': str(perp_entry),
                'buffer_pct': str(buffer_pct),
            },
        )
        cls._sync_live_balance(account, gateway=gw)
        logger.info(
            "Carry LIVE opened %s [%s]: spot %.8f @ %s (id=%s), "
            "perp %.8f @ %s (id=%s), basis %.4f%%, fees $%.4f",
            pair.symbol, status, net_spot_qty, spot_entry, spot_order_id,
            filled_perp_qty, perp_entry, perp_order_id, entry_basis, entry_fees,
        )
        return pos

    @classmethod
    def open(cls, account, pair, capital_pct=Decimal('10'), mode='PAPER',
             now=None, spot_price=None, perp_price=None, gateway=None) -> CarryPosition:
        mode = str(mode or 'PAPER').upper()
        if mode == 'LIVE':
            return cls.open_live(
                account, pair, capital_pct=capital_pct, now=now, gateway=gateway,
            )
        if mode != 'PAPER':
            raise CarryError(f"Неизвестный режим carry: {mode}.")
        return cls.open_paper(
            account, pair, capital_pct=capital_pct, now=now,
            spot_price=spot_price, perp_price=perp_price,
        )

    @classmethod
    def accrue_funding(cls, pos: CarryPosition, now=None) -> Decimal:
        """Accrue settled funding once per settlement timestamp."""
        now = now or timezone.now()
        now_utc = now.astimezone(dt_timezone.utc) if getattr(now, 'tzinfo', None) else now.replace(tzinfo=dt_timezone.utc)
        last = pos.last_funding_at or pos.opened_at
        try:
            f_res = load_admitted_funding(
                pos.pair,
                lookback=500,
                evaluation_time=now_utc,
                max_age_hours=24.0 * 30.0,
            )
        except Exception:
            return ZERO
        if not f_res.trusted or not f_res.points:
            return ZERO
        rows = [
            pt for pt in f_res.points
            if pt.event_timestamp > last and pt.event_timestamp <= now_utc
        ]
        if not rows:
            return ZERO

        notional = _d(pos.perp_qty) * _d(pos.perp_current_price or pos.perp_entry_price)
        for row in rows:
            try:
                CarryFundingPayment.objects.get_or_create(
                    carry_position=pos,
                    timestamp=row.event_timestamp,
                    defaults={
                        'rate': row.rate,
                        'notional_usd': notional,
                        # Short perp receives positive funding.
                        'amount': notional * _d(row.rate),
                    },
                )
            except IntegrityError:
                # Another worker inserted the same settlement first; the
                # unique constraint makes the payment idempotent.
                pass

        total = (
            CarryFundingPayment.objects.filter(carry_position=pos)
            .aggregate(total=Sum('amount'))['total']
            or ZERO
        )
        pos.funding_received = total
        pos.last_funding_at = rows[-1].event_timestamp
        pos.save(update_fields=['funding_received', 'last_funding_at'])
        return total

    @classmethod
    def _exit_reason(cls, pos: CarryPosition, funding_rate, settings) -> str | None:
        if funding_rate is not None and _d(funding_rate) < 0:
            return f"Funding rate отрицательный ({_d(funding_rate) * 100:.4f}%)."
        max_basis = _d(settings.carry_max_basis_pct)
        if pos.current_basis_pct > max_basis:
            return f"Basis {pos.current_basis_pct:.4f}% выше лимита {max_basis:.4f}%."
        if pos.current_basis_pct < -max_basis:
            return f"Basis {pos.current_basis_pct:.4f}% ниже -{max_basis:.4f}%."
        if pos.perp_entry_price and pos.perp_current_price:
            adverse = (
                _d(pos.perp_current_price) / _d(pos.perp_entry_price) - Decimal('1')
            ) * Decimal('100')
            if adverse > MAX_PERP_ADVERSE_PCT:
                return (
                    f"Perp-нога ушла против short на {adverse:.2f}% "
                    f"(лимит {MAX_PERP_ADVERSE_PCT}%) — защита маржи."
                )
        return None

    @classmethod
    def update_pair(
        cls, account, pair, spot_price, perp_price, funding_rate=None, now=None,
        gateway=None,
    ) -> list[str]:
        """Mark and, if needed, close all open carry positions for one pair (PAPER and LIVE)."""
        now = now or timezone.now()
        settings = SystemGlobalSettings.get_settings()
        spot = _d(spot_price)
        perp = _d(perp_price)
        if spot <= 0 or perp <= 0:
            return [f"{pair.symbol}: пропуск mark — нет валидных spot/perp цен."]

        updates = []
        for pos in CarryPosition.objects.filter(
            account=account, pair=pair, status='OPEN',
        ):
            cls.accrue_funding(pos, now=now)
            pos.spot_current_price = spot
            pos.perp_current_price = perp
            pos.current_basis_pct = (perp / spot - Decimal('1')) * Decimal('100')
            gross = (
                (spot - _d(pos.spot_entry_price)) * _d(pos.spot_qty)
                + (_d(pos.perp_entry_price) - perp) * _d(pos.perp_qty)
            )
            pos.unrealized_pnl = (
                gross - _d(pos.fees_paid) + _d(pos.funding_received)
            )
            pos.save(update_fields=[
                'spot_current_price', 'perp_current_price', 'current_basis_pct',
                'unrealized_pnl',
            ])

            reason = cls._exit_reason(pos, funding_rate, settings)
            if reason:
                try:
                    cls.close_position(
                        pos, reason, spot_price=spot, perp_price=perp, now=now,
                        gateway=gateway,
                    )
                    updates.append(f"{pair.symbol}: carry [{pos.mode}] closed — {reason}")
                except CarryError as exc:
                    updates.append(f"{pair.symbol}: ошибка закрытия carry [{pos.mode}] — {exc}")
            else:
                updates.append(
                    f"{pair.symbol}: carry [{pos.mode}] marked, basis {pos.current_basis_pct:.4f}%, "
                    f"uPnL ${pos.unrealized_pnl:.2f}"
                )
        return updates

    @classmethod
    def close_live_position(
        cls, pos: CarryPosition, reason: str, now=None, gateway=None,
    ) -> None:
        """
        Парное закрытие LIVE carry на бирже:
        1. Сначала закрываем SHORT perp (reduceOnly=True), чтобы мгновенно убрать риск ликвидации.
        2. Затем продаём базовый актив на споте (с учётом фактического free-баланса).
        3. Если perp закрылся, а spot не продался — переводим в status='UNHEDGED'
           и НИКОГДА не маскируем под CLOSED.
        """
        if pos.status != 'OPEN':
            return
        now = now or timezone.now()
        try:
            gw = gateway or ExchangeGateway(pos.account)
        except ExchangeGatewayError as exc:
            raise CarryError(
                f"LIVE carry нельзя закрыть локально (шлюз недоступен): {exc}"
            )

        cid = f"carry-cls-{pos.id}-{int(now.timestamp() * 1000)}"

        # Step 1: Close Perp SHORT first (reduceOnly=True)
        try:
            perp_qty = gw.amount_to_precision(pos.perp_symbol, _d(pos.perp_qty))
            perp_fill = gw.close_market_order(
                pos.perp_symbol, 'SHORT', perp_qty, client_order_id=f"{cid}-pp",
            )
        except ExchangeGatewayError as exc:
            raise CarryError(
                f"LIVE carry: отказ закрытия perp-ноги {pos.perp_symbol} "
                f"(обе ноги остаются открыты): {exc}"
            )

        perp_exit_id = str(perp_fill.get('id') or '')
        perp_exit = _d(perp_fill.get('price') or pos.perp_current_price or pos.perp_entry_price)

        # Step 2: Close Spot LONG
        sell_qty = _d(pos.spot_qty)
        spot_bal = gw.fetch_spot_asset_balance(pos.pair.base_asset)
        if spot_bal is not None and spot_bal['free'] > 0:
            sell_qty = min(sell_qty, spot_bal['free'])

        try:
            sell_qty = gw.spot_amount_to_precision(pos.spot_symbol, sell_qty)
            if sell_qty <= 0:
                raise ExchangeGatewayError("Доступный spot-объём для продажи равен 0")
            spot_fill = gw.close_spot_market_sell(
                pos.spot_symbol, sell_qty, client_order_id=f"{cid}-sp",
            )
        except ExchangeGatewayError as spot_exc:
            note = (
                f"PARTIAL CLOSE ({reason}): perp {pos.perp_symbol} закрыт "
                f"(order={perp_exit_id} @ {perp_exit}), но продажа spot {pos.spot_symbol} "
                f"УПАЛА ({spot_exc}). На споте остался {pos.spot_qty} {pos.pair.base_asset}!"
            )
            logger.critical("🚨 %s", note)
            pos.status = 'UNHEDGED'
            pos.perp_exit_order_id = perp_exit_id
            pos.perp_exit_price = perp_exit
            pos.last_reconciled_at = now
            pos.reconciliation_note = note
            pos.close_reason = f"PARTIAL: {reason}"
            pos.save()
            ReconciliationEvent.objects.create(
                account=pos.account,
                symbol=pos.pair.symbol,
                kind='UNVERIFIED_CLOSE',
                severity='CRITICAL',
                message=note,
            )
            raise CarryError(note)

        spot_exit_id = str(spot_fill.get('id') or '')
        spot_exit = _d(spot_fill.get('price') or pos.spot_current_price or pos.spot_entry_price)

        cls.accrue_funding(pos, now=now)
        spot_notional = sell_qty * spot_exit
        perp_notional = _d(pos.perp_qty) * perp_exit
        exit_fees = (
            cls._fee_in_usdt(spot_fill, pos.pair.base_asset, spot_notional, spot_exit)
            + cls._fee_in_usdt(perp_fill, pos.pair.base_asset, perp_notional, perp_exit)
        )
        gross = (
            (spot_exit - _d(pos.spot_entry_price)) * _d(pos.spot_qty)
            + (_d(pos.perp_entry_price) - perp_exit) * _d(pos.perp_qty)
        )
        realized = gross - _d(pos.fees_paid) - exit_fees + _d(pos.funding_received)

        pos.status = 'CLOSED'
        pos.spot_exit_order_id = spot_exit_id
        pos.perp_exit_order_id = perp_exit_id
        pos.spot_exit_price = spot_exit
        pos.perp_exit_price = perp_exit
        pos.spot_current_price = spot_exit
        pos.perp_current_price = perp_exit
        if spot_exit > 0:
            pos.current_basis_pct = (perp_exit / spot_exit - Decimal('1')) * Decimal('100')
        pos.exit_fees = exit_fees
        pos.fees_paid = _d(pos.fees_paid) + exit_fees
        pos.realized_pnl = realized
        pos.unrealized_pnl = ZERO
        pos.closed_at = now
        pos.close_reason = reason
        pos.last_reconciled_at = now
        pos.reconciliation_note = 'CLOSED_BOTH_LEGS'
        pos.save()
        cls._sync_live_balance(pos.account, gateway=gw)
        logger.warning(
            "Carry LIVE closed %s: reason=%s, spot_id=%s, perp_id=%s, "
            "realized $%.4f, funding $%.4f, fees $%.4f",
            pos.pair.symbol, reason, spot_exit_id, perp_exit_id,
            realized, pos.funding_received, pos.fees_paid,
        )

    @classmethod
    def close_position(
        cls, pos: CarryPosition, reason: str, spot_price=None, perp_price=None,
        now=None, gateway=None,
    ) -> None:
        if pos.status != 'OPEN':
            return
        if pos.mode == 'LIVE':
            return cls.close_live_position(pos, reason, now=now, gateway=gateway)

        now = now or timezone.now()
        cls.accrue_funding(pos, now=now)
        spot = _d(spot_price if spot_price is not None else pos.spot_current_price)
        perp = _d(perp_price if perp_price is not None else pos.perp_current_price)
        if spot <= 0 or perp <= 0:
            raise CarryError("Нельзя закрыть carry без валидных цен обеих ног.")

        # Conservative exit: sell spot at bid-slippage, buy perp at ask+slippage.
        spot_exit = spot * (Decimal('1') - SLIPPAGE)
        perp_exit = perp * (Decimal('1') + SLIPPAGE)
        exit_fees = (
            _d(pos.spot_qty) * spot_exit + _d(pos.perp_qty) * perp_exit
        ) * TAKER_FEE
        gross = (
            (spot_exit - _d(pos.spot_entry_price)) * _d(pos.spot_qty)
            + (_d(pos.perp_entry_price) - perp_exit) * _d(pos.perp_qty)
        )
        realized = (
            gross - _d(pos.fees_paid) - exit_fees + _d(pos.funding_received)
        )

        pos.status = 'CLOSED'
        pos.spot_exit_price = spot_exit
        pos.perp_exit_price = perp_exit
        pos.spot_current_price = spot
        pos.perp_current_price = perp
        pos.current_basis_pct = (perp / spot - Decimal('1')) * Decimal('100')
        pos.exit_fees = exit_fees
        pos.fees_paid = _d(pos.fees_paid) + exit_fees
        pos.realized_pnl = realized
        pos.unrealized_pnl = ZERO
        pos.closed_at = now
        pos.close_reason = reason
        pos.save()
        logger.warning(
            "Carry PAPER closed %s: reason=%s, realized $%.4f, "
            "funding $%.4f, fees $%.4f",
            pos.pair.symbol, reason, realized, pos.funding_received, pos.fees_paid,
        )

    @classmethod
    def close_all(cls, account, reason: str, prices=None, now=None, gateway=None) -> dict:
        now = now or timezone.now()
        prices = prices or {}
        result = {'closed': 0, 'errors': []}
        for pos in CarryPosition.objects.filter(account=account, status='OPEN'):
            price_info = prices.get(pos.pair.symbol)
            if price_info:
                spot, perp = price_info[0], price_info[1]
            else:
                spot, perp = pos.spot_current_price, pos.perp_current_price
            try:
                cls.close_position(
                    pos, reason, spot_price=spot, perp_price=perp, now=now,
                    gateway=gateway,
                )
                result['closed'] += 1
            except Exception as exc:
                result['errors'].append(f"{pos.pair.symbol}: {exc}")
                logger.error("Carry close_all failed for %s: %s", pos.pair.symbol, exc)
        return result

    @classmethod
    def reconcile_live_positions(cls, account, now=None, gateway=None) -> dict:
        """
        Двухногий reconciliation всех OPEN LIVE CarryPosition:
        * проверяет наличие и объём SHORT-ноги на перпе;
        * проверяет достаточность баланса базового актива на споте;
        * при недоступности API (None) — fail-closed пропуск без изменений;
        * при пропаже ноги (ADL/ликвидация/ручное закрытие) или дрейфе > 3% —
          помечает позицию как UNHEDGED и фиксирует CRITICAL ReconciliationEvent.
        """
        now = now or timezone.now()
        report = {'verified': 0, 'unhedged': [], 'skipped': [], 'errors': []}
        live_positions = list(
            CarryPosition.objects.filter(
                account=account, mode='LIVE', status='OPEN',
            ).select_related('pair')
        )
        if not live_positions:
            return report

        try:
            gw = gateway or ExchangeGateway(account)
        except ExchangeGatewayError as exc:
            report['errors'].append(f"LIVE carry reconcile шлюз недоступен: {exc}")
            return report

        for pos in live_positions:
            perp_state = gw.get_perp_position(pos.perp_symbol)
            spot_bal = gw.fetch_spot_asset_balance(pos.pair.base_asset)
            if perp_state is None or spot_bal is None:
                msg = (
                    f"{pos.pair.symbol}: пропуск reconcile — биржа не вернула "
                    f"{'perp_position' if perp_state is None else 'spot_balance'}."
                )
                report['skipped'].append(msg)
                logger.warning("Carry LIVE reconcile: %s", msg)
                continue

            issues = []
            expected_perp = _d(pos.perp_qty)
            expected_spot = _d(pos.spot_qty)

            if not perp_state:
                issues.append(
                    f"perp-нога {pos.perp_symbol} отсутствует на бирже (ожидалось SHORT {expected_perp})"
                )
            else:
                if perp_state.get('side') and perp_state['side'] != 'SHORT':
                    issues.append(
                        f"perp-нога {pos.perp_symbol} имеет сторону {perp_state['side']} вместо SHORT"
                    )
                actual_perp = _d(perp_state.get('contracts'))
                if expected_perp > 0:
                    drift = abs(actual_perp - expected_perp) / expected_perp
                    if drift > LEG_MISMATCH_TOLERANCE:
                        issues.append(
                            f"дрейф perp-ноги {drift * 100:.2f}% (биржа={actual_perp}, локально={expected_perp})"
                        )

            actual_spot = _d(spot_bal.get('total'))
            min_expected_spot = expected_spot * (Decimal('1') - LEG_MISMATCH_TOLERANCE)
            if actual_spot < min_expected_spot:
                issues.append(
                    f"недостаточный spot-баланс {pos.pair.base_asset}: "
                    f"биржа={actual_spot}, ожидалось >= {min_expected_spot:.8f}"
                )

            if issues:
                note = f"CARRY UNHEDGED ({pos.pair.symbol}): " + '; '.join(issues)
                pos.status = 'UNHEDGED'
                pos.last_reconciled_at = now
                pos.reconciliation_note = note
                pos.save(update_fields=['status', 'last_reconciled_at', 'reconciliation_note'])
                ReconciliationEvent.objects.create(
                    account=account,
                    symbol=pos.pair.symbol,
                    kind='UNVERIFIED_CLOSE',
                    severity='CRITICAL',
                    message=note,
                )
                report['unhedged'].append(note)
                logger.critical("🚨 %s", note)
            else:
                pos.last_reconciled_at = now
                pos.reconciliation_note = 'OK'
                pos.save(update_fields=['last_reconciled_at', 'reconciliation_note'])
                report['verified'] += 1

        return report

    @classmethod
    def _candidate_pairs(cls, account):
        return list(
            TradingPair.objects.filter(
                exchange=account,
                is_active=True,
                base_asset__in=SUPPORTED_BASES,
                symbol__contains=':',
            ).order_by('symbol')
        )

    @classmethod
    def manage_account(
        cls, account, prices=None, allow_open=False, capital_pct=ZERO, now=None,
        mode='PAPER', gateway=None,
    ) -> dict:
        """Mark/accrue/close all carry positions, optionally open new ones."""
        now = now or timezone.now()
        prices = prices or {}
        mode = str(mode or 'PAPER').upper()
        settings = SystemGlobalSettings.get_settings()
        updates = []
        analyses = []
        errors = []

        for pair in cls._candidate_pairs(account):
            funding_rate = None
            if pair.symbol in prices:
                price_info = prices[pair.symbol]
                spot, perp = price_info[0], price_info[1]
                if len(price_info) >= 3:
                    funding_rate = price_info[2]
            else:
                metric = cls._latest_metric(pair, now=now)
                if metric is None or not metric.spot_price or not metric.mark_price:
                    continue
                max_age = int(settings.carry_max_price_age_minutes or 30)
                age_minutes = (now - metric.event_timestamp).total_seconds() / 60.0
                if age_minutes > max_age:
                    updates.append(
                        f"{pair.symbol}: пропуск mark — котировки устарели "
                        f"({age_minutes:.1f} мин > {max_age})."
                    )
                    continue
                spot, perp = metric.spot_price, metric.mark_price
                funding_rate = metric.funding_rate
            try:
                updates.extend(cls.update_pair(
                    account, pair, spot, perp,
                    funding_rate=funding_rate,
                    now=now,
                    gateway=gateway,
                ))
            except Exception as exc:
                errors.append(f"{pair.symbol}: {exc}")
                continue

            try:
                analysis = cls.analyze_pair(
                    account, pair, capital_pct=capital_pct or Decimal('10'), now=now,
                    spot_price=spot, perp_price=perp,
                )
                if analysis.get('is_actionable'):
                    analyses.append((pair, analysis))
            except Exception as exc:
                errors.append(f"{pair.symbol}: {exc}")

        opened = 0
        if allow_open and settings.carry_execution_enabled:
            open_positions = list(
                CarryPosition.objects.filter(
                    account=account, status__in=['OPEN', 'UNHEDGED'],
                )
            )
            open_count = len(open_positions)
            slots = max(0, int(settings.carry_max_positions or 0) - open_count)
            candidates = [
                (pair, analysis) for pair, analysis in analyses
                if not any(pos.pair_id == pair.id for pos in open_positions)
            ]
            candidates.sort(
                key=lambda item: float(item[1].get('net_apr_pct') or -999),
                reverse=True,
            )

            # The orchestrator budget is for the whole carry path, not per
            # position. Existing open carry capital must consume that budget.
            balance = _d(account.balance_usdt)
            existing_capital = sum(
                (_d(pos.capital_usd) for pos in open_positions), ZERO,
            )
            existing_pct = (
                existing_capital / balance * Decimal('100') if balance > 0 else ZERO
            )
            remaining_pct = max(ZERO, _d(capital_pct) - existing_pct)
            if slots > 0 and candidates and remaining_pct > 0:
                per_position = remaining_pct / Decimal(str(len(candidates[:slots])))
                for pair, analysis in candidates[:slots]:
                    try:
                        cls.open(
                            account, pair, capital_pct=per_position,
                            mode=mode, now=now,
                            spot_price=analysis['spot_price'],
                            perp_price=analysis['perp_price'],
                            gateway=gateway,
                        )
                        opened += 1
                    except Exception as exc:
                        errors.append(f"{pair.symbol}: {exc}")

        return {
            'updated': len(updates),
            'opened': opened,
            'errors': errors,
            'updates': updates,
            'candidates': [
                {
                    'pair': pair.symbol,
                    'net_apr_pct': analysis.get('net_apr_pct'),
                    'basis_pct': analysis.get('basis_pct'),
                }
                for pair, analysis in analyses
            ],
        }
