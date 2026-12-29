"""Read-only SystemHealthContract for Stage 2 Market Intelligence (MI-1).

This module evaluates explicit component health into a fail-closed system state:
HEALTHY / DEGRADED / READ_ONLY / HALTED. Core evaluators are pure functions;
the bounded collector uses SELECT-only ORM reads and never mutates data.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import math
from typing import Any

SCHEMA_VERSION = "system-health-contract-v1"
STATE_HEALTHY = "HEALTHY"
STATE_DEGRADED = "DEGRADED"
STATE_READ_ONLY = "READ_ONLY"
STATE_HALTED = "HALTED"
VALID_SYSTEM_STATES = (
    STATE_HEALTHY,
    STATE_DEGRADED,
    STATE_READ_ONLY,
    STATE_HALTED,
)

COMPONENT_STATUSES = (
    "OK",
    "PARTIAL",
    "STALE",
    "MISSING",
    "ERROR",
    "LEGACY_UNTRUSTED",
    "UNAVAILABLE",
    "NOT_APPLICABLE",
    "UNKNOWN",
)
DEGRADED_COMPONENT_STATUSES = (
    "PARTIAL",
    "STALE",
    "MISSING",
    "ERROR",
    "LEGACY_UNTRUSTED",
    "UNAVAILABLE",
    "UNKNOWN",
)
CORE_DATA_COMPONENTS = ("candles", "funding", "derivatives")

REASON_MANUAL_HALT = "MANUAL_HALT"
REASON_DATABASE_UNAVAILABLE = "DATABASE_UNAVAILABLE"
REASON_SETTINGS_UNAVAILABLE = "SETTINGS_UNAVAILABLE"
REASON_RESEARCH_GATE_UNAVAILABLE = "RESEARCH_GATE_UNAVAILABLE"
REASON_INVALID_EVALUATION_TIME = "INVALID_EVALUATION_TIME"
REASON_ALL_DATA_UNAVAILABLE = "ALL_DATA_UNAVAILABLE"
REASON_COMPONENT_DEGRADED = "COMPONENT_DEGRADED"
REASON_NO_OK_DATA_COMPONENTS = "NO_OK_DATA_COMPONENTS"
REASON_INVALID_COMPONENT_STATUS = "INVALID_COMPONENT_STATUS"

DEFAULT_MAX_CANDLE_AGE_HOURS = 24.0
DEFAULT_COLLECT_PAIR_CAP = 50

_UNAVAILABLE_CORE_STATUSES = (
    "UNAVAILABLE",
    "ERROR",
    "MISSING",
    "LEGACY_UNTRUSTED",
)
_CRITICAL_HALT_STATUSES = ("UNAVAILABLE", "ERROR")


def is_utc_aware(value: Any) -> bool:
    if not isinstance(value, datetime):
        return False
    if value.tzinfo is None or value.utcoffset() is None:
        return False
    return value.utcoffset() == timedelta(0)


@dataclass(frozen=True)
class ComponentHealth:
    name: str
    status: str
    critical: bool = False
    reasons: tuple[str, ...] = ()
    last_event_timestamp: datetime | None = None
    age_minutes: float | None = None
    detail: str | None = None

    def to_dict(self) -> dict:
        timestamp = self.last_event_timestamp
        return {
            "name": self.name,
            "status": self.status,
            "critical": bool(self.critical),
            "reasons": list(self.reasons),
            "last_event_timestamp": (
                timestamp.isoformat()
                if isinstance(timestamp, datetime)
                else timestamp
            ),
            "age_minutes": self.age_minutes,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class SystemHealthResult:
    state: str
    evaluation_time: datetime | None
    ranking_is_current: bool
    writes_allowed: bool
    trading_allowed: bool
    components: tuple[ComponentHealth, ...]
    degraded_components: tuple[str, ...]
    reasons: tuple[str, ...]
    manual_halt: bool = False
    schema_version: str = field(default=SCHEMA_VERSION, init=False)

    def to_dict(self) -> dict:
        evaluation = self.evaluation_time
        return {
            "schema_version": self.schema_version,
            "state": self.state,
            "evaluation_time": (
                evaluation.isoformat()
                if isinstance(evaluation, datetime)
                else evaluation
            ),
            "ranking_is_current": bool(self.ranking_is_current),
            "writes_allowed": bool(self.writes_allowed),
            "trading_allowed": bool(self.trading_allowed),
            "components": [component.to_dict() for component in self.components],
            "degraded_components": list(self.degraded_components),
            "reasons": list(self.reasons),
            "manual_halt": bool(self.manual_halt),
        }


def _normalize_component(component: Any) -> tuple[ComponentHealth, bool]:
    if isinstance(component, ComponentHealth):
        name = component.name
        status = component.status
        critical = bool(component.critical)
        reasons = tuple(component.reasons or ())
        last_ts = component.last_event_timestamp
        age_minutes = component.age_minutes
        detail = component.detail
    else:
        name = str(getattr(component, "name", "unknown"))
        status = getattr(component, "status", "UNKNOWN")
        critical = bool(getattr(component, "critical", False))
        reasons = tuple(getattr(component, "reasons", ()) or ())
        last_ts = getattr(component, "last_event_timestamp", None)
        age_minutes = getattr(component, "age_minutes", None)
        detail = getattr(component, "detail", None)
    invalid_status = status not in COMPONENT_STATUSES
    normalized_status = "UNKNOWN" if invalid_status else status
    normalized_reasons = reasons
    if invalid_status and REASON_INVALID_COMPONENT_STATUS not in reasons:
        normalized_reasons = reasons + (REASON_INVALID_COMPONENT_STATUS,)
    normalized = ComponentHealth(
        name=name,
        status=normalized_status,
        critical=critical,
        reasons=tuple(dict.fromkeys(normalized_reasons)),
        last_event_timestamp=last_ts,
        age_minutes=age_minutes,
        detail=detail,
    )
    return normalized, invalid_status


def evaluate_system_health(
    *,
    evaluation_time,
    components=(),
    manual_halt=False,
    db_ok=True,
    settings_available=True,
    research_gate_ok=True,
) -> SystemHealthResult:
    """Evaluate explicit component health fail-closed into a system state."""
    manual_halt_flag = bool(manual_halt)
    db_ok_flag = bool(db_ok)
    settings_flag = bool(settings_available)
    research_flag = bool(research_gate_ok)

    reasons: list[str] = []

    def add_reason(code: str) -> None:
        if code not in reasons:
            reasons.append(code)

    normalized_components: list[ComponentHealth] = []
    invalid_status_found = False
    for component in components or ():
        normalized, invalid_status = _normalize_component(component)
        normalized_components.append(normalized)
        if invalid_status:
            invalid_status_found = True

    degraded_components = tuple(
        component.name for component in normalized_components
        if component.status in DEGRADED_COMPONENT_STATUSES
    )
    evaluation_ok = is_utc_aware(evaluation_time)

    if manual_halt_flag:
        add_reason(REASON_MANUAL_HALT)
    if not db_ok_flag:
        add_reason(REASON_DATABASE_UNAVAILABLE)
    if not settings_flag:
        add_reason(REASON_SETTINGS_UNAVAILABLE)
    if not research_flag:
        add_reason(REASON_RESEARCH_GATE_UNAVAILABLE)
    if not evaluation_ok:
        add_reason(REASON_INVALID_EVALUATION_TIME)
    if invalid_status_found:
        add_reason(REASON_INVALID_COMPONENT_STATUS)
    if degraded_components:
        add_reason(REASON_COMPONENT_DEGRADED)

    core_present = [
        component for component in normalized_components
        if component.name in CORE_DATA_COMPONENTS
    ]
    core_applicable = [
        component for component in core_present
        if component.status != "NOT_APPLICABLE"
    ]
    no_core_data = not core_applicable
    all_data_unavailable = False
    if no_core_data:
        add_reason(REASON_NO_OK_DATA_COMPONENTS)
    else:
        all_data_unavailable = (
            all(
                component.status in _UNAVAILABLE_CORE_STATUSES
                for component in core_applicable
            )
            and not any(
                component.status in ("OK", "PARTIAL")
                for component in core_applicable
            )
        )
        if all_data_unavailable:
            add_reason(REASON_ALL_DATA_UNAVAILABLE)
        if not any(component.status == "OK" for component in core_applicable):
            add_reason(REASON_NO_OK_DATA_COMPONENTS)

    critical_halt = any(
        component.critical
        and component.status in _CRITICAL_HALT_STATUSES
        for component in normalized_components
    )
    halted = bool(manual_halt_flag or not db_ok_flag or critical_halt)
    read_only = bool(
        not evaluation_ok
        or not settings_flag
        or not research_flag
        or no_core_data
        or all_data_unavailable
    )
    degraded = bool(
        degraded_components
        or not any(
            component.status == "OK" for component in core_applicable
        )
    )

    if halted:
        state = STATE_HALTED
        ranking_is_current = False
        writes_allowed = False
        trading_allowed = False
    elif read_only:
        state = STATE_READ_ONLY
        ranking_is_current = False
        writes_allowed = False
        trading_allowed = False
    elif degraded:
        state = STATE_DEGRADED
        ranking_is_current = False
        writes_allowed = True
        trading_allowed = False
    else:
        state = STATE_HEALTHY
        ranking_is_current = True
        writes_allowed = True
        trading_allowed = True

    return SystemHealthResult(
        state=state,
        evaluation_time=(
            evaluation_time
            if isinstance(evaluation_time, datetime) else None
        ),
        ranking_is_current=ranking_is_current,
        writes_allowed=writes_allowed,
        trading_allowed=trading_allowed,
        components=tuple(normalized_components),
        degraded_components=degraded_components,
        reasons=tuple(reasons),
        manual_halt=manual_halt_flag,
    )


def _component_status_from_state_counts(state_counts: Any) -> str:
    if not isinstance(state_counts, dict) or not state_counts:
        return "MISSING"
    active = {
        str(key).upper() for key, value in state_counts.items() if value
    }
    if not active:
        return "MISSING"
    priority = (
        ("UNAVAILABLE", {"UNAVAILABLE"}),
        ("ERROR", {"ERROR"}),
        ("LEGACY_UNTRUSTED", {"LEGACY_UNTRUSTED"}),
        ("STALE", {"STALE"}),
        ("MISSING", {"MISSING", "INCOMPLETE"}),
        ("PARTIAL", {"PARTIAL"}),
    )
    for status, aliases in priority:
        if active & aliases:
            return status
    known_terminal = {"NOT_APPLICABLE", "TRUSTED", "OK"}
    if active - known_terminal:
        return "UNKNOWN"
    if active & {"TRUSTED", "OK"}:
        return "OK"
    if active <= {"NOT_APPLICABLE"}:
        return "NOT_APPLICABLE"
    return "MISSING"


def _last_timestamp(overview: dict, key: str):
    value = overview.get(key)
    return value if isinstance(value, datetime) else None


def _age_minutes(last_timestamp, evaluation_time):
    if last_timestamp is None or not is_utc_aware(evaluation_time):
        return None
    try:
        return (evaluation_time - last_timestamp).total_seconds() / 60.0
    except TypeError:
        return None


def _candles_component(
    overview: dict,
    evaluation_time,
    max_candle_age_hours,
) -> ComponentHealth:
    count = overview.get("candle_count")
    last = overview.get("candle_last")
    last_timestamp = last if isinstance(last, datetime) else None
    age_minutes = _age_minutes(last_timestamp, evaluation_time)
    if count is None:
        status = "UNAVAILABLE"
    elif count == 0 or last is None:
        status = "MISSING"
    elif not isinstance(last, datetime):
        status = "ERROR"
    elif not is_utc_aware(evaluation_time):
        status = "UNKNOWN"
    else:
        try:
            if last > evaluation_time:
                status = "ERROR"
            else:
                age_hours = (
                    evaluation_time - last
                ).total_seconds() / 3600.0
                limit = max_candle_age_hours
                if (
                    isinstance(limit, bool)
                    or not isinstance(limit, (int, float))
                    or not math.isfinite(float(limit))
                    or float(limit) <= 0
                ):
                    limit = DEFAULT_MAX_CANDLE_AGE_HOURS
                status = "STALE" if age_hours > float(limit) else "OK"
        except TypeError:
            status = "ERROR"
    return ComponentHealth(
        name="candles",
        status=status,
        critical=False,
        last_event_timestamp=last_timestamp,
        age_minutes=age_minutes,
    )


def _state_component(
    name: str,
    overview: dict,
    state_key: str,
    last_key: str,
    evaluation_time,
) -> ComponentHealth:
    status = _component_status_from_state_counts(overview.get(state_key))
    last_timestamp = _last_timestamp(overview, last_key)
    return ComponentHealth(
        name=name,
        status=status,
        critical=False,
        last_event_timestamp=last_timestamp,
        age_minutes=_age_minutes(last_timestamp, evaluation_time),
    )


def build_market_intelligence_health(
    overview,
    *,
    evaluation_time,
    settings_available=True,
    research_gate_ok=True,
    manual_halt=False,
    max_candle_age_hours=DEFAULT_MAX_CANDLE_AGE_HOURS,
) -> SystemHealthResult:
    """Pure adapter over an already-computed Market Intelligence overview dict."""
    data = overview if isinstance(overview, dict) else {}
    components = (
        _candles_component(data, evaluation_time, max_candle_age_hours),
        _state_component(
            "funding", data, "funding_state_counts", "funding_last",
            evaluation_time,
        ),
        _state_component(
            "derivatives", data, "deriv_state_counts", "deriv_last",
            evaluation_time,
        ),
        _state_component(
            "oi", data, "oi_state_counts", "oi_last", evaluation_time,
        ),
    )
    return evaluate_system_health(
        evaluation_time=evaluation_time,
        components=components,
        manual_halt=manual_halt,
        db_ok=True,
        settings_available=settings_available,
        research_gate_ok=research_gate_ok,
    )


def _research_gate_available() -> bool:
    try:
        from apps.strategies.gate import ResearchGate
        strategies = getattr(ResearchGate, "ALL_STRATEGIES", None)
        engine_version = getattr(ResearchGate, "ENGINE_VERSION", None)
        return bool(engine_version) and isinstance(strategies, tuple) and bool(strategies)
    except Exception:
        return False


def collect_system_health(
    *,
    evaluation_time,
    overview=None,
    settings_row=None,
    settings_checked=False,
    manual_halt=False,
    max_candle_age_hours=DEFAULT_MAX_CANDLE_AGE_HOURS,
    pair_cap=DEFAULT_COLLECT_PAIR_CAP,
) -> SystemHealthResult:
    """Bounded SELECT-only collector for read-only staff dashboards."""
    if not is_utc_aware(evaluation_time):
        return evaluate_system_health(
            evaluation_time=evaluation_time,
            components=(),
            manual_halt=manual_halt,
            db_ok=True,
            settings_available=True,
            research_gate_ok=True,
        )

    if overview is not None:
        if settings_checked:
            settings_available = settings_row is not None
        else:
            try:
                from apps.accounts.models import SystemGlobalSettings
                settings_available = (
                    SystemGlobalSettings.objects.order_by("pk").first()
                    is not None
                )
            except Exception:
                settings_available = False
        return build_market_intelligence_health(
            overview,
            evaluation_time=evaluation_time,
            settings_available=settings_available,
            research_gate_ok=_research_gate_available(),
            manual_halt=manual_halt,
            max_candle_age_hours=max_candle_age_hours,
        )

    cap = pair_cap
    if (
        isinstance(cap, bool)
        or not isinstance(cap, int)
        or cap <= 0
    ):
        cap = DEFAULT_COLLECT_PAIR_CAP
    try:
        from django.db.models import Max
        from apps.accounts.models import SystemGlobalSettings
        from apps.exchanges.models import TradingPair
        from apps.market_data.models import Candle
        from apps.market_data.funding_admission import load_admitted_funding
        from apps.market_data.oi_admission import load_admitted_oi
        from apps.market_data.derivatives_admission import load_admitted_derivatives

        pairs = list(
            TradingPair.objects.select_related("exchange")
            .order_by("id")[:cap]
        )
        candle_count = Candle.objects.count()
        candle_last = Candle.objects.aggregate(m=Max("timestamp"))["m"]
        if settings_checked:
            settings_available = settings_row is not None
        else:
            settings_available = (
                SystemGlobalSettings.objects.order_by("pk").first()
                is not None
            )
    except Exception:
        return evaluate_system_health(
            evaluation_time=evaluation_time,
            components=(),
            manual_halt=manual_halt,
            db_ok=False,
            settings_available=True,
            research_gate_ok=True,
        )

    funding_counts: dict[str, int] = {}
    deriv_counts: dict[str, int] = {}
    oi_counts: dict[str, int] = {}
    for pair in pairs:
        try:
            funding_state = load_admitted_funding(
                pair, evaluation_time=evaluation_time,
            ).derived_state
        except Exception:
            funding_state = "UNAVAILABLE"
        funding_counts[funding_state] = funding_counts.get(funding_state, 0) + 1
        try:
            deriv_state = load_admitted_derivatives(
                pair, evaluation_time=evaluation_time,
            ).derived_state
        except Exception:
            deriv_state = "UNAVAILABLE"
        deriv_counts[deriv_state] = deriv_counts.get(deriv_state, 0) + 1
        try:
            oi_state = load_admitted_oi(
                pair, evaluation_time=evaluation_time,
            ).derived_state
        except Exception:
            oi_state = "UNAVAILABLE"
        oi_counts[oi_state] = oi_counts.get(oi_state, 0) + 1

    overview_data = {
        "candle_count": candle_count,
        "candle_last": candle_last,
        "funding_state_counts": funding_counts,
        "deriv_state_counts": deriv_counts,
        "oi_state_counts": oi_counts,
    }
    return build_market_intelligence_health(
        overview_data,
        evaluation_time=evaluation_time,
        settings_available=settings_available,
        research_gate_ok=_research_gate_available(),
        manual_halt=manual_halt,
        max_candle_age_hours=max_candle_age_hours,
    )
