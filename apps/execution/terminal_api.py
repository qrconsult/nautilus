"""Backend REST API for the unified Nautilus trading terminal (``/terminal/``).

All endpoints are JSON, require an authenticated user and are strictly scoped to
``account__user=request.user``. The helpers in this module are intentionally
plain functions so a future MCP bridge (Release 3) can reuse them directly.
Sensitive account fields (API keys/secrets/password, Telegram bot token) are
never serialized into a response.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timezone as dt_timezone
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.accounts.models import SystemGlobalSettings, UserTradingProfile
from apps.accounts.services import (
    safe_int,
    update_account_deposit_and_risk,
    update_telegram_settings,
)
from apps.core.system_health import collect_system_health
from apps.decision.arbiter import SignalArbiter
from apps.decision.influencer_context import InfluencerContextService
from apps.decision.telegram import TelegramNotifier
from apps.execution.models import Position, TradeProposal
from apps.execution.services import ExecutionEngine
from apps.execution.signal_review import manual_card_passes
from apps.execution.views import _annotate_manual_position, _annotate_proposal
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.derivatives_admission import load_admitted_derivatives
from apps.market_data.indicators import (
    ALLOWED_INDICATORS,
    ALLOWED_TIMEFRAMES,
    compute_chart_payload,
)
from apps.market_data.quality import load_admitted_candles
from apps.market_data.services import CryptoCollector
from apps.market_data.tasks import _create_manual_signal_proposal
from apps.risk.services import RiskManager
from apps.strategies.gate import ResearchGate
from apps.strategies.models import CarryPosition
from apps.strategies.resolver import evaluate_active_strategy, required_candle_timeframes
from apps.strategies.snapshots import RadarSnapshotService
from apps.strategies.studio import StrategyStudioService
from apps.strategies.services import (
    FundingOISqueezeStrategy,
    MeanReversionStrategy,
    ModerateTrendStrategy,
    TrendBreakoutStrategy,
    TripleSuperTrendStrategy,
    VolatilitySqueezeStrategy,
    build_trailing_ladder,
)

logger = logging.getLogger(__name__)

STAFF_SETTING_KEYS = frozenset({
    'execution_mode',
    'strategy_mode',
    'telegram_bot_token',
    'telegram_chat_id',
    'telegram_alerts_enabled',
    'max_risk_per_trade_pct',
})
TRADE_MODES = ('MANUAL', 'PAPER', 'LIVE')


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------

def _error(message: str, status: int = 400) -> JsonResponse:
    return JsonResponse({'ok': False, 'error': str(message)}, status=status)


def _json_safe(value):
    """Recursively convert Decimal/date/datetime values to JSON-safe builtins."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    return value


def _parse_json_body(request) -> dict:
    if not request.body:
        return {}
    try:
        data = json.loads(request.body.decode('utf-8'))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"Некорректный JSON в теле запроса: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("Тело запроса должно быть JSON-объектом.")
    return data


def _to_decimal(value, field: str) -> Decimal:
    if isinstance(value, (bool, list, dict, tuple, set)):
        raise ValueError(f"Некорректное числовое значение поля '{field}'.")
    if value is None or value == '':
        raise ValueError(f"Не указано числовое поле: {field}")
    try:
        dec = Decimal(str(value).strip().replace(',', '.'))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Некорректное числовое значение поля '{field}'.") from exc
    if not dec.is_finite():
        raise ValueError(f"Поле '{field}' должно быть конечным числом.")
    return dec


def _as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ('1', 'true', 'yes', 'on')


def _float_or_none(value) -> float | None:
    return None if value is None else float(value)


def _resolve_user_account(user, account_id=None, create_if_missing=True):
    """Return (accounts queryset, selected account).

    When create_if_missing=True (default, for POST/mutation paths), creates a
    keyless account if none exists. When False (for GET/read-only paths),
    never writes — returns an empty queryset and None selected account.
    """
    accounts = ExchangeAccount.objects.filter(user=user).order_by('id')
    if not accounts.exists() and create_if_missing:
        ExchangeAccount.objects.create(
            user=user,
            name="Bybit Futures (Сигналы)",
            exchange_id='bybit',
            balance_usdt=Decimal('1000.0'),
            is_testnet=False,
        )
        accounts = ExchangeAccount.objects.filter(user=user).order_by('id')

    selected = None
    parsed_account_id = safe_int(account_id)
    if parsed_account_id is not None:
        selected = accounts.filter(id=parsed_account_id).first()
    if selected is None:
        selected = accounts.first()
    return accounts, selected


def _ensure_default_pairs(account, create_if_missing=True):
    """Return active pairs for the account.

    When create_if_missing=True (default, for POST/mutation paths), seeds default
    pairs ONLY on a brand-new account with zero pairs; never resurrects user-removed pairs.
    When False (for GET/read-only paths), never writes.
    """
    if account is None:
        return TradingPair.objects.none()
    all_pairs = TradingPair.objects.filter(exchange=account)
    if not all_pairs.exists() and create_if_missing:
        for symbol in ('BTC/USDT:USDT', 'ETH/USDT:USDT'):
            TradingPair.objects.get_or_create(
                exchange=account,
                symbol=symbol,
                defaults={
                    'base_asset': symbol.split('/')[0],
                    'quote_asset': 'USDT',
                    'is_active': True,
                },
            )
    return TradingPair.objects.filter(exchange=account, is_active=True).order_by('symbol')


def _get_global_settings_readonly():
    """Get global settings without creating a row (for GET/read-only paths).

    Returns an unsaved instance with model defaults if no settings row exists,
    so GET requests never trigger the get_or_create write in get_settings().
    """
    settings = SystemGlobalSettings.objects.order_by('pk').first()
    if settings is not None:
        return settings
    return SystemGlobalSettings(pk=1)  # unsaved — defaults only, no DB write


def _get_risk_policy_readonly():
    """Get active RiskSettings without creating a row (for GET/read-only paths).

    Returns an unsaved instance with model defaults if no active policy exists,
    so GET requests never trigger the create write in RiskManager.get_active_policy().
    """
    from apps.risk.models import RiskSettings
    policy = RiskSettings.objects.filter(is_active=True).first()
    if policy is not None:
        return policy
    return RiskSettings(name='Default Auto Policy')  # unsaved — defaults only


def _research_gate_status_readonly(pair, global_settings, strategy: str) -> dict:
    """Read-only equivalent of ResearchGate.status_for_pair for GET paths.

    Passes global_settings explicitly to ResearchGate.evaluate() so it never
    calls SystemGlobalSettings.get_settings() (which auto-creates a row).
    """
    from apps.strategies.dsr import effective_dsr, quantize_dsr
    decision = ResearchGate.evaluate(pair, settings=global_settings, strategy=strategy)
    result = decision.result
    dsr = effective_dsr(result)
    min_dsr = quantize_dsr(global_settings.min_deflated_sharpe)
    blocked = None
    if not decision.allowed:
        blocked = decision.reason
        if result and dsr is not None and min_dsr is not None and dsr < min_dsr:
            blocked = f"DSR {dsr:.4f} < {min_dsr:.4f}: {decision.reason}"
    return {
        "allowed": decision.allowed,
        "reason": decision.reason,
        "created_at": result.created_at.isoformat() if result else None,
        "oos_net_return_pct": float(result.oos_net_return_pct) if result else None,
        "oos_max_drawdown_pct": float(result.oos_max_drawdown_pct) if result else None,
        "oos_trades": result.oos_trades if result else None,
        "deflated_sharpe": float(dsr) if dsr is not None else None,
        "live_blocked_reason": blocked,
    }


def _effective_strategy_mode_readonly(global_settings) -> str:
    """Read-only equivalent of RadarSnapshotService.effective_strategy_mode.

    Queries StudioStrategy directly to avoid _ensure_imported() writes.
    """
    from apps.strategies.models import StudioStrategy
    for row in StudioStrategy.objects.all():
        cfg = row.config or {}
        if cfg.get('active') and not cfg.get('builtin', False):
            return 'STUDIO_ACTIVE'
    mode = str(getattr(global_settings, 'strategy_mode', None) or 'AUTO').strip().upper()
    return mode or 'AUTO'


