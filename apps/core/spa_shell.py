"""Read-only SPA shell and JSON API for Stage 3 SPA-1.

Strictly SELECT-only read-only views. No writes, no settings/profile creation,
no collectors, no network, no execution actions and no secret exposure.
"""
from __future__ import annotations

from datetime import date, datetime, timezone as dt_timezone
from decimal import Decimal, InvalidOperation
import json
import logging
import math
import random
import re
import uuid

from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db.models import Q, Sum
from django.http import HttpResponseNotFound, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.accounts.models import SystemGlobalSettings
from apps.core.asset_risk_v1 import load_asset_risk_assessment
from apps.core.market_intelligence import _overview as market_intelligence_overview
from apps.core.models import ResearchConfigProfile
from apps.core.opportunity_ranking import (
    build_ranking,
    classify_signal_data_state,
)
from apps.core.regime_router import load_regime_assessment
from apps.core.system_health import collect_system_health
from apps.decision.models import KnowledgeChunk, KnowledgeSyncJob
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.models import Position, TradeProposal
from apps.market_data.derivatives_admission import load_admitted_derivatives
from apps.market_data.models import CarrySnapshot
from apps.market_data.quality import load_admitted_candles
from apps.risk.models import RiskSettings
from apps.strategies.models import (
    ArbScan,
    LabJob,
    Portfolio,
    PortfolioMembership,
    Strategy,
    StrategyReturnObservation,
    StrategyVersion,
    StudioStrategy,
)

logger = logging.getLogger(__name__)

SPA_MODES = ("market", "desk", "research", "portfolio", "system")
SPA_MODE_LABELS = {
    "market": "Обзор и Рынок",
    "desk": "Рабочий стол и График",
    "research": "Стратегии и Исследования",
    "portfolio": "Портфель и Риск",
    "system": "Знания, Агенты и Настройки",
}
SPA_CONTRACT_VERSION = "spa-shell-v1"
SPA_MI_REGIME_TIMEFRAMES = ("5m", "15m", "1h", "4h", "1d")
MIN_MONTE_CARLO_SAMPLES = 20
SPA_ANALYTICS_MODES = ("ALL", "PAPER", "MANUAL", "LIVE")


def _json_safe(value):
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, Decimal):
        try:
            amount = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return amount if math.isfinite(amount) else None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    return str(value)


def _safe(fn, default=None, label=""):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - dashboard must degrade safely
        logger.warning("SPA shell [%s] unavailable: %s", label, exc)
        return default


def _envelope(
    ok: bool,
    data: dict,
    *,
    system_health: dict,
    data_state: str,
    signal_state: str,
    evaluation_time: datetime,
    reasons: list[str] | tuple = (),
) -> dict:
    health = system_health if isinstance(system_health, dict) else {}
    return {
        "ok": bool(ok),
        "data": _json_safe(data),
        "meta": {
            "contract_version": SPA_CONTRACT_VERSION,
            "system_state": health.get("state", "UNAVAILABLE"),
            "ranking_is_current": bool(
                health.get("ranking_is_current", False)
            ),
            "data_state": data_state,
            "signal_state": signal_state,
            "evaluation_time": (
                evaluation_time.isoformat()
                if isinstance(evaluation_time, datetime)
                else _json_safe(evaluation_time)
            ),
            "reasons": _json_safe(list(reasons or ())),
        },
    }


def check_mutation_gate(request, action_name, payload=None):
    """Read-only mutation gate: system_state block + idempotency keys.

    Returns a JsonResponse (423/409) when the mutation must be blocked, or
    None when the caller may proceed. Performs no DB writes.
    """
    payload = payload if isinstance(payload, dict) else {}
    settings_row = _settings_row()
    now_utc = _now_utc()
    system_health = _system_health(now_utc, settings_row)
    system_state = str(system_health.get("state") or "UNAVAILABLE")
    execution_mode = str(getattr(settings_row, "execution_mode", "") or "")
    gate_header = request.headers.get("X-SPA-Gate") == "1"
    gate_payload = bool(payload.get("enforce_spa_gate"))
    read_only_enforced = (
        execution_mode == "READ_ONLY" or gate_header or gate_payload
    )
    if system_state == "HALTED" or (
        system_state == "READ_ONLY" and read_only_enforced
    ):
        return JsonResponse(
            {
                "ok": False,
                "error": "Blocked by system_state=%s" % system_state,
                "code": "SYSTEM_%s" % system_state,
                "system_state": system_state,
            },
            status=423,
        )
    idem_key = payload.get("idempotency_key") or request.headers.get(
        "X-Idempotency-Key",
    )
    if idem_key:
        cache_key = "spa_idem:%s:%s:%s" % (
            getattr(request.user, "id", "anonymous"), action_name, idem_key,
        )
        if not cache.add(cache_key, "1", timeout=300):
            return JsonResponse(
                {
                    "ok": False,
                    "error": "Duplicate idempotency_key",
                    "code": "DUPLICATE_IDEMPOTENCY_KEY",
                },
                status=409,
            )
    return None


def _error_envelope_response(now_utc, status, message, reason):
    return JsonResponse(
        _envelope(
            False,
            {"error": message},
            system_health={
                "state": "UNAVAILABLE",
                "ranking_is_current": False,
            },
            data_state="UNAVAILABLE",
            signal_state="UNAVAILABLE",
            evaluation_time=now_utc,
            reasons=[reason],
        ),
        status=status,
    )


def _staff_forbidden_response(now_utc):
    return _error_envelope_response(
        now_utc, 403, "Доступ только для staff.", "FORBIDDEN",
    )


def _assessment_state(assessment_dict) -> str:
    if not isinstance(assessment_dict, dict):
        return "UNAVAILABLE"
    states = assessment_dict.get("source_states") or {}
    values = [str(value) for value in states.values()]
    if not values:
        return "UNAVAILABLE"
    degraded = {
        "UNAVAILABLE", "UNTRUSTED", "INSUFFICIENT_HISTORY", "STALE",
    }
    if any(value in degraded for value in values):
        return "PARTIAL"
    return "FRESH"


def _mi_opportunity_row(row) -> dict:
    return {
        "symbol": row.get("symbol"),
        "class_id": row.get("class_id"),
        "family": row.get("family"),
        "family_label": row.get("family_label"),
        "row_id": row.get("row_id"),
        "gate": row.get("gate"),
        "gate_reason": row.get("gate_reason"),
        "rank_score": row.get("rank_score"),
        "opportunity_score": row.get("opportunity_score"),
        "execution_readiness": row.get("execution_readiness"),
        "signal_data_state": row.get("signal_data_state"),
        "freshness_status": row.get("freshness_status"),
        "regime_assessment": row.get("regime_assessment"),
        "asset_risk_v1": row.get("asset_risk_v1"),
        "factors": row.get("factors"),
    }


def _research_gate_constants() -> dict:
    try:
        from apps.strategies.gate import ResearchGate
        return {
            "engine_version": getattr(ResearchGate, "ENGINE_VERSION", None),
            "oos_engine_version": getattr(
                ResearchGate, "OOS_ENGINE_VERSION", None,
            ),
            "oos_p2_protocol": getattr(ResearchGate, "OOS_P2_PROTOCOL", None),
            "evidence_schema_version": getattr(
                ResearchGate, "OOS_EVIDENCE_SCHEMA_VERSION", None,
            ),
            "strategies": list(
                getattr(ResearchGate, "ALL_STRATEGIES", ()) or ()
            ),
            "available": True,
        }
    except Exception:
        return {
            "engine_version": None,
            "oos_engine_version": None,
            "oos_p2_protocol": None,
            "evidence_schema_version": None,
            "strategies": [],
            "available": False,
        }


def _research_mode_extras() -> dict:
    studio = _safe(
        lambda: list(
            StudioStrategy.objects.order_by(
                "-is_active", "-updated_at", "id",
            )[:50]
        ),
        [], "studio_strategies",
    )
    studio_rows = [
        {
            "id": str(getattr(item, "pk", "")),
            "config_hash": getattr(item, "config_hash", ""),
            "builtin": bool(getattr(item, "builtin", False)),
            "is_active": bool(getattr(item, "is_active", False)),
            "version": getattr(item, "version", None),
            "created_at": getattr(item, "created_at", None),
            "updated_at": getattr(item, "updated_at", None),
        }
        for item in studio
    ]
    strategy_total = _safe(
        lambda: Strategy.objects.count(), None, "strategy_total",
    )
    version_total = _safe(
        lambda: StrategyVersion.objects.count(), None, "version_total",
    )
    version_active = _safe(
        lambda: StrategyVersion.objects.filter(
            status=StrategyVersion.STATUS_ACTIVE,
        ).count(),
        None, "version_active",
    )
    version_passed = _safe(
        lambda: StrategyVersion.objects.filter(
            status=StrategyVersion.STATUS_PASSED,
        ).count(),
        None, "version_passed",
    )
    version_draft = _safe(
        lambda: StrategyVersion.objects.filter(
            status=StrategyVersion.STATUS_DRAFT,
        ).count(),
        None, "version_draft",
    )
    carry = _safe(
        lambda: list(
            CarrySnapshot.objects.select_related("pair")
            .order_by("-timestamp")[:20]
        ),
        [], "carry_snapshots",
    )
    carry_rows = [
        {
            "pair": (
                getattr(getattr(item, "pair", None), "symbol", None)
            ),
            "timestamp": getattr(item, "timestamp", None),
            "funding_rate": getattr(item, "funding_rate", None),
            "gross_apr_pct": getattr(item, "gross_apr_pct", None),
            "net_apr_pct": getattr(item, "net_apr_pct", None),
            "fee_drag_pct": getattr(item, "fee_drag_pct", None),
            "is_actionable": bool(
                getattr(item, "is_actionable", False)
            ),
        }
        for item in carry
    ]
    arb_total = _safe(
        lambda: ArbScan.objects.count(), None, "arb_scans_total",
    )
    latest_arb = _safe(
        lambda: ArbScan.objects.order_by("-created_at").first(),
        None, "arb_scan_latest",
    )
    return {
        "studio_strategies": studio_rows,
        "strategy_counts": {
            "strategies_total": strategy_total,
            "versions_total": version_total,
            "versions_active": version_active,
            "versions_passed": version_passed,
            "versions_draft": version_draft,
        },
        "research_gate": _research_gate_constants(),
        "carry_snapshots": carry_rows,
        "arb_scans": {
            "total": arb_total,
            "latest_created_at": (
                getattr(latest_arb, "created_at", None)
                if latest_arb is not None else None
            ),
            "latest_quotes_count": (
                getattr(latest_arb, "quotes_count", None)
                if latest_arb is not None else None
            ),
        },
    }


def _position_fees(position):
    fee = getattr(position, "fee", None)
    entry = getattr(position, "entry_price", None)
    size = getattr(position, "size", None)
    fees_pct = None
    try:
        notional = Decimal(entry) * Decimal(size)
        if notional:
            fees_pct = float(
                (Decimal(fee or 0) / notional) * Decimal("100")
            )
    except (TypeError, ValueError, ArithmeticError):
        fees_pct = None
    return {
        "fees_usd": _json_safe(fee),
        "fees_pct": fees_pct,
    }


def _position_summary_row(position) -> dict:
    pair = getattr(position, "pair", None)
    fees = _position_fees(position)
    return {
        "id": getattr(position, "pk", None),
        "symbol": getattr(pair, "symbol", None) if pair is not None else None,
        "side": getattr(position, "side", None),
        "status": getattr(position, "status", None),
        "mode": getattr(position, "mode", None),
        "entry_price": getattr(position, "entry_price", None),
        "stop_loss": getattr(position, "stop_loss_price", None),
        "size": getattr(position, "size", None),
        "leverage": getattr(position, "leverage", None),
        "realized_pnl": getattr(position, "realized_pnl", None),
        "unrealized_pnl": getattr(position, "unrealized_pnl", None),
        "fees_usd": fees["fees_usd"],
        "fees_pct": fees["fees_pct"],
        "opened_at": getattr(position, "opened_at", None),
        "closed_at": getattr(position, "closed_at", None),
    }


def _portfolio_positions(request, account) -> dict:
    if account is not None:
        queryset = Position.objects.filter(account=account)
    else:
        queryset = Position.objects.filter(account__user=request.user)
    open_rows = _safe(
        lambda: list(
            queryset.filter(status="OPEN")
            .select_related("pair").order_by("-opened_at")[:50]
        ),
        [], "portfolio_open_positions",
    )
    closed_rows = _safe(
        lambda: list(
            queryset.filter(status="CLOSED")
            .select_related("pair").order_by("-closed_at")[:50]
        ),
        [], "portfolio_closed_positions",
    )
    return {
        "open_positions_summary": {
            "count": len(open_rows),
            "rows": [_position_summary_row(item) for item in open_rows],
        },
        "closed_positions_summary": {
            "count": len(closed_rows),
            "rows": [_position_summary_row(item) for item in closed_rows],
        },
    }


def _risk_policy_read_only() -> dict:
    policy = _safe(
        lambda: RiskSettings.objects.filter(is_active=True)
        .order_by("-pk").first(),
        None, "risk_policy",
    )
    if policy is None:
        return {
            "available": False,
            "source": "UNAVAILABLE",
            "name": None,
            "max_risk_per_trade_pct": None,
            "max_position_pct": None,
            "max_leverage": None,
            "max_open_positions": None,
        }
    return {
        "available": True,
        "source": "SELECT_ONLY",
        "name": getattr(policy, "name", None),
        "max_risk_per_trade_pct": getattr(
            policy, "max_risk_per_trade_pct", None,
        ),
        "max_position_pct": getattr(policy, "max_position_pct", None),
        "max_leverage": getattr(policy, "max_leverage", None),
        "max_open_positions": getattr(
            policy, "max_open_positions", None,
        ),
    }


def _accessible_portfolios_queryset(request):
    """Owner-scoped Portfolio queryset for SPA read paths.

    staff: all Portfolio rows, including legacy owner=NULL;
    non-staff authenticated: only owner_id == request.user.id;
    anonymous/unsaved: no access (fail closed).
    """
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return Portfolio.objects.none()
    if getattr(user, "id", None) is None:
        # Unsaved user instance (e.g. User(username=..., id=None)) — fail closed.
        return Portfolio.objects.none()
    if user.is_staff:
        return Portfolio.objects.all()
    return Portfolio.objects.filter(owner_id=user.id)


