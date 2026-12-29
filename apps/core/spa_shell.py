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
from apps.core.opportunity_ranking import (
    build_ranking,
    classify_signal_data_state,
)
from apps.core.regime_router import load_regime_assessment
from apps.core.system_health import collect_system_health
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.models import Position, TradeProposal
from apps.strategies.models import LabJob, Portfolio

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
