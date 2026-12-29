"""Market Intelligence dashboard v1 - read-only staff overview (GET only).

All data comes from existing models via SELECT queries and from the existing
read-only CrossSectionalMomentumEngine.get_live_ranking service. No writes,
no new models, no migrations; no scheduler/scanner/backtest/execution/advisor.

Missing data is rendered as UNAVAILABLE - never as a fake zero. The panel does
not build a cross-source ranking: each opportunity keeps its own source and
raw metrics; rows in the unified table are only ordered by timestamp.
"""
import logging
import re
from datetime import datetime, timedelta, timezone as dt_timezone

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Max, Q
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.accounts.models import SystemGlobalSettings
from apps.core.system_health import build_market_intelligence_health
from apps.decision.models import SignalVerdict
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.models import SignalIdea
from apps.market_data.derivatives_admission import load_admitted_derivatives
from apps.market_data.funding_admission import load_admitted_funding
from apps.market_data.liquidity_hunter.models import LiquidityHunterEvent
from apps.market_data.models import (
    Candle,
    CarrySnapshot,
    MoveEvent,
    MoveScan,
)
from apps.market_data.oi_admission import load_admitted_oi
from apps.strategies.cross_sectional import CrossSectionalMomentumEngine
from apps.strategies.models import ArbScan

logger = logging.getLogger(__name__)

# Thresholds of the panel (read-only presentation constants).
STALE_AFTER = timedelta(hours=24)
CANDLE_TIMEFRAMES = ("5m", "15m", "1h", "4h", "12h", "1d")
CS_TIMEFRAMES = ("15m", "1h", "4h", "12h", "1d")
EVENT_LIMIT = 25
SIGNAL_LIMIT = 15
OPPORTUNITY_LIMIT = 10
FUNDING_OVERVIEW_LOOKBACK = 300
OI_OVERVIEW_LOOKBACK = 300
DERIV_OVERVIEW_LOOKBACK = 20

KINDS = (("", "Все"), ("carry", "Carry"), ("arbitrage", "Arbitrage"),
         ("cross_sectional", "Cross-sectional"))
KINDS_LABELS = {"carry": "Carry", "arbitrage": "Arbitrage",
                "cross_sectional": "Cross-sectional"}
# Timeframe duration for Cross-sectional freshness (daily bars close at day boundary).
CS_TIMEFRAME_DELTA = {"15m": timedelta(minutes=15), "1h": timedelta(hours=1),
                      "4h": timedelta(hours=4), "12h": timedelta(hours=12),
                      "1d": timedelta(days=1)}
SORTS = (("time_desc", "Сначала новые"), ("time_asc", "Сначала старые"))
STAGE_LABELS = {"early": "Необычная активность", "impulse": "Импульс начался"}
DECISION_TONES = {"APPROVE": "ds-badge-long", "REJECT": "ds-badge-short",
                  "UNAVAILABLE": "ds-badge-warn"}

PRICE_RE = re.compile(r"цена bid ([+-]\d+(?:\.\d+)?)%")
OI_RE = re.compile(r"открытый интерес ([+-]\d+(?:\.\d+)?)%")

MISSING_SOURCES = (
    ("TradeFlow / LocalOrderBook / CVD",
     "in-memory поток данных (WebSocket), в БД не персистится"),
    ("Pre-pump / Order flow (ORDER_FLOW_V1)",
     "код есть, не подключён к сбору/UI; данных в БД нет"),
)


def _safe(fn, default=None, label=""):
    """Read-only probe: on error returns default and logs; never fakes a zero."""
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - dashboard must degrade, not crash
        logger.warning("Market Intelligence [%s] unavailable: %s", label, exc)
        return default


def _pct(part, total):
    if part is None or not total:
        return None
    return round(100.0 * part / total, 1)


def _freshness(ts, now, stale_after=None):
    """FRESH / STALE / UNAVAILABLE by age vs threshold (default STALE_AFTER)."""
    if ts is None:
        return {"ts": None, "age_hours": None, "status": "UNAVAILABLE",
                "badge": "ds-badge-warn"}
    try:
        age = now - ts
    except TypeError:
        return {"ts": None, "age_hours": None, "status": "UNAVAILABLE",
                "badge": "ds-badge-warn"}
    hours = round(max(0.0, age.total_seconds()) / 3600.0, 1)
    limit = STALE_AFTER if stale_after is None else stale_after
    if age > limit:
        return {"ts": ts, "age_hours": hours, "status": "STALE",
                "badge": "ds-badge-warn"}
    return {"ts": ts, "age_hours": hours, "status": "FRESH",
            "badge": "ds-badge-long"}


def _parse_move(evidence):
    """Direction/magnitude from the stored MoveEvent.evidence['reason'] text."""
    reason = ""
    if isinstance(evidence, dict):
        reason = str(evidence.get("reason") or "")
    pm = PRICE_RE.search(reason)
    om = OI_RE.search(reason)
    price_pct = pm.group(1) if pm else None
    oi_pct = om.group(1) if om else None
    direction = None
    if price_pct is not None:
        direction = "DOWN" if price_pct.startswith("-") else "UP"
    return {"direction": direction, "price_pct": price_pct,
            "oi_pct": oi_pct, "reason": reason}


# --------------------------------------------------------------------------
# 1. Market overview
# --------------------------------------------------------------------------

