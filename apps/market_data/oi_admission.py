"""Central read-only manual research OI-history admission API (F5-3A).

Bounded, strictly read-only admission over the accepted F5-1 OpenInterestHistory
schema and pure ``oi_contract`` semantics. Every point/result explicitly
exposes ``manual_research_only=True`` and ``continuous_oi_claimed=False`` as
non-overridable invariants. No writes, mutations, repairs, promotions, external
data-source fallbacks, clock fallbacks or network/runtime actions occur here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal
import math
from typing import Any

from apps.exchanges.models import TradingPair

from .models import OpenInterestHistory
from .oi_contract import (
    APPROVED_OI_SCHEMA_VERSION,
    DEFAULT_OI_MAX_AGE_HOURS,
    DERIVED_ERROR,
    DERIVED_INCOMPLETE,
    DERIVED_LEGACY_UNTRUSTED,
    DERIVED_MISSING,
    DERIVED_STALE,
    DERIVED_TRUSTED,
    DERIVED_UNTRUSTED,
    NOT_AVAILABLE,
    REASON_DUPLICATES,
    REASON_EMPTY_SERIES,
    REASON_FUTURE_COLLECTION_TIMESTAMP,
    REASON_FUTURE_EVENT_TIMESTAMP,
    REASON_GAPS,
    REASON_INVALID_EVALUATION_TIME,
    REASON_INVALID_MAX_AGE_HOURS,
    REASON_INVALID_SCHEMA_VERSION,
    REASON_INVALID_SOURCE_EXCHANGE,
    REASON_INVALID_STEP_HOURS,
    REASON_INVALID_VALUE,
    REASON_LEGACY_ROW,
    REASON_MISSING_EVALUATION_TIME,
    REASON_MISSING_OPEN_INTEREST,
    REASON_OFF_GRID,
    REASON_STALE_OI,
    REASON_STATUS_ERROR,
    REASON_STATUS_MISSING,
    REASON_ZERO_DENOMINATOR,
    SCORE_STATE_UNAVAILABLE,
    STATUS_ERROR,
    STATUS_MISSING,
    STATUS_OK,
    OIRecord,
    is_utc_aware,
    validate_oi_record,
)

DERIVED_UNAVAILABLE = "UNAVAILABLE"
DERIVED_NOT_APPLICABLE = "NOT_APPLICABLE"
REASON_READ_UNAVAILABLE = "READ_UNAVAILABLE"
REASON_NOT_APPLICABLE = "NOT_APPLICABLE"
REASON_INVALID_PAIR = "INVALID_PAIR"
REASON_INVALID_ADMISSION_LOOKBACK = "INVALID_ADMISSION_LOOKBACK"
REASON_MIXED_SCOPE = "MIXED_SERIES_SCOPE"

DEFAULT_ADMISSION_LOOKBACK = 300
MAX_ADMISSION_LOOKBACK = 5000


@dataclass(frozen=True)
class OIAdmissionPoint:
    """One admitted trusted manual research OI-history point."""

    pair_id: int | None
    event_timestamp: datetime
    collection_timestamp: datetime
    open_interest: Decimal
    open_interest_usd: Decimal | None
    mark_price: Decimal | None
    source_exchange: str
    schema_ingestion_version: str
    oi_id: int | None = None
    manual_research_only: bool = field(default=True, init=False)
    continuous_oi_claimed: bool = field(default=False, init=False)


@dataclass(frozen=True)
class OIAdmissionResult:
    """Read-only central OI admission result plus explicit diagnostics."""

    pair_id: int | None
    evaluation_time: datetime | None
    trusted: bool
    derived_state: str
    reasons: tuple[str, ...] = ()
    rows: tuple = ()
    points: tuple[OIAdmissionPoint, ...] = ()
    raw_rows: int = 0
    trusted_rows: int = 0
    trusted_events: int = 0
    unique_events: int = 0
    duplicates: int = 0
    legacy_rows: int = 0
    missing_observations: int = 0
    error_observations: int = 0
    invalid_rows: int = 0
    future_events: int = 0
    future_collections: int = 0
    off_grid_rows: int = 0
    off_grid: bool = False
    stale: bool = False
    status_counts: dict[str, int] = field(default_factory=dict)
    reason_counts: dict[str, int] = field(default_factory=dict)
    expected_events: Any = NOT_AVAILABLE
    missing_events: Any = NOT_AVAILABLE
    coverage_pct: Any = NOT_AVAILABLE
    gap_count: int = 0
    gaps: tuple[dict, ...] = ()
    grid_policy_supplied: bool = False
    grid_step_hours: float | None = None
    max_age_hours: float | None = None
    oi_age_hours: float | None = None
    last_event_timestamp: datetime | None = None
    lookback: int | None = None
    score: None = None
    score_state: str = SCORE_STATE_UNAVAILABLE
    manual_research_only: bool = field(default=True, init=False)
    continuous_oi_claimed: bool = field(default=False, init=False)

    @property
    def diagnostics(self) -> dict:
        return {
            "pair_id": self.pair_id,
            "evaluation_time": self.evaluation_time,
            "trusted": self.trusted,
            "derived_state": self.derived_state,
            "reasons": self.reasons,
            "reason_counts": dict(self.reason_counts),
            "raw_rows": self.raw_rows,
            "trusted_rows": self.trusted_rows,
            "trusted_events": self.trusted_events,
            "unique_events": self.unique_events,
            "duplicates": self.duplicates,
            "legacy_rows": self.legacy_rows,
            "missing_observations": self.missing_observations,
            "error_observations": self.error_observations,
            "invalid_rows": self.invalid_rows,
            "future_events": self.future_events,
            "future_collections": self.future_collections,
            "off_grid_rows": self.off_grid_rows,
            "off_grid": self.off_grid,
            "stale": self.stale,
            "status_counts": dict(self.status_counts),
            "expected_events": self.expected_events,
            "missing_events": self.missing_events,
            "coverage_pct": self.coverage_pct,
            "gap_count": self.gap_count,
            "gaps": self.gaps,
            "grid_policy_supplied": self.grid_policy_supplied,
            "grid_step_hours": self.grid_step_hours,
            "max_age_hours": self.max_age_hours,
            "oi_age_hours": self.oi_age_hours,
            "last_event_timestamp": self.last_event_timestamp,
            "lookback": self.lookback,
            "manual_research_only": self.manual_research_only,
            "continuous_oi_claimed": self.continuous_oi_claimed,
        }


def _validate_pair_for_admission(pair) -> tuple[int | None, str | None, str | None]:
    if not isinstance(pair, TradingPair):
        return None, None, REASON_INVALID_PAIR
    pair_id = getattr(pair, "pk", None)
    if pair_id is None:
        return None, None, REASON_INVALID_PAIR
    pair_state = getattr(pair, "_state", None)
    if pair_state is not None and getattr(pair_state, "adding", False):
        return None, None, REASON_INVALID_PAIR
    if not getattr(pair, "exchange_id", None):
        return pair_id, None, REASON_INVALID_PAIR
    symbol = getattr(pair, "symbol", None)
    if not isinstance(symbol, str) or not symbol.strip():
        return pair_id, None, REASON_INVALID_PAIR
    try:
        exchange = pair.exchange
    except Exception:
        return pair_id, None, REASON_INVALID_PAIR
    if exchange is None or getattr(exchange, "pk", None) is None:
        return pair_id, None, REASON_INVALID_PAIR
    exchange_state = getattr(exchange, "_state", None)
    if exchange_state is not None and getattr(exchange_state, "adding", False):
        return pair_id, None, REASON_INVALID_PAIR
    exchange_id = getattr(exchange, "exchange_id", None)
    if (
        not isinstance(exchange_id, str)
        or not exchange_id
        or exchange_id != exchange_id.strip()
        or len(exchange_id) > 32
    ):
        return pair_id, None, REASON_INVALID_PAIR
    return pair_id, exchange_id, None


def _normalize_lookback(lookback):
    if lookback is None:
        return DEFAULT_ADMISSION_LOOKBACK, None
    if isinstance(lookback, bool):
        return None, REASON_INVALID_ADMISSION_LOOKBACK
    try:
        need = int(lookback)
    except (TypeError, ValueError):
        return None, REASON_INVALID_ADMISSION_LOOKBACK
    if need <= 0 or need > MAX_ADMISSION_LOOKBACK:
        return None, REASON_INVALID_ADMISSION_LOOKBACK
    return need, None


def _normalize_positive_hours(value, default, invalid_reason):
    if value is None:
        return default, None
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None, invalid_reason
    try:
        amount = float(value)
    except (TypeError, ValueError, OverflowError):
        return None, invalid_reason
    if not math.isfinite(amount) or amount <= 0:
        return None, invalid_reason
    return amount, None


def _is_spot_symbol(symbol) -> bool:
    return isinstance(symbol, str) and ":" not in symbol


def _normalize_decimal(value) -> Decimal:
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, bool) or not isinstance(value, (Decimal, int, float)):
        raise ValueError("invalid numeric value")
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite numeric value")
        result = Decimal(repr(value))
    else:
        result = Decimal(value)
    if not result.is_finite() or result < 0:
        raise ValueError("invalid numeric value")
    return result


def _normalize_optional_decimal(value):
    if value is None:
        return None
    return _normalize_decimal(value)


def _admission_precheck(pair, lookback, evaluation_time, max_age_hours,
                        expected_step_hours):
    pair_id, pair_exchange_id, pair_reason = _validate_pair_for_admission(pair)
    reasons = []
    if pair_reason:
        reasons.append(pair_reason)
    if evaluation_time is None:
        reasons.append(REASON_MISSING_EVALUATION_TIME)
    elif not is_utc_aware(evaluation_time):
        reasons.append(REASON_INVALID_EVALUATION_TIME)
    need, lookback_reason = _normalize_lookback(lookback)
    if lookback_reason:
        reasons.append(lookback_reason)
    explicit_max_age, max_age_reason = _normalize_positive_hours(
        max_age_hours, DEFAULT_OI_MAX_AGE_HOURS, REASON_INVALID_MAX_AGE_HOURS,
    )
    if max_age_reason:
        reasons.append(max_age_reason)
    grid_step, step_reason = _normalize_positive_hours(
        expected_step_hours, None, REASON_INVALID_STEP_HOURS,
    )
    if grid_step is not None and int(round(grid_step * 3600.0)) < 1:
        grid_step = None
        step_reason = REASON_INVALID_STEP_HOURS
    if step_reason:
        reasons.append(step_reason)
    return (
        pair_id, pair_exchange_id, need, explicit_max_age, grid_step,
        expected_step_hours is not None,
        tuple(dict.fromkeys(reasons)),
    )


def _scope_rows_for_admission(rows, need):
    if len(rows) <= need:
        return list(rows)

    def sort_key(item):
        index, row = item
        identity = getattr(row, "event_timestamp", None)
        if identity is None:
            identity = getattr(row, "timestamp", None)
        if isinstance(identity, datetime):
            if identity.tzinfo is None:
                identity = identity.replace(tzinfo=dt_timezone.utc)
            return (0, identity.timestamp(), index)
        return (1, 0.0, index)

    ordered = [row for _, row in sorted(enumerate(rows), key=sort_key)]
    return ordered[-need:]


def _is_on_grid(event_time: datetime, step_hours: float) -> bool:
    if event_time.microsecond != 0:
        return False
    step_seconds = int(round(step_hours * 3600.0))
    if step_seconds <= 0:
        return False
    return int(round(event_time.timestamp())) % step_seconds == 0


def admit_oi_records(pair, rows=(), lookback: int = DEFAULT_ADMISSION_LOOKBACK,
                     evaluation_time=None, max_age_hours=None,
                     expected_step_hours=None) -> OIAdmissionResult:
    """Admit already-loaded OI-history-like rows read-only (no writes)."""
    (
        pair_id, pair_exchange_id, need, max_age_effective, grid_step,
        grid_policy_supplied, precheck_reasons,
    ) = _admission_precheck(
        pair, lookback, evaluation_time, max_age_hours, expected_step_hours,
    )
    eval_for_result = evaluation_time if isinstance(evaluation_time, datetime) else None
    raw_input = list(rows or [])
    if precheck_reasons:
        return OIAdmissionResult(
            pair_id=pair_id,
            evaluation_time=eval_for_result,
            trusted=False,
            derived_state=DERIVED_INCOMPLETE,
            reasons=precheck_reasons,
            reason_counts={reason: 1 for reason in precheck_reasons},
            raw_rows=len(raw_input),
            lookback=need,
            grid_policy_supplied=grid_policy_supplied,
            grid_step_hours=grid_step,
            max_age_hours=max_age_effective,
        )
    symbol = getattr(pair, "symbol", None)
    if _is_spot_symbol(symbol):
        return OIAdmissionResult(
            pair_id=pair_id,
            evaluation_time=eval_for_result,
            trusted=False,
            derived_state=DERIVED_NOT_APPLICABLE,
            reasons=(REASON_NOT_APPLICABLE,),
            reason_counts={REASON_NOT_APPLICABLE: 1},
            raw_rows=len(raw_input),
            lookback=need,
            grid_policy_supplied=grid_policy_supplied,
            grid_step_hours=grid_step,
            max_age_hours=max_age_effective,
        )

    rows = _scope_rows_for_admission(raw_input, need)
    if not rows:
        return OIAdmissionResult(
            pair_id=pair_id,
            evaluation_time=eval_for_result,
            trusted=False,
            derived_state=DERIVED_INCOMPLETE,
            reasons=(REASON_EMPTY_SERIES, REASON_ZERO_DENOMINATOR),
            reason_counts={
                REASON_EMPTY_SERIES: 1,
                REASON_ZERO_DENOMINATOR: 1,
            },
            raw_rows=0,
            lookback=need,
            grid_policy_supplied=grid_policy_supplied,
            grid_step_hours=grid_step,
            max_age_hours=max_age_effective,
        )

    reason_order: list[str] = []
    reason_counts: dict[str, int] = {}

    def add_reason(code: str | None) -> None:
        if not code:
            return
        if code not in reason_counts:
            reason_order.append(code)
            reason_counts[code] = 0
        reason_counts[code] += 1

    status_counts: dict[str, int] = {}
    legacy_rows = 0
    missing_observations = 0
    error_observations = 0
    invalid_rows = 0
    future_events = 0
    future_collections = 0
    off_grid_rows = 0
    duplicates = 0
    seen_identities = set()
    trusted_candidates: list[dict] = []
    mixed_scope = False

    for row in rows:
        if row is None:
            invalid_rows += 1
            add_reason(REASON_INVALID_VALUE)
            continue
        row_pair_id = getattr(row, "pair_id", None)
        if row_pair_id is not None and pair_id is not None and row_pair_id != pair_id:
            mixed_scope = True
            add_reason(REASON_MIXED_SCOPE)

        timestamp = getattr(row, "timestamp", None)
        event_ts = getattr(row, "event_timestamp", None)
        collection_ts = getattr(row, "collection_timestamp", None)
        oi = getattr(row, "open_interest", None)
        oi_usd = getattr(row, "open_interest_usd", None)
        mark_price = getattr(row, "mark_price", None)
        status = getattr(row, "status", None)
        source = getattr(row, "source_exchange", None)
        version = getattr(row, "schema_ingestion_version", None)

        if event_ts is not None:
            try:
                identity_key = (
                    row_pair_id if row_pair_id is not None else pair_id,
                    event_ts,
                )
                hash(identity_key)
            except TypeError:
                identity_key = None
            if identity_key is not None:
                if identity_key in seen_identities:
                    duplicates += 1
                else:
                    seen_identities.add(identity_key)

        is_legacy = all(
            value is None for value in (event_ts, collection_ts, source, status, version)
        )
        if is_legacy:
            legacy_rows += 1
            add_reason(REASON_LEGACY_ROW)
            continue

        if status in (STATUS_OK, STATUS_MISSING, STATUS_ERROR):
            status_counts[status] = status_counts.get(status, 0) + 1
        if status == STATUS_MISSING:
            missing_observations += 1
        elif status == STATUS_ERROR:
            error_observations += 1

        record = OIRecord(
            pair=str(pair_id),
            timestamp=timestamp,
            event_time=event_ts,
            collection_time=collection_ts,
            open_interest=oi,
            open_interest_usd=oi_usd,
            mark_price=mark_price,
            status=status,
            source_exchange=source,
            schema_ingestion_version=version,
            reason_code=getattr(row, "reason_code", None),
            detail=getattr(row, "detail", None),
            is_legacy=False,
        )
        validation = validate_oi_record(record, evaluation_time=evaluation_time)
        row_reasons = list(validation.reasons)
        source_mismatch = False
        if source is not None:
            if (
                not isinstance(source, str)
                or not source
                or source != source.strip()
                or len(source) > 32
                or source != pair_exchange_id
            ):
                source_mismatch = True
                if REASON_INVALID_SOURCE_EXCHANGE not in row_reasons:
                    row_reasons.append(REASON_INVALID_SOURCE_EXCHANGE)
        row_reasons = list(dict.fromkeys(row_reasons))
        for code in row_reasons:
            add_reason(code)

        if validation.future_event:
            future_events += 1
        if validation.future_collection:
            future_collections += 1
        if validation.event_time_valid and grid_step is not None:
            if not _is_on_grid(event_ts, grid_step):
                off_grid_rows += 1

        is_valid_trusted = bool(
            validation.trusted and not source_mismatch and not row_reasons
        )
        status_reason = (
            REASON_STATUS_MISSING
            if status == STATUS_MISSING
            else REASON_STATUS_ERROR
            if status == STATUS_ERROR
            else None
        )
        clean_observation = bool(
            status_reason is not None
            and set(row_reasons) == {status_reason}
            and not source_mismatch
        )
        if not is_valid_trusted and not clean_observation:
            invalid_rows += 1
        if is_valid_trusted:
            try:
                stored_oi = _normalize_decimal(oi)
                stored_usd = _normalize_optional_decimal(oi_usd)
                stored_mark = _normalize_optional_decimal(mark_price)
            except Exception:
                invalid_rows += 1
                add_reason(REASON_INVALID_VALUE)
            else:
                trusted_candidates.append({
                    "row": row,
                    "event_timestamp": event_ts,
                    "collection_timestamp": collection_ts,
                    "open_interest": stored_oi,
                    "open_interest_usd": stored_usd,
                    "mark_price": stored_mark,
                    "source_exchange": source,
                    "schema_ingestion_version": version,
                    "oi_id": getattr(row, "pk", None),
                })

    if duplicates:
        add_reason(REASON_DUPLICATES)
    if off_grid_rows:
        add_reason(REASON_OFF_GRID)
    if future_events:
        add_reason(REASON_FUTURE_EVENT_TIMESTAMP)
    if future_collections:
        add_reason(REASON_FUTURE_COLLECTION_TIMESTAMP)

    trusted_by_event = {}
    for candidate in trusted_candidates:
        trusted_by_event.setdefault(candidate["event_timestamp"], candidate)
    trusted_event_keys = sorted(trusted_by_event)
    unique_events = len(trusted_event_keys)
    trusted_rows = len(trusted_candidates)
    off_grid = bool(off_grid_rows)

    na_coverage = bool(
        not trusted_event_keys or off_grid or future_events or future_collections
        or mixed_scope or grid_step is None
    )
    expected_events: Any = NOT_AVAILABLE
    missing_events: Any = NOT_AVAILABLE
    coverage_pct: Any = NOT_AVAILABLE
    gaps: list[dict] = []
    if not trusted_event_keys:
        add_reason(REASON_ZERO_DENOMINATOR)
    elif grid_step is not None and not na_coverage:
        step_sec = int(round(grid_step * 3600.0))
        missing_total = 0
        for ts_a, ts_b in zip(trusted_event_keys, trusted_event_keys[1:]):
            delta_sec = (ts_b - ts_a).total_seconds()
            ratio = delta_sec / step_sec
            nearest = round(ratio)
            steps = int(nearest) if abs(ratio - nearest) <= 1e-9 else int(math.ceil(ratio))
            if steps > 1:
                missing = steps - 1
                missing_total += missing
                gaps.append({
                    "after": ts_a,
                    "before": ts_b,
                    "missing": missing,
                })
        expected_events = unique_events + missing_total
        missing_events = missing_total
        if expected_events > 0:
            coverage_pct = min(
                100.0,
                round(100.0 * unique_events / expected_events, 1),
            )
        else:
            expected_events = NOT_AVAILABLE
            missing_events = NOT_AVAILABLE
            coverage_pct = NOT_AVAILABLE
            add_reason(REASON_ZERO_DENOMINATOR)
        if gaps:
            add_reason(REASON_GAPS)

    last_event_timestamp = trusted_event_keys[-1] if trusted_event_keys else None
    oi_age_hours = None
    stale = False
    if last_event_timestamp is not None:
        oi_age_hours = (
            evaluation_time - last_event_timestamp
        ).total_seconds() / 3600.0
        if max_age_effective is not None and oi_age_hours > max_age_effective:
            stale = True
            add_reason(REASON_STALE_OI)

    reasons = tuple(reason_order)
    trusted = bool(
        trusted_candidates
        and len(trusted_candidates) == len(rows)
        and legacy_rows == 0
        and missing_observations == 0
        and error_observations == 0
        and invalid_rows == 0
        and duplicates == 0
        and future_events == 0
        and future_collections == 0
        and not off_grid
        and not mixed_scope
        and not stale
        and not gaps
        and (grid_step is None or coverage_pct == 100.0)
        and not reasons
    )

    if trusted:
        derived_state = DERIVED_TRUSTED
    elif error_observations > 0:
        derived_state = DERIVED_ERROR
    elif missing_observations > 0:
        derived_state = DERIVED_MISSING
    elif legacy_rows > 0 and not trusted_candidates:
        derived_state = DERIVED_LEGACY_UNTRUSTED
    elif (
        future_events or future_collections or off_grid or mixed_scope
        or not is_utc_aware(evaluation_time)
    ):
        derived_state = DERIVED_INCOMPLETE
    elif stale:
        derived_state = DERIVED_STALE
    elif legacy_rows > 0:
        derived_state = DERIVED_LEGACY_UNTRUSTED
    elif not trusted_event_keys:
        derived_state = DERIVED_INCOMPLETE
    elif gaps or duplicates or invalid_rows or reasons:
        derived_state = DERIVED_INCOMPLETE
    else:
        derived_state = DERIVED_UNTRUSTED

    points = ()
    admitted_rows = ()
    if trusted:
        ordered = sorted(
            trusted_candidates,
            key=lambda candidate: candidate["event_timestamp"],
        )
        points = tuple(
            OIAdmissionPoint(
                pair_id=pair_id,
                event_timestamp=candidate["event_timestamp"],
                collection_timestamp=candidate["collection_timestamp"],
                open_interest=candidate["open_interest"],
                open_interest_usd=candidate["open_interest_usd"],
                mark_price=candidate["mark_price"],
                source_exchange=candidate["source_exchange"],
                schema_ingestion_version=candidate["schema_ingestion_version"],
                oi_id=candidate["oi_id"],
            )
            for candidate in ordered
        )
        admitted_rows = tuple(candidate["row"] for candidate in ordered)

    return OIAdmissionResult(
        pair_id=pair_id,
        evaluation_time=eval_for_result,
        trusted=trusted,
        derived_state=derived_state,
        reasons=reasons,
        rows=admitted_rows,
        points=points,
        raw_rows=len(rows),
        trusted_rows=trusted_rows,
        trusted_events=unique_events,
        unique_events=unique_events,
        duplicates=duplicates,
        legacy_rows=legacy_rows,
        missing_observations=missing_observations,
        error_observations=error_observations,
        invalid_rows=invalid_rows,
        future_events=future_events,
        future_collections=future_collections,
        off_grid_rows=off_grid_rows,
        off_grid=off_grid,
        stale=stale,
        status_counts=dict(status_counts),
        reason_counts=dict(reason_counts),
        expected_events=expected_events,
        missing_events=missing_events,
        coverage_pct=coverage_pct,
        gap_count=len(gaps),
        gaps=tuple(gaps),
        grid_policy_supplied=grid_policy_supplied,
        grid_step_hours=grid_step,
        max_age_hours=max_age_effective,
        oi_age_hours=oi_age_hours,
        last_event_timestamp=last_event_timestamp,
        lookback=need,
    )


def load_admitted_oi(pair, *, evaluation_time, lookback=DEFAULT_ADMISSION_LOOKBACK,
                     max_age_hours=None, expected_step_hours=None) -> OIAdmissionResult:
    """Central read-only trusted OI-history loader/admission API (F5-3A)."""
    (
        pair_id, _pair_exchange_id, need, max_age_effective, grid_step,
        grid_policy_supplied, precheck_reasons,
    ) = _admission_precheck(
        pair, lookback, evaluation_time, max_age_hours, expected_step_hours,
    )
    eval_for_result = evaluation_time if isinstance(evaluation_time, datetime) else None
    if precheck_reasons:
        return OIAdmissionResult(
            pair_id=pair_id,
            evaluation_time=eval_for_result,
            trusted=False,
            derived_state=DERIVED_INCOMPLETE,
            reasons=precheck_reasons,
            reason_counts={reason: 1 for reason in precheck_reasons},
            lookback=need,
            grid_policy_supplied=grid_policy_supplied,
            grid_step_hours=grid_step,
            max_age_hours=max_age_effective,
        )
    symbol = getattr(pair, "symbol", None)
    if _is_spot_symbol(symbol):
        return OIAdmissionResult(
            pair_id=pair_id,
            evaluation_time=eval_for_result,
            trusted=False,
            derived_state=DERIVED_NOT_APPLICABLE,
            reasons=(REASON_NOT_APPLICABLE,),
            reason_counts={REASON_NOT_APPLICABLE: 1},
            lookback=need,
            grid_policy_supplied=grid_policy_supplied,
            grid_step_hours=grid_step,
            max_age_hours=max_age_effective,
        )
    try:
        rows_desc = list(
            OpenInterestHistory.objects.filter(pair=pair)
            .order_by("-timestamp", "-id")[:need]
        )
        rows = list(reversed(rows_desc))
    except Exception:
        return OIAdmissionResult(
            pair_id=pair_id,
            evaluation_time=eval_for_result,
            trusted=False,
            derived_state=DERIVED_UNAVAILABLE,
            reasons=(REASON_READ_UNAVAILABLE,),
            reason_counts={REASON_READ_UNAVAILABLE: 1},
            lookback=need,
            grid_policy_supplied=grid_policy_supplied,
            grid_step_hours=grid_step,
            max_age_hours=max_age_effective,
        )
    return admit_oi_records(
        pair, rows,
        lookback=need,
        evaluation_time=evaluation_time,
        max_age_hours=max_age_hours,
        expected_step_hours=expected_step_hours,
    )