def _select_pair(pairs, symbol=None):
    if symbol:
        found = pairs.filter(symbol=symbol).first()
        if found:
            return found
    btc_default = (
        pairs.filter(symbol='BTC/USDT:USDT', is_active=True).first()
        or pairs.filter(symbol='BTC/USDT:USDT').first()
    )
    if btc_default:
        return btc_default
    return pairs.filter(is_active=True).first() or pairs.first()


def _normalize_symbol(raw: str) -> str:
    """Normalize a bare ticker into a CCXT perpetual symbol, preserving explicit CCXT symbols (spot/swap/future)."""
    symbol = str(raw or '').strip().upper().replace(' ', '')
    if not symbol:
        return ''
    if '/' in symbol:
        base, _, tail = symbol.partition('/')
        if not base or not tail:
            return ''
        return f"{base}/{tail}"
    base = symbol[:-4] if symbol.endswith('USDT') else symbol
    return f"{base}/USDT:USDT" if base else ''


class _HoldStrategy:
    """No-op strategy used for CARRY_ONLY or unknown global strategy modes."""

    def analyze(self, symbol="", account=None) -> dict:
        return {
            'action': 'HOLD',
            'strategy': 'carry_only',
            'pair': symbol,
            'reason': 'CARRY_ONLY: направленные входы отключены.',
        }


def _resolve_auto_strategies(symbol: str, account, timeframe: str = '4h') -> list:
    """Подбирает упорядоченный список стратегий под текущий режим рынка (Funding / ADX)."""
    from apps.strategies.backtest import Bar, _adx

    tf = timeframe or '4h'
    pair_qs = TradingPair.objects.filter(symbol=symbol)
    pair = pair_qs.filter(exchange=account).first() if account is not None else pair_qs.first()
    if pair is None:
        return [TrendBreakoutStrategy(timeframe=tf), TripleSuperTrendStrategy(timeframe=tf)]

    now_utc = timezone.now().astimezone(dt_timezone.utc)
    try:
        d_res = load_admitted_derivatives(
            pair, evaluation_time=now_utc, required_fields=('funding',),
        )
    except Exception:
        d_res = None
    if (
        d_res is not None
        and d_res.trusted
        and d_res.latest_point is not None
        and d_res.latest_point.funding_trusted
        and d_res.latest_point.funding_rate is not None
    ):
        fr = float(d_res.latest_point.funding_rate)
        if fr >= 0.0003 or fr <= -0.0002:
            return [FundingOISqueezeStrategy.from_db(symbol, account)]

    try:
        c_res = load_admitted_candles(pair, tf, lookback=60, evaluation_time=now_utc)
    except Exception:
        c_res = None
    if (c_res is None or not c_res.trusted or len(c_res.bars) < 30) and tf != '4h':
        try:
            c_res = load_admitted_candles(pair, '4h', lookback=60, evaluation_time=now_utc)
        except Exception:
            c_res = None
    if c_res is not None and c_res.trusted and len(c_res.bars) >= 30:
        bars = [Bar(ts, o, h, l, c, v) for ts, o, h, l, c, v in c_res.bars]
        adx = _adx(bars, 14)
        if adx and adx[-1] is not None and adx[-1] >= 24.0:
            return [
                TrendBreakoutStrategy(timeframe=tf),
                TripleSuperTrendStrategy(timeframe=tf),
            ]
    return [
        VolatilitySqueezeStrategy(timeframe=tf),
        MeanReversionStrategy(timeframe=tf),
        ModerateTrendStrategy.from_db(symbol, account),
    ]


def _resolve_auto_strategy(symbol: str, account):
    """Автоматически подбирает основную стратегию по текущему режиму рынка (Funding / ADX)."""
    return _resolve_auto_strategies(symbol, account, timeframe='4h')[0]


def _strategy_for_mode(strategy_mode: str, symbol: str, account):
    if strategy_mode == 'AUTO':
        return _resolve_auto_strategy(symbol, account)
    if strategy_mode == 'TREND_BREAKOUT':
        return TrendBreakoutStrategy('4h')
    if strategy_mode == 'VOLATILITY_SQUEEZE':
        return VolatilitySqueezeStrategy('4h')
    if strategy_mode == 'MEAN_REVERSION':
        return MeanReversionStrategy('4h')
    if strategy_mode == 'TRIPLE_SUPERTREND':
        return TripleSuperTrendStrategy()
    if strategy_mode == 'MODERATE_TREND':
        return ModerateTrendStrategy.from_db(symbol, account)
    if strategy_mode == 'FUNDING_SQUEEZE':
        return FundingOISqueezeStrategy.from_db(symbol, account)
    return _HoldStrategy()


def _account_summary(account) -> dict:
    return {
        'id': account.id,
        'name': account.name,
        'exchange_id': account.exchange_id,
        'balance_usdt': float(account.balance_usdt or 0),
        'is_testnet': bool(account.is_testnet),
        'has_api_keys': bool(account.api_key),
    }


def _serialize_position(pos) -> dict:
    ann = _annotate_manual_position(pos)
    return {
        'id': pos.id,
        'symbol': pos.pair.symbol if pos.pair else '',
        'mode': pos.mode,
        'side': pos.side,
        'entry_price': float(pos.entry_price),
        'current_price': float(pos.current_price or pos.entry_price),
        'exit_price': _float_or_none(pos.exit_price),
        'stop_loss_price': _float_or_none(pos.stop_loss_price),
        'initial_stop_price': _float_or_none(pos.initial_stop_price),
        'take_profit_price': _float_or_none(pos.take_profit_price),
        'size': float(pos.size),
        'notional_usd': float(ann['notional_usd']),
        'unrealized_pnl': float(pos.unrealized_pnl or 0),
        'realized_pnl': float(pos.realized_pnl or 0),
        'r_multiple': float(ann['r_multiple']),
        'step_r': float(ann['step_r']),
        'stop_status': ann['stop_status'],
        'next_step': _json_safe(ann['next_step']),
        'ladder': _json_safe(ann['ladder']),
        'strategy_name': pos.strategy_name or '',
        'opened_at': pos.opened_at.isoformat() if pos.opened_at else None,
        'closed_at': pos.closed_at.isoformat() if pos.closed_at else None,
    }


def _serialize_proposal(prop) -> dict:
    ann = _annotate_proposal(prop)
    sig = prop.signal if isinstance(prop.signal, dict) else {}
    return {
        'id': prop.id,
        'symbol': prop.pair.symbol if prop.pair else '',
        'mode': prop.mode,
        'side': prop.side,
        'entry_price': float(prop.entry_price),
        'stop_loss_price': float(prop.stop_loss_price),
        'take_profit_price': _float_or_none(prop.take_profit_price),
        'size_usd': float(prop.size_usd),
        'qty': float(ann['qty']) if ann['qty'] else 0.0,
        'step_r': float(ann['step_r']) if ann['step_r'] is not None else 0.0,
        'ladder': _json_safe(ann['ladder']),
        'reason': prop.reason or '',
        'strategy': ann['strategy'],
        'strategy_title': ann['strategy_title'],
        'confidence': float(sig.get('confidence') or 0.0),
        'expires_at': prop.expires_at.isoformat() if prop.expires_at else None,
        'created_at': prop.created_at.isoformat() if prop.created_at else None,
    }


def _check_live_authorization(user, account) -> tuple[bool, str]:
    """Check user-level authorization for LIVE trading. Returns (allowed, reason).

    Checks: profile trading_mode=LIVE, can_switch_trading_mode, account.research_only.
    These are authorization gates — failures return 403 for explicit LIVE requests.
    """
    if account is not None and account.research_only:
        return False, "LIVE-торговля запрещена для исследовательского аккаунта (research_only)."
    if user is not None:
        from apps.accounts.views import can_switch_trading_mode
        profile = getattr(user, 'profile', None)
        if profile is None:
            profile = UserTradingProfile.objects.filter(user=user).first()
        if profile is None or profile.trading_mode != 'LIVE':
            return False, "LIVE-торговля требует режима LIVE в профиле пользователя."
        if not can_switch_trading_mode(user):
            return False, "Смена режима торговли недоступна для этого пользователя."
    return True, ''


