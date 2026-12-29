"""Strict B2 observation query contract.

All B2/PAPER reads go through ``load_b2_window`` (or the legacy wrappers that
delegate to it): pair_id mandatory, period='1h', one validated sealed source
result with B2_ELIGIBLE classification, explicit ``now_utc``, exact calendar
grid (up to 720h), continuity, no mixed sources/tiers/pairs, future/stale
fail-closed. Math M2-M5 is unchanged.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from apps.strategies.models import (
    BacktestResult, StrategyReturnObservation, StrategyVersion,
)
from apps.strategies.oos_contract import (
    CURVE_EXECUTABLE_ACCOUNT, CURVE_NORMALIZED_INDEX, NUMERIC_D1, NUMERIC_D2,
    OBS_SCHEMA_VERSION, PROTOCOL_APPROVED_FOR_B2, PROTOCOL_P2, TRUST_B2,
    TRUST_PAPER_LAUNCH, TRUST_PAPER_RESEARCH, ContractError,
    MissingNowUtcError, build_gate_settings_snapshot, closed_candle_cutoff,
    compute_observation_source_hash_v2, expected_grid, parse_utc_timestamp,
    protocol_b2_eligible, validate_evidence_timestamps_v2,
    validate_freshness_v2,
)

# Mirrors portfolio_alloc.MIN_COMMON_OBSERVATIONS without creating an import
# cycle (portfolio_alloc uses this loader).
MIN_COMMON_OBSERVATIONS = 30
MAX_WINDOW_HOURS = 720

# Sentinel: omitted window_hours means "default math/PAPER snapshot" mode:
# take the actual contiguous valid window up to 720h (>= 30), full_720=False
# for short contiguous history. An explicit window_hours is exact.
_AUTO_WINDOW = object()


class B2QueryError(ContractError):
    pass


@dataclass
class B2Window:
    strategy_version_id: object
    pair_id: int
    period: str
    end_ts: datetime
    window_hours: int
    timestamps: list = field(default_factory=list)
    values: list = field(default_factory=list)
    source_result_id: int | None = None
    canonical_oos_hash: str = ""
    tier: str = ""
    coverage: str = "COMPLETE"
    full_720: bool = False
    requested_window_hours: int | None = None
    curve_semantics: str = ""


@dataclass(frozen=True)
class B2Scope:
    pair_id: int
    period: str
    source_result_id: int | None = None


def _resolve_settings(settings):
    """Read-only default settings for legacy callers (no get_or_create write)."""
    if settings is not None:
        return settings
    from apps.accounts.models import SystemGlobalSettings

    row = SystemGlobalSettings.objects.order_by("pk").first()
    if row is not None:
        return row
    # Unsaved model with field defaults: read-only fallback, no DB side effect.
    return SystemGlobalSettings()


def _approved_protocols(settings=None):
    """Approved protocol registry; P2 default, P1 never implicitly approved."""
    if settings is not None:
        if isinstance(settings, dict):
            vals = settings.get("approved_protocols")
            if vals:
                return set(vals)
        else:
            vals = getattr(settings, "approved_protocols", None)
            if vals:
                return set(vals)
    return {PROTOCOL_P2}


def _current_settings_dict(settings) -> dict:
    if settings is None:
        return {}
    if isinstance(settings, dict):
        return settings
    fields = (
        "min_deflated_sharpe", "min_oos_trades", "max_oos_drawdown_pct",
        "research_max_age_days", "require_research_approval", "strategy_mode",
    )
    return {f: getattr(settings, f, None) for f in fields}


def resolve_b2_scope(strategy_version_id, *, pair_id=None, period="1h",
                     source_result_id=None) -> B2Scope:
    """Resolve pair/timeframe/source for legacy callers that pass pair_id=None.

    If the version/observations have exactly one pair_id it is used explicitly;
    multiple pairs or none fail closed (no implicit pair=None fallback).
    """
    if strategy_version_id is None:
        raise B2QueryError("VERSION_ID_REQUIRED")
    if period != "1h":
        raise B2QueryError("UNSUPPORTED_PERIOD", "period must be '1h'")
    obs_pair_ids = set(
        StrategyReturnObservation.objects.filter(
            strategy_version_id=strategy_version_id, period=period,
        ).values_list("pair_id", flat=True)
    )
    sealed_results = BacktestResult.objects.filter(
        version_id=strategy_version_id,
        evidence_schema_version="wf-oos-v2-evidence",
        sealed_at__isnull=False,
    )
    sealed_pair_ids = set(sealed_results.values_list("pair_id", flat=True))
    resolved_pair = pair_id
    if resolved_pair is None:
        all_pairs = obs_pair_ids | sealed_pair_ids
        if not all_pairs:
            raise B2QueryError("PAIR_ID_REQUIRED", "pair_id is mandatory")
        if len(all_pairs) > 1:
            raise B2QueryError(
                "PAIR_ID_AMBIGUOUS",
                "multiple pairs on version; pair_id must be explicit",
            )
        resolved_pair = next(iter(all_pairs))
    sealed_timeframes = set(
        sealed_results.filter(pair_id=resolved_pair).values_list(
            "timeframe", flat=True)
    )
    if sealed_timeframes and sealed_timeframes != {period}:
        raise B2QueryError(
            "TIMEFRAME_MISMATCH",
            "sealed source timeframe does not match required period",
        )
    resolved_source = source_result_id
    if resolved_source is None:
        source_ids = set(
            StrategyReturnObservation.objects.filter(
                strategy_version_id=strategy_version_id,
                pair_id=resolved_pair,
                period=period,
            ).values_list("backtest_result_id", flat=True)
        )
        if len(source_ids) == 1:
            resolved_source = next(iter(source_ids))
        elif not source_ids:
            sealed_ids = set(
                sealed_results.filter(
                    pair_id=resolved_pair, timeframe=period,
                ).values_list("pk", flat=True)
            )
            if len(sealed_ids) == 1:
                resolved_source = next(iter(sealed_ids))
    return B2Scope(
        pair_id=resolved_pair, period=period, source_result_id=resolved_source,
    )


def _result_eligibility(result: BacktestResult, version: StrategyVersion,
                         now_utc: datetime, settings, approved_protocols=None):
    """Return (ok, code, tier). Strict provenance/trust check on a source result."""
    if now_utc is None:
        raise MissingNowUtcError()
    settings = _resolve_settings(settings)
    settings_dict = _current_settings_dict(settings)
    if not settings_dict:
        return False, "SETTINGS_UNAVAILABLE", ""
    # Legacy/quarantine: no sealed canonical evidence
    if (not result.evidence_schema_version
            or result.evidence_schema_version != "wf-oos-v2-evidence"
            or result.sealed_at is None
            or not result.canonical_oos_hash
            or not result.evidence_hash
            or not result.manifest_hash
            or result.curve_semantics not in (
                CURVE_NORMALIZED_INDEX, CURVE_EXECUTABLE_ACCOUNT)):
        return False, "LEGACY_OR_UNSEALED_SOURCE", ""
    if result.version_id != version.pk or result.strategy != version.strategy.key:
        return False, "SOURCE_VERSION_MISMATCH", ""
    if result.timeframe != "1h":
        return False, "UNSUPPORTED_TIMEFRAME", ""
    # Re-verify full sealed provenance/hashes from the stored result; a forged
    # or tampered canonical hash/evidence must never pass the loader.
    from apps.strategies.oos_provenance import verify_sealed_result
    sealed_ok, sealed_errors = verify_sealed_result(result)
    if not sealed_ok:
        return False, "SEALED_EVIDENCE_INVALID", ""
    ev = result.validation_evidence if isinstance(result.validation_evidence, dict) else {}
    if (result.validation_status != "PASSED"
            or ev.get("gate_passed") is not True
            or result.status != "PASSED"
            or not result.is_oos_positive
            or version.status not in ("PASSED", "ACTIVE")):
        return False, "GATE_OR_VERSION_NOT_ELIGIBLE", ""
    if str(ev.get("config_hash")) != str(version.config_hash):
        return False, "CONFIG_HASH_MISMATCH", ""
    if ev.get("canonical_oos_hash") and ev.get("canonical_oos_hash") != result.canonical_oos_hash:
        return False, "EVIDENCE_HASH_MISMATCH", ""
    # Current protected settings must match the sealed snapshot.
    current_snapshot = build_gate_settings_snapshot(settings)
    sealed_snapshot = result.gate_settings_snapshot if isinstance(
        result.gate_settings_snapshot, dict) else {}
    for key in (
        "min_deflated_sharpe", "min_oos_trades", "max_oos_drawdown_pct",
        "research_max_age_days", "require_research_approval",
        "trials_multiplicity", "dsr_contract_version", "gate_engine_version",
        "dsr_impl_hash",
    ):
        if sealed_snapshot.get(key) != current_snapshot.get(key):
            return False, "PROTECTED_SETTINGS_MISMATCH", ""
    ts_ok, ts_code, _ = validate_evidence_timestamps_v2(
        result.sealed_at, ev.get("evaluated_at"), now_utc)
    if not ts_ok:
        return False, ts_code or "EVIDENCE_TIMESTAMP_INVALID", ""
    proto_ok, proto_code = protocol_b2_eligible(
        result.protocol_version,
        result.multiplicity_contract.get("protocol_eligibility_status")
        if isinstance(result.multiplicity_contract, dict) else None,
        result.multiplicity_contract.get("multiplicity_approval_status")
        if isinstance(result.multiplicity_contract, dict) else None,
        approved_protocols=(approved_protocols
                            if approved_protocols is not None
                            else _approved_protocols(settings)),
    )
    if not proto_ok:
        return False, proto_code or "PROTOCOL_NOT_ELIGIBLE", ""
    mc = result.multiplicity_contract if isinstance(
        result.multiplicity_contract, dict) else {}
    numeric_ok = (
        result.numeric_contract in (NUMERIC_D1, NUMERIC_D2)
        and mc.get("numeric_contract_approval_status") == "APPROVED"
    )
    if not numeric_ok:
        return False, "NUMERIC_CONTRACT_NOT_APPROVED", ""
    max_age = settings_dict.get("research_max_age_days")
    fresh_ok, fresh_code = validate_freshness_v2(
        result.data_end, now_utc, max_age)
    if not fresh_ok:
        # Future/invalid data is reject, not merely stale
        return False, fresh_code or "STALE_DATA", ""
    return True, None, TRUST_B2


def _is_finite_decimal(value) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def load_b2_window(
    *,
    strategy_version_id,
    pair_id,
    period="1h",
    end_ts=None,
    window_hours=_AUTO_WINDOW,
    source_result_id=None,
    now_utc,
    settings=None,
    approved_protocols=None,
    allow_research=False,
    allow_research_window=False,
):
    """Load a validated B2 window; fail-closed on any contract violation.

    ``window_hours`` omitted/None: default math/PAPER snapshot mode, actual
    contiguous valid window up to 720h ending at ``end_ts`` or latest valid
    timestamp, min 30 common observations; returns actual window_hours and
    ``full_720`` flag. Explicit ``window_hours`` is exact: if it exceeds the
    actual contiguous history it fails unless ``allow_research_window=True``
    (research 30..720h; clamped to actual contiguous history >= 30).
    """
    if now_utc is None:
        raise MissingNowUtcError()
    if pair_id is None:
        raise B2QueryError("PAIR_ID_REQUIRED", "pair_id is mandatory")
    if strategy_version_id is None:
        raise B2QueryError("VERSION_ID_REQUIRED")
    if period != "1h":
        raise B2QueryError("UNSUPPORTED_PERIOD", "period must be '1h'")
    settings = _resolve_settings(settings)

    auto_window = window_hours is _AUTO_WINDOW or window_hours is None
    requested = None
    if not auto_window:
        if isinstance(window_hours, bool) or not isinstance(window_hours, int):
            raise B2QueryError("INVALID_WINDOW_HOURS")
        requested = window_hours
        if requested <= 0 or requested > MAX_WINDOW_HOURS:
            raise B2QueryError("INVALID_WINDOW_HOURS")
        if requested < MIN_COMMON_OBSERVATIONS:
            raise B2QueryError(
                "INSUFFICIENT_WINDOW",
                "window_hours < MIN_COMMON_OBSERVATIONS",
            )
        if requested < MAX_WINDOW_HOURS and not allow_research_window:
            raise B2QueryError(
                "INCOMPLETE_720_WINDOW", "short window requires research flag")

    now = parse_utc_timestamp(now_utc)
    cutoff = closed_candle_cutoff(now, period=period)
    try:
        version = StrategyVersion.objects.select_related("strategy").get(
            pk=strategy_version_id)
    except StrategyVersion.DoesNotExist:
        raise B2QueryError("VERSION_NOT_FOUND")
    if version.status not in ("PASSED", "ACTIVE"):
        raise B2QueryError("VERSION_NOT_PASSED_OR_ACTIVE")

    base_qs = StrategyReturnObservation.objects.filter(
        strategy_version_id=version.pk, pair_id=pair_id, period=period,
    )
    if source_result_id is not None:
        base_qs = base_qs.filter(backtest_result_id=source_result_id)
    all_rows = list(base_qs.order_by("timestamp", "id"))
    if not all_rows:
        raise B2QueryError("NO_VALIDATED_OBSERVATIONS")
    legacy_rows = [
        o for o in all_rows
        if o.observation_schema_version != OBS_SCHEMA_VERSION
    ]
    obs_all = [
        o for o in all_rows
        if o.observation_schema_version == OBS_SCHEMA_VERSION
    ]
    if not obs_all:
        raise B2QueryError("NO_VALIDATED_OBSERVATIONS")
    if legacy_rows:
        raise B2QueryError(
            "MIXED_PROVENANCE",
            "legacy/quarantine rows mixed with obs-v2 observations",
        )
    source_ids = {o.backtest_result_id for o in obs_all}
    if len(source_ids) != 1:
        raise B2QueryError(
            "MIXED_SOURCES", "multiple source results in version/pair")
    result_id = next(iter(source_ids))
    result = BacktestResult.objects.filter(pk=result_id).select_related(
        "pair", "version").first()
    if result is None:
        raise B2QueryError("SOURCE_RESULT_NOT_FOUND")
    if result.version_id != version.pk:
        raise B2QueryError("SOURCE_VERSION_MISMATCH")
    if result.strategy != version.strategy.key:
        raise B2QueryError("SOURCE_VERSION_MISMATCH")
    if result.pair_id != pair_id:
        raise B2QueryError("PAIR_SCOPE_MISMATCH")
    if result.timeframe != period:
        raise B2QueryError("TIMEFRAME_MISMATCH")
    ok, code, tier = _result_eligibility(
        result, version, now, settings,
        approved_protocols=approved_protocols)
    if not ok:
        raise B2QueryError(code or "SOURCE_NOT_ELIGIBLE")
    if tier != TRUST_B2 and not allow_research:
        raise B2QueryError("TIER_NOT_B2_ELIGIBLE", tier)

    from apps.strategies.oos_provenance import (
        _fold_manifest, build_canonical_from_result,
    )
    canonical = build_canonical_from_result(
        result, curve_semantics=result.curve_semantics)
    fold_ranges = [
        (parse_utc_timestamp(f["test_start"]),
         parse_utc_timestamp(f["test_end"]), f["fold_curve_hash"])
        for f in _fold_manifest(result, canonical)
    ]

    def _expected_fold_hash(ts_utc):
        for start, end, h in fold_ranges:
            if start < ts_utc <= end:
                return h
        return ""

    # Future observations fail closed (never silently ignored).
    for o in obs_all:
        ts = o.timestamp
        if ts is None or ts.tzinfo is None or ts.utcoffset() is None:
            raise B2QueryError("INVALID_OBSERVATION_TIMESTAMP")
        ts_utc = ts.astimezone(timezone.utc)
        if ts_utc > cutoff or ts_utc > now:
            raise B2QueryError(
                "FUTURE_OBSERVATION", "future/missing observation timestamp")
        if result.data_end is not None and ts_utc > result.data_end:
            raise B2QueryError(
                "OBSERVATION_AFTER_DATA_END",
                "observation timestamp exceeds sealed data_end")
        if o.fold_curve_hash != _expected_fold_hash(ts_utc):
            raise B2QueryError(
                "OBSERVATION_FOLD_HASH_MISMATCH",
                "observation fold_curve_hash does not match sealed fold")
        expected_source_hash = compute_observation_source_hash_v2(
            version_id=o.strategy_version_id,
            backtest_result_id=o.backtest_result_id,
            pair_id=o.pair_id,
            timestamp=o.timestamp,
            period=o.period,
            equity_before=o.equity_before,
            equity_after=o.equity_after,
            net_return=o.net_return,
            canonical_oos_hash=o.canonical_oos_hash,
            fold_curve_hash=o.fold_curve_hash,
            source_evidence_hash=o.source_evidence_hash,
        )
        if o.source_hash != expected_source_hash:
            raise B2QueryError(
                "OBSERVATION_SOURCE_HASH_MISMATCH",
                "observation source_hash is not canonical")

    by_ts = {}
    for o in obs_all:
        ts = o.timestamp.astimezone(timezone.utc)
        if ts in by_ts:
            raise B2QueryError("DUPLICATE_TIMESTAMP")
        if ts.minute or ts.second or ts.microsecond:
            raise B2QueryError(
                "OBSERVATION_NOT_HOUR_ALIGNED",
                "observation timestamp must be hour-aligned",
            )
        if o.canonical_oos_hash != result.canonical_oos_hash:
            raise B2QueryError("PROVENANCE_HASH_MISMATCH")
        if (not o.source_evidence_hash
                or o.source_evidence_hash != result.evidence_hash):
            raise B2QueryError("SOURCE_EVIDENCE_MISMATCH")
        if not o.fold_curve_hash or len(o.fold_curve_hash) != 64:
            raise B2QueryError("PROVENANCE_HASH_MISMATCH")
        if (o.net_return is None or o.equity_before is None
                or o.equity_after is None
                or not _is_finite_decimal(o.net_return)
                or not _is_finite_decimal(o.equity_before)
                or not _is_finite_decimal(o.equity_after)
                or o.equity_before <= 0 or o.equity_after <= 0):
            raise B2QueryError("INVALID_OBSERVATION")
        if o.net_return <= Decimal("-1") or o.net_return >= Decimal("10"):
            raise B2QueryError("INVALID_OBSERVATION")
        by_ts[ts] = o

    latest_ts = max(by_ts)
    if end_ts is not None:
        end = parse_utc_timestamp(end_ts).astimezone(timezone.utc)
        if end.minute or end.second or end.microsecond:
            raise B2QueryError("END_TS_NOT_HOUR_ALIGNED")
        if end > cutoff:
            raise B2QueryError("END_TS_IN_FUTURE")
    else:
        end = latest_ts
    if end.minute or end.second or end.microsecond:
        raise B2QueryError("END_TS_NOT_HOUR_ALIGNED")

    # Actual contiguous valid run ending at `end`, cap at MAX_WINDOW_HOURS.
    run_len = 0
    cursor = end
    step = timedelta(hours=1)
    while run_len < MAX_WINDOW_HOURS and cursor in by_ts:
        run_len += 1
        cursor -= step

    if auto_window:
        if run_len < MIN_COMMON_OBSERVATIONS:
            raise B2QueryError(
                "INSUFFICIENT_WINDOW",
                f"actual contiguous window {run_len}h < "
                f"MIN_COMMON_OBSERVATIONS={MIN_COMMON_OBSERVATIONS}",
            )
        actual = min(run_len, MAX_WINDOW_HOURS)
    else:
        if requested > run_len:
            if allow_research_window and run_len >= MIN_COMMON_OBSERVATIONS:
                # explicit research window may be clamped to actual available
                # contiguous history (30..720h); never extends grid with holes.
                actual = min(run_len, MAX_WINDOW_HOURS)
            else:
                if requested == MAX_WINDOW_HOURS and not allow_research_window:
                    raise B2QueryError(
                        "INCOMPLETE_720_WINDOW",
                        f"requested {requested}h > contiguous {run_len}h",
                    )
                raise B2QueryError(
                    "INCOMPLETE_WINDOW",
                    f"requested {requested}h > contiguous {run_len}h",
                )
        else:
            actual = requested

    if actual < MIN_COMMON_OBSERVATIONS:
        raise B2QueryError(
            "INSUFFICIENT_WINDOW",
            f"window_hours {actual} < MIN_COMMON_OBSERVATIONS="
            f"{MIN_COMMON_OBSERVATIONS}",
        )
    full_720 = actual == MAX_WINDOW_HOURS
    grid = [end - step * i for i in range(actual - 1, -1, -1)]
    values = []
    timestamps = []
    for ts in grid:
        o = by_ts.get(ts)
        if o is None:
            raise B2QueryError("INCOMPLETE_WINDOW", "missing hourly timestamp")
        values.append(o.net_return)
        timestamps.append(ts)
    return B2Window(
        strategy_version_id=version.pk, pair_id=pair_id, period=period,
        end_ts=end, window_hours=actual, timestamps=timestamps,
        values=values, source_result_id=result_id,
        canonical_oos_hash=result.canonical_oos_hash, tier=tier,
        coverage="COMPLETE", full_720=full_720,
        requested_window_hours=requested,
        curve_semantics=result.curve_semantics or "",
    )