def _portfolio_mode_extras(request, account) -> dict:
    portfolios = _safe(
        lambda: list(
            _accessible_portfolios_queryset(request).order_by("name")[:50]
        ),
        [], "portfolios",
    )
    portfolio_rows = []
    for item in portfolios:
        memberships = _safe(
            lambda: item.memberships.count(), None, "portfolio_memberships",
        )
        status = getattr(item, "status", None)
        portfolio_rows.append({
            "id": getattr(item, "pk", None),
            "name": getattr(item, "name", ""),
            "description": getattr(item, "description", ""),
            "status": status,
            "is_active": status == "ACTIVE",
            "const_weight_max": getattr(item, "const_weight_max", None),
            "min_strategies": getattr(item, "min_strategies", None),
            "total_allocated_pct": getattr(
                item, "total_allocated_pct", None,
            ),
            "membership_count": memberships,
        })
    return {
        "portfolios": portfolio_rows,
        "risk_policy": _risk_policy_read_only(),
        **_portfolio_positions(request, account),
    }


def _system_mode_extras(settings_row, accounts) -> dict:
    chunks_total = _safe(
        lambda: KnowledgeChunk.objects.count(), None, "knowledge_chunks",
    )
    jobs_total = _safe(
        lambda: KnowledgeSyncJob.objects.count(), None, "knowledge_jobs",
    )
    jobs_running = _safe(
        lambda: KnowledgeSyncJob.objects.filter(status="RUNNING").count(),
        None, "knowledge_jobs_running",
    )
    latest_job = _safe(
        lambda: KnowledgeSyncJob.objects.order_by("-started_at").first(),
        None, "knowledge_job_latest",
    )
    profiles_total = _safe(
        lambda: ResearchConfigProfile.objects.count(),
        None, "research_profiles_total",
    )
    profiles_active = _safe(
        lambda: ResearchConfigProfile.objects.filter(
            is_active=True,
        ).count(),
        None, "research_profiles_active",
    )
    return {
        "knowledge_summary": {
            "chunks_total": chunks_total,
            "jobs_total": jobs_total,
            "jobs_running": jobs_running,
            "latest_job": (
                {
                    "id": str(getattr(latest_job, "pk", "")),
                    "kind": getattr(latest_job, "kind", None),
                    "status": getattr(latest_job, "status", None),
                    "stage": getattr(latest_job, "stage", None),
                    "progress_pct": getattr(
                        latest_job, "progress_pct", None,
                    ),
                    "created_at": getattr(latest_job, "started_at", None),
                }
                if latest_job is not None else None
            ),
        },
        "profiles_summary": {
            "total": profiles_total,
            "active": profiles_active,
        },
        "settings_summary": _safe_settings_summary(settings_row),
        "accounts": [_account_summary(acc) for acc in accounts],
    }


def _resolve_request_pair(request, symbol):
    symbol = str(symbol or "").strip()
    if not symbol:
        return None
    raw_account_id = request.GET.get("account_id")
    if raw_account_id not in (None, ""):
        try:
            account_id = int(raw_account_id)
        except (TypeError, ValueError):
            return None
        account = _safe(
            lambda: ExchangeAccount.objects.filter(
                user=request.user, pk=account_id,
            ).first(),
            None, "mi:account",
        )
        if account is None:
            return None
        return _safe(
            lambda: TradingPair.objects.filter(
                exchange=account, symbol__iexact=symbol,
            ).select_related("exchange").order_by("id").first(),
            None, "mi:pair",
        )
    owned = _safe(
        lambda: TradingPair.objects.filter(
            exchange__user=request.user, symbol__iexact=symbol,
        ).select_related("exchange").order_by("id").first(),
        None, "mi:owned_pair",
    )
    if owned is not None:
        return owned
    if request.user.is_staff:
        return _safe(
            lambda: TradingPair.objects.filter(
                symbol__iexact=symbol,
            ).select_related("exchange").order_by("id").first(),
            None, "mi:global_pair",
        )
    return None


def _mode_definitions() -> list[dict]:
    return [
        {"id": mode, "label": SPA_MODE_LABELS[mode]}
        for mode in SPA_MODES
    ]


def _now_utc():
    now = timezone.now()
    if isinstance(now, datetime) and now.tzinfo is not None:
        return now.astimezone(dt_timezone.utc)
    return now


def _account_summary(account) -> dict | None:
    if account is None:
        return None
    return {
        "id": getattr(account, "pk", None),
        "name": getattr(account, "name", ""),
        "exchange_id": getattr(account, "exchange_id", ""),
        "balance_usdt": getattr(account, "balance_usdt", None),
        "is_testnet": bool(getattr(account, "is_testnet", False)),
        "research_only": bool(getattr(account, "research_only", False)),
        "is_active": bool(getattr(account, "is_active", False)),
    }


def _resolve_accounts(request):
    accounts = _safe(
        lambda: list(
            ExchangeAccount.objects.filter(user=request.user).order_by("id")
        ),
        [], "accounts",
    )
    selected = None
    raw_account_id = request.GET.get("account_id")
    if raw_account_id not in (None, ""):
        try:
            requested_id = int(raw_account_id)
        except (TypeError, ValueError):
            requested_id = None
        if requested_id is not None:
            selected = next(
                (acc for acc in accounts if acc.pk == requested_id),
                None,
            )
    if selected is None and accounts:
        selected = accounts[0]
    return accounts, selected


def _settings_row():
    return _safe(
        lambda: SystemGlobalSettings.objects.order_by("pk").first(),
        None, "system_settings",
    )


def _safe_settings_summary(settings_row) -> dict:
    if settings_row is None:
        return {
            "available": False,
            "strategy_mode": None,
            "execution_mode": None,
            "allow_live_trading": False,
            "require_research_approval": True,
            "telegram_alerts_enabled": False,
        }
    return {
        "available": True,
        "strategy_mode": getattr(settings_row, "strategy_mode", None),
        "execution_mode": getattr(settings_row, "execution_mode", None),
        "allow_live_trading": bool(
            getattr(settings_row, "allow_live_trading", False)
        ),
        "require_research_approval": bool(
            getattr(settings_row, "require_research_approval", True)
        ),
        "telegram_alerts_enabled": bool(
            getattr(settings_row, "telegram_alerts_enabled", False)
        ),
    }


def _is_test_process() -> bool:
    import sys as _sys
    return 'test' in _sys.argv or 'pytest' in _sys.modules


def _system_health(now_utc, settings_row) -> dict:
    try:
        use_cache = not _is_test_process()
        cache_key = f"spa_shell:system_health:{getattr(settings_row, 'pk', 0)}"
        if use_cache:
            from django.core.cache import cache as _cache
            cached = _cache.get(cache_key)
            if isinstance(cached, dict):
                return cached
        res = collect_system_health(
            evaluation_time=now_utc,
            settings_row=settings_row,
            settings_checked=True,
        ).to_dict()
        if use_cache:
            from django.core.cache import cache as _cache
            _cache.set(cache_key, res, timeout=15)
        return res
    except Exception as exc:  # noqa: BLE001 - fail closed safely
        logger.warning("SPA shell system health unavailable: %s", exc)
        return {
            "state": "UNAVAILABLE",
            "ranking_is_current": False,
            "reasons": ["UNAVAILABLE"],
        }


def _cached_build_ranking(now_utc):
    use_cache = not _is_test_process()
    cache_key = "spa_shell:build_ranking:v1"
    if use_cache:
        from django.core.cache import cache as _cache
        cached = _cache.get(cache_key)
        if isinstance(cached, dict):
            return cached
    data = build_ranking(now=now_utc)
    if use_cache and isinstance(data, dict):
        from django.core.cache import cache as _cache
        _cache.set(cache_key, data, timeout=120)
    return data


def _health_for_user(system_health: dict, is_staff: bool) -> dict:
    health = system_health if isinstance(system_health, dict) else {}
    if is_staff:
        return health
    return {
        "state": health.get("state", "UNAVAILABLE"),
        "ranking_is_current": bool(health.get("ranking_is_current", False)),
        "schema_version": health.get("schema_version"),
        "reasons": list(health.get("reasons") or ()),
    }


def _pairs_payload() -> list[dict]:
    pairs = _safe(
        lambda: list(
            TradingPair.objects.select_related("exchange")
            .order_by("id")[:200]
        ),
        [], "pairs",
    )
    rows = []
    for pair in pairs:
        exchange = getattr(pair, "exchange", None)
        rows.append({
            "id": getattr(pair, "pk", None),
            "symbol": getattr(pair, "symbol", ""),
            "base_asset": getattr(pair, "base_asset", ""),
            "quote_asset": getattr(pair, "quote_asset", ""),
            "is_active": bool(getattr(pair, "is_active", False)),
            "exchange_id": (
                getattr(exchange, "exchange_id", None)
                if exchange is not None else None
            ),
        })
    return rows


def _positions_and_portfolios(request, account) -> dict:
    if account is not None:
        positions_qs = Position.objects.filter(account=account)
        proposals_qs = TradeProposal.objects.filter(account=account)
        jobs_qs = LabJob.objects.filter(account=account)
    else:
        positions_qs = Position.objects.filter(account__user=request.user)
        proposals_qs = TradeProposal.objects.filter(account__user=request.user)
        jobs_qs = LabJob.objects.filter(account__user=request.user)
    open_count = _safe(
        lambda: positions_qs.filter(status="OPEN").count(), 0, "positions:open",
    )
    closed_count = _safe(
        lambda: positions_qs.filter(status="CLOSED").count(), 0,
        "positions:closed",
    )
    pending_count = _safe(
        lambda: proposals_qs.filter(status="PENDING").count(), 0,
        "proposals:pending",
    )
    portfolio_count = _safe(
        lambda: _accessible_portfolios_queryset(request).count(), 0,
        "portfolios:count",
    )
    jobs = _safe(
        lambda: list(
            jobs_qs.select_related("pair").order_by("-started_at")[:10]
        ),
        [], "lab_jobs",
    )
    job_rows = []
    for job in jobs:
        pair = getattr(job, "pair", None)
        job_rows.append({
            "id": str(getattr(job, "pk", "")),
            "kind": getattr(job, "kind", ""),
            "status": getattr(job, "status", ""),
            "stage": getattr(job, "stage", ""),
            "progress_pct": getattr(job, "progress_pct", 0),
            "pair": getattr(pair, "symbol", None) if pair is not None else None,
            "started_at": getattr(job, "started_at", None),
            "updated_at": getattr(job, "updated_at", None),
            "finished_at": getattr(job, "finished_at", None),
            "error_text": (getattr(job, "error_text", "") or "")[:200],
        })
    return {
        "open_positions": open_count,
        "closed_positions": closed_count,
        "pending_proposals": pending_count,
        "portfolio_count": portfolio_count,
        "lab_jobs": job_rows,
    }


def _execution_read_only_status() -> dict:
    try:
        from apps.execution.services import ExecutionEngine
        available = ExecutionEngine is not None
    except Exception:
        available = False
    return {
        "available": bool(available),
        "read_only": True,
        "live_blocked": True,
        "live_trading_enabled": False,
    }


def _research_gate_read_only_status() -> dict:
    try:
        from apps.strategies.gate import ResearchGate
        return {
            "available": True,
            "engine_version": getattr(ResearchGate, "ENGINE_VERSION", None),
            "strategies": list(
                getattr(ResearchGate, "ALL_STRATEGIES", ()) or ()
            ),
            "evaluated": False,
            "read_only": True,
        }
    except Exception:
        return {
            "available": False,
            "engine_version": None,
            "strategies": [],
            "evaluated": False,
            "read_only": True,
        }


def _cached_mi_overview(now_utc):
    use_cache = not _is_test_process()
    cache_key = "spa_shell:mi_overview:v1"
    if use_cache:
        from django.core.cache import cache as _cache
        cached = _cache.get(cache_key)
        if isinstance(cached, dict):
            return cached
    data = market_intelligence_overview(now_utc)
    if use_cache and isinstance(data, dict):
        from django.core.cache import cache as _cache
        _cache.set(cache_key, data, timeout=30)
    return data


def _ranking_summary(now_utc) -> dict | None:
    data = _safe(
        lambda: _cached_build_ranking(now_utc), None, "opportunity_ranking",
    )
    if not isinstance(data, dict):
        return None
    rows = data.get("rows") or []
    active_rows = [row for row in rows if row.get("gate") == 1]
    top_rows = (active_rows or rows)[:10]
    return {
        "ranking_is_current": bool(data.get("ranking_is_current")),
        "formula_version": data.get("formula_version"),
        "as_of": data.get("as_of"),
        "candidates_total": data.get("candidates_total"),
        "active_total": data.get("active_total"),
        "historical_total": data.get("historical_total"),
        "classes_total": data.get("classes_total"),
        "top": [
            {
                "symbol": row.get("symbol"),
                "class_id": row.get("class_id"),
                "family": row.get("family"),
                "rank_score": row.get("rank_score"),
                "gate": row.get("gate"),
                "gate_reason": row.get("gate_reason"),
                "freshness_status": row.get("freshness_status"),
                "signal_data_state": row.get("signal_data_state"),
            }
            for row in top_rows
        ],
    }


def _response_states(system_health, ranking_summary, is_staff):
    health_state = str(
        (system_health or {}).get("state", "UNAVAILABLE")
    )
    if health_state == "HEALTHY":
        data_state = "FRESH"
    elif health_state == "DEGRADED":
        data_state = "PARTIAL"
    else:
        data_state = "UNAVAILABLE"
    if not is_staff:
        return data_state, "UNAVAILABLE"
    if ranking_summary is None:
        return data_state, "UNAVAILABLE"
    active_total = ranking_summary.get("active_total") or 0
    signal_state = classify_signal_data_state(
        has_signal=bool(active_total),
        data_state=data_state,
        filtered_out=False,
    )
    return data_state, signal_state


def _build_mode_payload(
    request, mode, now_utc, accounts, selected_account, settings_row,
    system_health, *, skip_ranking: bool = False,
):
    is_staff = bool(request.user.is_staff)
    common = _positions_and_portfolios(request, selected_account)
    pairs = _pairs_payload()
    account_summary = _account_summary(selected_account)
    want_ranking = is_staff and mode == "market" and not skip_ranking
    ranking_summary = _ranking_summary(now_utc) if want_ranking else None
    data_state, signal_state = _response_states(
        system_health, ranking_summary, is_staff,
    )
    payload = {
        "mode": mode,
        "label": SPA_MODE_LABELS.get(mode, ""),
        "is_staff": is_staff,
        "account": account_summary,
        "accounts": [_account_summary(acc) for acc in accounts],
        "account_id": getattr(selected_account, "pk", None),
        "pairs": pairs,
        "positions": {
            "open": common["open_positions"],
            "closed": common["closed_positions"],
        },
        "open_positions": common["open_positions"],
        "closed_positions": common["closed_positions"],
        "pending_proposals": common["pending_proposals"],
        "portfolio_count": common["portfolio_count"],
        "lab_jobs": common["lab_jobs"],
        "execution": _execution_read_only_status(),
        "research_gate": _research_gate_read_only_status(),
        "settings": _safe_settings_summary(settings_row),
        "system_health": _health_for_user(system_health, is_staff),
        "ranking_is_current": bool(
            (system_health or {}).get("ranking_is_current", False)
        ),
        "read_only": True,
        "live_blocked": True,
        "contract_version": SPA_CONTRACT_VERSION,
    }
    if is_staff:
        payload["ranking_summary"] = ranking_summary
        if mode == "market" and not skip_ranking:
            payload["overview"] = _safe(
                lambda: _cached_mi_overview(now_utc),
                None, "market_intelligence_overview",
            )
    else:
        payload["ranking_available"] = False
        if mode == "market":
            payload["public_summary"] = {
                "account": account_summary,
                "open_positions": common["open_positions"],
                "closed_positions": common["closed_positions"],
                "pending_proposals": common["pending_proposals"],
                "pairs_total": len(pairs),
                "read_only": True,
                "live_blocked": True,
            }
    if mode == "research":
        payload.update(_research_mode_extras())
    elif mode == "portfolio":
        payload.update(_portfolio_mode_extras(request, selected_account))
    elif mode == "system":
        payload.update(_system_mode_extras(settings_row, accounts))
    return payload, data_state, signal_state