def _check_live_gates(pair, global_settings) -> tuple[bool, str]:
    """Check ResearchGate for LIVE trading. Returns (allowed, reason).

    The global allow_live_trading flag and user authorization are checked
    separately by callers before invoking this.
    """
    gate = ResearchGate.evaluate(
        pair,
        global_settings,
        strategy=ResearchGate.strategy_for_mode(global_settings.strategy_mode),
    )
    if not gate.allowed:
        return False, f"ResearchGate: {gate.reason}"
    return True, ''


# ---------------------------------------------------------------------------
# Chart overlay helpers (open position ALWAYS wins over pending proposal)
# ---------------------------------------------------------------------------

def _price_line(label: str, price: float, color: str, line_style: int,
                line_width: int = 1, kind: str = '') -> dict:
    line = {
        'label': label,
        'title': label,
        'price': float(price),
        'color': color,
        'lineWidth': line_width,
        'lineStyle': line_style,
    }
    if kind:
        line['kind'] = kind
    return line


def _ladder_lines(ladder: list[dict]) -> list[dict]:
    lines = []
    for step in ladder or []:
        trigger_r = float(step.get('trigger_r') or 0)
        label = f"+{trigger_r:g}R → {step.get('label') or ''}"
        line = _price_line(label, float(step['new_stop']), '#f59e0b', 2, kind='ladder')
        line['trigger_r'] = trigger_r
        line['trigger_price'] = float(step.get('trigger_price') or 0)
        lines.append(line)
    return lines


def _stop_color(side: str, stop_price, entry_price: float) -> str:
    if stop_price is None:
        return '#ef5350'
    stop = float(stop_price)
    if (side == 'LONG' and stop >= entry_price) or (side == 'SHORT' and stop <= entry_price):
        return '#f59e0b'  # already at breakeven / in profit
    return '#ef5350'


def _entry_marker(side: str, candles: list[dict], opened_at, label: str = 'Вход') -> list[dict]:
    if not candles or opened_at is None:
        return []
    target_ts = int(opened_at.timestamp())
    previous = [c for c in candles if int(c.get('time', 0)) <= target_ts]
    if not previous:
        return []
    marker_time = max(int(c['time']) for c in previous)
    return [{
        'time': marker_time,
        'position': 'belowBar' if side == 'LONG' else 'aboveBar',
        'color': '#3b82f6',
        'shape': 'arrowUp' if side == 'LONG' else 'arrowDown',
        'text': f"{label} {side}",
        'label': f"{label} {side}",
        'kind': 'entry',
    }]


def _build_chart_overlays(account, pair, candles: list[dict]) -> tuple[list[dict], list[dict]]:
    """Build price lines and markers with strict open-position precedence."""
    position = (
        Position.objects.filter(account=account, pair=pair, status='OPEN')
        .select_related('pair')
        .order_by('-opened_at')
        .first()
    )
    if position is not None:
        entry = float(position.entry_price)
        ann = _annotate_manual_position(position)
        lines = [
            _price_line(f"Вход {position.side} {entry:g}", entry, '#3b82f6', 0, kind='entry'),
        ]
        if position.stop_loss_price is not None:
            stop = float(position.stop_loss_price)
            lines.append(_price_line(
                f"Стоп {stop:g}", stop,
                _stop_color(position.side, stop, entry), 0, line_width=2, kind='stop',
            ))
        if position.take_profit_price is not None:
            lines.append(_price_line(
                f"Цель {float(position.take_profit_price):g}",
                float(position.take_profit_price), '#26a69a', 0, kind='take_profit',
            ))
        lines.extend(_ladder_lines(ann['ladder']))
        return lines, _entry_marker(position.side, candles, position.opened_at)

    proposal = (
        TradeProposal.objects.filter(
            account=account, pair=pair, status='PENDING', expires_at__gt=timezone.now(),
        )
        .select_related('pair')
        .order_by('-created_at')
        .first()
    )
    if proposal is None:
        return [], []

    ann = _annotate_proposal(proposal)
    entry = float(proposal.entry_price)
    lines = [
        _price_line(f"Сигнал {proposal.side} {entry:g}", entry, '#3b82f6', 2, kind='entry'),
        _price_line(
            f"Стоп {float(proposal.stop_loss_price):g}", float(proposal.stop_loss_price),
            '#ef5350', 2, line_width=2, kind='stop',
        ),
    ]
    if proposal.take_profit_price is not None:
        lines.append(_price_line(
            f"Цель {float(proposal.take_profit_price):g}",
            float(proposal.take_profit_price), '#26a69a', 2, kind='take_profit',
        ))
    lines.extend(_ladder_lines(ann['ladder']))
    markers = _entry_marker(proposal.side, candles, proposal.created_at, label='Сигнал')
    return lines, markers


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

@login_required
def terminal_view(request):
    """Render the terminal shell. Read-only: performs NO database writes and NO network calls."""
    accounts, account = _resolve_user_account(
        request.user, request.GET.get('account_id'), create_if_missing=False,
    )
    pairs = _ensure_default_pairs(account, create_if_missing=False)
    pair = _select_pair(pairs, request.GET.get('symbol'))
    is_staff = bool(request.user.is_staff)
    context = {
        'accounts': accounts,
        'account': account,
        'nav_active': 'terminal',
        'shell_compact': True,
        'strategy_modes': SystemGlobalSettings.STRATEGY_MODE_CHOICES,
        'execution_modes': SystemGlobalSettings.EXECUTION_MODE_CHOICES,
        'terminal_config': {
            'account_id': account.id if account else None,
            'symbol': pair.symbol if pair else 'BTC/USDT:USDT',
            'is_staff': is_staff,
            'username': request.user.username,
        },
        'is_staff': is_staff,
        'username': request.user.username,
    }
    return render(request, 'terminal.html', context)


@login_required
def root_view(request):
    """Root entry point: GET opens the Trading Terminal; POST preserves legacy dashboard actions."""
    if request.method == 'POST':
        from apps.execution.views import dashboard_view
        return dashboard_view(request)
    return terminal_view(request)


TV_SUPPORTED_EXCHANGES = frozenset({'BYBIT', 'BINANCE', 'OKX', 'BITGET', 'GATEIO', 'KUCOIN'})


def _tv_symbol_for(pair, account, fallback_symbol: str = '') -> str | None:
    """Символ TradingView для поддерживаемых бирж; None — использовать локальный график."""
    if not account:
        return None
    exchange = str(account.exchange_id or '').upper()
    if exchange not in TV_SUPPORTED_EXCHANGES:
        return None
    if pair is not None:
        base = ''.join(c for c in str(pair.base_asset or '').upper() if c.isalnum())
        quote = ''.join(c for c in str(pair.quote_asset or '').upper() if c.isalnum())
    elif fallback_symbol and '/' in fallback_symbol:
        left, _, right = fallback_symbol.partition('/')
        base = ''.join(c for c in left.upper() if c.isalnum())
        quote = ''.join(c for c in right.split(':')[0].upper() if c.isalnum())
    else:
        return None
    if not base or not quote:
        return None
    return f"{exchange}:{base}{quote}"


def _admitted_metrics_by_pair(pair_list: list, evaluation_time: datetime) -> tuple[dict, dict]:
    """Read-only admitted DerivativesMetric points & states per pair (DC-1)."""
    metric_by_pair = {}
    state_by_pair = {}
    for p in pair_list:
        try:
            d_res = load_admitted_derivatives(
                p, evaluation_time=evaluation_time, lookback=5,
            )
        except Exception:
            state_by_pair[p.id] = 'UNAVAILABLE'
            continue
        state_by_pair[p.id] = d_res.derived_state
        if d_res.trusted and d_res.latest_point is not None:
            metric_by_pair[p.id] = d_res.latest_point
    return metric_by_pair, state_by_pair


