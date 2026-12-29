"""Read-only SPA shell and JSON API for Stage 3 SPA-1.

Strictly SELECT-only read-only views. No writes, no settings/profile creation,
no collectors, no network, no execution actions and no secret exposure.
"""
from __future__ import annotations

from datetime import date, datetime, timezone as dt_timezone
from decimal import Decimal
import json
import logging
import math

from django.contrib.auth.decorators import login_required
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
from apps.market_data.models import CarrySnapshot
from apps.market_data.quality import load_admitted_candles
from apps.risk.models import RiskSettings
from apps.strategies.models import (
    ArbScan,
    LabJob,
    Portfolio,
    Strategy,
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


def _portfolio_mode_extras(request, account) -> dict:
    portfolios = _safe(
        lambda: list(Portfolio.objects.order_by("name")[:50]),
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


def _system_health(now_utc, settings_row) -> dict:
    try:
        return collect_system_health(
            evaluation_time=now_utc,
            settings_row=settings_row,
            settings_checked=True,
        ).to_dict()
    except Exception as exc:  # noqa: BLE001 - fail closed safely
        logger.warning("SPA shell system health unavailable: %s", exc)
        return {
            "state": "UNAVAILABLE",
            "ranking_is_current": False,
            "reasons": ["UNAVAILABLE"],
        }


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
        lambda: Portfolio.objects.count(), 0, "portfolios:count",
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


def _ranking_summary(now_utc) -> dict | None:
    data = _safe(
        lambda: build_ranking(now=now_utc), None, "opportunity_ranking",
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
    system_health,
):
    is_staff = bool(request.user.is_staff)
    common = _positions_and_portfolios(request, selected_account)
    pairs = _pairs_payload()
    account_summary = _account_summary(selected_account)
    ranking_summary = _ranking_summary(now_utc) if is_staff else None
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
        if mode == "market":
            payload["overview"] = _safe(
                lambda: market_intelligence_overview(now_utc),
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
        system_health,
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
        lambda: build_ranking(now=now_utc), None, "mi_opportunities",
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