def _safe_health_summary(system_health: dict, is_staff: bool) -> dict:
    return _health_for_user(system_health, is_staff)


@login_required
@require_GET
def spa_shell_view(request, mode="market"):
    if mode not in SPA_MODES:
        return HttpResponseNotFound("SPA mode not found")
    spa_config = {
        "initialMode": mode,
        "bootstrapUrl": "/api/spa/bootstrap/",
        "modeUrlTemplate": "/api/spa/mode/__MODE__/",
        "miOverviewUrl": "/api/spa/mi/overview/",
        "miOpportunitiesUrl": "/api/spa/mi/opportunities/",
        "miAssetRiskUrl": "/api/spa/mi/asset-risk/",
        "miRegimeUrl": "/api/spa/mi/regime/",
        "terminalChartUrl": "/api/terminal/chart/",
        "deskAgentContextUrl": "/api/spa/desk/agent-context/",
        "deskEventsUrl": "/api/spa/desk/events/",
        "deskRiskCalcUrl": "/api/spa/desk/risk-calc/",
        "miMorningBriefUrl": "/api/spa/mi/morning-brief/",
        "researchRecipePreviewUrl": "/api/spa/research/recipe-preview/",
        "researchLabInspectorUrl": "/api/spa/research/lab-inspector/",
        "portfolioMonteCarloUrl": "/api/spa/portfolio/monte-carlo/",
        "portfolioAnalyticsUrl": "/api/spa/portfolio/analytics/",
        "researchLearningUrl": "/api/spa/research/learning/",
        "deskMicrostructureUrl": "/api/spa/desk/microstructure/",
    }
    spa_config_json = (
        json.dumps(spa_config, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    context = {
        "initial_mode": mode,
        "spa_modes": _mode_definitions(),
        "spa_config": spa_config,
        "spa_config_json": spa_config_json,
        "is_staff": bool(request.user.is_staff),
        "nav_active": "spa",
    }
    return render(request, "spa_shell.html", context)


@login_required
@require_GET
def api_spa_bootstrap(request):
    now_utc = _now_utc()
    mode = request.GET.get("mode") or "market"
    if mode not in SPA_MODES:
        return JsonResponse(
            _envelope(
                False,
                {"error": "Неизвестный режим SPA."},
                system_health={
                    "state": "UNAVAILABLE",
                    "ranking_is_current": False,
                },
                data_state="UNAVAILABLE",
                signal_state="UNAVAILABLE",
                evaluation_time=now_utc,
                reasons=["INVALID_MODE"],
            ),
            status=400,
        )
    accounts, selected_account = _resolve_accounts(request)
    settings_row = _settings_row()
    system_health = _system_health(now_utc, settings_row)
    is_staff = bool(request.user.is_staff)
    mode_summary, data_state, signal_state = _build_mode_payload(
        request, mode, now_utc, accounts, selected_account, settings_row,
        system_health, skip_ranking=not _is_test_process(),
    )
    data = {
        "initial_mode": mode,
        "modes": _mode_definitions(),
        "accounts": [_account_summary(acc) for acc in accounts],
        "account_id": getattr(selected_account, "pk", None),
        "account": _account_summary(selected_account),
        "active_account": _account_summary(selected_account),
        "is_staff": is_staff,
        "system_health": _safe_health_summary(system_health, is_staff),
        "ranking_is_current": bool(
            system_health.get("ranking_is_current", False)
        ),
        "read_only": True,
        "live_blocked": True,
        "contract_version": SPA_CONTRACT_VERSION,
        "mode_summary": mode_summary,
    }
    return JsonResponse(
        _envelope(
            True,
            data,
            system_health=system_health,
            data_state=data_state,
            signal_state=signal_state,
            evaluation_time=now_utc,
            reasons=system_health.get("reasons") or (),
        )
    )


@login_required
@require_GET
def api_spa_mode_data(request, mode):
    now_utc = _now_utc()
    if mode not in SPA_MODES:
        return JsonResponse(
            _envelope(
                False,
                {"error": "Неизвестный режим SPA."},
                system_health={
                    "state": "UNAVAILABLE",
                    "ranking_is_current": False,
                },
                data_state="UNAVAILABLE",
                signal_state="UNAVAILABLE",
                evaluation_time=now_utc,
                reasons=["INVALID_MODE"],
            ),
            status=404,
        )
    accounts, selected_account = _resolve_accounts(request)
    settings_row = _settings_row()
    system_health = _system_health(now_utc, settings_row)
    data, data_state, signal_state = _build_mode_payload(
        request, mode, now_utc, accounts, selected_account, settings_row,
        system_health,
    )
    return JsonResponse(
        _envelope(
            True,
            data,
            system_health=system_health,
            data_state=data_state,
            signal_state=signal_state,
            evaluation_time=now_utc,
            reasons=system_health.get("reasons") or (),
        )
    )


@login_required
@require_GET
def api_spa_mi_overview(request):
    now_utc = _now_utc()
    if not request.user.is_staff:
        return _staff_forbidden_response(now_utc)
    settings_row = _settings_row()
    system_health = _system_health(now_utc, settings_row)
    overview = _safe(
        lambda: market_intelligence_overview(now_utc),
        None, "mi_overview",
    )
    payload = overview if isinstance(overview, dict) else {}
    data = {
        "system_health": system_health,
        "candle_count": payload.get("candle_count"),
        "candle_last": payload.get("candle_last"),
        "funding_diagnostics": payload.get("funding_diagnostics"),
        "oi_diagnostics": payload.get("oi_diagnostics"),
        "derivatives_diagnostics": payload.get("derivatives_diagnostics"),
        "exchanges": payload.get("exchanges"),
        "timeframes": payload.get("timeframes"),
        "overview_available": overview is not None,
        "read_only": True,
        "live_blocked": True,
        "contract_version": SPA_CONTRACT_VERSION,
    }
    data_state, signal_state = _response_states(system_health, None, True)
    if overview is None:
        data_state = "UNAVAILABLE"
    return JsonResponse(
        _envelope(
            True,
            data,
            system_health=system_health,
            data_state=data_state,
            signal_state=signal_state,
            evaluation_time=now_utc,
            reasons=system_health.get("reasons") or (),
        )
    )


@login_required
@require_GET
def api_spa_mi_opportunities(request):
    now_utc = _now_utc()
    if not request.user.is_staff:
        return _staff_forbidden_response(now_utc)
    settings_row = _settings_row()
    system_health = _system_health(now_utc, settings_row)
    ranking = _safe(
        lambda: _cached_build_ranking(now_utc), None, "mi_opportunities",
    )
    payload = ranking if isinstance(ranking, dict) else {}
    rows = payload.get("rows") or []
    active_rows = [row for row in rows if row.get("gate") == 1]
    top_rows = [
        _mi_opportunity_row(row) for row in (active_rows or rows)[:50]
    ]
    classes = [
        {
            "class_id": item.get("class_id"),
            "family": item.get("family"),
            "family_label": item.get("family_label"),
            "total": item.get("total"),
            "active_count": item.get("active_count"),
            "historical_count": item.get("historical_count"),
            "cohort_below_min": item.get("cohort_below_min"),
        }
        for item in payload.get("classes") or []
    ]
    data = {
        "formula_version": payload.get("formula_version"),
        "v1_contract": payload.get("v1_contract"),
        "ranking_is_current": bool(payload.get("ranking_is_current")),
        "system_health": system_health,
        "classes": classes,
        "rows": top_rows,
        "candidates_total": payload.get("candidates_total"),
        "active_total": payload.get("active_total"),
        "historical_total": payload.get("historical_total"),
        "classes_total": payload.get("classes_total"),
        "ranking_available": ranking is not None,
        "read_only": True,
        "live_blocked": True,
        "contract_version": SPA_CONTRACT_VERSION,
    }
    data_state, signal_state = _response_states(
        system_health,
        {"active_total": payload.get("active_total")},
        True,
    )
    if ranking is None:
        data_state = "UNAVAILABLE"
        signal_state = "UNAVAILABLE"
    return JsonResponse(
        _envelope(
            True,
            data,
            system_health=system_health,
            data_state=data_state,
            signal_state=signal_state,
            evaluation_time=now_utc,
            reasons=system_health.get("reasons") or (),
        )
    )


@login_required
@require_GET
def api_spa_mi_asset_risk(request):
    now_utc = _now_utc()
    symbol = (request.GET.get("symbol") or "").strip()
    if not symbol:
        return _error_envelope_response(
            now_utc, 400, "Укажите symbol.", "MISSING_SYMBOL",
        )
    pair = _resolve_request_pair(request, symbol)
    if pair is None:
        return _error_envelope_response(
            now_utc, 404, "Инструмент не найден.", "PAIR_NOT_FOUND",
        )
    settings_row = _settings_row()
    system_health = _system_health(now_utc, settings_row)
    assessment = _safe(
        lambda: load_asset_risk_assessment(
            pair, evaluation_time=now_utc,
        ),
        None, "mi_asset_risk",
    )
    assessment_dict = (
        assessment.to_dict() if assessment is not None else None
    )
    data_state = _assessment_state(assessment_dict)
    data = {
        "system_health": _health_for_user(
            system_health, bool(request.user.is_staff),
        ),
        "symbol": symbol,
        "pair_id": getattr(pair, "pk", None),
        "assessment": assessment_dict,
        "assessment_available": assessment_dict is not None,
        "read_only": True,
        "live_blocked": True,
        "contract_version": SPA_CONTRACT_VERSION,
    }
    return JsonResponse(
        _envelope(
            True,
            data,
            system_health=system_health,
            data_state=data_state,
            signal_state=(
                "UNAVAILABLE" if data_state == "UNAVAILABLE" else "OBSERVED"
            ),
            evaluation_time=now_utc,
            reasons=(
                (assessment_dict or {}).get("reasons")
                or system_health.get("reasons")
                or ()
            ),
        )
    )


@login_required
@require_GET
def api_spa_mi_regime(request):
    now_utc = _now_utc()
    symbol = (request.GET.get("symbol") or "").strip()
    if not symbol:
        return _error_envelope_response(
            now_utc, 400, "Укажите symbol.", "MISSING_SYMBOL",
        )
    timeframe = request.GET.get("timeframe") or "1h"
    if timeframe not in SPA_MI_REGIME_TIMEFRAMES:
        return _error_envelope_response(
            now_utc, 400, "Неподдерживаемый timeframe.", "INVALID_TIMEFRAME",
        )
    pair = _resolve_request_pair(request, symbol)
    if pair is None:
        return _error_envelope_response(
            now_utc, 404, "Инструмент не найден.", "PAIR_NOT_FOUND",
        )
    settings_row = _settings_row()
    system_health = _system_health(now_utc, settings_row)
    assessment = _safe(
        lambda: load_regime_assessment(
            pair, timeframe=timeframe, evaluation_time=now_utc,
        ),
        None, "mi_regime",
    )
    assessment_dict = (
        assessment.to_dict() if assessment is not None else None
    )
    data_state = _assessment_state(assessment_dict)
    data = {
        "system_health": _health_for_user(
            system_health, bool(request.user.is_staff),
        ),
        "symbol": symbol,
        "pair_id": getattr(pair, "pk", None),
        "timeframe": timeframe,
        "assessment": assessment_dict,
        "assessment_available": assessment_dict is not None,
        "read_only": True,
        "live_blocked": True,
        "contract_version": SPA_CONTRACT_VERSION,
    }
    return JsonResponse(
        _envelope(
            True,
            data,
            system_health=system_health,
            data_state=data_state,
            signal_state=(
                "UNAVAILABLE" if data_state == "UNAVAILABLE" else "OBSERVED"
            ),
            evaluation_time=now_utc,
            reasons=(
                (assessment_dict or {}).get("reasons")
                or system_health.get("reasons")
                or ()
            ),
        )
    )

def _parse_context_timestamp(value):
    """Parse epoch seconds or ISO datetime; returns (datetime|None, had_error)."""
    if value is None or str(value).strip() == "":
        return None, False
    text = str(value).strip()
    try:
        if text.lstrip("-").isdigit():
            return (
                datetime.fromtimestamp(int(text), tz=dt_timezone.utc),
                False,
            )
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError, OSError):
        return None, True
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_timezone.utc)
    return parsed.astimezone(dt_timezone.utc), False


def _agent_level(context, level_id, label, price, kind):
    return {
        "id": level_id,
        "label": label,
        "price": price,
        "kind": kind,
        "symbol": context["symbol"],
        "timeframe": context["timeframe"],
        "from_ts": context["from_ts"],
        "to_ts": context["to_ts"],
    }


def _agent_context_empty(context, message):
    return {
        "bars_count": 0,
        "range_high": None,
        "range_low": None,
        "range_return_pct": None,
        "range_start": None,
        "range_end": None,
        "regime_state": "UNAVAILABLE",
        "risk_level": "UNAVAILABLE",
        "unknown_is_not_safe": True,
        "summary_text": message,
        "proposed_levels": [],
        "context": context,
    }