@login_required
@require_GET
def api_terminal_bootstrap(request):
    accounts, account = _resolve_user_account(
        request.user, request.GET.get('account_id'), create_if_missing=False,
    )
    if account is None:
        return _error("Нет аккаунта. Создайте аккаунт через POST или настройку профиля.", 404)
    pairs = _ensure_default_pairs(account, create_if_missing=False)
    pair = _select_pair(pairs, request.GET.get('symbol'))

    now = timezone.now()
    now_utc = now.astimezone(dt_timezone.utc)
    global_settings = _get_global_settings_readonly()
    eff_mode = _effective_strategy_mode_readonly(global_settings)
    pair_list = list(pairs)
    metric_by_pair, deriv_state_by_pair = _admitted_metrics_by_pair(pair_list, now_utc)
    try:
        system_health = collect_system_health(
            evaluation_time=now_utc,
            settings_row=global_settings,
            settings_checked=True,
        ).to_dict()
    except Exception:
        system_health = {'state': 'UNAVAILABLE', 'ranking_is_current': False}
    snap_by_pair, snap_meta = RadarSnapshotService.get_or_compute_for_account(
        account,
        pair_list,
        strategy_mode=eff_mode,
        global_settings=global_settings,
        metric_by_pair=metric_by_pair,
        compute_missing=False,
    )

    open_pos_pair_ids = set(
        Position.objects.filter(account=account, status='OPEN').values_list('pair_id', flat=True)
    )
    watchlist = []
    for p in pair_list:
        snap = snap_by_pair.get(p.id)
        scan_payload = (snap.scan_payload or {}) if snap else {}
        evals_by_tf = scan_payload.get('evals_by_tf') or {}
        tf4 = evals_by_tf.get('4h') if isinstance(evals_by_tf.get('4h'), dict) else scan_payload
        action = str((tf4 or {}).get('action') or (snap.action if snap else 'HOLD') or 'HOLD').upper()
        metrics = (tf4 or {}).get('metrics') or {}
        bull = int(metrics.get('bull_supertrends') or 0)
        bear = int(metrics.get('bear_supertrends') or 0)

        m = metric_by_pair.get(p.id)
        mark_price = (
            float(m.mark_price)
            if m is not None and m.mark_price is not None
            else (float(snap.mark_price) if snap and snap.mark_price is not None else None)
        )
        if m is not None and m.funding_rate is not None:
            funding_pct = float(m.funding_rate * 100)
        elif snap is not None and snap.funding_rate is not None:
            funding_pct = float(snap.funding_rate * 100)
        else:
            funding_pct = 0.0

        if m is not None and m.open_interest_usd is not None:
            open_interest_usd = float(m.open_interest_usd)
        elif m is not None and m.open_interest is not None:
            open_interest_usd = float(m.open_interest)
        else:
            open_interest_usd = snap.open_interest_usd if snap else None

        watchlist.append({
            'symbol': p.symbol,
            'base_asset': p.base_asset,
            'quote_asset': p.quote_asset,
            'min_notional': float(p.min_notional or 0),
            'mark_price': mark_price,
            'change_24h_pct': snap.change_24h_pct if snap else None,
            'volume_24h_usd': snap.volume_24h_usd if snap else None,
            'open_interest_usd': open_interest_usd,
            'funding_pct': funding_pct,
            'action': action,
            'bull_supertrends': bull,
            'bear_supertrends': bear,
            'has_open_position': p.id in open_pos_pair_ids,
            'deriv_data_state': deriv_state_by_pair.get(p.id, 'UNAVAILABLE'),
        })

    profile = UserTradingProfile.objects.filter(user=request.user).first()
    if profile is not None:
        preferences = profile.get_terminal_preferences(account.id)
    else:
        # No profile exists — use default preferences without creating a row (GET is read-only).
        from apps.accounts.models import UserTradingProfile as _UTP
        default_prefs = dict(_UTP.DEFAULT_TERMINAL_PREFERENCES)
        default_prefs['favorite_symbols'] = []
        preferences = default_prefs
    favorite_symbols = set(preferences['favorite_symbols'])
    for row in watchlist:
        row['is_favorite'] = row['symbol'] in favorite_symbols
    policy = _get_risk_policy_readonly()

    open_positions = (
        Position.objects.filter(account=account, status='OPEN')
        .select_related('pair')
        .order_by('-opened_at')
    )
    pending_proposals = (
        TradeProposal.objects.filter(
            account=account, status='PENDING', expires_at__gt=now,
        )
        .select_related('pair')
        .order_by('-created_at')
    )
    closed_positions = (
        Position.objects.filter(account=account, status='CLOSED')
        .select_related('pair')
        .order_by('-closed_at')[:20]
    )

    try:
        bases = [p.base_asset for p in pairs if p.base_asset]
        influencer_ctx = _json_safe(
            InfluencerContextService.get_multi_source_context(
                limit=80, watchlist_bases=bases or None, user=request.user,
            )
        )
    except Exception as exc:
        logger.warning("Terminal influencer context unavailable: %s", exc)
        influencer_ctx = {}

    gate = _research_gate_status_readonly(
        pair, global_settings, ResearchGate.strategy_for_mode(global_settings.strategy_mode),
    ) if pair else {'allowed': False, 'reason': 'Нет выбранной пары.'}

    payload = {
        'ok': True,
        'accounts': [_account_summary(acc) for acc in accounts],
        'account': _account_summary(account),
        'selected_symbol': pair.symbol if pair else 'BTC/USDT:USDT',
        'tv_symbol': _tv_symbol_for(pair, account, fallback_symbol='BTC/USDT:USDT'),
        'active_pair': (
            {'symbol': pair.symbol, 'base_asset': pair.base_asset, 'quote_asset': pair.quote_asset}
            if pair else None
        ),
        'empty_reason': (
            None if pair else
            'Нет активных пар. Добавьте тикер через поиск или нажмите «Обновить данные».'
        ),
        'empty_action': None if pair else 'refresh_data',
        'watchlist': watchlist,
        'preferences': preferences,
        'is_staff': bool(request.user.is_staff),
        'global_settings': {
            'execution_mode': global_settings.execution_mode,
            'strategy_mode': global_settings.strategy_mode,
            'strategy_modes': [
                {'value': k, 'label': f'{k} — {lbl}'}
                for k, lbl in SystemGlobalSettings.STRATEGY_MODE_CHOICES
            ],
            'allow_live_trading': bool(global_settings.allow_live_trading),
            'require_research_approval': bool(global_settings.require_research_approval),
            'telegram_alerts_enabled': bool(global_settings.telegram_alerts_enabled),
            'telegram_chat_id': global_settings.telegram_chat_id or '',
            'telegram_configured': bool(global_settings.telegram_bot_token),
        },
        'risk_policy': {
            'max_risk_per_trade_pct': float(policy.max_risk_per_trade_pct),
            'max_position_pct': float(policy.max_position_pct),
            'max_leverage': float(policy.max_leverage),
            'max_open_positions': int(policy.max_open_positions),
        },
        'open_positions': [_serialize_position(pos) for pos in open_positions],
        'pending_proposals': [_serialize_proposal(prop) for prop in pending_proposals],
        'closed_positions': [_serialize_position(pos) for pos in closed_positions],
        'influencer_ctx': influencer_ctx,
        'research_gate': _json_safe(gate),
        'snapshots_stale': bool(snap_meta['is_stale']),
        'snapshots_age_minutes': snap_meta['age_minutes'],
        'system_health': system_health,
        'ranking_is_current': bool(system_health.get('ranking_is_current')),
    }
    return JsonResponse(payload)