def _json_safe_funding(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [_json_safe_funding(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_safe_funding(item) for key, item in value.items()}
    return str(value)


def _funding_pair_diagnostics(admission):
    return _json_safe_funding({
        "pair_id": admission.pair_id,
        "trusted": admission.trusted,
        "derived_state": admission.derived_state,
        "reasons": list(admission.reasons),
        "reason_counts": dict(admission.reason_counts),
        "raw_rows": admission.raw_rows,
        "trusted_rows": admission.trusted_rows,
        "trusted_events": admission.trusted_events,
        "unique_events": admission.unique_events,
        "duplicates": admission.duplicates,
        "legacy_rows": admission.legacy_rows,
        "missing_observations": admission.missing_observations,
        "error_observations": admission.error_observations,
        "invalid_rows": admission.invalid_rows,
        "future_rows": admission.future_rows,
        "off_grid": admission.off_grid,
        "off_grid_rows": admission.off_grid_rows,
        "stale": admission.stale,
        "status_counts": dict(admission.status_counts),
        "expected_events": admission.expected_events,
        "missing_events": admission.missing_events,
        "coverage_pct": admission.coverage_pct,
        "gap_count": admission.gap_count,
        "gaps": list(admission.gaps),
        "intervals": list(admission.intervals),
        "interval_hours": admission.interval_hours,
        "max_age_hours": admission.max_age_hours,
        "funding_age_hours": admission.funding_age_hours,
        "last_event_timestamp": admission.last_event_timestamp,
        "lookback": admission.lookback,
    })


def _funding_overview(now):
    """Read-only FundingHistory overview via central admission (F4-3C)."""
    try:
        pairs = list(
            TradingPair.objects.select_related("exchange").order_by("id")
        )
    except Exception as exc:  # noqa: BLE001 - dashboard degrades explicitly
        logger.warning("Market Intelligence [funding:admission] unavailable: %s", exc)
        return {
            "funding_pairs": None,
            "funding_trusted_pairs": 0,
            "funding_last": None,
            "funding_applicable_pairs": None,
            "funding_not_applicable_pairs": None,
            "funding_state_counts": {"UNAVAILABLE": 1},
            "funding_reason_counts": {"READ_UNAVAILABLE": 1},
            "funding_diagnostics": {
                "derived_state": "UNAVAILABLE",
                "trusted": False,
                "reasons": ["READ_UNAVAILABLE"],
                "states": {"UNAVAILABLE": 1},
                "pair_states": [],
                "lookback": FUNDING_OVERVIEW_LOOKBACK,
                "evaluation_time": _json_safe_funding(now),
            },
        }

    state_counts = {}
    reason_counts = {}
    trusted_pairs = 0
    applicable_pairs = 0
    not_applicable_pairs = 0
    last_trusted = None
    pair_states = []
    for pair in pairs:
        symbol = str(getattr(pair, "symbol", "") or "")
        applicable = ":" in symbol
        if applicable:
            applicable_pairs += 1
        else:
            not_applicable_pairs += 1
        try:
            admission = load_admitted_funding(
                pair,
                lookback=FUNDING_OVERVIEW_LOOKBACK,
                evaluation_time=now,
            )
        except Exception as exc:  # noqa: BLE001 - preserve explicit UNAVAILABLE
            logger.warning(
                "Market Intelligence funding admission failed for %s: %s",
                symbol, exc,
            )
            state = "UNAVAILABLE"
            reasons = ("READ_UNAVAILABLE",)
            trusted = False
            last_event = None
            diagnostics = {
                "pair_id": getattr(pair, "pk", None),
                "derived_state": "UNAVAILABLE",
                "trusted": False,
                "reasons": ["READ_UNAVAILABLE"],
                "reason_counts": {"READ_UNAVAILABLE": 1},
                "lookback": FUNDING_OVERVIEW_LOOKBACK,
            }
        else:
            state = admission.derived_state
            reasons = tuple(admission.reasons)
            trusted = bool(admission.trusted)
            last_event = admission.last_event_timestamp if trusted else None
            diagnostics = _funding_pair_diagnostics(admission)
        state_counts[state] = state_counts.get(state, 0) + 1
        for reason in reasons:
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
        if trusted:
            trusted_pairs += 1
            if last_event is not None and (
                last_trusted is None or last_event > last_trusted
            ):
                last_trusted = last_event
        pair_states.append({
            "pair_id": getattr(pair, "pk", None),
            "symbol": symbol,
            "applicable": applicable,
            "derived_state": state,
            "trusted": trusted,
            "reasons": list(reasons),
            "last_event_timestamp": last_event,
            "diagnostics": diagnostics,
        })

    return {
        "funding_pairs": trusted_pairs if trusted_pairs > 0 else None,
        "funding_trusted_pairs": trusted_pairs,
        "funding_last": last_trusted,
        "funding_applicable_pairs": applicable_pairs,
        "funding_not_applicable_pairs": not_applicable_pairs,
        "funding_state_counts": state_counts,
        "funding_reason_counts": reason_counts,
        "funding_diagnostics": {
            "trusted_pairs": trusted_pairs,
            "applicable_pairs": applicable_pairs,
            "not_applicable_pairs": not_applicable_pairs,
            "states": dict(state_counts),
            "reasons": dict(reason_counts),
            "pair_states": pair_states,
            "lookback": FUNDING_OVERVIEW_LOOKBACK,
            "evaluation_time": _json_safe_funding(now),
        },
    }


def _funding_states_text(ov):
    counts = ov.get("funding_state_counts") or {}
    if not counts:
        return ""
    return ", ".join("%s=%s" % (key, counts[key]) for key in sorted(counts))


def _funding_coverage_pct(ov):
    trusted = ov.get("funding_trusted_pairs")
    applicable = ov.get("funding_applicable_pairs")
    if not trusted or not applicable:
        return None
    return _pct(trusted, applicable)


def _oi_pair_diagnostics(admission):
    return _json_safe_funding({
        "pair_id": admission.pair_id,
        "trusted": admission.trusted,
        "derived_state": admission.derived_state,
        "reasons": list(admission.reasons),
        "reason_counts": dict(admission.reason_counts),
        "raw_rows": admission.raw_rows,
        "trusted_rows": admission.trusted_rows,
        "trusted_events": admission.trusted_events,
        "unique_events": admission.unique_events,
        "duplicates": admission.duplicates,
        "legacy_rows": admission.legacy_rows,
        "missing_observations": admission.missing_observations,
        "error_observations": admission.error_observations,
        "invalid_rows": admission.invalid_rows,
        "future_events": admission.future_events,
        "future_collections": admission.future_collections,
        "off_grid": admission.off_grid,
        "off_grid_rows": admission.off_grid_rows,
        "stale": admission.stale,
        "status_counts": dict(admission.status_counts),
        "expected_events": admission.expected_events,
        "missing_events": admission.missing_events,
        "coverage_pct": admission.coverage_pct,
        "gap_count": admission.gap_count,
        "gaps": list(admission.gaps),
        "grid_policy_supplied": admission.grid_policy_supplied,
        "grid_step_hours": admission.grid_step_hours,
        "max_age_hours": admission.max_age_hours,
        "oi_age_hours": admission.oi_age_hours,
        "last_event_timestamp": admission.last_event_timestamp,
        "lookback": admission.lookback,
        "manual_research_only": admission.manual_research_only,
        "continuous_oi_claimed": admission.continuous_oi_claimed,
    })


def _oi_overview(now):
    """Read-only manual research OI overview via central admission (F5-3B)."""
    try:
        pairs = list(
            TradingPair.objects.select_related("exchange").order_by("id")
        )
    except Exception as exc:  # noqa: BLE001 - dashboard degrades explicitly
        logger.warning("Market Intelligence [oi:admission] unavailable: %s", exc)
        return {
            "oi_pairs": None,
            "oi_trusted_pairs": 0,
            "oi_last": None,
            "oi_applicable_pairs": None,
            "oi_not_applicable_pairs": None,
            "oi_state_counts": {"UNAVAILABLE": 1},
            "oi_reason_counts": {"READ_UNAVAILABLE": 1},
            "oi_diagnostics": {
                "derived_state": "UNAVAILABLE",
                "trusted": False,
                "reasons": ["READ_UNAVAILABLE"],
                "states": {"UNAVAILABLE": 1},
                "pair_states": [],
                "lookback": OI_OVERVIEW_LOOKBACK,
                "evaluation_time": _json_safe_funding(now),
                "manual_research_only": True,
                "continuous_oi_claimed": False,
            },
        }

    state_counts = {}
    reason_counts = {}
    trusted_pairs = 0
    applicable_pairs = 0
    not_applicable_pairs = 0
    last_trusted = None
    pair_states = []
    for pair in pairs:
        symbol = str(getattr(pair, "symbol", "") or "")
        applicable = ":" in symbol
        if applicable:
            applicable_pairs += 1
        else:
            not_applicable_pairs += 1
        try:
            admission = load_admitted_oi(
                pair,
                evaluation_time=now,
                lookback=OI_OVERVIEW_LOOKBACK,
            )
        except Exception as exc:  # noqa: BLE001 - preserve explicit UNAVAILABLE
            logger.warning(
                "Market Intelligence OI admission failed for %s: %s",
                symbol, exc,
            )
            state = "UNAVAILABLE"
            reasons = ("READ_UNAVAILABLE",)
            trusted = False
            last_event = None
            diagnostics = {
                "pair_id": getattr(pair, "pk", None),
                "derived_state": "UNAVAILABLE",
                "trusted": False,
                "reasons": ["READ_UNAVAILABLE"],
                "reason_counts": {"READ_UNAVAILABLE": 1},
                "lookback": OI_OVERVIEW_LOOKBACK,
                "manual_research_only": True,
                "continuous_oi_claimed": False,
            }
        else:
            state = admission.derived_state
            reasons = tuple(admission.reasons)
            trusted = bool(admission.trusted)
            last_event = admission.last_event_timestamp if trusted else None
            diagnostics = _oi_pair_diagnostics(admission)
        state_counts[state] = state_counts.get(state, 0) + 1
        for reason in reasons:
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
        if trusted:
            trusted_pairs += 1
            if last_event is not None and (
                last_trusted is None or last_event > last_trusted
            ):
                last_trusted = last_event
        pair_states.append({
            "pair_id": getattr(pair, "pk", None),
            "symbol": symbol,
            "applicable": applicable,
            "derived_state": state,
            "trusted": trusted,
            "reasons": list(reasons),
            "last_event_timestamp": last_event,
            "manual_research_only": True,
            "continuous_oi_claimed": False,
            "diagnostics": diagnostics,
        })

    return {
        "oi_pairs": trusted_pairs if trusted_pairs > 0 else None,
        "oi_trusted_pairs": trusted_pairs,
        "oi_last": last_trusted,
        "oi_applicable_pairs": applicable_pairs,
        "oi_not_applicable_pairs": not_applicable_pairs,
        "oi_state_counts": state_counts,
        "oi_reason_counts": reason_counts,
        "oi_diagnostics": {
            "trusted_pairs": trusted_pairs,
            "applicable_pairs": applicable_pairs,
            "not_applicable_pairs": not_applicable_pairs,
            "states": dict(state_counts),
            "reasons": dict(reason_counts),
            "pair_states": pair_states,
            "lookback": OI_OVERVIEW_LOOKBACK,
            "evaluation_time": _json_safe_funding(now),
            "manual_research_only": True,
            "continuous_oi_claimed": False,
        },
    }


def _oi_states_text(ov):
    counts = ov.get("oi_state_counts") or {}
    if not counts:
        return ""
    return ", ".join("%s=%s" % (key, counts[key]) for key in sorted(counts))


def _oi_coverage_pct(ov):
    trusted = ov.get("oi_trusted_pairs")
    applicable = ov.get("oi_applicable_pairs")
    if not trusted or not applicable:
        return None
    return _pct(trusted, applicable)


def _derivatives_pair_diagnostics(admission):
    return _json_safe_funding({
        "pair_id": admission.pair_id,
        "is_spot_pair": admission.is_spot_pair,
        "trusted": admission.trusted,
        "partial": admission.partial,
        "derived_state": admission.derived_state,
        "reasons": list(admission.reasons),
        "reason_counts": dict(admission.reason_counts),
        "funding_trusted": admission.funding_trusted,
        "oi_trusted": admission.oi_trusted,
        "mark_trusted": admission.mark_trusted,
        "spot_trusted": admission.spot_trusted,
        "funding_status": admission.funding_status,
        "oi_status": admission.oi_status,
        "mark_status": admission.mark_status,
        "spot_status": admission.spot_status,
        "raw_rows": admission.raw_rows,
        "trusted_rows": admission.trusted_rows,
        "partial_rows": admission.partial_rows,
        "unique_events": admission.unique_events,
        "duplicates": admission.duplicates,
        "legacy_rows": admission.legacy_rows,
        "missing_observations": admission.missing_observations,
        "error_observations": admission.error_observations,
        "invalid_rows": admission.invalid_rows,
        "future_events": admission.future_events,
        "future_collections": admission.future_collections,
        "status_counts": dict(admission.status_counts),
        "stale": admission.stale,
        "snapshot_age_minutes": admission.snapshot_age_minutes,
        "max_age_minutes": admission.max_age_minutes,
        "last_event_timestamp": admission.last_event_timestamp,
        "lookback": admission.lookback,
        "current_snapshot_only": admission.current_snapshot_only,
        "settled_funding_claimed": admission.settled_funding_claimed,
        "continuous_oi_history_claimed": admission.continuous_oi_history_claimed,
    })


def _derivatives_overview(now):
    """Read-only DerivativesMetric snapshot overview via central admission (F6-3B)."""
    try:
        pairs = list(
            TradingPair.objects.select_related("exchange").order_by("id")
        )
    except Exception as exc:  # noqa: BLE001 - dashboard degrades explicitly
        logger.warning(
            "Market Intelligence [derivatives:admission] unavailable: %s", exc,
        )
        return {
            "deriv_pairs": None,
            "deriv_trusted_pairs": 0,
            "deriv_partial_pairs": 0,
            "deriv_full_trusted_pairs": 0,
            "deriv_last": None,
            "deriv_total_pairs": None,
            "deriv_spot_pairs": None,
            "deriv_perp_pairs": None,
            "deriv_field_trusted_counts": {},
            "deriv_state_counts": {"UNAVAILABLE": 1},
            "deriv_reason_counts": {"READ_UNAVAILABLE": 1},
            "derivatives_diagnostics": {
                "derived_state": "UNAVAILABLE",
                "trusted": False,
                "reasons": ["READ_UNAVAILABLE"],
                "states": {"UNAVAILABLE": 1},
                "pair_states": [],
                "lookback": DERIV_OVERVIEW_LOOKBACK,
                "evaluation_time": _json_safe_funding(now),
                "current_snapshot_only": True,
                "settled_funding_claimed": False,
                "continuous_oi_history_claimed": False,
            },
        }

    state_counts = {}
    reason_counts = {}
    field_trusted_counts = {"funding": 0, "oi": 0, "mark": 0, "spot": 0}
    total_pairs = 0
    spot_pairs = 0
    perp_pairs = 0
    trusted_pairs = 0
    partial_pairs = 0
    full_trusted_pairs = 0
    last_trusted = None
    pair_states = []
    for pair in pairs:
        total_pairs += 1
        symbol = str(getattr(pair, "symbol", "") or "")
        is_spot_pair = ":" not in symbol
        if is_spot_pair:
            spot_pairs += 1
        else:
            perp_pairs += 1
        try:
            admission = load_admitted_derivatives(
                pair,
                evaluation_time=now,
                lookback=DERIV_OVERVIEW_LOOKBACK,
            )
        except Exception as exc:  # noqa: BLE001 - preserve explicit UNAVAILABLE
            logger.warning(
                "Market Intelligence derivatives admission failed for %s: %s",
                symbol, exc,
            )
            state = "UNAVAILABLE"
            reasons = ("READ_UNAVAILABLE",)
            trusted = False
            partial = False
            last_event = None
            diagnostics = _json_safe_funding({
                "pair_id": getattr(pair, "pk", None),
                "is_spot_pair": is_spot_pair,
                "trusted": False,
                "partial": False,
                "derived_state": "UNAVAILABLE",
                "reasons": ["READ_UNAVAILABLE"],
                "reason_counts": {"READ_UNAVAILABLE": 1},
                "funding_trusted": False,
                "oi_trusted": False,
                "mark_trusted": False,
                "spot_trusted": False,
                "funding_status": None,
                "oi_status": None,
                "mark_status": None,
                "spot_status": None,
                "raw_rows": 0,
                "trusted_rows": 0,
                "partial_rows": 0,
                "unique_events": 0,
                "duplicates": 0,
                "legacy_rows": 0,
                "missing_observations": 0,
                "error_observations": 0,
                "invalid_rows": 0,
                "future_events": 0,
                "future_collections": 0,
                "status_counts": {},
                "stale": False,
                "snapshot_age_minutes": None,
                "max_age_minutes": None,
                "last_event_timestamp": None,
                "lookback": DERIV_OVERVIEW_LOOKBACK,
                "current_snapshot_only": True,
                "settled_funding_claimed": False,
                "continuous_oi_history_claimed": False,
            })
        else:
            state = admission.derived_state
            reasons = tuple(admission.reasons)
            trusted = bool(admission.trusted)
            partial = bool(admission.partial)
            last_event = admission.last_event_timestamp if trusted else None
            diagnostics = _derivatives_pair_diagnostics(admission)
        state_counts[state] = state_counts.get(state, 0) + 1
        for reason in reasons:
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
        if trusted:
            trusted_pairs += 1
            if partial:
                partial_pairs += 1
            else:
                full_trusted_pairs += 1
            for field_name in field_trusted_counts:
                if getattr(admission, f"{field_name}_trusted", False):
                    field_trusted_counts[field_name] += 1
            if last_event is not None and (
                last_trusted is None or last_event > last_trusted
            ):
                last_trusted = last_event
        pair_states.append(_json_safe_funding({
            "pair_id": getattr(pair, "pk", None),
            "symbol": symbol,
            "is_spot_pair": is_spot_pair,
            "derived_state": state,
            "trusted": trusted,
            "partial": partial,
            "reasons": list(reasons),
            "last_event_timestamp": last_event,
            "current_snapshot_only": True,
            "settled_funding_claimed": False,
            "continuous_oi_history_claimed": False,
            "diagnostics": diagnostics,
        }))

    return {
        "deriv_pairs": trusted_pairs if trusted_pairs > 0 else None,
        "deriv_trusted_pairs": trusted_pairs,
        "deriv_partial_pairs": partial_pairs,
        "deriv_full_trusted_pairs": full_trusted_pairs,
        "deriv_last": last_trusted,
        "deriv_total_pairs": total_pairs,
        "deriv_spot_pairs": spot_pairs,
        "deriv_perp_pairs": perp_pairs,
        "deriv_field_trusted_counts": field_trusted_counts,
        "deriv_state_counts": state_counts,
        "deriv_reason_counts": reason_counts,
        "derivatives_diagnostics": {
            "trusted_pairs": trusted_pairs,
            "partial_pairs": partial_pairs,
            "full_trusted_pairs": full_trusted_pairs,
            "total_pairs": total_pairs,
            "spot_pairs": spot_pairs,
            "perp_pairs": perp_pairs,
            "field_trusted_counts": dict(field_trusted_counts),
            "states": dict(state_counts),
            "reasons": dict(reason_counts),
            "pair_states": pair_states,
            "lookback": DERIV_OVERVIEW_LOOKBACK,
            "evaluation_time": _json_safe_funding(now),
            "current_snapshot_only": True,
            "settled_funding_claimed": False,
            "continuous_oi_history_claimed": False,
        },
    }


def _derivatives_states_text(ov):
    counts = ov.get("deriv_state_counts") or {}
    if not counts:
        return ""
    return ", ".join("%s=%s" % (key, counts[key]) for key in sorted(counts))


def _derivatives_coverage_pct(ov):
    trusted = ov.get("deriv_trusted_pairs")
    total = ov.get("deriv_total_pairs")
    if not trusted or not total:
        return None
    return _pct(trusted, total)


def _overview(now=None):
    if now is None:
        now = timezone.now()
    elif isinstance(now, datetime) and now.tzinfo is not None:
        now = now.astimezone(dt_timezone.utc)
    out = {}
    agg = _safe(lambda: TradingPair.objects.aggregate(
        total=Count("id"),
        active=Count("id", filter=Q(is_active=True)),
        perp=Count("id", filter=Q(symbol__contains=":")),
    ), None, "pairs")
    out["pairs_total"] = agg["total"] if agg is not None else None
    out["pairs_active"] = agg["active"] if agg is not None else None
    out["pairs_perp"] = agg["perp"] if agg is not None else None

    exch = _safe(lambda: list(
        TradingPair.objects.values("exchange__exchange_id")
        .annotate(n=Count("id")).order_by("exchange__exchange_id")),
        None, "exchanges")
    out["exchanges"] = (
        [{"exchange_id": (r["exchange__exchange_id"] or "—"), "pairs": r["n"]}
         for r in exch] if exch is not None else None)

    tfs = []
    tf_errors = False
    for tf in CANDLE_TIMEFRAMES:
        ok = _safe(lambda tf=tf: Candle.objects.filter(timeframe=tf).exists(),
                   None, "timeframe:" + tf)
        if ok is None:
            tf_errors = True
        elif ok:
            tfs.append(tf)
    out["timeframes"] = None if tf_errors else tfs

    c = _safe(lambda: Candle.objects.count(), None, "candles:count")
    out["candle_count"] = c
    out["candle_last"] = _safe(
        lambda: Candle.objects.aggregate(m=Max("timestamp"))["m"],
        None, "candles:last")

    out.update(_funding_overview(now))
    out.update(_oi_overview(now))
    out.update(_derivatives_overview(now))
    return out


def _overview_cards(ov, now):
    cards = []

    def add(label, value, meta=""):
        ok = value is not None and str(value) != ""
        cards.append({"label": label,
                      "value": str(value) if ok else None,
                      "available": ok, "meta": meta})

    add("Активные инструменты", ov.get("pairs_active"),
        "всего пар: %s · perpetual: %s" % (
            ov["pairs_total"] if ov.get("pairs_total") is not None else "UNAVAILABLE",
            ov["pairs_perp"] if ov.get("pairs_perp") is not None else "UNAVAILABLE"))
    exch = ov.get("exchanges")
    add("Биржи (по TradingPair)", ", ".join(
        "%s: %d" % (e["exchange_id"], e["pairs"]) for e in exch) if exch else None,
        "exchange_id — число пар")
    add("Доступные таймфреймы OHLCV",
        ", ".join(ov["timeframes"]) if ov.get("timeframes") is not None else None,
        "проверка наличия записей в Candle")
    c_fr = _freshness(ov.get("candle_last"), now)
    add("Candle OHLCV", ov.get("candle_count"),
        "последняя метка: %s (%s)" % (
            ov["candle_last"] if ov.get("candle_last") is not None else "UNAVAILABLE",
            c_fr["status"]))

    funding_last = ov.get("funding_last")
    funding_fr = _freshness(funding_last, now)
    funding_cov = _funding_coverage_pct(ov)
    funding_meta = (
        "покрытие: %s%% · последняя метка: %s (%s)" % (
            funding_cov if funding_cov is not None else "UNAVAILABLE",
            funding_last if funding_last is not None else "UNAVAILABLE",
            funding_fr["status"],
        )
    )
    states_text = _funding_states_text(ov)
    if states_text:
        funding_meta += " · состояния: " + states_text
    if ov.get("funding_not_applicable_pairs"):
        funding_meta += " · NOT_APPLICABLE (spot): %s" % ov.get("funding_not_applicable_pairs")
    add("FundingHistory (пары)", ov.get("funding_pairs"), funding_meta)

    oi_last = ov.get("oi_last")
    oi_fr = _freshness(oi_last, now)
    oi_cov = _oi_coverage_pct(ov)
    oi_meta = (
        "покрытие: %s%% · последняя метка: %s (%s) · manual_research_only=True · "
        "continuous_oi_claimed=False" % (
            oi_cov if oi_cov is not None else "UNAVAILABLE",
            oi_last if oi_last is not None else "UNAVAILABLE",
            oi_fr["status"],
        )
    )
    oi_states_text = _oi_states_text(ov)
    if oi_states_text:
        oi_meta += " · состояния: " + oi_states_text
    if ov.get("oi_not_applicable_pairs"):
        oi_meta += " · NOT_APPLICABLE (spot): %s" % ov.get("oi_not_applicable_pairs")
    add("OpenInterestHistory (пары)", ov.get("oi_pairs"), oi_meta)

    deriv_last = ov.get("deriv_last")
    deriv_fr = _freshness(deriv_last, now)
    deriv_cov = _derivatives_coverage_pct(ov)
    deriv_meta = (
        "покрытие: %s%% · последняя метка: %s (%s) · current_snapshot_only=True · "
        "settled_funding_claimed=False · continuous_oi_history_claimed=False" % (
            deriv_cov if deriv_cov is not None else "UNAVAILABLE",
            deriv_last if deriv_last is not None else "UNAVAILABLE",
            deriv_fr["status"],
        )
    )
    deriv_states_text = _derivatives_states_text(ov)
    if deriv_states_text:
        deriv_meta += " · состояния: " + deriv_states_text
    if ov.get("deriv_partial_pairs"):
        deriv_meta += " · partial: %s" % ov.get("deriv_partial_pairs")
    if ov.get("deriv_spot_pairs"):
        deriv_meta += " · spot: %s" % ov.get("deriv_spot_pairs")
    add("DerivativesMetric (пары)", ov.get("deriv_pairs"), deriv_meta)
    return cards


# --------------------------------------------------------------------------
# 2. Market movers
# --------------------------------------------------------------------------

def _movers(filters, owned_ids, now):
    try:
        qs = MoveEvent.objects.select_related("account").order_by("-alerted_at", "-pk")
        if filters["exchange"]:
            qs = qs.filter(account__exchange_id=filters["exchange"])
        if filters["symbol"]:
            qs = qs.filter(symbol__icontains=filters["symbol"])
        events = list(qs[:EVENT_LIMIT])
    except Exception as exc:  # noqa: BLE001
        logger.warning("Market Intelligence [movers] unavailable: %s", exc)
        return None
    rows = []
    for ev in events:
        acc = ev.account
        parsed = _parse_move(ev.evidence)
        fresh = _freshness(ev.alerted_at, now)
        owned = acc is not None and acc.pk in owned_ids
        details = ("/signals/?account_id=%d&fragment=moves#move-%d" % (acc.pk, ev.pk)
                   if owned else "/signals/")
        rows.append({
            "id": ev.pk, "symbol": ev.symbol,
            "exchange": acc.exchange_id if acc is not None else None,
            "stage": STAGE_LABELS.get(ev.stage, ev.stage),
            "alerted_at": ev.alerted_at,
            "fresh": fresh,
            "direction": parsed["direction"],
            "price_pct": parsed["price_pct"],
            "oi_pct": parsed["oi_pct"],
            "reason": parsed["reason"],
            "finished": ev.finished,
            "details_url": details,
        })
    return rows


# --------------------------------------------------------------------------
# 3. Signal intelligence
# --------------------------------------------------------------------------

def _signals(filters, owned_ids):
    out = {"error": False, "ideas": [], "verdicts": [],
           "verdict_by_decision": {}, "verdict_total": None, "idea_total": None}
    try:
        by = {r["decision"]: r["n"] for r in
              SignalVerdict.objects.values("decision").annotate(n=Count("id"))}
        out["verdict_by_decision"] = by
        out["verdict_total"] = sum(by.values())
        out["idea_total"] = SignalIdea.objects.count()

        idea_qs = (SignalIdea.objects.select_related("pair", "account")
                   .order_by("-created_at", "-id"))
        v_qs = (SignalVerdict.objects.select_related("account")
                .order_by("-created_at", "-id"))
        if filters["exchange"]:
            idea_qs = idea_qs.filter(account__exchange_id=filters["exchange"])
            v_qs = v_qs.filter(account__exchange_id=filters["exchange"])
        if filters["symbol"]:
            idea_qs = idea_qs.filter(pair__symbol__icontains=filters["symbol"])
            v_qs = v_qs.filter(pair_symbol__icontains=filters["symbol"])
        if filters["timeframe"]:
            idea_qs = idea_qs.filter(timeframe=filters["timeframe"])
            v_qs = v_qs.filter(timeframe=filters["timeframe"])

        ideas = []
        for idea in idea_qs[:SIGNAL_LIMIT]:
            acc = idea.account
            owned = acc is not None and acc.pk in owned_ids
            details = (("/signals/?account_id=%d#idea-%d" % (acc.pk, idea.pk))
                       if owned else "/signals/")
            ideas.append({
                "id": idea.pk,
                "symbol": idea.pair.symbol if idea.pair is not None else None,
                "exchange": acc.exchange_id if acc is not None else None,
                "strategy": idea.strategy, "timeframe": idea.timeframe,
                "side": idea.side, "source": idea.source,
                "created_at": idea.created_at,
                "signal_at": idea.signal_at,
                "expires_at": idea.expires_at,
                "original_group": idea.original_group,
                "reason": idea.reason,
                "details_url": details,
            })
        verdicts = []
        for v in v_qs[:SIGNAL_LIMIT]:
            acc = v.account
            owned = acc is not None and acc.pk in owned_ids
            details = ("/signals/?account_id=%d" % acc.pk) if owned else "/signals/"
            verdicts.append({
                "id": v.pk, "proposal_id": v.proposal_id,
                "symbol": v.pair_symbol or None,
                "exchange": acc.exchange_id if acc is not None else None,
                "strategy": v.strategy, "timeframe": v.timeframe, "side": v.side,
                "decision": v.decision,
                "decision_class": DECISION_TONES.get(v.decision, "ds-badge-muted"),
                "confidence": v.confidence,
                "risk_level": v.risk_level,
                "reasoning": (v.reasoning or "")[:400],
                "error": (v.error or "")[:200],
                "created_at": v.created_at,
                "details_url": details,
            })
        out["ideas"] = ideas
        out["verdicts"] = verdicts
    except Exception as exc:  # noqa: BLE001
        logger.warning("Market Intelligence [signals] unavailable: %s", exc)
        out["error"] = True
    return out


# --------------------------------------------------------------------------
# 4. Market opportunities (unified read-only rows, no cross-source scoring)
# --------------------------------------------------------------------------

def _opp_row(kind, symbol, exchange, source, direction, ts, fresh, reason,
             details_url, extra="", actionable=None):
    """Unified opportunity row.

    `actionable` comes only from the real source field: CarrySnapshot.is_actionable,
    ArbScan payload `actionable`; Cross-sectional passes None -> UNAVAILABLE
    (no invented flag). Direction alone never implies actionable.
    """
    if actionable is None:
        act_text, act_cls = "UNAVAILABLE", "ds-badge-warn"
    elif actionable:
        act_text, act_cls = "YES", "ds-badge-long"
    else:
        act_text, act_cls = "NO", "ds-badge-muted"
    return {
        "kind": kind, "kind_label": KINDS_LABELS.get(kind, kind),
        "symbol": symbol, "exchange": exchange, "source": source,
        "direction": direction, "ts": ts,
        "quality": fresh["status"], "quality_badge": fresh["badge"],
        "age_hours": fresh["age_hours"],
        "actionable": actionable, "actionable_text": act_text,
        "actionable_class": act_cls,
        "reason": reason or "", "extra": extra, "details_url": details_url,
    }


def _counts(found, filtered_out, stale, current, actionable,
            shown=None, stale_shown=None):
    return {
        "found": found,
        "filtered_out": filtered_out,
        "stale": stale,
        "current": current,
        "shown": current if shown is None else shown,
        "stale_shown": stale if stale_shown is None else stale_shown,
        "actionable": actionable,
        "actionable_text": ("UNAVAILABLE" if actionable is None
                            else str(actionable)),
    }


def _split_rows(rows, fresh, is_stale=None):
    """Current rows only when FRESH; STALE rows go to the historical section."""
    stale = fresh["status"] == "STALE" if is_stale is None else is_stale
    if stale:
        return [], rows
    return rows, []


def _carry_block(filters, now):
    res = {"available": False, "status": "UNAVAILABLE", "current_rows": [],
           "historical_rows": [], "latest": None, "note": "",
           "counts": None, "skipped_by_filter": False}
    try:
        latest = CarrySnapshot.objects.aggregate(m=Max("timestamp"))["m"]
        if latest is None:
            res["note"] = "CarrySnapshot пуст"
            return res
        all_rows = list(
            CarrySnapshot.objects.filter(timestamp=latest)
            .select_related("pair", "pair__exchange")
            .order_by("-is_actionable", "-net_apr_pct"))
        fresh = _freshness(latest, now)
        sym_filter = (filters["symbol"] or "").lower()
        exch_filter = filters["exchange"]

        matched = []
        for c in all_rows:
            pair = c.pair
            exch = (pair.exchange.exchange_id
                    if pair is not None and pair.exchange is not None else None)
            if exch_filter and exch != exch_filter:
                continue
            if sym_filter and sym_filter not in str(
                    pair.symbol if pair is not None else "").lower():
                continue
            matched.append(c)

        rows = []
        for c in matched:
            pair = c.pair
            exch = (pair.exchange.exchange_id
                    if pair is not None and pair.exchange is not None else None)
            rows.append(_opp_row(
                "carry", pair.symbol if pair is not None else None, exch,
                "CarrySnapshot", "SHORT PERP / LONG SPOT", c.timestamp, fresh,
                c.note or "", "/carry/",
                "%s · net APR %s%% · gross %s%%" % (
                    "actionable" if c.is_actionable else "not actionable",
                    c.net_apr_pct, c.gross_apr_pct),
                actionable=bool(c.is_actionable)))

        current_rows, hist_rows = _split_rows(rows, fresh)
        actionable_current = sum(1 for c in matched
                                 if fresh["status"] != "STALE" and c.is_actionable)
        res.update({
            "available": True, "status": fresh["status"], "latest": latest,
            "current_rows": current_rows[:OPPORTUNITY_LIMIT],
            "historical_rows": hist_rows[:OPPORTUNITY_LIMIT],
            "counts": _counts(
                found=len(all_rows),
                filtered_out=len(all_rows) - len(matched),
                stale=len(hist_rows), current=len(current_rows),
                actionable=actionable_current,
                shown=min(len(current_rows), OPPORTUNITY_LIMIT),
                stale_shown=min(len(hist_rows), OPPORTUNITY_LIMIT)),
        })
    except Exception as exc:  # noqa: BLE001
        logger.warning("Market Intelligence [carry] unavailable: %s", exc)
    return res


def _arbitrage_block(filters, now):
    res = {"available": False, "status": "UNAVAILABLE", "current_rows": [],
           "historical_rows": [], "scan_at": None, "quotes_count": None,
           "errors": [], "note": "", "counts": None,
           "skipped_by_filter": False}
    try:
        scan = ArbScan.objects.order_by("-created_at").first()
        if scan is None:
            res["note"] = "ArbScan пуст"
            return res
        fresh = _freshness(scan.created_at, now)
        payload = scan.payload_json if isinstance(scan.payload_json, dict) else {}
        sym_filter = (filters["symbol"] or "").lower()
        exch_filter = filters["exchange"]

        entries = []  # (sort_val, kept, row, actionable_bool_or_None)
        for op in payload.get("price_opportunities") or []:
            buy = str(op.get("buy_exchange") or "?")
            sell = str(op.get("sell_exchange") or "?")
            kept = ((not exch_filter or exch_filter in (buy, sell))
                    and (not sym_filter or sym_filter in str(op.get("symbol") or "").lower()))
            act = op.get("actionable")
            act = act if isinstance(act, bool) else None
            row = _opp_row(
                "arbitrage", op.get("symbol"), "%s → %s" % (buy, sell),
                "ArbScan (price)", "BUY %s → SELL %s" % (buy, sell),
                scan.created_at, fresh,
                "net spread %s%% · gross %s%% · est profit $%s · actionable=%s" % (
                    op.get("net_spread_pct"), op.get("gross_spread_pct"),
                    op.get("est_profit_usd"), op.get("actionable")),
                "/arbitrage/", actionable=act)
            entries.append((float(op.get("est_profit_usd") or 0), kept, row, act))
        for op in payload.get("funding_opportunities") or []:
            lng = str(op.get("long_exchange") or "?")
            sht = str(op.get("short_exchange") or "?")
            kept = ((not exch_filter or exch_filter in (lng, sht))
                    and (not sym_filter or sym_filter in str(op.get("symbol") or "").lower()))
            act = op.get("actionable")
            act = act if isinstance(act, bool) else None
            row = _opp_row(
                "arbitrage", op.get("symbol"), "%s → %s" % (lng, sht),
                "ArbScan (funding)", "LONG %s / SHORT %s" % (lng, sht),
                scan.created_at, fresh,
                "funding diff %s%% · gross APR %s%% · net APR %s%% · "
                "est profit $%s · actionable=%s" % (
                    op.get("funding_diff_pct"), op.get("gross_apr_pct"),
                    op.get("net_apr_pct"), op.get("est_profit_usd"),
                    op.get("actionable")),
                "/arbitrage/", actionable=act)
            entries.append((float(op.get("est_profit_usd") or 0), kept, row, act))

        kept_entries = [e for e in entries if e[1]]
        kept_entries.sort(key=lambda e: e[0], reverse=True)
        kept_rows = [e[2] for e in kept_entries]
        current_rows, hist_rows = _split_rows(kept_rows, fresh)
        actionable_current = sum(1 for e in kept_entries
                                 if fresh["status"] != "STALE" and e[3] is True)
        err_map = payload.get("exchange_errors") or scan.exchange_errors or {}
        res.update({
            "available": True, "status": fresh["status"],
            "scan_at": scan.created_at, "quotes_count": scan.quotes_count,
            "errors": sorted(str(k) for k in err_map) if isinstance(err_map, dict) else [],
            "current_rows": current_rows[:OPPORTUNITY_LIMIT],
            "historical_rows": hist_rows[:OPPORTUNITY_LIMIT],
            "counts": _counts(
                found=len(entries),
                filtered_out=len(entries) - len(kept_entries),
                stale=len(hist_rows), current=len(current_rows),
                actionable=actionable_current,
                shown=min(len(current_rows), OPPORTUNITY_LIMIT),
                stale_shown=min(len(hist_rows), OPPORTUNITY_LIMIT)),
        })
    except Exception as exc:  # noqa: BLE001
        logger.warning("Market Intelligence [arbitrage] unavailable: %s", exc)
    return res


def _cross_sectional_block(filters, now, enabled=True):
    cs_tf = filters["timeframe"] if filters["timeframe"] in CS_TIMEFRAMES else "1d"
    res = {"available": False, "status": "UNAVAILABLE", "current_rows": [],
           "historical_rows": [], "as_of": None, "timeframe": cs_tf,
           "universe_size": None, "note": "", "counts": None,
           "skipped_by_filter": False}
    if not enabled:
        res["note"] = "не запрашивалось (фильтр типа)"
        res["skipped_by_filter"] = True
        return res
    try:
        research_pairs = list(
            TradingPair.objects.filter(exchange__name__startswith="Research")
            .values_list("symbol", "exchange__exchange_id"))
        if not research_pairs:
            res["note"] = "нет Research-пар"
            return res
        exch_ids = {exch for _, exch in research_pairs if exch}
        exch_filter = filters["exchange"]
        if exch_filter and exch_filter not in exch_ids:
            res["note"] = ("выбранная биржа %s вне Research Universe (%s)" % (
                exch_filter, ", ".join(sorted(exch_ids))))
            res["skipped_by_filter"] = True
            return res
        sym_filter = (filters["symbol"] or "").lower()
        if sym_filter and not any(sym_filter in str(s or "").lower()
                                  for s, _ in research_pairs):
            res["note"] = "выбранный инструмент вне Research Universe"
            res["skipped_by_filter"] = True
            return res

        ranking = CrossSectionalMomentumEngine.get_live_ranking(
            lookback_bars=14, top_k=3, timeframe=cs_tf)
        if not isinstance(ranking, dict):
            res["note"] = "сервис вернул неожиданный ответ"
            return res
        exch_by_symbol = {sym: exch for sym, exch in research_pairs}
        as_of = ranking.get("as_of")
        cs_delta = CS_TIMEFRAME_DELTA.get(cs_tf, timedelta(hours=1))
        # daily bars close at day boundary: allow 2x timeframe (min STALE_AFTER)
        cs_threshold = max(STALE_AFTER, cs_delta * 2)
        fresh = _freshness(as_of, now, stale_after=cs_threshold)
        ranking_available = bool(ranking.get("available"))
        res["as_of"] = as_of
        res["timeframe"] = ranking.get("timeframe") or cs_tf
        res["universe_size"] = ranking.get("universe_size")

        entries = []
        for bucket, direction in (("longs", "LONG"), ("shorts", "SHORT")):
            for item in ranking.get(bucket) or []:
                sym = item.get("symbol")
                exch = exch_by_symbol.get(sym)
                kept = True
                if exch_filter and exch != exch_filter:
                    kept = False
                if sym_filter and sym_filter not in str(sym or "").lower():
                    kept = False
                row = _opp_row(
                    "cross_sectional", sym, exch, "CrossSectionalMomentumEngine",
                    direction, as_of, fresh,
                    "score %s · return %s%% · vol %s%% · funding %s%%" % (
                        item.get("score"), item.get("return_pct"),
                        item.get("vol_pct"), item.get("funding_pct")),
                    "/research/", actionable=None)
                entries.append((kept, row))
        kept_rows = [r for k, r in entries if k]
        res["counts"] = _counts(
            found=len(entries), filtered_out=len(entries) - len(kept_rows),
            stale=0, current=0, actionable=None, shown=0, stale_shown=0)
        if not ranking_available:
            res["note"] = "ranking.available=False (недостаточно данных, %s)" % res["timeframe"]
            return res
        if not kept_rows:
            res["note"] = "после фильтрации нет результатов (строки отсеяны фильтром)"
            return res

        current_rows, hist_rows = _split_rows(kept_rows, fresh)
        res.update({
            "available": True,
            "status": fresh["status"],
            "current_rows": current_rows[:OPPORTUNITY_LIMIT],
            "historical_rows": hist_rows[:OPPORTUNITY_LIMIT],
            "counts": _counts(
                found=len(entries),
                filtered_out=len(entries) - len(kept_rows),
                stale=len(hist_rows), current=len(current_rows),
                actionable=None,
                shown=min(len(current_rows), OPPORTUNITY_LIMIT),
                stale_shown=min(len(hist_rows), OPPORTUNITY_LIMIT)),
        })
    except Exception as exc:  # noqa: BLE001
        logger.warning("Market Intelligence [cross-sectional] unavailable: %s", exc)
        res["note"] = "ошибка сервиса"
    return res


def _sort_key(row):
    ts = row.get("ts")
    if ts is None:
        return None
    try:
        return ts.timestamp()
    except Exception:  # noqa: BLE001
        try:
            return ts.replace(tzinfo=timezone.utc).timestamp()
        except Exception:  # noqa: BLE001
            return None


def _sort_rows(rows, sort):
    keys = {id(r): _sort_key(r) for r in rows}
    # None timestamp always goes last; otherwise order by ts asc/desc.
    if sort == "time_desc":
        rows.sort(key=lambda r: (keys[id(r)] is None, -(keys[id(r)] or 0.0)))
    else:
        rows.sort(key=lambda r: (keys[id(r)] is None, keys[id(r)] or 0.0))
    return rows


def _opportunities(filters, now):
    kind = filters["kind"]
    blocks = {
        "carry": _carry_block(filters, now),
        "arbitrage": _arbitrage_block(filters, now),
        "cross_sectional": _cross_sectional_block(
            filters, now, enabled=(kind in ("", "cross_sectional"))),
    }
    current_rows = []
    historical_rows = []
    for k in ("carry", "arbitrage", "cross_sectional"):
        if kind and kind != k:
            continue
        current_rows.extend(blocks[k].get("current_rows") or [])
        historical_rows.extend(blocks[k].get("historical_rows") or [])
    return (blocks,
            _sort_rows(current_rows, filters["sort"]),
            _sort_rows(historical_rows, filters["sort"]))


# --------------------------------------------------------------------------
# 5. Data quality
# --------------------------------------------------------------------------

def _coverage(part, total):
    if part is None or total is None:
        return None
    pct = _pct(part, total)
    return "%d / %d пар (%s%%)" % (part, total, pct if pct is not None else "—")


def _data_quality(now, ov, blocks):
    items = []

    def _fmt_ts(ts):
        if ts is None:
            return None
        try:
            return timezone.localtime(ts).strftime("%d.%m %H:%M")
        except Exception:  # noqa: BLE001
            return ts.strftime("%d.%m %H:%M")

    def add(name, last_ts, coverage=None, note="", extra=None):
        fr = _freshness(last_ts, now)
        item = {"name": name, "last_ts": last_ts,
                "last_text": _fmt_ts(last_ts),
                "age_hours": fr["age_hours"],
                "age_text": ("%s ч" % fr["age_hours"])
                if fr["age_hours"] is not None else None,
                "status": fr["status"],
                "badge": fr["badge"], "coverage": coverage,
                "note": note, "available": True}
        if extra:
            item.update(extra)
        items.append(item)

    total = ov.get("pairs_total")
    add("Candle (OHLCV)", ov.get("candle_last"),
        ("%s строк" % ov["candle_count"])
        if ov.get("candle_count") is not None else None,
        "ТФ: " + (", ".join(ov["timeframes"])
                  if ov.get("timeframes") is not None else "UNAVAILABLE"))

    funding_note = "settled funding"
    funding_states_text = _funding_states_text(ov)
    if funding_states_text:
        funding_note += "; состояния: " + funding_states_text
    if ov.get("funding_not_applicable_pairs"):
        funding_note += "; NOT_APPLICABLE (spot): %s" % ov.get("funding_not_applicable_pairs")
    add("FundingHistory", ov.get("funding_last"),
        _coverage(ov.get("funding_pairs"), ov.get("funding_applicable_pairs")),
        funding_note,
        extra={
            "funding_trusted_pairs": ov.get("funding_trusted_pairs"),
            "funding_pairs": ov.get("funding_pairs"),
            "funding_applicable_pairs": ov.get("funding_applicable_pairs"),
            "funding_not_applicable_pairs": ov.get("funding_not_applicable_pairs"),
            "funding_state_counts": ov.get("funding_state_counts"),
            "funding_reason_counts": ov.get("funding_reason_counts"),
            "funding_diagnostics": ov.get("funding_diagnostics"),
        })
    oi_note = "manual_research_only=True; continuous_oi_claimed=False"
    oi_states_text = _oi_states_text(ov)
    if oi_states_text:
        oi_note += "; состояния: " + oi_states_text
    if ov.get("oi_not_applicable_pairs"):
        oi_note += "; NOT_APPLICABLE (spot): %s" % ov.get("oi_not_applicable_pairs")
    add("OpenInterestHistory", ov.get("oi_last"),
        _coverage(ov.get("oi_pairs"), ov.get("oi_applicable_pairs")),
        oi_note,
        extra={
            "oi_trusted_pairs": ov.get("oi_trusted_pairs"),
            "oi_pairs": ov.get("oi_pairs"),
            "oi_applicable_pairs": ov.get("oi_applicable_pairs"),
            "oi_not_applicable_pairs": ov.get("oi_not_applicable_pairs"),
            "oi_state_counts": ov.get("oi_state_counts"),
            "oi_reason_counts": ov.get("oi_reason_counts"),
            "oi_diagnostics": ov.get("oi_diagnostics"),
            "manual_research_only": True,
            "continuous_oi_claimed": False,
        })
    deriv_note = (
        "current_snapshot_only=True; settled_funding_claimed=False; "
        "continuous_oi_history_claimed=False"
    )
    deriv_states_text = _derivatives_states_text(ov)
    if deriv_states_text:
        deriv_note += "; состояния: " + deriv_states_text
    if ov.get("deriv_partial_pairs"):
        deriv_note += "; partial: %s" % ov.get("deriv_partial_pairs")
    if ov.get("deriv_spot_pairs"):
        deriv_note += "; spot: %s" % ov.get("deriv_spot_pairs")
    add("DerivativesMetric", ov.get("deriv_last"),
        _coverage(ov.get("deriv_pairs"), ov.get("deriv_total_pairs")),
        deriv_note,
        extra={
            "deriv_trusted_pairs": ov.get("deriv_trusted_pairs"),
            "deriv_partial_pairs": ov.get("deriv_partial_pairs"),
            "deriv_pairs": ov.get("deriv_pairs"),
            "deriv_total_pairs": ov.get("deriv_total_pairs"),
            "deriv_spot_pairs": ov.get("deriv_spot_pairs"),
            "deriv_perp_pairs": ov.get("deriv_perp_pairs"),
            "deriv_field_trusted_counts": ov.get("deriv_field_trusted_counts"),
            "deriv_state_counts": ov.get("deriv_state_counts"),
            "deriv_reason_counts": ov.get("deriv_reason_counts"),
            "derivatives_diagnostics": ov.get("derivatives_diagnostics"),
            "current_snapshot_only": True,
            "settled_funding_claimed": False,
            "continuous_oi_history_claimed": False,
        })

    me = _safe(lambda: MoveEvent.objects.aggregate(
        cnt=Count("id"), last=Max("alerted_at")), None, "dq:moveevent")
    add("MoveEvent", me["last"] if me is not None else None,
        ("%d событий" % me["cnt"]) if me is not None else None,
        "PRICE_MOMENTUM_V1")

    scan = _safe(lambda: MoveScan.objects.order_by("-seen_at").first(), None,
                 "dq:movescan")
    add("MoveScan (последний скан)", getattr(scan, "seen_at", None),
        "запись есть" if scan is not None else None, "job market_moves")

    carry = _safe(lambda: CarrySnapshot.objects.aggregate(
        cnt=Count("id"), last=Max("timestamp")), None, "dq:carry")
    add("CarrySnapshot", carry["last"] if carry is not None else None,
        ("%d снимков" % carry["cnt"]) if carry is not None else None,
        "carry-сканер")

    arb = _safe(lambda: ArbScan.objects.aggregate(
        cnt=Count("id"), last=Max("created_at")), None, "dq:arb")
    add("ArbScan", arb["last"] if arb is not None else None,
        ("%d сканов" % arb["cnt"]) if arb is not None else None,
        "арбитраж-сканер")

    si = _safe(lambda: SignalIdea.objects.aggregate(
        cnt=Count("id"), last=Max("created_at")), None, "dq:idea")
    add("SignalIdea", si["last"] if si is not None else None,
        ("%d идей" % si["cnt"]) if si is not None else None, "")

    sv = _safe(lambda: SignalVerdict.objects.aggregate(
        cnt=Count("id"), last=Max("created_at")), None, "dq:verdict")
    add("SignalVerdict", sv["last"] if sv is not None else None,
        ("%d вердиктов" % sv["cnt"]) if sv is not None else None, "ИИ-вердикты")

    lh = _safe(lambda: LiquidityHunterEvent.objects.count(), None, "dq:lh")
    if lh is None:
        items.append({"name": "LiquidityHunterEvent", "last_ts": None,
                      "last_text": None, "age_hours": None, "age_text": None,
                      "status": "UNAVAILABLE",
                      "badge": "ds-badge-warn", "coverage": None,
                      "note": "источник недоступен", "available": False})
    elif lh == 0:
        items.append({"name": "LiquidityHunterEvent", "last_ts": None,
                      "last_text": None, "age_hours": None, "age_text": None,
                      "status": "UNAVAILABLE",
                      "badge": "ds-badge-warn", "coverage": "0 записей",
                      "note": "модуль не подключён: данных нет", "available": False})
    else:
        last_lh = _safe(lambda: LiquidityHunterEvent.objects.aggregate(
            last=Max("detected_at"))["last"], None, "dq:lh_last")
        add("LiquidityHunterEvent", last_lh, "%d событий" % lh, "")

    missing = []
    for name, note in MISSING_SOURCES:
        missing.append({"name": name, "note": note})
    for k, label in (("carry", "Carry"), ("arbitrage", "Arbitrage"),
                     ("cross_sectional", "Cross-sectional momentum")):
        b = blocks.get(k) or {}
        if not b.get("available") and not b.get("skipped_by_filter"):
            missing.append({"name": label,
                            "note": b.get("note") or "нет данных"})
    return items, missing


# --------------------------------------------------------------------------
# Filters and view
# --------------------------------------------------------------------------

def _arb_exchange_ids(scan):
    """Exchanges that really appear in the ArbScan payload opportunities."""
    if scan is None:
        return set()
    payload = scan.payload_json if isinstance(scan.payload_json, dict) else {}
    out = set()
    for op in payload.get("price_opportunities") or []:
        for key in ("buy_exchange", "sell_exchange"):
            v = op.get(key)
            if v:
                out.add(str(v))
    for op in payload.get("funding_opportunities") or []:
        for key in ("long_exchange", "short_exchange"):
            v = op.get(key)
            if v:
                out.add(str(v))
    return out


def _filter_options():
    """Exchange list consistent with real sources only: ExchangeAccount +
    ArbScan payload + CarrySnapshot (latest). Label notes non-account sources."""
    sources = {}

    def mark(ex, tag):
        if ex:
            sources.setdefault(str(ex), set()).add(tag)

    acc_ex = _safe(lambda: sorted({
        x for x in ExchangeAccount.objects.values_list("exchange_id", flat=True).distinct() if x
    }), None, "opt:exchanges")
    if acc_ex is None:
        acc_ex = []
    for ex in acc_ex:
        mark(ex, "accounts")
    scan = _safe(lambda: ArbScan.objects.order_by("-created_at").first(),
                 None, "opt:arbscan")
    for ex in _arb_exchange_ids(scan):
        mark(ex, "ArbScan")
    try:
        latest_carry = CarrySnapshot.objects.aggregate(m=Max("timestamp"))["m"]
        if latest_carry is not None:
            for ex in CarrySnapshot.objects.filter(
                    timestamp=latest_carry).values_list(
                    "pair__exchange__exchange_id", flat=True).distinct():
                mark(ex, "Carry")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Market Intelligence [opt:carry] unavailable: %s", exc)

    tag_labels = {"ArbScan": "ArbScan", "Carry": "Carry"}
    exchanges = []
    for ex in sorted(sources):
        tags = sources[ex]
        if "accounts" in tags:
            label = ex  # реальный ExchangeAccount — доп. пометка не нужна
        else:
            non_acc = sorted(t for t in tags if t != "accounts")
            label = "%s (%s)" % (
                ex, ", ".join(tag_labels.get(t, t) for t in non_acc))
        exchanges.append({"value": ex, "label": label})

    tfs = _safe(lambda: sorted(
        {t for t in SignalIdea.objects.values_list("timeframe", flat=True).distinct() if t}
        | {t for t in SignalVerdict.objects.values_list("timeframe", flat=True).distinct() if t}
        | {"1d"}
    ), None, "opt:timeframes")
    return {
        "exchanges": exchanges,
        "timeframes": tfs if tfs is not None else [],
        "kinds": KINDS,
        "sorts": SORTS,
    }


def _parse_filters(request, options):
    def raw(name):
        return (request.GET.get(name) or "").strip()

    exchange = raw("exchange")[:64]
    symbol = raw("symbol")[:64]
    timeframe = raw("timeframe")[:8]
    kind = raw("kind")[:32]
    sort = raw("sort")[:16]
    ex_values = {e["value"] for e in options["exchanges"]}
    if exchange not in ex_values:
        exchange = ""
    if timeframe not in options["timeframes"]:
        timeframe = ""
    if kind not in dict(KINDS):
        kind = ""
    if sort not in dict(SORTS):
        sort = "time_desc"
    return {"exchange": exchange, "symbol": symbol, "timeframe": timeframe,
            "kind": kind, "sort": sort}


@login_required
@require_GET
def market_intelligence_view(request):
    """Market Intelligence dashboard v1: read-only staff page, GET only."""
    if not request.user.is_staff:
        raise PermissionDenied("Market Intelligence доступен только staff.")

    now = timezone.now()
    now_utc = (
        now.astimezone(dt_timezone.utc)
        if isinstance(now, datetime) and now.tzinfo is not None else now
    )
    accounts = _safe(lambda: list(
        ExchangeAccount.objects.filter(user=request.user).order_by("id")), [], "accounts")
    account = accounts[0] if accounts else None
    owned_ids = {a.pk for a in accounts}

    options = _filter_options()
    filters = _parse_filters(request, options)

    overview = _overview(now)
    settings_row = _safe(
        lambda: SystemGlobalSettings.objects.order_by("pk").first(),
        None, "system_settings",
    )
    health = build_market_intelligence_health(
        overview,
        evaluation_time=now_utc,
        settings_available=settings_row is not None,
    )
    movers = _movers(filters, owned_ids, now)
    signals = _signals(filters, owned_ids)
    blocks, opportunities, historical = _opportunities(filters, now)
    dq_items, missing = _data_quality(now, overview, blocks)

    avail_blocks = [b for b in blocks.values() if b.get("available")]
    all_current_stale = bool(avail_blocks) and all(
        b.get("status") == "STALE" for b in avail_blocks)

    context = {
        "nav_active": "market_intelligence",
        "account": account,
        "filters": filters,
        "filter_options": options,
        "overview_cards": _overview_cards(overview, now),
        "funding_diagnostics": overview.get("funding_diagnostics"),
        "oi_diagnostics": overview.get("oi_diagnostics"),
        "derivatives_diagnostics": overview.get("derivatives_diagnostics"),
        "system_health": health.to_dict(),
        "ranking_is_current": health.ranking_is_current,
        "movers": movers,
        "movers_error": movers is None,
        "movers_truncated": movers is not None and len(movers) >= EVENT_LIMIT,
        "signals": signals,
        "opportunities": opportunities,
        "historical_opportunities": historical,
        "all_current_stale": all_current_stale,
        "opportunity_blocks": blocks,
        "data_quality": dq_items,
        "missing_sources": missing,
        "event_limit": EVENT_LIMIT,
        "signal_limit": SIGNAL_LIMIT,
        "opportunity_limit": OPPORTUNITY_LIMIT,
        "stale_after_hours": int(STALE_AFTER.total_seconds() // 3600),
    }
    return render(request, "market_intelligence.html", context)