def _agent_range_context(pair, timeframe, from_dt, to_dt, now_utc):
    """Deterministic read-only range summary over closed admitted bars only."""
    symbol = getattr(pair, "symbol", None)
    context = {
        "symbol": symbol,
        "timeframe": timeframe,
        "from_ts": from_dt.isoformat() if from_dt is not None else None,
        "to_ts": to_dt.isoformat() if to_dt is not None else None,
    }
    result = _safe(
        lambda: load_admitted_candles(
            pair, timeframe, lookback=1000, evaluation_time=now_utc,
        ),
        None, "agent_candles",
    )
    if result is None or not bool(getattr(result, "trusted", False)):
        return _agent_context_empty(
            context,
            "UNAVAILABLE: подтверждённые закрытые бары недоступны "
            "(незакрытые и legacy-ряды не используются).",
        )
    selected = []
    for bar in list(getattr(result, "bars", ()) or ()):
        if not isinstance(bar, (tuple, list)) or len(bar) < 5:
            continue
        ts = bar[0]
        if not isinstance(ts, datetime):
            continue
        ts_aware = (
            ts if ts.tzinfo is not None
            else ts.replace(tzinfo=dt_timezone.utc)
        ).astimezone(dt_timezone.utc)
        if from_dt is not None and ts_aware < from_dt:
            continue
        if to_dt is not None and ts_aware > to_dt:
            continue
        selected.append((ts_aware, bar))
    if not selected:
        return _agent_context_empty(
            context,
            "UNAVAILABLE: в указанном диапазоне нет подтверждённых "
            "закрытых баров.",
        )
    first_ts, first_bar = selected[0]
    last_ts, last_bar = selected[-1]
    try:
        range_high = max(float(bar[2]) for _ts, bar in selected)
        range_low = min(float(bar[3]) for _ts, bar in selected)
        open_price = float(first_bar[1])
        close_price = float(last_bar[4])
    except (TypeError, ValueError):
        return _agent_context_empty(
            context, "UNAVAILABLE: некорректные значения баров.",
        )
    return_pct = None
    if open_price:
        return_pct = round(
            (close_price - open_price) / open_price * 100.0, 4,
        )
    regime_state = "UNAVAILABLE"
    regime = _safe(
        lambda: load_regime_assessment(
            pair, timeframe=timeframe, evaluation_time=now_utc,
        ),
        None, "agent_regime",
    )
    if regime is not None:
        regime_dict = _safe(lambda: regime.to_dict(), None, "agent_regime")
        if isinstance(regime_dict, dict) and regime_dict.get("state"):
            regime_state = regime_dict["state"]
    risk_level = "UNAVAILABLE"
    risk = _safe(
        lambda: load_asset_risk_assessment(
            pair, evaluation_time=now_utc,
        ),
        None, "agent_risk",
    )
    if risk is not None:
        risk_dict = _safe(lambda: risk.to_dict(), None, "agent_risk")
        if isinstance(risk_dict, dict) and risk_dict.get("risk_level"):
            risk_level = risk_dict["risk_level"]
    levels = [
        _agent_level(
            context, "support", "Поддержка (минимум диапазона)",
            round(range_low, 8), "support",
        ),
        _agent_level(
            context, "resistance", "Сопротивление (максимум диапазона)",
            round(range_high, 8), "resistance",
        ),
    ]
    if range_high > range_low:
        levels.append(_agent_level(
            context, "midpoint", "Середина диапазона",
            round((range_high + range_low) / 2.0, 8), "midpoint",
        ))
    summary_text = (
        "%s %s: %d закрытых баров [%s — %s], диапазон %.8g — %.8g, "
        "изменение %s%%, режим %s, риск %s. Уровни детерминированные; "
        "UNKNOWN != SAFE." % (
            symbol, timeframe, len(selected),
            first_ts.isoformat(), last_ts.isoformat(),
            range_low, range_high,
            "UNAVAILABLE" if return_pct is None else ("%+.4f" % return_pct),
            regime_state, risk_level,
        )
    )
    return {
        "bars_count": len(selected),
        "range_high": round(range_high, 8),
        "range_low": round(range_low, 8),
        "range_return_pct": return_pct,
        "range_start": first_ts.isoformat(),
        "range_end": last_ts.isoformat(),
        "regime_state": regime_state,
        "risk_level": risk_level,
        "unknown_is_not_safe": True,
        "summary_text": summary_text,
        "proposed_levels": levels,
        "context": context,
    }


@login_required
@require_GET
def api_spa_desk_agent_context(request):
    now_utc = _now_utc()
    symbol = (request.GET.get("symbol") or "").strip()
    if not symbol:
        return _error_envelope_response(
            now_utc, 400, "Укажите symbol.", "MISSING_SYMBOL",
        )
    timeframe = request.GET.get("timeframe") or "1h"
    if timeframe not in SPA_MI_REGIME_TIMEFRAMES:
        return _error_envelope_response(
            now_utc, 400, "Неподдерживаемый timeframe.", "INVALID_TIMEFRAME",
        )
    from_dt, from_error = _parse_context_timestamp(
        request.GET.get("from_ts"),
    )
    if from_error:
        return _error_envelope_response(
            now_utc, 400, "Некорректный from_ts.", "INVALID_FROM_TS",
        )
    to_dt, to_error = _parse_context_timestamp(request.GET.get("to_ts"))
    if to_error:
        return _error_envelope_response(
            now_utc, 400, "Некорректный to_ts.", "INVALID_TO_TS",
        )
    if from_dt is not None and to_dt is not None and from_dt > to_dt:
        return _error_envelope_response(
            now_utc, 400, "from_ts больше to_ts.", "INVALID_RANGE",
        )
    pair = _resolve_request_pair(request, symbol)
    if pair is None:
        return _error_envelope_response(
            now_utc, 404, "Инструмент не найден.", "PAIR_NOT_FOUND",
        )
    settings_row = _settings_row()
    system_health = _system_health(now_utc, settings_row)
    summary = _agent_range_context(
        pair, timeframe, from_dt, to_dt, now_utc,
    )
    available = summary["bars_count"] > 0
    data = {
        "symbol": summary["context"]["symbol"],
        "timeframe": timeframe,
        "from_ts": summary["context"]["from_ts"],
        "to_ts": summary["context"]["to_ts"],
        "mode": "desk_agent_context",
        "read_only": True,
        "live_blocked": True,
        "contract_version": SPA_CONTRACT_VERSION,
        **summary,
    }
    return JsonResponse(
        _envelope(
            True,
            data,
            system_health=system_health,
            data_state="FRESH" if available else "UNAVAILABLE",
            signal_state="OBSERVED" if available else "UNAVAILABLE",
            evaluation_time=now_utc,
            reasons=(
                (system_health.get("reasons") or ())
                if available else ("CANDLES_UNAVAILABLE",)
            ),
        )
    )


def _parse_positive_decimal(value):
    """Parse a positive finite Decimal; returns (value|None, error|None)."""
    if value is None or str(value).strip() == "":
        return None, "MISSING"
    try:
        parsed = Decimal(str(value).strip().replace(",", "."))
    except (InvalidOperation, ValueError):
        return None, "INVALID"
    if not parsed.is_finite() or parsed <= 0:
        return None, "INVALID"
    return parsed, None


def _desk_macro_terms():
    return (
        "macro", "fed", "cpi", "inflation", "interest rate",
        "геополит", "ставка", "инфляц",
    )


def _desk_events(pair, from_dt, to_dt, limit):
    """SELECT-only KnowledgeChunk event lookup; returns (events, ok)."""
    symbol = str(getattr(pair, "symbol", "") or "")
    base_asset = str(getattr(pair, "base_asset", "") or "")
    terms = [term for term in (symbol, base_asset) if term]
    terms.extend(_desk_macro_terms())
    filters = Q(published_at__isnull=False)
    if from_dt is not None:
        filters &= Q(published_at__gte=from_dt)
    if to_dt is not None:
        filters &= Q(published_at__lte=to_dt)
    text_filter = Q()
    for term in terms:
        text_filter |= (
            Q(title__icontains=term)
            | Q(text__icontains=term)
            | Q(category__icontains=term)
        )
    filters &= text_filter
    try:
        rows = list(
            KnowledgeChunk.objects.filter(filters)
            .order_by("published_at", "id")[:limit]
        )
    except Exception as exc:  # noqa: BLE001 - degrade safely, never fabricate
        logger.warning("SPA desk events unavailable: %s", exc)
        return [], False
    events = [
        {
            "id": str(getattr(item, "pk", "")),
            "timestamp": getattr(item, "published_at", None),
            "title": getattr(item, "title", "") or getattr(item, "doc_id", ""),
            "source_type": getattr(item, "category", "") or getattr(item, "source", ""),
            "symbol": symbol or None,
        }
        for item in rows
    ]
    events.sort(
        key=lambda item: (
            item["timestamp"].isoformat()
            if isinstance(item["timestamp"], datetime) else ""
        )
    )
    return events, True


@login_required
@require_GET
def api_spa_desk_events(request):
    now_utc = _now_utc()
    symbol = (request.GET.get("symbol") or "").strip()
    if not symbol:
        return _error_envelope_response(
            now_utc, 400, "Укажите symbol.", "MISSING_SYMBOL",
        )
    from_dt, from_error = _parse_context_timestamp(
        request.GET.get("from_ts"),
    )
    if from_error:
        return _error_envelope_response(
            now_utc, 400, "Некорректный from_ts.", "INVALID_FROM_TS",
        )
    to_dt, to_error = _parse_context_timestamp(request.GET.get("to_ts"))
    if to_error:
        return _error_envelope_response(
            now_utc, 400, "Некорректный to_ts.", "INVALID_TO_TS",
        )
    if from_dt is not None and to_dt is not None and from_dt > to_dt:
        return _error_envelope_response(
            now_utc, 400, "from_ts больше to_ts.", "INVALID_RANGE",
        )
    raw_limit = request.GET.get("limit")
    try:
        limit = int(raw_limit) if raw_limit is not None else 20
    except (TypeError, ValueError):
        limit = 20
    limit = max(1, min(limit, 50))
    pair = _resolve_request_pair(request, symbol)
    if pair is None:
        return _error_envelope_response(
            now_utc, 404, "Инструмент не найден.", "PAIR_NOT_FOUND",
        )
    settings_row = _settings_row()
    system_health = _system_health(now_utc, settings_row)
    events, events_ok = _desk_events(pair, from_dt, to_dt, limit)
    if not events_ok:
        data_state = "UNAVAILABLE"
    elif events:
        data_state = "FRESH"
    else:
        data_state = "NO_SIGNAL"
    data = {
        "symbol": symbol,
        "from_ts": from_dt.isoformat() if from_dt is not None else None,
        "to_ts": to_dt.isoformat() if to_dt is not None else None,
        "limit": limit,
        "events": events,
        "events_count": len(events),
        "events_available": events_ok,
        "read_only": True,
        "live_blocked": True,
        "contract_version": SPA_CONTRACT_VERSION,
    }
    return JsonResponse(
        _envelope(
            True,
            data,
            system_health=system_health,
            data_state=data_state,
            signal_state="OBSERVED" if events else "UNAVAILABLE",
            evaluation_time=now_utc,
            reasons=system_health.get("reasons") or (),
        )
    )


def _risk_calc_payload(
    account, pair, side, entry, stop, take_profit, risk_pct, policy,
):
    def invalid(reason):
        return {
            "valid": False,
            "reason": reason,
            "symbol": getattr(pair, "symbol", None),
            "side": side,
            "entry_price": entry,
            "stop_loss": stop,
            "take_profit": take_profit,
            "risk_usd": None,
            "stop_distance_pct": None,
            "position_notional_usd": None,
            "position_qty": None,
            "rr_ratio": None,
            "fees_usd": None,
            "fees_pct": None,
            "balances_used_usd": None,
            "entry_locked_for_open_positions": True,
        }

    if stop == entry:
        return invalid("ZERO_STOP_DISTANCE")
    if side == "LONG" and stop >= entry:
        return invalid("INVALID_LONG_STOP")
    if side == "SHORT" and stop <= entry:
        return invalid("INVALID_SHORT_STOP")
    balance = getattr(account, "balance_usdt", None)
    try:
        balance_dec = Decimal(balance) if balance is not None else None
    except (TypeError, ValueError, ArithmeticError):
        balance_dec = None
    if balance_dec is None or not balance_dec.is_finite() or balance_dec <= 0:
        return invalid("UNAVAILABLE_BALANCE")
    stop_distance = abs(entry - stop)
    if stop_distance <= 0:
        return invalid("ZERO_STOP_DISTANCE")
    policy_risk_pct = getattr(policy, "max_risk_per_trade_pct", None)
    risk_pct_used = risk_pct
    if risk_pct_used is None and policy_risk_pct is not None:
        try:
            risk_pct_used = Decimal(policy_risk_pct)
        except (TypeError, ValueError, ArithmeticError):
            risk_pct_used = None
    if risk_pct_used is None:
        return invalid("UNAVAILABLE_RISK_PCT")
    risk_usd = balance_dec * risk_pct_used / Decimal("100")
    stop_distance_pct = stop_distance / entry * Decimal("100")
    if stop_distance_pct <= 0:
        return invalid("ZERO_STOP_DISTANCE")
    position_notional = risk_usd / (stop_distance_pct / Decimal("100"))
    policy_max_position_pct = getattr(policy, "max_position_pct", None)
    if policy_max_position_pct is not None:
        try:
            max_pct = Decimal(policy_max_position_pct)
        except (TypeError, ValueError, ArithmeticError):
            max_pct = None
        if max_pct is not None and max_pct > 0:
            max_notional = balance_dec * max_pct / Decimal("100")
            if position_notional > max_notional:
                position_notional = max_notional
    if position_notional <= 0 or not position_notional.is_finite():
        return invalid("ZERO_STOP_DISTANCE")
    position_qty = position_notional / entry
    rr_ratio = None
    if take_profit is not None and stop_distance > 0:
        reward = abs(take_profit - entry)
        rr_ratio = reward / stop_distance
    fees_usd = Decimal("0")
    fees_pct = Decimal("0")
    return {
        "valid": True,
        "reason": None,
        "symbol": getattr(pair, "symbol", None),
        "side": side,
        "entry_price": entry,
        "stop_loss": stop,
        "take_profit": take_profit,
        "risk_usd": risk_usd,
        "stop_distance_pct": stop_distance_pct,
        "position_notional_usd": position_notional,
        "position_qty": position_qty,
        "rr_ratio": rr_ratio,
        "fees_usd": fees_usd,
        "fees_pct": fees_pct,
        "fees_estimated": False,
        "balances_used_usd": balance_dec,
        "risk_pct_used": risk_pct_used,
        "entry_locked_for_open_positions": True,
    }