@login_required
@require_GET
def api_terminal_chart(request):
    accounts, account = _resolve_user_account(
        request.user, request.GET.get('account_id'), create_if_missing=False,
    )
    if account is None:
        return _error("Нет аккаунта. Создайте аккаунт через POST или настройку профиля.", 404)
    pairs = _ensure_default_pairs(account, create_if_missing=False)
    symbol = request.GET.get('symbol')
    if symbol:
        pair = (
            pairs.filter(symbol=symbol).first()
            or TradingPair.objects.filter(exchange=account, symbol=symbol).first()
        )
    else:
        pair = _select_pair(pairs)
    if pair is None:
        return _error(f"Пара '{symbol}' не найдена на этом аккаунте.", 400)

    timeframe = request.GET.get('timeframe') or '4h'
    if timeframe not in ALLOWED_TIMEFRAMES:
        return _error(
            f"Неподдерживаемый таймфрейм '{timeframe}'. Допустимые: {', '.join(ALLOWED_TIMEFRAMES)}",
            400,
        )

    profile = UserTradingProfile.objects.filter(user=request.user).first()
    if profile is not None:
        preferences = profile.get_terminal_preferences()
    else:
        # No profile exists — use default preferences without creating a row (GET is read-only).
        from apps.accounts.models import UserTradingProfile as _UTP
        preferences = dict(_UTP.DEFAULT_TERMINAL_PREFERENCES)
        preferences['favorite_symbols'] = []
    raw_indicators = request.GET.get('indicators')
    if raw_indicators is None:
        indicators = preferences['indicators']
    else:
        indicators = [k.strip() for k in raw_indicators.split(',') if k.strip() in ALLOWED_INDICATORS]
    # GET is strictly read-only: reject any fetch request. Fetching must go through POST/background.
    fetch_param = request.GET.get('fetch')
    if fetch_param not in (None, '', '0'):
        return _error(
            "Fetching data via GET is not allowed. Use POST/background paths to refresh market data.",
            400,
        )
    raw_limit = request.GET.get('limit')
    try:
        chart_limit = max(50, min(int(raw_limit), 5000)) if raw_limit is not None else 2000
    except (TypeError, ValueError):
        chart_limit = 2000

    try:
        payload = dict(compute_chart_payload(
            pair, timeframe, indicators, limit=chart_limit, fetch_if_missing=False,
        ))
    except ValueError as exc:
        return _error(exc, 400)
    except Exception as exc:
        logger.warning("Terminal chart payload failed for %s: %s", pair.symbol, exc)
        return _error(f"Не удалось построить график: {exc}", 400)

    price_lines, markers = _build_chart_overlays(account, pair, payload.get('candles', []))

    from apps.decision.trade_card import build_trade_decision_card
    from apps.market_data.bootstrap_pool import get_pair_market_snapshot
    from apps.market_data.quality import evaluation_cache
    from apps.strategies.resolver import evaluate_active_strategy

    global_settings = _get_global_settings_readonly()
    with evaluation_cache():
        try:
            signal = _json_safe(evaluate_active_strategy(
                pair, account, global_settings, readonly=True,
            ))
        except Exception as exc:
            logger.warning("Terminal strategy snapshot failed for %s: %s", pair.symbol, exc)
            signal = {'action': 'HOLD', 'reason': str(exc)}

        gate = _research_gate_status_readonly(
            pair, global_settings, ResearchGate.strategy_for_mode(global_settings.strategy_mode),
        )
        arbiter = SignalArbiter.evaluate(signal, account=account, use_remote_embeddings=False)
        snapshot = get_pair_market_snapshot(pair)
        policy = _get_risk_policy_readonly()
        trade_card = _json_safe(
            build_trade_decision_card(pair, account, policy, signal, arbiter, snapshot)
        )
    payload.update({
        'ok': True,
        'is_active': bool(pair.is_active),
        'bars_count': len(payload.get('candles') or []),
        'price_lines': price_lines,
        'markers': markers,
        'signal': signal,
        'arbiter': arbiter,
        'trade_card': trade_card,
        'research_gate': _json_safe(gate),
    })
    return JsonResponse(payload)


@login_required
@require_POST
def api_terminal_preferences(request):
    try:
        data = _parse_json_body(request)
    except ValueError as exc:
        return _error(exc, 400)

    profile, _ = UserTradingProfile.objects.get_or_create(user=request.user)
    current = profile.get_terminal_preferences()
    updated = dict(current)
    raw_preferences = (
        profile.terminal_preferences if isinstance(profile.terminal_preferences, dict) else {}
    )

    favorite_account = None
    if 'favorite_symbols' in data:
        _, favorite_account = _resolve_user_account(request.user, data.get('account_id'))
        raw_favorites = data.get('favorite_symbols')
        if not isinstance(raw_favorites, list):
            return _error("favorite_symbols должен быть списком символов.", 400)
        requested = []
        seen_symbols = set()
        for value in raw_favorites:
            if not isinstance(value, str):
                continue
            symbol = value.strip()
            if symbol and len(symbol) <= 64 and symbol not in seen_symbols:
                requested.append(symbol)
                seen_symbols.add(symbol)
        if len(requested) > 500:
            return _error("Можно сохранить не более 500 избранных тикеров на счёт.", 400)
        available = set(
            TradingPair.objects.filter(
                exchange=favorite_account, is_active=True, symbol__in=requested,
            ).values_list('symbol', flat=True)
        )
        unknown = [symbol for symbol in requested if symbol not in available]
        if unknown:
            return _error(f"Тикер не найден среди активных пар счёта: {unknown[0]}.", 400)
        favorite_map = raw_preferences.get('favorite_symbols_by_account')
        favorite_map = dict(favorite_map) if isinstance(favorite_map, dict) else {}
        favorite_map[str(favorite_account.id)] = requested
        updated['favorite_symbols_by_account'] = favorite_map
        updated['favorite_symbols'] = requested
    elif isinstance(raw_preferences.get('favorite_symbols_by_account'), dict):
        # Regular preference saves (timeframe, chart engine, etc.) must not
        # erase the account-scoped favorites stored alongside them.
        updated['favorite_symbols_by_account'] = raw_preferences['favorite_symbols_by_account']

    if 'timeframe' in data and data['timeframe'] in UserTradingProfile.ALLOWED_TERMINAL_TIMEFRAMES:
        updated['timeframe'] = data['timeframe']
    if 'chart_engine' in data and data['chart_engine'] in UserTradingProfile.ALLOWED_CHART_ENGINES:
        updated['chart_engine'] = data['chart_engine']
    if 'bottom_tab' in data and data['bottom_tab'] in UserTradingProfile.ALLOWED_BOTTOM_TABS:
        updated['bottom_tab'] = data['bottom_tab']
    if 'right_tab' in data and data['right_tab'] in UserTradingProfile.ALLOWED_RIGHT_TABS:
        updated['right_tab'] = data['right_tab']
    if 'indicators' in data and isinstance(data['indicators'], list):
        seen = set()
        updated['indicators'] = [
            key for key in data['indicators']
            if isinstance(key, str) and key in UserTradingProfile.ALLOWED_TERMINAL_INDICATORS
            and not (key in seen or seen.add(key))
        ]

    trade_mode_synced = False
    if 'trade_mode' in data and data['trade_mode'] in UserTradingProfile.ALLOWED_TERMINAL_TRADE_MODES:
        req_trade_mode = data['trade_mode']
        if req_trade_mode == 'MANUAL':
            updated['trade_mode'] = 'MANUAL'
        else:
            from apps.accounts.views import can_switch_trading_mode

            if can_switch_trading_mode(request.user):
                updated['trade_mode'] = req_trade_mode
                profile.trading_mode = req_trade_mode
                trade_mode_synced = True

    profile.terminal_preferences = updated
    profile.save(update_fields=['terminal_preferences', 'trading_mode', 'updated_at'])
    return JsonResponse({
        'ok': True,
        'preferences': profile.get_terminal_preferences(
            favorite_account.id if favorite_account else None,
        ),
        'trading_mode': profile.trading_mode,
        'trading_mode_synced': trade_mode_synced,
    })