@login_required
@require_GET
def api_spa_desk_risk_calc(request):
    now_utc = _now_utc()
    symbol = (request.GET.get("symbol") or "").strip()
    if not symbol:
        return _error_envelope_response(
            now_utc, 400, "Укажите symbol.", "MISSING_SYMBOL",
        )
    side = (request.GET.get("side") or "").strip().upper()
    if side not in ("LONG", "SHORT"):
        return _error_envelope_response(
            now_utc, 400, "side должен быть LONG или SHORT.", "INVALID_SIDE",
        )
    entry, entry_error = _parse_positive_decimal(
        request.GET.get("entry_price"),
    )
    if entry_error:
        return _error_envelope_response(
            now_utc, 400, "Некорректный entry_price.", "INVALID_ENTRY",
        )
    stop, stop_error = _parse_positive_decimal(
        request.GET.get("stop_loss"),
    )
    if stop_error:
        return _error_envelope_response(
            now_utc, 400, "Некорректный stop_loss.", "INVALID_STOP",
        )
    take_profit = None
    raw_take_profit = request.GET.get("take_profit")
    if raw_take_profit not in (None, ""):
        take_profit, tp_error = _parse_positive_decimal(raw_take_profit)
        if tp_error:
            return _error_envelope_response(
                now_utc, 400, "Некорректный take_profit.", "INVALID_TP",
            )
    risk_pct = None
    raw_risk_pct = request.GET.get("risk_pct")
    if raw_risk_pct not in (None, ""):
        risk_pct, risk_error = _parse_positive_decimal(raw_risk_pct)
        if risk_error or risk_pct > Decimal("100"):
            return _error_envelope_response(
                now_utc, 400, "Некорректный risk_pct.", "INVALID_RISK_PCT",
            )
    pair = _resolve_request_pair(request, symbol)
    if pair is None:
        return _error_envelope_response(
            now_utc, 404, "Инструмент не найден.", "PAIR_NOT_FOUND",
        )
    settings_row = _settings_row()
    system_health = _system_health(now_utc, settings_row)
    policy = _safe(
        lambda: RiskSettings.objects.filter(is_active=True)
        .order_by("-pk").first(),
        None, "risk_settings",
    )
    _accounts, account = _resolve_accounts(request)
    result = _risk_calc_payload(
        account, pair, side, entry, stop, take_profit, risk_pct, policy,
    )
    data = {
        **result,
        "read_only": True,
        "live_blocked": True,
        "contract_version": SPA_CONTRACT_VERSION,
    }
    if not result["valid"]:
        data_state = "UNAVAILABLE"
        if result["reason"] in (
            "ZERO_STOP_DISTANCE", "INVALID_LONG_STOP",
            "INVALID_SHORT_STOP",
        ):
            data_state = "PARTIAL"
    else:
        data_state = "FRESH"
    return JsonResponse(
        _envelope(
            True,
            data,
            system_health=system_health,
            data_state=data_state,
            signal_state="OBSERVED" if result["valid"] else "UNAVAILABLE",
            evaluation_time=now_utc,
            reasons=system_health.get("reasons") or (),
        )
    )


@login_required
@require_GET
def api_spa_mi_morning_brief(request):
    now_utc = _now_utc()
    if not request.user.is_staff:
        return _staff_forbidden_response(now_utc)
    timeframe = request.GET.get("timeframe") or "1h"
    if timeframe not in SPA_MI_REGIME_TIMEFRAMES:
        return _error_envelope_response(
            now_utc, 400, "Неподдерживаемый timeframe.", "INVALID_TIMEFRAME",
        )
    symbol = (request.GET.get("symbol") or "").strip()
    settings_row = _settings_row()
    system_health = _system_health(now_utc, settings_row)
    pair = _resolve_request_pair(request, symbol) if symbol else None
    regime = None
    if pair is not None:
        assessment = _safe(
            lambda: load_regime_assessment(
                pair, timeframe=timeframe, evaluation_time=now_utc,
            ),
            None, "morning_regime",
        )
        if assessment is not None:
            regime = _safe(
                lambda: assessment.to_dict(), None, "morning_regime",
            )
    asset_risk = None
    if pair is not None:
        risk_assessment = _safe(
            lambda: load_asset_risk_assessment(
                pair, evaluation_time=now_utc,
            ),
            None, "morning_asset_risk",
        )
        if risk_assessment is not None:
            asset_risk = _safe(
                lambda: risk_assessment.to_dict(), None,
                "morning_asset_risk",
            )
    ranking = _safe(
        lambda: _cached_build_ranking(now_utc), None, "morning_ranking",
    )
    top_opportunities = []
    ranking_is_current = False
    if isinstance(ranking, dict):
        ranking_is_current = bool(ranking.get("ranking_is_current"))
        rows = ranking.get("rows") or []
        active_rows = [row for row in rows if row.get("gate") == 1]
        for row in (active_rows or rows)[:5]:
            top_opportunities.append({
                "symbol": row.get("symbol"),
                "opportunity_score": row.get("opportunity_score"),
                "signal_data_state": row.get("signal_data_state"),
                "gate": row.get("gate"),
            })
    knowledge_chunks = _safe(
        lambda: KnowledgeChunk.objects.count(), 0, "morning_knowledge",
    )
    data = {
        "symbol": symbol or None,
        "timeframe": timeframe,
        "system_health": system_health,
        "regime": regime,
        "asset_risk": asset_risk,
        "unknown_is_not_safe": True,
        "top_opportunities": top_opportunities,
        "ranking_is_current": ranking_is_current,
        "knowledge_chunks_total": knowledge_chunks,
        "age_seconds": 0,
        "read_only": True,
        "live_blocked": True,
        "contract_version": SPA_CONTRACT_VERSION,
    }
    data_state = "FRESH" if system_health.get("state") == "HEALTHY" else "PARTIAL"
    if system_health.get("state") in (None, "UNAVAILABLE"):
        data_state = "UNAVAILABLE"
    payload = _envelope(
        True,
        data,
        system_health=system_health,
        data_state=data_state,
        signal_state="OBSERVED" if top_opportunities else "UNAVAILABLE",
        evaluation_time=now_utc,
        reasons=system_health.get("reasons") or (),
    )
    payload["meta"]["age_seconds"] = 0
    return JsonResponse(payload)


def _normalize_recipe_text(text):
    return str(text or "").lower().replace("ё", "е")


def _recipe_number(value):
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None


def _bounded_pct(value):
    number = _recipe_number(value)
    if number is None or number <= 0 or number > 50:
        return None
    return round(number, 4)


def _translate_strategy_words_to_recipe(text, timeframe):
    """Pure deterministic RU/EN keyword parser. No eval/exec, no network."""
    source_text = str(text or "")
    normalized = _normalize_recipe_text(source_text)
    valid_timeframe = (
        timeframe if timeframe in SPA_MI_REGIME_TIMEFRAMES else None
    )
    indicators = []
    entry_rules = []

    def add_indicator(name, **fields):
        row = {"name": name}
        row.update(fields)
        if row not in indicators:
            indicators.append(row)

    def add_rule(rule):
        if rule and rule not in entry_rules:
            entry_rules.append(rule)

    long_hit = bool(re.search(r"\b(long|лонг)\b", normalized))
    short_hit = bool(re.search(r"\b(short|шорт)\b", normalized))

    rsi_match = re.search(
        r"\brsi\s*(?:\(\s*(\d{1,3})\s*\))?\s*([<>]=?)\s*"
        r"(\d{1,3}(?:[.,]\d+)?)",
        normalized,
    )
    if rsi_match:
        period = int(rsi_match.group(1)) if rsi_match.group(1) else 14
        operator = rsi_match.group(2)
        threshold = _recipe_number(rsi_match.group(3))
        add_indicator(
            "RSI", period=period, operator=operator, threshold=threshold,
        )
        add_rule("rsi %s %s" % (operator, rsi_match.group(3).replace(",", ".")))
    else:
        rsi_period = re.search(r"\brsi\s*\(\s*(\d{1,3})\s*\)", normalized)
        if rsi_period:
            add_indicator("RSI", period=int(rsi_period.group(1)))
        elif re.search(r"\brsi\b", normalized):
            add_indicator("RSI", period=14)

    for match in re.finditer(
        r"\b(ema|sma)\s*\(?\s*(\d{1,3})\s*\)?\s*"
        r"(?:([/<>])\s*(?:(ema|sma)\s*)?\(?\s*(\d{1,3})\s*\)?)?",
        normalized,
    ):
        name = match.group(1).upper()
        fast = int(match.group(2))
        slow = int(match.group(5)) if match.group(5) else None
        if slow is not None:
            add_indicator(name, fast=fast, slow=slow)
            operator = match.group(3) or ">"
            add_rule(
                "%s%s %s %s%s" % (
                    name.lower(), fast, operator, name.lower(), slow,
                )
            )
        else:
            add_indicator(name, period=fast)

    if re.search(r"\bmacd\b", normalized):
        add_indicator("MACD")
        add_rule("macd signal cross")

    if re.search(
        r"\b(bb|bollinger)\b|боллинджер|боллиндж", normalized,
    ):
        add_indicator("BB", period=20, std=2)
        add_rule("price at bollinger band")

    if re.search(r"\batr\b", normalized):
        atr_period = re.search(r"\batr\s*\(?\s*(\d{1,3})", normalized)
        add_indicator(
            "ATR", period=int(atr_period.group(1)) if atr_period else 14,
        )

    if re.search(r"\bvolume\b|объем", normalized):
        add_indicator("Volume")
        if re.search(
            r"(volume|объем)\s*(?:>|выше|above|всплеск|spike)",
            normalized,
        ):
            add_rule("volume above average")

    stop_loss_pct = None
    stop_match = re.search(
        r"(?:sl|stop[\s_-]?loss|стоп[\s_-]?лосс|стоп)\s*[:=]?\s*"
        r"(\d{1,3}(?:[.,]\d+)?)\s*%?",
        normalized,
    )
    if stop_match:
        stop_loss_pct = _bounded_pct(stop_match.group(1))
    take_profit_pct = None
    take_match = re.search(
        r"(?:tp|take[\s_-]?profit|тейк[\s_-]?профит|тейк|тп)\s*[:=]?\s*"
        r"(\d{1,3}(?:[.,]\d+)?)\s*%?",
        normalized,
    )
    if take_match:
        take_profit_pct = _bounded_pct(take_match.group(1))

    has_entry_rules = bool(entry_rules)
    if long_hit and not short_hit:
        side = "LONG"
    elif short_hit and not long_hit:
        side = "SHORT"
    else:
        side = "BOTH" if has_entry_rules else None

    risk_params = {
        "stop_loss_pct": stop_loss_pct,
        "take_profit_pct": take_profit_pct,
    }
    valid = has_entry_rules
    reason = None if valid else "UNSUPPORTED_OR_AMBIGUOUS_RECIPE"
    recipe = None
    if valid:
        recipe = {
            "timeframe": valid_timeframe,
            "side": side,
            "indicators": indicators,
            "entry_rules": entry_rules,
            "risk_params": risk_params,
            "execution": {
                "mode": "PREVIEW_ONLY",
                "live_allowed": False,
                "orders_enabled": False,
            },
            "research": {
                "research_gate_passed": False,
                "requires_oos_dsr_validation": True,
            },
            "safety": {
                "code_self_modification_allowed": False,
            },
        }
    return {
        "valid": valid,
        "reason": reason,
        "recipe": recipe,
        "timeframe": valid_timeframe,
        "side": side,
        "indicators": indicators,
        "entry_rules": entry_rules,
        "risk_params": risk_params,
        "research_gate_passed": False,
        "code_self_modification_allowed": False,
        "requires_oos_dsr_validation": True,
        "source_text": source_text[:1000],
    }


@login_required
@require_GET
def api_spa_research_recipe_preview(request):
    now_utc = _now_utc()
    raw_text = request.GET.get("text")
    if raw_text is None or str(raw_text).strip() == "":
        return _error_envelope_response(
            now_utc, 400, "Укажите text.", "MISSING_TEXT",
        )
    if len(str(raw_text)) > 1000:
        return _error_envelope_response(
            now_utc, 400, "text слишком длинный (макс. 1000).",
            "TEXT_TOO_LONG",
        )
    timeframe = request.GET.get("timeframe") or "1h"
    if timeframe not in SPA_MI_REGIME_TIMEFRAMES:
        return _error_envelope_response(
            now_utc, 400, "Неподдерживаемый timeframe.", "INVALID_TIMEFRAME",
        )
    settings_row = _settings_row()
    system_health = _system_health(now_utc, settings_row)
    payload = _translate_strategy_words_to_recipe(raw_text, timeframe)
    return JsonResponse(
        _envelope(
            True,
            payload,
            system_health=system_health,
            data_state="TRUSTED" if payload["valid"] else "UNAVAILABLE",
            signal_state="NO_SIGNAL",
            evaluation_time=now_utc,
            reasons=(
                (system_health.get("reasons") or ())
                if payload["valid"]
                else (payload["reason"],)
            ),
        )
    )


_OOS_DSR_KEYS = (
    "oos_sharpe",
    "oos_return_pct",
    "dsr",
    "pbo",
    "folds_count",
    "research_gate_passed",
    "gate_reasons",
    "evidence_schema_version",
)


def _extract_oos_dsr_summary(result_json):
    source = result_json if isinstance(result_json, dict) else {}
    nested = source.get("metrics") if isinstance(source.get("metrics"), dict) else {}
    summary = {}
    for key in _OOS_DSR_KEYS:
        value = source.get(key)
        if value is None:
            value = nested.get(key)
        summary[key] = _json_safe(value)
    return summary


def _lab_job_row(job):
    pair = getattr(job, "pair", None)
    error_text = (getattr(job, "error_text", "") or "")[:240]
    return {
        "id": str(getattr(job, "pk", "")),
        "kind": getattr(job, "kind", None),
        "status": getattr(job, "status", None),
        "stage": getattr(job, "stage", None),
        "progress_pct": getattr(job, "progress_pct", None),
        "pair_symbol": getattr(pair, "symbol", None),
        "params_hash": getattr(job, "params_hash", None),
        "started_at": getattr(job, "started_at", None),
        "finished_at": getattr(job, "finished_at", None),
        "error_text": error_text,
        "oos_dsr_summary": _extract_oos_dsr_summary(
            getattr(job, "result_json", None),
        ),
    }


def _strategy_version_row(version):
    strategy = getattr(version, "strategy", None)
    metrics_json = getattr(version, "metrics_json", None)
    summary = _extract_oos_dsr_summary(metrics_json)
    gate_passed = getattr(version, "research_gate_passed", None)
    if gate_passed is None:
        gate_passed = summary.get("research_gate_passed")
    dsr = summary.get("dsr")
    if dsr is None:
        dsr = getattr(version, "dsr_score", None)
    return {
        "id": str(getattr(version, "pk", "")),
        "strategy_key": getattr(strategy, "key", None),
        "version_number": getattr(version, "version_number", None),
        "status": getattr(version, "status", None),
        "config_hash": getattr(version, "config_hash", None),
        "created_at": getattr(version, "created_at", None),
        "research_gate_passed": gate_passed,
        "dsr": dsr,
        "oos_sharpe": summary.get("oos_sharpe"),
        "evidence_schema_version": summary.get("evidence_schema_version"),
    }


@login_required
@require_GET
def api_spa_research_lab_inspector(request):
    now_utc = _now_utc()
    raw_job_id = request.GET.get("job_id")
    job_uuid = None
    if raw_job_id not in (None, ""):
        try:
            job_uuid = uuid.UUID(str(raw_job_id))
        except (TypeError, ValueError, AttributeError):
            return _error_envelope_response(
                now_utc, 400, "Некорректный job_id.", "INVALID_JOB_ID",
            )
    raw_limit = request.GET.get("limit")
    try:
        limit = int(raw_limit) if raw_limit is not None else 20
    except (TypeError, ValueError):
        limit = 20
    limit = max(1, min(limit, 50))
    queryset = LabJob.objects.select_related("pair", "account")
    if not request.user.is_staff:
        queryset = queryset.filter(account__user=request.user)
    selected = None
    if job_uuid is not None:
        selected = _safe(
            lambda: queryset.filter(pk=job_uuid).first(),
            None, "lab_job_selected",
        )
        if selected is None:
            return _error_envelope_response(
                now_utc, 404, "LabJob не найден.", "JOB_NOT_FOUND",
            )
    jobs = _safe(
        lambda: list(queryset.order_by("-started_at")[:limit]),
        None, "lab_jobs_list",
    )
    versions = _safe(
        lambda: list(
            StrategyVersion.objects.select_related("strategy")
            .order_by("-created_at")[:30]
        ),
        None, "strategy_versions_list",
    )
    read_error = jobs is None or versions is None
    job_rows = [_lab_job_row(item) for item in (jobs or [])]
    version_rows = [_strategy_version_row(item) for item in (versions or [])]
    data = {
        "limit": limit,
        "selected_job": _lab_job_row(selected) if selected is not None else None,
        "jobs": job_rows,
        "strategy_versions": version_rows,
        "research_gate_constants": _research_gate_constants(),
        "read_only": True,
        "live_blocked": True,
        "contract_version": SPA_CONTRACT_VERSION,
    }
    if read_error:
        data_state = "UNAVAILABLE"
    elif job_rows or version_rows or data["selected_job"]:
        data_state = "TRUSTED"
    else:
        data_state = "NO_SIGNAL"
    system_health = _system_health(now_utc, _settings_row())
    return JsonResponse(
        _envelope(
            True,
            data,
            system_health=system_health,
            data_state=data_state,
            signal_state="OBSERVED" if data_state == "TRUSTED" else "UNAVAILABLE",
            evaluation_time=now_utc,
            reasons=system_health.get("reasons") or (),
        )
    )


def _mc_percentile(sorted_values, quantile):
    """Linear-interpolated percentile on a pre-sorted list."""
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    position = (len(sorted_values) - 1) * (quantile / 100.0)
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return float(sorted_values[lower])
    weight = position - lower
    return float(
        sorted_values[lower] * (1.0 - weight)
        + sorted_values[upper] * weight
    )


def _monte_carlo_returns(request, portfolio):
    """SELECT-only canonical observations with optional closed-position fallback."""
    returns = []
    source_kind = "STRATEGY_RETURN_OBSERVATION"
    observation_error = False
    if portfolio is not None:
        version_ids = list(
            portfolio.memberships.values_list("strategy_version_id", flat=True)
        )
        observations = _safe(
            lambda: list(
                StrategyReturnObservation.objects.filter(
                    source_hash__gt="",
                    strategy_version_id__in=version_ids,
                ).order_by("timestamp")
            ),
            None, "mc_portfolio_observations",
        )
    else:
        _mc_user = getattr(request, "user", None)
        _mc_global_staff = (
            _mc_user is not None
            and _mc_user.is_authenticated
            and getattr(_mc_user, "id", None) is not None
            and _mc_user.is_staff
        )
        if _mc_global_staff:
            observations = _safe(
                lambda: list(
                    StrategyReturnObservation.objects.filter(
                        source_hash__gt="",
                    ).order_by("-timestamp")[:500]
                ),
                None, "mc_observations",
            )
        else:
            accessible = _accessible_portfolios_queryset(request)
            version_ids = _safe(
                lambda: list(
                    PortfolioMembership.objects.filter(
                        portfolio__in=accessible,
                    ).values_list("strategy_version_id", flat=True)
                ),
                None, "mc_version_ids",
            )
            if version_ids is None:
                observations = None
            elif not version_ids:
                observations = []
            else:
                observations = _safe(
                    lambda: list(
                        StrategyReturnObservation.objects.filter(
                            source_hash__gt="",
                            strategy_version_id__in=version_ids,
                        ).order_by("-timestamp")[:500]
                    ),
                    None, "mc_observations",
                )
    if observations is None:
        observation_error = True
    else:
        for item in observations:
            try:
                value = float(item.net_return)
            except (TypeError, ValueError, ArithmeticError):
                continue
            if math.isfinite(value) and value > -1.0:
                returns.append(value)
    if len(returns) < MIN_MONTE_CARLO_SAMPLES and portfolio is None:
        positions = _safe(
            lambda: list(
                Position.objects.filter(
                    account__user=request.user,
                    status="CLOSED",
                    entry_price__gt=0,
                    size__gt=0,
                ).order_by("-closed_at")[:500]
            ),
            None, "mc_closed_positions",
        )
        if positions is None:
            observation_error = True
        elif positions:
            position_returns = []
            for item in positions:
                try:
                    notional = float(item.entry_price) * float(item.size)
                    value = float(item.realized_pnl) / notional
                except (TypeError, ValueError, ArithmeticError):
                    continue
                if math.isfinite(value) and value > -1.0:
                    position_returns.append(value)
            if position_returns:
                source_kind = (
                    "MIXED" if returns else "CLOSED_POSITIONS_FALLBACK"
                )
                returns.extend(position_returns)
    return returns, source_kind, observation_error


def _run_monte_carlo(returns, simulations, horizon, ruin_drawdown_pct, seed):
    rng = random.Random(seed)
    count = len(returns)
    final_returns = []
    max_drawdowns = []
    for _simulation in range(simulations):
        equity = 1.0
        peak = 1.0
        max_dd = 0.0
        for _step in range(horizon):
            value = returns[rng.randrange(count)]
            equity = max(0.0, equity * (1.0 + value))
            if equity > peak:
                peak = equity
            if peak > 0.0:
                drawdown = (peak - equity) / peak * 100.0
                if drawdown > max_dd:
                    max_dd = drawdown
        final_returns.append((equity - 1.0) * 100.0)
        max_drawdowns.append(max_dd)
    final_sorted = sorted(final_returns)
    drawdowns_sorted = sorted(max_drawdowns)
    var_95 = _mc_percentile(final_sorted, 5.0)
    tail_count = max(1, int(simulations * 0.05))
    cvar_95 = sum(final_sorted[:tail_count]) / tail_count
    ruin_probability = (
        sum(1 for dd in max_drawdowns if dd >= ruin_drawdown_pct)
        / float(simulations) * 100.0
    )
    return {
        "final_return_p5_pct": _mc_percentile(final_sorted, 5.0),
        "final_return_p50_pct": _mc_percentile(final_sorted, 50.0),
        "final_return_p95_pct": _mc_percentile(final_sorted, 95.0),
        "max_drawdown_p5_pct": _mc_percentile(drawdowns_sorted, 5.0),
        "max_drawdown_p50_pct": _mc_percentile(drawdowns_sorted, 50.0),
        "max_drawdown_p95_pct": _mc_percentile(drawdowns_sorted, 95.0),
        "var_95_pct": var_95,
        "cvar_95_pct": cvar_95,
        "ruin_probability_pct": ruin_probability,
    }


@login_required
@require_GET
def api_spa_portfolio_monte_carlo(request):
    now_utc = _now_utc()
    raw_portfolio_id = request.GET.get("portfolio_id")
    portfolio_id = None
    if raw_portfolio_id not in (None, ""):
        try:
            portfolio_id = int(raw_portfolio_id)
        except (TypeError, ValueError):
            return _error_envelope_response(
                now_utc, 400, "Некорректный portfolio_id.",
                "INVALID_PORTFOLIO_ID",
            )
    portfolio = None
    if portfolio_id is not None:
        portfolio = _safe(
            lambda: _accessible_portfolios_queryset(request).filter(
                pk=portfolio_id,
            ).first(),
            None, "mc_portfolio",
        )
        if portfolio is None:
            return _error_envelope_response(
                now_utc, 404, "Портфель не найден.", "PORTFOLIO_NOT_FOUND",
            )
    try:
        simulations = int(request.GET.get("simulations") or 1000)
    except (TypeError, ValueError):
        return _error_envelope_response(
            now_utc, 400, "Некорректный simulations.", "INVALID_SIMULATIONS",
        )
    if simulations < 1000 or simulations > 5000:
        return _error_envelope_response(
            now_utc, 400, "simulations должно быть 1000..5000.",
            "INVALID_SIMULATIONS",
        )
    try:
        horizon = int(request.GET.get("horizon") or 100)
    except (TypeError, ValueError):
        return _error_envelope_response(
            now_utc, 400, "Некорректный horizon.", "INVALID_HORIZON",
        )
    if horizon < 10 or horizon > 500:
        return _error_envelope_response(
            now_utc, 400, "horizon должно быть 10..500.", "INVALID_HORIZON",
        )
    try:
        ruin_drawdown_pct = float(request.GET.get("ruin_drawdown_pct") or 25.0)
    except (TypeError, ValueError):
        return _error_envelope_response(
            now_utc, 400, "Некорректный ruin_drawdown_pct.",
            "INVALID_RUIN_DRAWDOWN",
        )
    if not math.isfinite(ruin_drawdown_pct) or not (
        0.0 < ruin_drawdown_pct < 100.0
    ):
        return _error_envelope_response(
            now_utc, 400, "ruin_drawdown_pct должно быть (0, 100).",
            "INVALID_RUIN_DRAWDOWN",
        )
    try:
        seed = int(request.GET.get("seed") or 42)
    except (TypeError, ValueError):
        return _error_envelope_response(
            now_utc, 400, "Некорректный seed.", "INVALID_SEED",
        )
    settings_row = _settings_row()
    system_health = _system_health(now_utc, settings_row)
    returns, source_kind, observation_error = _monte_carlo_returns(
        request, portfolio,
    )
    base_data = {
        "simulations": simulations,
        "horizon": horizon,
        "ruin_drawdown_pct": ruin_drawdown_pct,
        "seed": seed,
        "portfolio_id": portfolio_id,
        "sample_size": len(returns),
        "min_samples": MIN_MONTE_CARLO_SAMPLES,
        "source_kind": source_kind,
        "read_only": True,
        "live_blocked": True,
        "contract_version": SPA_CONTRACT_VERSION,
    }
    if len(returns) < MIN_MONTE_CARLO_SAMPLES:
        data = {
            **base_data,
            "available": False,
            "reason": "INSUFFICIENT_OBSERVATIONS",
            "simulations": 0,
        }
        reasons = ("INSUFFICIENT_OBSERVATIONS",)
        if observation_error:
            reasons = ("INSUFFICIENT_OBSERVATIONS", "UNAVAILABLE")
        return JsonResponse(
            _envelope(
                True,
                data,
                system_health=system_health,
                data_state="UNAVAILABLE",
                signal_state="INCOMPLETE_DATA",
                evaluation_time=now_utc,
                reasons=reasons,
            )
        )
    metrics = _run_monte_carlo(
        returns, simulations, horizon, ruin_drawdown_pct, seed,
    )
    data = {**base_data, "available": True, "reason": None, **metrics}
    return JsonResponse(
        _envelope(
            True,
            data,
            system_health=system_health,
            data_state="TRUSTED",
            signal_state="NO_SIGNAL",
            evaluation_time=now_utc,
            reasons=system_health.get("reasons") or (),
        )
    )


def _float_value(value):
    try:
        number = float(value)
    except (TypeError, ValueError, ArithmeticError):
        return None
    return number if math.isfinite(number) else None


def _exposure_summary(open_rows, balance_usdt):
    balance = _float_value(balance_usdt)
    gross = 0.0
    net = 0.0
    unrealized = 0.0
    by_symbol = {}
    for position in open_rows:
        pair = getattr(position, "pair", None)
        symbol = getattr(pair, "symbol", None) or "UNAVAILABLE"
        price = _float_value(getattr(position, "current_price", None))
        if price is None or price <= 0:
            price = _float_value(getattr(position, "entry_price", None))
        size = _float_value(getattr(position, "size", None))
        notional = (price * size) if (price is not None and size is not None) else 0.0
        side = str(getattr(position, "side", "") or "").upper()
        signed = notional if side == "LONG" else (-notional if side == "SHORT" else 0.0)
        pnl = _float_value(getattr(position, "unrealized_pnl", 0)) or 0.0
        gross += notional
        net += signed
        unrealized += pnl
        bucket = by_symbol.setdefault(
            symbol,
            {
                "symbol": symbol,
                "open_count": 0,
                "gross_notional_usd": 0.0,
                "net_notional_usd": 0.0,
                "unrealized_pnl_usd": 0.0,
            },
        )
        bucket["open_count"] += 1
        bucket["gross_notional_usd"] += notional
        bucket["net_notional_usd"] += signed
        bucket["unrealized_pnl_usd"] += pnl
    for bucket in by_symbol.values():
        for key in (
            "gross_notional_usd", "net_notional_usd", "unrealized_pnl_usd",
        ):
            bucket[key] = round(bucket[key], 4)
    return {
        "open_count": len(open_rows),
        "gross_notional_usd": round(gross, 4),
        "net_notional_usd": round(net, 4),
        "gross_exposure_pct": (
            round(gross / balance * 100.0, 4)
            if balance is not None and balance > 0 else None
        ),
        "net_exposure_pct": (
            round(net / balance * 100.0, 4)
            if balance is not None and balance > 0 else None
        ),
        "total_unrealized_pnl_usd": round(unrealized, 4),
        "balance_usd": balance,
        "by_symbol": list(by_symbol.values()),
    }


def _admitted_close_returns(pair, now_utc):
    """Stage 1 admitted 1h closed-bar close-to-close returns keyed by UTC ts."""
    result = _safe(
        lambda: load_admitted_candles(
            pair, "1h", lookback=72, evaluation_time=now_utc,
        ),
        None, "analytics_candles",
    )
    if result is None or not bool(getattr(result, "trusted", False)):
        return None
    bars = list(getattr(result, "bars", ()) or ())
    closes = []
    for bar in bars:
        if not isinstance(bar, (tuple, list)) or len(bar) < 5:
            continue
        ts = bar[0]
        close = _float_value(bar[4])
        if not isinstance(ts, datetime) or close is None or close <= 0:
            continue
        ts_aware = (
            ts if ts.tzinfo is not None
            else ts.replace(tzinfo=dt_timezone.utc)
        ).astimezone(dt_timezone.utc)
        closes.append((int(ts_aware.timestamp()), close))
    closes.sort(key=lambda item: item[0])
    returns = {}
    for index in range(1, len(closes)):
        previous = closes[index - 1][1]
        if previous:
            returns[closes[index][0]] = (closes[index][1] - previous) / previous
    return returns or None