@login_required
@require_POST
def api_terminal_watchlist(request):
    try:
        data = _parse_json_body(request)
    except ValueError as exc:
        return _error(exc, 400)
    _, account = _resolve_user_account(request.user, data.get('account_id'))
    action = str(data.get('action') or '').strip().lower()

    if action == 'seed_liquid_pool':
        from apps.market_data.bootstrap_pool import activate_liquid_pool
        limit_val = safe_int(data.get('limit') if data.get('limit') not in (None, '') else 8)
        if limit_val is None or limit_val < 1:
            return _error("Поле limit должно быть положительным целым числом.", 400)
        activated = activate_liquid_pool(account, limit=min(limit_val, 30))
        return JsonResponse({
            'ok': True,
            'activated': [p.symbol for p in activated],
        })

    symbol = _normalize_symbol(data.get('symbol'))
    if not symbol:
        return _error("Укажите символ тикера (например, SOL или SOL/USDT:USDT).", 400)

    if action == 'add':
        try:
            collector = CryptoCollector(account.exchange_id, account)
        except Exception as exc:
            return _error(f"Биржа {account.exchange_id} недоступна: {exc}", 400)
        try:
            pair = collector.ensure_pair(symbol)
        except ValueError as exc:
            suggestions = []
            try:
                suggestions = [
                    item['symbol'] for item in collector.fetch_markets(
                        search=symbol.split('/')[0], limit=5,
                    )
                ]
            except Exception:
                pass
            hint = f" Похожие: {', '.join(suggestions)}" if suggestions else ""
            return _error(f"{exc}{hint}", 400)
        except Exception as exc:
            return _error(f"Не удалось проверить символ {symbol}: {exc}", 400)

        if not pair.is_active:
            pair.is_active = True
            pair.save(update_fields=['is_active'])

        try:
            if getattr(settings, 'MDF_FUNDING_WRITER_INTEGRATION_ENABLED', False):
                now_utc = timezone.now()
                collector.backfill_funding_for_pair(
                    pair, days=30,
                    evaluation_time=now_utc,
                    collection_timestamp=now_utc,
                )
            else:
                collector.backfill_funding_for_pair(pair, days=30)
        except Exception as exc:
            logger.warning("Terminal funding backfill failed for %s: %s", pair.symbol, exc)

        try:
            collector.fetch_and_save_candles(pair.symbol, '4h', 260, account=account)
        except Exception as exc:
            logger.warning("Terminal initial candles failed for %s: %s", pair.symbol, exc)
        try:
            if getattr(settings, 'MDF_DERIV_WRITER_INTEGRATION_ENABLED', False):
                now_utc = timezone.now()
                collector.fetch_and_save_derivatives(
                    pair.symbol, account,
                    evaluation_time=now_utc,
                    collection_timestamp=now_utc,
                )
            else:
                collector.fetch_and_save_derivatives(pair.symbol, account)
        except Exception as exc:
            logger.warning("Terminal initial derivatives failed for %s: %s", pair.symbol, exc)

        return JsonResponse({
            'ok': True,
            'pair': {
                'symbol': pair.symbol,
                'base_asset': pair.base_asset,
                'min_notional': float(pair.min_notional or 0),
            },
        })

    if action == 'remove':
        pair = TradingPair.objects.filter(exchange=account, symbol=symbol).first()
        if pair is not None and pair.is_active:
            pair.is_active = False
            pair.save(update_fields=['is_active'])
            RadarSnapshotService.invalidate(account=account, pair=pair)
        return JsonResponse({'ok': True, 'symbol': symbol, 'removed': pair is not None})

    return _error("Неизвестное действие watchlist. Ожидалось 'add', 'remove' или 'seed_liquid_pool'.", 400)


def _scan_pairs(account, pairs, global_settings) -> dict:
    """Public-data market scan: MANUAL proposals in SIGNALS mode, unified with resolver.py."""
    influencer_ctx = InfluencerContextService.get_recent_context(limit=10)
    scanned = 0
    created = 0
    signals_found = 0
    skipped_open = 0
    errors: list[str] = []
    current_prices: dict[str, Decimal] = {}

    try:
        collector = CryptoCollector(account.exchange_id, account)
    except Exception as exc:
        return {'ok': False, 'error': f"Биржа недоступна: {exc}"}

    needed_tfs = list(required_candle_timeframes(global_settings.strategy_mode, account=account))
    if '4h' not in needed_tfs:
        needed_tfs.append('4h')

    for pair in pairs:
        try:
            metric = collector.fetch_and_save_derivatives(pair.symbol, account)
            for tf_need in needed_tfs:
                collector.fetch_and_save_candles(pair.symbol, tf_need, 260, account=account)
            scanned += 1
            if metric and metric.mark_price:
                current_prices[pair.symbol] = metric.mark_price

            sig = evaluate_active_strategy(pair, account, global_settings)
            if sig.get('action') not in ('LONG', 'SHORT'):
                continue
            signals_found += 1
            already_open = (
                Position.objects.filter(account=account, pair=pair, status='OPEN').exists()
                or CarryPosition.objects.filter(account=account, pair=pair, status='OPEN').exists()
            )
            if already_open:
                skipped_open += 1
                continue
            if global_settings.execution_mode != 'SIGNALS':
                continue

            proposal, size_usd, qty = _create_manual_signal_proposal(
                account, pair, sig, influencer_ctx=influencer_ctx,
            )
            if proposal is not None:
                created += 1
                TelegramNotifier.send_signal_alert(
                    sig,
                    size_usd=size_usd if size_usd > 0 else None,
                    qty=qty if qty > 0 else None,
                    influencer_ctx=influencer_ctx,
                )
        except Exception as exc:
            errors.append(f"{pair.symbol}: {exc}")

    trailing_updates = []
    if current_prices:
        try:
            trailing_updates = ExecutionEngine.update_positions_trailing(
                account, current_prices, modes={'MANUAL'},
            )
        except Exception as exc:
            errors.append(f"Трейлинг: {exc}")

    pair_list = list(pairs)
    if pair_list:
        try:
            RadarSnapshotService.refresh_for_account(
                account,
                pairs=pair_list,
                strategy_modes={RadarSnapshotService.effective_strategy_mode(global_settings), 'AUTO'},
                global_settings=global_settings,
            )
        except Exception as exc:
            logger.warning("RadarSnapshot refresh after _scan_pairs failed: %s", exc)

    mode_note = (
        f" Найдено входов по стратегии: {signals_found}, но execution_mode={global_settings.execution_mode} (карточки создаются в SIGNALS)."
        if signals_found > created and global_settings.execution_mode != 'SIGNALS'
        else ""
    )
    return {
        'ok': True,
        'scanned': scanned,
        'signals_found': signals_found,
        'created': created,
        'skipped_open': skipped_open,
        'trailing_updates': trailing_updates,
        'errors': errors,
        'summary': (
            f"Скан завершён: проверено пар {scanned}, новых сигналов {created}, "
            f"обновлений трейлинга {len(trailing_updates)}.{mode_note}"
        ),
    }


def _take_signal(data: dict, user, global_settings) -> JsonResponse:
    proposal_id = safe_int(data.get('proposal_id'))
    if proposal_id is None:
        return _error("Некорректный proposal_id.", 400)
    with transaction.atomic():
        proposal = (
            TradeProposal.objects.select_for_update()
            .select_related('account', 'pair')
            .filter(id=proposal_id, account__user=user, status='PENDING')
            .first()
        )
        if proposal is None:
            return _error("Сигнал не найден или уже обработан.", 404)

        if proposal.expires_at <= timezone.now():
            proposal.status = 'EXPIRED'
            proposal.decided_at = timezone.now()
            proposal.save(update_fields=['status', 'decided_at'])
            return _error("Срок действия сигнала истёк.", 400)

        try:
            entry = (
                _to_decimal(data['actual_entry_price'], 'actual_entry_price')
                if data.get('actual_entry_price') not in (None, '')
                else proposal.entry_price
            )
            stop = (
                _to_decimal(data['actual_stop_loss'], 'actual_stop_loss')
                if data.get('actual_stop_loss') not in (None, '')
                else proposal.stop_loss_price
            )
            size_usd = (
                _to_decimal(data['actual_size_usd'], 'actual_size_usd')
                if data.get('actual_size_usd') not in (None, '')
                else proposal.size_usd
            )
        except ValueError as exc:
            return _error(exc, 400)

        if entry <= 0 or stop <= 0 or size_usd <= 0:
            return _error("Цена входа, стоп и объём должны быть больше нуля.", 400)
        if proposal.side == 'LONG' and stop >= entry:
            return _error("Для LONG стоп-лосс должен быть ниже цены входа.", 400)
        if proposal.side == 'SHORT' and stop <= entry:
            return _error("Для SHORT стоп-лосс должен быть выше цены входа.", 400)

        target_mode = data.get('mode') if data.get('mode') in TRADE_MODES else proposal.mode
        explicit_live_requested = data.get('mode') == 'LIVE'
        if target_mode == 'LIVE':
            # Step 1: global allow_live_trading flag → 400 (global config gate)
            if not global_settings.allow_live_trading:
                return _error("LIVE-торговля отключена в глобальных настройках.", 400)
            # Step 2: authorization check (profile, can_switch, research_only) → 403 for explicit requests
            auth_ok, auth_reason = _check_live_authorization(user, proposal.account)
            if not auth_ok:
                if explicit_live_requested:
                    return _error(auth_reason, 403)
                target_mode = 'PAPER'
            else:
                # Step 3: ResearchGate → 400 on failure
                allowed, reason = _check_live_gates(proposal.pair, global_settings)
                if not allowed:
                    return _error(reason, 400)

        if proposal.mode == 'MANUAL' and not manual_card_passes(proposal, global_settings, timezone.now()):
            return _error('Карточка не прошла проверку. Доступно только наблюдение.', 400)

        sig = proposal.signal if isinstance(proposal.signal, dict) else {}
        try:
            pos = ExecutionEngine.open_position(
                account=proposal.account,
                pair=proposal.pair,
                side=proposal.side,
                size_usd=size_usd,
                entry_price=entry,
                stop_loss_price=stop,
                take_profit_price=proposal.take_profit_price,
                mode=target_mode,
                trailing_step_r=sig.get('step_r') or 1.0,
                strategy_name=str(sig.get('strategy') or 'triple_supertrend'),
                leverage=sig.get('recommended_leverage') or 1,
                require_reduce_only_stop=bool(sig.get('require_reduce_only_stop', False)),
            )
        except Exception as exc:
            return _error(f"Не удалось открыть позицию: {exc}", 400)

        proposal.position = pos
        proposal.status = 'CONFIRMED'
        proposal.decided_at = timezone.now()
        proposal.save(update_fields=['status', 'decided_at', 'position'])
        return JsonResponse({'ok': True, 'position': _serialize_position(pos), 'mode': target_mode})


def _open_trade(data: dict, account, profile, global_settings) -> JsonResponse:
    try:
        symbol = _normalize_symbol(data.get('symbol'))
    except Exception:
        symbol = ''
    pair = TradingPair.objects.filter(exchange=account, symbol=symbol).first()
    if pair is None:
        return _error(f"Пара '{data.get('symbol')}' не найдена на этом аккаунте.", 400)

    side = str(data.get('side') or '').strip().upper()
    if side not in ('LONG', 'SHORT'):
        return _error("Укажите направление LONG или SHORT.", 400)

    default_mode = profile.get_terminal_preferences()['trade_mode']
    requested_mode = data.get('mode') if data.get('mode') in TRADE_MODES else None
    explicit_live_requested = requested_mode == 'LIVE'

    if requested_mode:
        mode = requested_mode
    else:
        mode = default_mode
        if mode not in TRADE_MODES:
            mode = 'MANUAL'

    # Fail-closed: if mode resolves to LIVE, all gates must pass.
    if mode == 'LIVE':
        # Step 1: global allow_live_trading flag → 400 (global config gate)
        if not global_settings.allow_live_trading:
            return _error("LIVE-торговля отключена в глобальных настройках.", 400)
        # Step 2: authorization check (profile, can_switch, research_only) → 403 for explicit requests
        auth_ok, auth_reason = _check_live_authorization(account.user, account)
        if not auth_ok:
            if explicit_live_requested:
                return _error(auth_reason, 403)
            mode = 'PAPER'  # derived LIVE from profile but not authorized → fall back to PAPER
        else:
            # Step 3: ResearchGate → 400 on failure
            allowed, reason = _check_live_gates(pair, global_settings)
            if not allowed:
                return _error(reason, 400)

    try:
        entry = _to_decimal(data.get('entry_price'), 'entry_price')
        stop = _to_decimal(data.get('stop_loss'), 'stop_loss')
        take_profit = (
            _to_decimal(data['take_profit'], 'take_profit')
            if data.get('take_profit') not in (None, '')
            else None
        )
        raw_size = data.get('size_usd')
        size_usd = _to_decimal(raw_size, 'size_usd') if raw_size not in (None, '') else None
        step_r = (
            _to_decimal(data['trailing_step_r'], 'trailing_step_r')
            if data.get('trailing_step_r') not in (None, '')
            else Decimal('1.0')
        )
    except ValueError as exc:
        return _error(exc, 400)

    if entry <= 0 or stop <= 0:
        return _error("Цена входа и стоп-лосс должны быть положительными.", 400)
    if side == 'LONG' and stop >= entry:
        return _error("Для LONG стоп-лосс должен быть ниже цены входа.", 400)
    if side == 'SHORT' and stop <= entry:
        return _error("Для SHORT стоп-лосс должен быть выше цены входа.", 400)
    if take_profit is not None:
        if take_profit <= 0:
            return _error("Тейк-профит должен быть положительным.", 400)
        if side == 'LONG' and take_profit <= entry:
            return _error("Для LONG тейк-профит должен быть выше входа.", 400)
        if side == 'SHORT' and take_profit >= entry:
            return _error("Для SHORT тейк-профит должен быть ниже входа.", 400)
    if step_r <= 0:
        return _error("Шаг трейлинга (trailing_step_r) должен быть больше нуля.", 400)

    if size_usd is None:
        size_usd = ExecutionEngine.calculate_position_size(account, pair, entry, stop)
    if size_usd <= 0:
        return _error(
            "Авто-расчёт объёма дал 0 (проверьте депозит, риск и минимальный notional пары).",
            400,
        )

    try:
        pos = ExecutionEngine.open_position(
            account=account,
            pair=pair,
            side=side,
            size_usd=size_usd,
            entry_price=entry,
            stop_loss_price=stop,
            take_profit_price=take_profit,
            mode=mode,
            trailing_step_r=step_r,
            strategy_name='manual_custom',
        )
    except Exception as exc:
        return _error(f"Не удалось открыть позицию: {exc}", 400)
    return JsonResponse({'ok': True, 'position': _serialize_position(pos), 'mode': mode})


def _close_position(data: dict, user) -> JsonResponse:
    position_id = safe_int(data.get('position_id'))
    if position_id is None:
        return _error("Некорректный position_id.", 400)
    pos = (
        Position.objects.filter(id=position_id, account__user=user, status='OPEN')
        .select_related('pair', 'account')
        .first()
    )
    if pos is None:
        return _error("Открытая позиция не найдена.", 404)

    raw_exit = data.get('actual_exit_price')
    explicit_exit = None
    if raw_exit not in (None, ''):
        try:
            explicit_exit = _to_decimal(raw_exit, 'actual_exit_price')
        except ValueError as exc:
            return _error(exc, 400)
        if explicit_exit <= 0:
            return _error("Цена закрытия должна быть больше нуля.", 400)

    try:
        if pos.mode == 'MANUAL':
            ExecutionEngine.close_manual_position(pos, exit_price=explicit_exit)
        elif pos.mode == 'PAPER':
            if explicit_exit is not None:
                exit_price = explicit_exit
            else:
                now_utc = timezone.now().astimezone(dt_timezone.utc)
                try:
                    d_res = load_admitted_derivatives(
                        pos.pair,
                        evaluation_time=now_utc,
                        required_fields=('mark',),
                    )
                except Exception:
                    d_res = None
                admitted_mark = (
                    d_res.latest_point.mark_price
                    if (
                        d_res is not None
                        and d_res.trusted
                        and d_res.latest_point is not None
                        and d_res.latest_point.mark_trusted
                    )
                    else None
                )
                exit_price = (
                    admitted_mark
                    if admitted_mark is not None and admitted_mark > 0
                    else (pos.current_price or pos.entry_price)
                )
            # Single slippage is applied inside finalize_close — never pre-slip here.
            ExecutionEngine.finalize_close(
                pos, exit_price, "Закрытие из терминала",
                order_type='MARKET', apply_slippage=True,
            )
        elif pos.mode == 'LIVE':
            ExecutionEngine._close_live_position(pos, "Закрытие из терминала")
        else:
            return _error(f"Неизвестный режим позиции: {pos.mode}", 400)
    except Exception as exc:
        return _error(f"Не удалось закрыть позицию: {exc}", 400)

    pos.refresh_from_db()
    return JsonResponse({
        'ok': True,
        'position': _serialize_position(pos),
        'exit_price': float(pos.exit_price) if pos.exit_price is not None else None,
    })