def _pearson_return_correlation(returns_a, returns_b):
    timestamps = sorted(set(returns_a.keys()) & set(returns_b.keys()))
    overlap = len(timestamps)
    if overlap < 20:
        return {"correlation": None, "status": "UNAVAILABLE", "overlap_bars": overlap}
    values_a = [returns_a[ts] for ts in timestamps]
    values_b = [returns_b[ts] for ts in timestamps]
    mean_a = sum(values_a) / overlap
    mean_b = sum(values_b) / overlap
    var_a = sum((value - mean_a) ** 2 for value in values_a)
    var_b = sum((value - mean_b) ** 2 for value in values_b)
    if var_a <= 0 or var_b <= 0:
        return {"correlation": None, "status": "UNAVAILABLE", "overlap_bars": overlap}
    covariance = sum(
        (a - mean_a) * (b - mean_b) for a, b in zip(values_a, values_b)
    )
    denominator = math.sqrt(var_a * var_b)
    if denominator <= 0 or not math.isfinite(denominator):
        return {"correlation": None, "status": "UNAVAILABLE", "overlap_bars": overlap}
    correlation = covariance / denominator
    correlation = max(-1.0, min(1.0, correlation))
    return {
        "correlation": round(correlation, 4),
        "status": "TRUSTED",
        "overlap_bars": overlap,
    }


def _correlation_matrix(open_rows, now_utc):
    symbols = []
    pairs_by_symbol = {}
    active_pairs = _safe(
        lambda: list(
            TradingPair.objects.filter(is_active=True)
            .select_related("exchange").order_by("id")
        ),
        None, "analytics_active_pairs",
    )
    active_error = active_pairs is None
    for position in open_rows:
        pair = getattr(position, "pair", None)
        symbol = getattr(pair, "symbol", None)
        if symbol and symbol not in pairs_by_symbol:
            pairs_by_symbol[symbol] = pair
            symbols.append(symbol)
    for pair in active_pairs or []:
        symbol = getattr(pair, "symbol", None)
        if symbol and symbol not in pairs_by_symbol:
            pairs_by_symbol[symbol] = pair
            symbols.append(symbol)
        if len(symbols) >= 8:
            break
    symbols = symbols[:8]
    series = {
        symbol: _admitted_close_returns(pairs_by_symbol[symbol], now_utc)
        for symbol in symbols
    }
    matrix = {}
    valid_pairs = 0
    for sym_a in symbols:
        row = {}
        for sym_b in symbols:
            returns_a = series.get(sym_a)
            returns_b = series.get(sym_b)
            if sym_a == sym_b:
                cell = (
                    {"correlation": 1.0, "status": "TRUSTED", "overlap_bars": len(returns_a or {})}
                    if returns_a and len(returns_a) >= 20
                    else {"correlation": None, "status": "UNAVAILABLE", "overlap_bars": len(returns_a or {})}
                )
            elif returns_a is None or returns_b is None:
                cell = {"correlation": None, "status": "UNAVAILABLE", "overlap_bars": 0}
            else:
                cell = _pearson_return_correlation(returns_a, returns_b)
            if sym_a != sym_b and cell["status"] == "TRUSTED":
                valid_pairs += 1
            row[sym_b] = cell
        matrix[sym_a] = row
    return {
        "symbols": symbols,
        "matrix": matrix,
        "valid_pairs_count": valid_pairs // 2,
        "read_error": active_error,
    }


def _position_fees_usd(position):
    """SELECT-only fee sum from related Order rows (Position has no fee field)."""
    direct = _float_value(getattr(position, "fee", None))
    if direct is not None:
        return direct
    total = _safe(
        lambda: position.orders.aggregate(total=Sum("fee"))["total"],
        None, "analytics_position_fees",
    )
    return _float_value(total)


def _postmortem_summary(closed_rows):
    wins = 0
    losses = 0
    breakevens = 0
    gross_profit = 0.0
    gross_loss = 0.0
    total_pnl = 0.0
    total_fees = 0.0
    fees_pct_values = []
    recent = []
    chronological = list(reversed(closed_rows))
    max_consecutive_losses = 0
    current_streak = 0
    for position in chronological:
        pnl = _float_value(getattr(position, "realized_pnl", 0)) or 0.0
        fee = _position_fees_usd(position) or 0.0
        pair = getattr(position, "pair", None)
        symbol = getattr(pair, "symbol", None)
        entry = _float_value(getattr(position, "entry_price", None))
        size = _float_value(getattr(position, "size", None))
        notional = (entry * size) if (entry and size) else None
        fees_pct = (
            round(fee / notional * 100.0, 4)
            if notional and notional > 0 else None
        )
        if fees_pct is not None:
            fees_pct_values.append(fees_pct)
        total_pnl += pnl
        total_fees += fee
        if pnl > 0:
            wins += 1
            gross_profit += pnl
            current_streak = 0
            outcome = "WIN"
        elif pnl < 0:
            losses += 1
            gross_loss += abs(pnl)
            current_streak += 1
            if current_streak > max_consecutive_losses:
                max_consecutive_losses = current_streak
            outcome = "LOSS"
        else:
            breakevens += 1
            current_streak = 0
            outcome = "BREAKEVEN"
        opened_at = getattr(position, "opened_at", None)
        closed_at = getattr(position, "closed_at", None)
        hold_minutes = None
        if isinstance(opened_at, datetime) and isinstance(closed_at, datetime):
            hold_minutes = round((closed_at - opened_at).total_seconds() / 60.0, 2)
        recent.append({
            "id": getattr(position, "pk", None),
            "symbol": symbol,
            "side": getattr(position, "side", None),
            "mode": getattr(position, "mode", None),
            "realized_pnl_usd": round(pnl, 4),
            "fees_usd": round(fee, 4),
            "fees_pct": fees_pct,
            "hold_minutes": hold_minutes,
            "outcome": outcome,
            "closed_at": closed_at,
        })
    closed_count = len(closed_rows)
    profit_factor = (
        round(gross_profit / gross_loss, 4)
        if gross_loss > 0 and wins > 0 else None
    )
    return {
        "closed_count": closed_count,
        "wins_count": wins,
        "losses_count": losses,
        "breakeven_count": breakevens,
        "winrate_pct": (
            round(wins / closed_count * 100.0, 4) if closed_count else None
        ),
        "profit_factor": profit_factor,
        "expectancy_usd": (
            round(total_pnl / closed_count, 4) if closed_count else None
        ),
        "total_realized_pnl_usd": round(total_pnl, 4),
        "total_fees_usd": round(total_fees, 4),
        "avg_fees_pct": (
            round(sum(fees_pct_values) / len(fees_pct_values), 4)
            if fees_pct_values else None
        ),
        "max_consecutive_losses": max_consecutive_losses,
        "recent_postmortems": list(reversed(recent))[:10],
    }


@login_required
@require_GET
def api_spa_portfolio_analytics(request):
    now_utc = _now_utc()
    raw_account_id = request.GET.get("account_id")
    if raw_account_id not in (None, ""):
        try:
            int(raw_account_id)
        except (TypeError, ValueError):
            return _error_envelope_response(
                now_utc, 400, "Некорректный account_id.", "INVALID_ACCOUNT_ID",
            )
    mode = str(request.GET.get("mode") or "ALL").strip().upper()
    if mode not in SPA_ANALYTICS_MODES:
        return _error_envelope_response(
            now_utc, 400, "Некорректный mode.", "INVALID_ANALYTICS_MODE",
        )
    _owned_accounts, selected_account = _resolve_accounts(request)
    if raw_account_id not in (None, ""):
        positions_qs = (
            Position.objects.filter(account=selected_account)
            if selected_account is not None else Position.objects.none()
        )
    elif request.user.is_staff:
        positions_qs = Position.objects.all()
    else:
        positions_qs = Position.objects.filter(account__user=request.user)
    settings_row = _settings_row()
    system_health = _system_health(now_utc, settings_row)
    open_rows = _safe(
        lambda: list(
            positions_qs.filter(status="OPEN")
            .select_related("pair", "account").order_by("-opened_at")[:500]
        ),
        None, "analytics_open_positions",
    )
    closed_qs = positions_qs.filter(status="CLOSED")
    if mode != "ALL":
        closed_qs = closed_qs.filter(mode=mode)
    closed_rows = _safe(
        lambda: list(
            closed_qs.select_related("pair", "account")
            .order_by("-closed_at")[:200]
        ),
        None, "analytics_closed_positions",
    )
    read_error = open_rows is None or closed_rows is None
    open_rows = open_rows or []
    closed_rows = closed_rows or []
    balance = None
    if selected_account is not None:
        balance = getattr(selected_account, "balance_usdt", None)
    elif not request.user.is_staff and _owned_accounts:
        balance = getattr(_owned_accounts[0], "balance_usdt", None)
    exposure = _exposure_summary(open_rows, balance)
    correlation = _correlation_matrix(open_rows, now_utc)
    if correlation["read_error"]:
        read_error = True
    postmortem = _postmortem_summary(closed_rows)
    data = {
        "mode": mode,
        "account_id": getattr(selected_account, "pk", None),
        "exposure": exposure,
        "correlation_matrix": correlation,
        "postmortem": postmortem,
        "read_only": True,
        "live_blocked": True,
        "contract_version": SPA_CONTRACT_VERSION,
    }
    has_signal = bool(
        open_rows or closed_rows or correlation["valid_pairs_count"] > 0
    )
    if read_error:
        data_state = "UNAVAILABLE"
    elif has_signal:
        data_state = "TRUSTED"
    else:
        data_state = "NO_SIGNAL"
    return JsonResponse(
        _envelope(
            True,
            data,
            system_health=system_health,
            data_state=data_state,
            signal_state="OBSERVED" if has_signal else "UNAVAILABLE",
            evaluation_time=now_utc,
            reasons=system_health.get("reasons") or (),
        )
    )


def _learning_version_row(version):
    strategy = getattr(version, "strategy", None)
    metrics = _extract_oos_dsr_summary(getattr(version, "metrics_json", None))
    dsr = metrics.get("dsr")
    if dsr is None:
        dsr = getattr(version, "dsr_score", None)
    gate_passed = getattr(version, "research_gate_passed", None)
    if gate_passed is None:
        gate_passed = metrics.get("research_gate_passed")
    return {
        "strategy_key": getattr(strategy, "key", None),
        "version_number": getattr(version, "version_number", None),
        "status": getattr(version, "status", None),
        "config_hash": getattr(version, "config_hash", None),
        "oos_sharpe": metrics.get("oos_sharpe"),
        "dsr": dsr,
        "research_gate_passed": gate_passed,
        "created_at": getattr(version, "created_at", None),
    }


def _hypothesis_ledger(versions, wf_jobs):
    version_counts = {
        "total": len(versions),
        "active": sum(1 for v in versions if getattr(v, "status", None) == "ACTIVE"),
        "passed": sum(1 for v in versions if getattr(v, "status", None) == "PASSED"),
        "draft": sum(1 for v in versions if getattr(v, "status", None) == "DRAFT"),
        "rejected_or_archived": sum(
            1 for v in versions
            if getattr(v, "status", None) in ("ARCHIVED", "REJECTED", "FAILED")
        ),
    }
    job_counts = {
        "total": len(wf_jobs),
        "done": sum(1 for j in wf_jobs if getattr(j, "status", None) == "DONE"),
        "failed": sum(1 for j in wf_jobs if getattr(j, "status", None) == "FAILED"),
        "running": sum(1 for j in wf_jobs if getattr(j, "status", None) == "RUNNING"),
    }
    recent = []
    for job in wf_jobs[:15]:
        summary = _extract_oos_dsr_summary(getattr(job, "result_json", None))
        recent.append({
            "id": str(getattr(job, "pk", "")),
            "kind": getattr(job, "kind", None),
            "status": getattr(job, "status", None),
            "params_hash": getattr(job, "params_hash", None),
            "research_gate_passed": summary.get("research_gate_passed"),
            "gate_reasons": summary.get("gate_reasons"),
            "error_text": (getattr(job, "error_text", "") or "")[:240],
        })
    return {
        "versions": version_counts,
        "lab_jobs": job_counts,
        "recent_hypotheses": recent,
    }


def _error_memory(failed_jobs, losing_positions):
    counter = {}

    def add(reason, source):
        text = str(reason or "").strip()[:240]
        if not text:
            return
        bucket = counter.setdefault(
            text, {"reason": text, "count": 0, "sources": []},
        )
        bucket["count"] += 1
        if source not in bucket["sources"]:
            bucket["sources"].append(source)

    for job in failed_jobs:
        add((getattr(job, "error_text", "") or ""), "LAB_JOB_ERROR")
        summary = _extract_oos_dsr_summary(getattr(job, "result_json", None))
        reasons = summary.get("gate_reasons")
        if isinstance(reasons, (list, tuple)):
            for reason in reasons:
                add(reason, "RESEARCH_GATE")
        elif reasons is not None:
            add(reasons, "RESEARCH_GATE")
    by_symbol_side = {}
    for position in losing_positions:
        pair = getattr(position, "pair", None)
        symbol = getattr(pair, "symbol", None) or "UNAVAILABLE"
        side = getattr(position, "side", None) or "UNKNOWN"
        key = "%s|%s" % (symbol, side)
        bucket = by_symbol_side.setdefault(
            key,
            {
                "symbol": symbol,
                "side": side,
                "losses_count": 0,
                "total_loss_usd": 0.0,
            },
        )
        bucket["losses_count"] += 1
        bucket["total_loss_usd"] += _float_value(
            getattr(position, "realized_pnl", 0),
        ) or 0.0
        add("LOSS %s %s" % (symbol, side), "CLOSED_POSITION")
    for bucket in by_symbol_side.values():
        bucket["total_loss_usd"] = round(bucket["total_loss_usd"], 4)
    top_reasons = sorted(
        counter.values(),
        key=lambda item: (-item["count"], item["reason"]),
    )[:10]
    return {
        "top_reasons": top_reasons,
        "losing_positions_by_symbol_side": sorted(
            by_symbol_side.values(),
            key=lambda item: (-item["losses_count"], item["symbol"]),
        )[:10],
    }