def _update_settings(data: dict, user, account) -> JsonResponse:
    # Staff-only keys are rejected BEFORE any owner field is modified.
    if any(key in data for key in STAFF_SETTING_KEYS) and not user.is_staff:
        return _error(
            "Изменение глобальных настроек доступно только администратору (staff).",
            403,
        )

    global_settings = SystemGlobalSettings.get_settings()
    prev_strategy_mode = global_settings.strategy_mode
    policy = RiskManager.get_active_policy()
    updated: list[str] = []

    if 'balance_usdt' in data or 'max_risk_per_trade_pct' in data:
        try:
            _, policy, risk_updated = update_account_deposit_and_risk(
                account,
                balance_raw=data.get('balance_usdt') if 'balance_usdt' in data else None,
                risk_pct_raw=data.get('max_risk_per_trade_pct') if 'max_risk_per_trade_pct' in data else None,
                can_edit_global_risk=user.is_staff,
            )
            updated.extend(risk_updated)
        except ValueError as exc:
            return _error(exc, 400)
        except PermissionError as exc:
            return _error(exc, 403)

    if user.is_staff:
        if 'execution_mode' in data:
            allowed_values = {choice[0] for choice in SystemGlobalSettings.EXECUTION_MODE_CHOICES}
            if data['execution_mode'] not in allowed_values:
                return _error("Недопустимый execution_mode.", 400)
            global_settings.execution_mode = data['execution_mode']
            updated.append('execution_mode')
        if 'strategy_mode' in data:
            allowed_values = {choice[0] for choice in SystemGlobalSettings.STRATEGY_MODE_CHOICES}
            if data['strategy_mode'] not in allowed_values:
                return _error("Недопустимый strategy_mode.", 400)
            global_settings.strategy_mode = data['strategy_mode']
            updated.append('strategy_mode')
        if any(k in data for k in ('telegram_bot_token', 'telegram_chat_id', 'telegram_alerts_enabled')):
            tg_fields = update_telegram_settings(
                global_settings,
                raw_token=data.get('telegram_bot_token', ''),
                chat_id=data.get('telegram_chat_id', global_settings.telegram_chat_id),
                enabled=_as_bool(data['telegram_alerts_enabled'])
                if 'telegram_alerts_enabled' in data
                else global_settings.telegram_alerts_enabled,
            )
            updated.extend([f for f in tg_fields if f in data])
        elif any(key in updated for key in ('execution_mode', 'strategy_mode')):
            global_settings.save(update_fields=[k for k in ('execution_mode', 'strategy_mode') if k in updated])
        if 'strategy_mode' in updated:
            StrategyStudioService.sync_from_global_mode(global_settings.strategy_mode)
            if global_settings.strategy_mode != prev_strategy_mode:
                RadarSnapshotService.invalidate(strategy_mode=global_settings.strategy_mode)
                RadarSnapshotService.invalidate(account=account)

    return JsonResponse({
        'ok': True,
        'updated': updated,
        'balance_usdt': float(account.balance_usdt or 0),
        'max_risk_per_trade_pct': float(policy.max_risk_per_trade_pct),
        'execution_mode': global_settings.execution_mode,
        'strategy_mode': global_settings.strategy_mode,
    })


def _test_telegram() -> JsonResponse:
    text = (
        "<b>Nautilus Terminal</b>\n"
        "Проверка связи пройдена. Сюда будут приходить сигналы и уведомления по позициям."
    )
    sender = getattr(TelegramNotifier, 'send_message', None)
    ok = bool(sender(text)) if callable(sender) else bool(TelegramNotifier._send_html(text))
    if not ok:
        return JsonResponse({
            'ok': False,
            'sent': False,
            'error': 'Не удалось отправить сообщение в Telegram. Проверьте токен бота, Chat ID и галочку алертов.',
        }, status=400)
    return JsonResponse({'ok': True, 'sent': True})


@login_required
@require_POST
def api_terminal_action(request):
    """Unified JSON POST dispatcher for all terminal trading actions."""
    try:
        data = _parse_json_body(request)
    except ValueError as exc:
        return _error(exc, 400)

    action = str(data.get('action') or '').strip().lower()
    from apps.core.spa_shell import check_mutation_gate
    gate_resp = check_mutation_gate(
        request, f"terminal_action:{action}", payload=data,
    )
    if gate_resp is not None:
        return gate_resp
    entry_price_supplied = data.get('entry_price') is not None
    if entry_price_supplied and action not in (
        'open_trade', 'take_signal', 'scan_pair', 'scan_all',
    ):
        modify_actions = {
            'modify_position', 'update_position', 'edit_position',
            'update_open_position', 'move_stop', 'update_stop',
            'modify_trade',
        }
        position_id = data.get('position_id') or data.get('id')
        open_positions = Position.objects.filter(
            account__user=request.user, status='OPEN',
        )
        if position_id is not None:
            try:
                open_positions = open_positions.filter(pk=int(position_id))
            except (TypeError, ValueError):
                open_positions = open_positions.none()
            if open_positions.exists():
                return JsonResponse({
                    'ok': False,
                    'error': 'entry_price заблокирован для открытой позиции',
                    'code': 'OPEN_POSITION_ENTRY_LOCKED',
                }, status=400)
        elif action in modify_actions and open_positions.exists():
            return JsonResponse({
                'ok': False,
                'error': 'entry_price заблокирован для открытой позиции',
                'code': 'OPEN_POSITION_ENTRY_LOCKED',
            }, status=400)
    accounts, account = _resolve_user_account(request.user, data.get('account_id'))
    global_settings = SystemGlobalSettings.get_settings()

    if action in ('scan_pair', 'scan_all'):
        pairs = _ensure_default_pairs(account)
        if action == 'scan_pair':
            symbol = _normalize_symbol(data.get('symbol'))
            selected = pairs.filter(symbol=symbol).first()
            if selected is None:
                return _error(f"Пара '{symbol or data.get('symbol') or ''}' не найдена в watchlist.", 404)
            pairs = [selected]
        scan_res = _scan_pairs(account, pairs, global_settings)
        return JsonResponse(scan_res, status=200 if scan_res.get('ok') else 400)

    if action == 'take_signal':
        return _take_signal(data, request.user, global_settings)

    if action == 'skip_signal':
        proposal_id = safe_int(data.get('proposal_id'))
        if proposal_id is None:
            return _error("Некорректный proposal_id.", 400)
        with transaction.atomic():
            proposal = (
                TradeProposal.objects.select_for_update()
                .filter(id=proposal_id, account__user=request.user, status='PENDING')
                .first()
            )
            if proposal is None:
                return _error("Сигнал не найден или уже обработан.", 404)
            proposal.status = 'REJECTED'
            proposal.decided_at = timezone.now()
            proposal.save(update_fields=['status', 'decided_at'])
        return JsonResponse({'ok': True, 'status': 'REJECTED', 'id': proposal.id})

    if action == 'open_trade':
        profile, _ = UserTradingProfile.objects.get_or_create(user=request.user)
        return _open_trade(data, account, profile, global_settings)

    if action == 'close_position':
        return _close_position(data, request.user)

    if action == 'update_settings':
        return _update_settings(data, request.user, account)

    if action == 'test_telegram':
        if not request.user.is_staff:
            return _error("Тест Telegram доступен только администратору (staff).", 403)
        return _test_telegram()

    return _error(f"Неизвестное действие: {action}", 400)