def _version_comparison(versions):
    by_key = {}
    for version in versions:
        key = (
            getattr(getattr(version, "strategy", None), "key", None)
            or "UNAVAILABLE"
        )
        by_key.setdefault(key, []).append(version)
    rows = []
    for key in sorted(by_key.keys()):
        group = by_key[key]
        active = None
        candidates = []
        for version in group:
            status = getattr(version, "status", None)
            if status == "ACTIVE":
                if active is None:
                    active = version
            elif status in ("PASSED", "CANDIDATE", "DRAFT"):
                candidates.append(version)
        if active is None and not candidates:
            continue
        active_row = _learning_version_row(active) if active else None
        candidate = None
        if candidates:
            candidate = max(
                candidates,
                key=lambda item: (
                    getattr(item, "created_at", None)
                    or datetime.min.replace(tzinfo=dt_timezone.utc),
                    getattr(item, "version_number", 0) or 0,
                ),
            )
        candidate_row = (
            _learning_version_row(candidate) if candidate else None
        )
        delta_dsr = None
        delta_oos_sharpe = None
        if active_row and candidate_row:
            if active_row["dsr"] is not None and candidate_row["dsr"] is not None:
                delta_dsr = round(
                    float(candidate_row["dsr"]) - float(active_row["dsr"]), 4,
                )
            if (
                active_row["oos_sharpe"] is not None
                and candidate_row["oos_sharpe"] is not None
            ):
                delta_oos_sharpe = round(
                    float(candidate_row["oos_sharpe"])
                    - float(active_row["oos_sharpe"]), 4,
                )
        rows.append({
            "strategy_key": key,
            "active": active_row,
            "candidate": candidate_row,
            "delta_dsr": delta_dsr,
            "delta_oos_sharpe": delta_oos_sharpe,
        })
    return {"rows": rows}


def _decay_killer(closed_rows, min_decay_sample):
    pnls = []
    wins = 0
    gross_profit = 0.0
    gross_loss = 0.0
    for position in closed_rows:
        value = _float_value(getattr(position, "realized_pnl", 0))
        if value is None:
            continue
        pnls.append(value)
        if value > 0:
            wins += 1
            gross_profit += value
        elif value < 0:
            gross_loss += abs(value)
    sample_size = len(pnls)
    result = {
        "MIN_DECAY_SAMPLE": min_decay_sample,
        "sample_size": sample_size,
        "status": "INSUFFICIENT_SAMPLE",
        "reaction_level": "NONE",
        "z_score": None,
        "t_stat": None,
        "mean_pnl": None,
        "std_pnl": None,
        "winrate_pct": None,
        "profit_factor": None,
        "auto_disabled": False,
        "code_self_modification_allowed": False,
        "requires_operator_decision": True,
    }
    if sample_size < min_decay_sample:
        return result
    mean_pnl = sum(pnls) / sample_size
    variance = sum((value - mean_pnl) ** 2 for value in pnls) / sample_size
    std_pnl = math.sqrt(variance) if variance > 0 else 0.0
    t_stat = (
        mean_pnl / (std_pnl / math.sqrt(sample_size))
        if std_pnl > 0 else 0.0
    )
    winrate_pct = wins / sample_size * 100.0
    profit_factor = (
        gross_profit / gross_loss
        if gross_loss > 0 and wins > 0 else None
    )
    if t_stat <= -2.58 or (
        sample_size >= 30 and profit_factor is not None
        and profit_factor < 0.7 and mean_pnl < 0
    ):
        reaction_level = "PROPOSE_DISABLE"
    elif t_stat <= -1.96:
        reaction_level = "REDUCE_CONFIDENCE"
    elif t_stat <= -1.28:
        reaction_level = "WARNING"
    else:
        reaction_level = "HEALTHY"
    result.update({
        "status": "EVALUATED",
        "reaction_level": reaction_level,
        "z_score": round(t_stat, 4),
        "t_stat": round(t_stat, 4),
        "mean_pnl": round(mean_pnl, 4),
        "std_pnl": round(std_pnl, 4),
        "winrate_pct": round(winrate_pct, 4),
        "profit_factor": (
            round(profit_factor, 4) if profit_factor is not None else None
        ),
    })
    return result


@login_required
@require_GET
def api_spa_research_learning(request):
    now_utc = _now_utc()
    raw_min = request.GET.get("min_decay_sample")
    try:
        min_decay_sample = int(raw_min) if raw_min not in (None, "") else 20
    except (TypeError, ValueError):
        return _error_envelope_response(
            now_utc, 400, "Некорректный min_decay_sample.",
            "INVALID_MIN_DECAY_SAMPLE",
        )
    if min_decay_sample < 10 or min_decay_sample > 100:
        return _error_envelope_response(
            now_utc, 400, "min_decay_sample должно быть 10..100.",
            "INVALID_MIN_DECAY_SAMPLE",
        )
    settings_row = _settings_row()
    system_health = _system_health(now_utc, settings_row)
    versions = _safe(
        lambda: list(
            StrategyVersion.objects.select_related("strategy")
            .order_by("-created_at")[:100]
        ),
        None, "learning_versions",
    )
    wf_jobs = _safe(
        lambda: list(
            LabJob.objects.filter(kind="research_wf")
            .order_by("-started_at")[:100]
        ),
        None, "learning_wf_jobs",
    )
    failed_jobs = _safe(
        lambda: list(
            LabJob.objects.filter(status="FAILED")
            .order_by("-started_at")[:100]
        ),
        None, "learning_failed_jobs",
    )
    closed_positions_qs = (
        Position.objects.all() if request.user.is_staff
        else Position.objects.filter(account__user=request.user)
    )
    closed_rows = _safe(
        lambda: list(
            closed_positions_qs.filter(status="CLOSED")
            .select_related("pair").order_by("closed_at")[:500]
        ),
        None, "learning_closed_positions",
    )
    read_error = any(
        item is None for item in (versions, wf_jobs, failed_jobs, closed_rows)
    )
    versions = versions or []
    wf_jobs = wf_jobs or []
    failed_jobs = failed_jobs or []
    closed_rows = closed_rows or []
    losing_positions = [
        item for item in closed_rows
        if (_float_value(getattr(item, "realized_pnl", 0)) or 0.0) < 0
    ]
    data = {
        "hypothesis_ledger": _hypothesis_ledger(versions, wf_jobs),
        "error_memory": _error_memory(failed_jobs, losing_positions),
        "version_comparison": _version_comparison(versions),
        "decay_killer": _decay_killer(closed_rows, min_decay_sample),
        "read_only": True,
        "auto_disabled": False,
        "code_self_modification_allowed": False,
        "live_blocked": True,
        "contract_version": SPA_CONTRACT_VERSION,
    }
    has_signal = bool(versions or wf_jobs or closed_rows)
    if read_error:
        data_state = "UNAVAILABLE"
    elif has_signal:
        data_state = "TRUSTED"
    else:
        data_state = "NO_SIGNAL"
    return JsonResponse(
        _envelope(
            True,
            data,
            system_health=system_health,
            data_state=data_state,
            signal_state="OBSERVED" if has_signal else "UNAVAILABLE",
            evaluation_time=now_utc,
            reasons=system_health.get("reasons") or (),
        )
    )


def _orderbook_l2_unavailable():
    return {
        "available": False,
        "status": "UNAVAILABLE",
        "stream_connected": False,
        "transport": "POLLING_FALLBACK",
        "reason": "WS_STREAM_NOT_CONNECTED",
    }


def _microstructure_unavailable(symbol, timeframe, lookback):
    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "lookback": lookback,
        "cvd_proxy": {"available": False, "status": "UNAVAILABLE", "points": []},
        "orderbook_l2": _orderbook_l2_unavailable(),
        "pump_anomaly": {
            "level": "UNAVAILABLE",
            "volume_zscore": None,
            "range_expansion_ratio": None,
            "funding_rate": None,
            "open_interest_usd": None,
        },
        "read_only": True,
        "live_blocked": True,
        "contract_version": SPA_CONTRACT_VERSION,
    }


def _cvd_proxy_from_bars(bars):
    cumulative = 0.0
    points = []
    latest_delta = 0.0
    for bar in bars:
        try:
            ts, open_p, high_p, low_p, close_p, volume = (
                bar[0], float(bar[1]), float(bar[2]),
                float(bar[3]), float(bar[4]), float(bar[5]),
            )
        except (TypeError, ValueError, ArithmeticError, IndexError):
            continue
        span = high_p - low_p
        delta = (
            volume * ((close_p - open_p) / span)
            if span > 0 and math.isfinite(span) else 0.0
        )
        if not math.isfinite(delta):
            delta = 0.0
        cumulative += delta
        latest_delta = delta
        ts_iso = (
            ts.isoformat() if isinstance(ts, datetime)
            else _json_safe(ts)
        )
        points.append({
            "time": ts_iso,
            "delta": round(delta, 6),
            "cvd": round(cumulative, 6),
        })
    return {
        "available": True,
        "status": "TRUSTED",
        "source": "ADMITTED_CANDLE_PROXY",
        "points": points[-30:],
        "latest_delta": round(latest_delta, 6),
        "cumulative_cvd": round(cumulative, 6),
    }


def _pump_anomaly_from_bars(bars, derivatives_result):
    prior = bars[:-1]
    last = bars[-1]
    prior_volumes = []
    prior_ranges = []
    for bar in prior:
        try:
            prior_volumes.append(float(bar[5]))
            prior_ranges.append(float(bar[2]) - float(bar[3]))
        except (TypeError, ValueError, ArithmeticError, IndexError):
            continue
    try:
        last_volume = float(last[5])
        last_range = float(last[2]) - float(last[3])
    except (TypeError, ValueError, ArithmeticError, IndexError):
        return {
            "level": "UNAVAILABLE", "volume_zscore": None,
            "range_expansion_ratio": None, "funding_rate": None,
            "open_interest_usd": None,
        }
    n = len(prior_volumes)
    mean_vol = (sum(prior_volumes) / n) if n else 0.0
    variance = (
        sum((value - mean_vol) ** 2 for value in prior_volumes) / n
    ) if n else 0.0
    std_vol = math.sqrt(variance) if variance > 0 else 0.0
    volume_zscore = (
        (last_volume - mean_vol) / std_vol
        if std_vol > 0 and math.isfinite(std_vol) else None
    )
    mean_range = (
        sum(prior_ranges) / len(prior_ranges) if prior_ranges else 0.0
    )
    range_expansion = (
        last_range / mean_range
        if mean_range > 0 and math.isfinite(mean_range) else None
    )
    z_ok = volume_zscore is not None
    r_ok = range_expansion is not None
    if z_ok and r_ok and volume_zscore >= 3.0 and range_expansion >= 2.0:
        level = "EXTREME"
    elif (z_ok and volume_zscore >= 2.0) or (r_ok and range_expansion >= 1.8):
        level = "ELEVATED"
    elif z_ok and volume_zscore >= 1.2:
        level = "WATCH"
    else:
        level = "NONE"
    point = getattr(derivatives_result, "latest_point", None)
    funding_rate = None
    open_interest_usd = None
    if point is not None:
        if getattr(point, "funding_trusted", False):
            funding_rate = _json_safe(getattr(point, "funding_rate", None))
        if getattr(point, "oi_trusted", False):
            open_interest_usd = _json_safe(
                getattr(point, "open_interest_usd", None),
            )
    return {
        "level": level,
        "volume_zscore": (
            round(volume_zscore, 4) if volume_zscore is not None else None
        ),
        "range_expansion_ratio": (
            round(range_expansion, 4) if range_expansion is not None else None
        ),
        "funding_rate": funding_rate,
        "open_interest_usd": open_interest_usd,
        "funding_state": "TRUSTED" if funding_rate is not None else "UNAVAILABLE",
        "oi_state": (
            "TRUSTED" if open_interest_usd is not None else "UNAVAILABLE"
        ),
    }


@login_required
@require_GET
def api_spa_desk_microstructure(request):
    now_utc = _now_utc()
    symbol = (request.GET.get("symbol") or "").strip()
    if not symbol:
        return _error_envelope_response(
            now_utc, 400, "Укажите symbol.", "MISSING_SYMBOL",
        )
    timeframe = request.GET.get("timeframe") or "1h"
    if timeframe not in SPA_MI_REGIME_TIMEFRAMES:
        return _error_envelope_response(
            now_utc, 400, "Неподдерживаемый timeframe.", "INVALID_TIMEFRAME",
        )
    try:
        lookback = int(request.GET.get("lookback") or 60)
    except (TypeError, ValueError):
        return _error_envelope_response(
            now_utc, 400, "Некорректный lookback.", "INVALID_LOOKBACK",
        )
    if lookback < 10 or lookback > 240:
        return _error_envelope_response(
            now_utc, 400, "lookback должно быть 10..240.", "INVALID_LOOKBACK",
        )
    pair = _resolve_request_pair(request, symbol)
    if pair is None:
        return _error_envelope_response(
            now_utc, 404, "Инструмент не найден.", "PAIR_NOT_FOUND",
        )
    settings_row = _settings_row()
    system_health = _system_health(now_utc, settings_row)
    candles = _safe(
        lambda: load_admitted_candles(
            pair, timeframe, lookback=lookback, evaluation_time=now_utc,
        ),
        None, "micro_candles",
    )
    bars = (
        list(getattr(candles, "bars", ()) or ())
        if candles is not None and bool(getattr(candles, "trusted", False))
        else []
    )
    if len(bars) < 10:
        data = _microstructure_unavailable(symbol, timeframe, lookback)
        return JsonResponse(
            _envelope(
                True,
                data,
                system_health=system_health,
                data_state="UNAVAILABLE",
                signal_state="UNAVAILABLE",
                evaluation_time=now_utc,
                reasons=("CANDLES_UNAVAILABLE",),
            )
        )
    derivatives = _safe(
        lambda: load_admitted_derivatives(
            pair, evaluation_time=now_utc,
        ),
        None, "micro_derivatives",
    )
    cvd_proxy = _cvd_proxy_from_bars(bars)
    pump_anomaly = _pump_anomaly_from_bars(bars, derivatives)
    data = {
        "symbol": symbol,
        "timeframe": timeframe,
        "lookback": lookback,
        "bars_count": len(bars),
        "cvd_proxy": cvd_proxy,
        "orderbook_l2": _orderbook_l2_unavailable(),
        "pump_anomaly": pump_anomaly,
        "read_only": True,
        "live_blocked": True,
        "contract_version": SPA_CONTRACT_VERSION,
    }
    signal_state = (
        "SIGNAL_PRESENT"
        if pump_anomaly["level"] in ("ELEVATED", "EXTREME")
        else "NO_SIGNAL"
    )
    return JsonResponse(
        _envelope(
            True,
            data,
            system_health=system_health,
            data_state="TRUSTED",
            signal_state=signal_state,
            evaluation_time=now_utc,
            reasons=system_health.get("reasons") or (),
        )
    )
