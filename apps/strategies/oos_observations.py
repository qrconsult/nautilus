"""OOS Observation Pipeline: BacktestResult OOS curve -> StrategyReturnObservation.

Research-only provenance pipeline (no DB schema changes, no lifecycle/gate bypass):

    BacktestResult.fold_results[].oos_curve
        -> source/provenance validation (B1 version + ResearchGate linked evidence)
        -> OOS-only fold/window/equity/return validation
        -> idempotent append-only StrategyReturnObservation rows

Semantics proven from the actual code (not assumed):
  * `BacktestEngine.simulate` appends `(bar.ts, equity_at_bar_close)` for bars
    starting at `trade_start_index`; `bar.ts` is `Candle.timestamp` (bar OPEN).
  * `StrategyReturnObservation` is a 1h CLOSED-bar observation (model docstring,
    B2 tests: PAPER starts entry one hour before the first observation); all B2
    lookback constants are for 1h bars (720 bars = 30 days).
  * Therefore curve open timestamp is converted to closed-bar end:
        observation.timestamp = open_ts + 1h
    and only `BacktestResult.timeframe == '1h'` is accepted. Non-1h results are
    rejected fail-closed (no hidden mixing / no fabricated hourly returns).

Observations are RESEARCH ARTIFACTS. Their creation never implies ResearchGate
approval, PASSED/ACTIVE version status, PAPER readiness or LIVE permission.
Linked FAILED/DRAFT evidence may be ingested for research, but the report
explicitly carries `research_gate_passed` / `version_status` and always sets
`research_scope='RESEARCH_ARTIFACT_ONLY'`.
"""
from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN

from django.db import IntegrityError, transaction

from apps.strategies.dsr import TRIALS_MULTIPLICITY, effective_dsr, quantize_dsr
from apps.strategies.models import (
    BacktestResult,
    StrategyReturnObservation,
    StrategyVersion,
    canonical_config_hash,
)

SUPPORTED_TIMEFRAME = "1h"
PERIOD = "1h"
TF_DELTA = timedelta(hours=1)
RETURN_MIN_EXCLUSIVE = Decimal("-1")
RETURN_MAX_EXCLUSIVE = Decimal("10")
EQUITY_MAX_DIGITS = 18
RETURN_MAX_DIGITS = 14
DECIMAL_PLACES = 8
QUANT = Decimal("0.00000001")
MAX_EQUITY = Decimal(10) ** (EQUITY_MAX_DIGITS - DECIMAL_PLACES) - QUANT
MAX_RETURN_FIELD = Decimal(10) ** (RETURN_MAX_DIGITS - DECIMAL_PLACES) - QUANT

# Required snapshot keys written by StrategyLifecycleService.link_backtest_to_version.
REQUIRED_EVIDENCE_KEYS = (
    "config_hash", "dsr", "trials", "min_dsr", "gate_passed", "gate_reason",
)
RESEARCH_SCOPE = "RESEARCH_ARTIFACT_ONLY"


@dataclass
class OOSIngestReport:
    """Structured result of processing one BacktestResult."""

    backtest_result_id: int | None = None
    strategy_version_id: str | None = None
    pair_id: int | None = None
    timeframe: str | None = None
    version_status: str | None = None
    research_gate_passed: bool | None = None
    research_scope: str = RESEARCH_SCOPE

    # source/validation counts
    source_points: int = 0          # raw oos_curve entries seen
    valid_points: int = 0           # validated unique candidate observations
    excluded_points: int = 0        # source_points - valid_points
    excluded_reasons: dict = field(default_factory=dict)
    gaps_detected: int = 0
    folds_total: int = 0
    folds_used: int = 0
    folds_skipped: int = 0
    fold_errors: dict = field(default_factory=dict)

    # persistence counts
    created: int = 0
    existing: int = 0
    conflicts: int = 0
    would_create: int = 0
    first_created_id: int | None = None
    last_created_id: int | None = None
    created_ids_sample: list = field(default_factory=list)
    dry_run: bool = False
    committed: bool = False
    fatal_errors: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.fatal_errors

    def to_dict(self) -> dict:
        result = asdict(self)
        result["ok"] = self.ok
        return result


@dataclass(frozen=True)
class _Candidate:
    timestamp: datetime
    equity_before: Decimal
    equity_after: Decimal
    net_return: Decimal
    fold_index: int
    source_open_ts: datetime


def _quantize(value: Decimal) -> Decimal:
    return value.quantize(QUANT, rounding=ROUND_HALF_EVEN)


def _to_decimal(value):
    """Finite Decimal for numbers/Decimal; reject bool, str, NaN/Inf."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        try:
            d = Decimal(str(value))
        except InvalidOperation:
            return None
    else:
        return None
    if not d.is_finite():
        return None
    return d


def _fits_field(value: Decimal, max_value: Decimal) -> bool:
    return value.is_finite() and Decimal(0) < value <= max_value


def _parse_utc_timestamp(raw):
    """Return (datetime_utc, None) or (None, reason_code)."""
    if isinstance(raw, datetime):
        if raw.tzinfo is None or raw.utcoffset() is None:
            return None, "NAIVE_TIMESTAMP"
        return raw.astimezone(timezone.utc), None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None, "INVALID_TIMESTAMP"
        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None, "INVALID_TIMESTAMP"
        if dt.tzinfo is None or dt.utcoffset() is None:
            return None, "NAIVE_TIMESTAMP"
        return dt.astimezone(timezone.utc), None
    return None, "INVALID_TIMESTAMP"


def validate_equity_return(equity_before, equity_after, net_return=None):
    """Validate finite positive equity and (optionally supplied) return.

    Returns (ok, reason_code, values_dict_or_None). `net_return` is a decimal
    FRACTION (e.g. 0.01 = +1%), strictly -1 < r < 10. If supplied it must be
    consistent with equity_after / equity_before - 1 within the 8dp storage
    tolerance; the stored value is derived from the validated equities.
    """
    eb = _to_decimal(equity_before)
    ea = _to_decimal(equity_after)
    if eb is None or ea is None:
        return False, "INVALID_EQUITY", None
    if eb <= 0 or ea <= 0:
        return False, "NON_POSITIVE_EQUITY", None
    ebq, eaq = _quantize(eb), _quantize(ea)
    if not (_fits_field(ebq, MAX_EQUITY) and _fits_field(eaq, MAX_EQUITY)):
        return False, "EQUITY_OUT_OF_RANGE", None
    computed = _quantize(eaq / ebq - Decimal(1))
    if not computed.is_finite():
        return False, "INVALID_RETURN", None
    if computed <= RETURN_MIN_EXCLUSIVE or computed >= RETURN_MAX_EXCLUSIVE:
        return False, "RETURN_OUT_OF_RANGE", None
    if abs(computed) > MAX_RETURN_FIELD:
        return False, "RETURN_OUT_OF_RANGE", None
    if net_return is not None:
        nr = _to_decimal(net_return)
        if nr is None:
            return False, "INVALID_RETURN", None
        if not math.isfinite(float(nr)):
            return False, "INVALID_RETURN", None
        nrq = _quantize(nr)
        if nrq <= RETURN_MIN_EXCLUSIVE or nrq >= RETURN_MAX_EXCLUSIVE:
            return False, "RETURN_OUT_OF_RANGE", None
        implied_after = ebq * (Decimal(1) + nrq)
        tolerance = max(
            Decimal("0.000001"), abs(ebq) * Decimal("0.00000002")
        )
        if abs(implied_after - eaq) > tolerance:
            return False, "EQUITY_RETURN_MISMATCH", None
    return True, None, {
        "equity_before": ebq,
        "equity_after": eaq,
        "net_return": computed,
    }


def compute_source_hash(strategy_version_id, backtest_result_id, timestamp,
                        equity_before, equity_after):
    """Same formula as StrategyReturnObservation.save() source_hash."""
    data = (
        str(strategy_version_id),
        str(backtest_result_id),
        timestamp.isoformat() if timestamp else "",
        str(equity_before),
        str(equity_after),
    )
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _inc(counter: Counter, code: str, n: int = 1):
    if n:
        counter[code] += n


def _raw_point_count(folds) -> int:
    if not isinstance(folds, list):
        return 0
    total = 0
    for fold in folds:
        if isinstance(fold, dict) and isinstance(fold.get("oos_curve"), list):
            total += len(fold["oos_curve"])
    return total


def _validate_source(result):
    """Validate provenance/version/RG-evidence before any fold/write work.

    Returns (context_dict, fatal_errors_list).
    """
    errors = []
    ctx = {
        "backtest_result_id": getattr(result, "pk", None),
        "strategy_version_id": None,
        "pair_id": None,
        "timeframe": getattr(result, "timeframe", None),
        "version_status": None,
        "research_gate_passed": None,
        "version": None,
        "pair": None,
        "initial_equity": None,
    }
    if result is None or getattr(result, "pk", None) is None:
        return ctx, ["MISSING_PERSISTED_BACKTEST: BacktestResult must be saved"]

    # pair / timeframe (basic fields before deeper checks)
    pair = None
    if getattr(result, "pair_id", None) is None:
        errors.append("PAIR_MISSING: BacktestResult has no pair")
    else:
        try:
            pair = result.pair
        except Exception:  # noqa: BLE001
            pair = None
        if pair is None:
            errors.append("PAIR_MISSING: TradingPair not found")
    ctx["pair"] = pair
    ctx["pair_id"] = getattr(pair, "pk", None) if pair is not None else None
    tf = str(getattr(result, "timeframe", "") or "")
    ctx["timeframe"] = tf
    if tf != SUPPORTED_TIMEFRAME:
        errors.append(
            "UNSUPPORTED_TIMEFRAME: StrategyReturnObservation period contract "
            "supports only '1h' closed bars; got %r" % tf
        )

    # version linkage
    version = None
    if getattr(result, "version_id", None) is None:
        errors.append(
            "MISSING_VERSION_LINKAGE: BacktestResult is not linked to a "
            "StrategyVersion (legacy validation_status is not evidence)"
        )
    else:
        try:
            version = StrategyVersion.objects.select_related("strategy").get(
                pk=result.version_id
            )
        except StrategyVersion.DoesNotExist:
            errors.append("VERSION_NOT_FOUND: linked StrategyVersion is missing")
    ctx["version"] = version
    if version is not None:
        ctx["strategy_version_id"] = str(version.pk)
        ctx["version_status"] = version.status

    if version is not None:
        strategy_key = getattr(getattr(version, "strategy", None), "key", None)
        if str(result.strategy) != str(strategy_key):
            errors.append(
                "STRATEGY_VERSION_MISMATCH: result.strategy=%r, version key=%r"
                % (result.strategy, strategy_key)
            )
        snapshot = version.config_snapshot if isinstance(
            version.config_snapshot, dict) else {}
        try:
            expected_hash = canonical_config_hash(snapshot)
        except Exception:  # noqa: BLE001
            expected_hash = None
        if not version.config_hash or expected_hash != version.config_hash:
            errors.append(
                "VERSION_CONFIG_HASH_MISMATCH: config_hash does not match "
                "canonical config_snapshot"
            )

        # Optional but authoritative metadata consistency when present.
        if "timeframe" in snapshot and snapshot.get("timeframe") is not None:
            if str(snapshot.get("timeframe")) != tf:
                errors.append(
                    "TIMEFRAME_CONFIG_MISMATCH: result.timeframe=%r, "
                    "version config=%r" % (tf, snapshot.get("timeframe"))
                )
        pair_symbol = str(getattr(pair, "symbol", "") or "")
        for key in ("study_pair", "pair_symbol", "symbol"):
            if key in snapshot and snapshot.get(key) not in (None, ""):
                if str(snapshot.get(key)) != pair_symbol:
                    errors.append(
                        "PAIR_CONFIG_MISMATCH: %s=%r, result pair=%r"
                        % (key, snapshot.get(key), pair_symbol)
                    )
                    break
        if "pair_id" in snapshot and snapshot.get("pair_id") is not None:
            if snapshot.get("pair_id") != getattr(pair, "pk", None):
                errors.append(
                    "PAIR_CONFIG_MISMATCH: pair_id=%r, result pair_id=%r"
                    % (snapshot.get("pair_id"), getattr(pair, "pk", None))
                )

        params = result.params if isinstance(result.params, dict) else {}
        if params.get("config_hash") and (
                str(params.get("config_hash")) != str(version.config_hash)):
            errors.append(
                "PARAMS_CONFIG_HASH_MISMATCH: result.params config_hash "
                "differs from StrategyVersion config_hash"
            )

        # ResearchGate linked evidence (written only by link_backtest_to_version).
        ev = result.validation_evidence
        if not isinstance(ev, dict) or not all(
                k in ev for k in REQUIRED_EVIDENCE_KEYS):
            errors.append(
                "MISSING_RESEARCH_GATE_EVIDENCE: linked validation_evidence "
                "with ResearchGate snapshot is required"
            )
        else:
            if str(ev.get("config_hash")) != str(version.config_hash):
                errors.append(
                    "CONFIG_HASH_MISMATCH: validation_evidence config_hash "
                    "differs from StrategyVersion config_hash"
                )
            trials = ev.get("trials")
            if (isinstance(trials, bool)
                    or trials != TRIALS_MULTIPLICITY
                    or result.deflated_sharpe_trials != TRIALS_MULTIPLICITY):
                errors.append(
                    "TRIALS_MISMATCH: evidence/result trials must equal "
                    "TRIALS_MULTIPLICITY=%d" % TRIALS_MULTIPLICITY
                )
            dsr = effective_dsr(result)
            if dsr is None:
                errors.append(
                    "EFFECTIVE_DSR_UNAVAILABLE: multiplicity DSR with "
                    "N=%d is required in linked evidence" % TRIALS_MULTIPLICITY
                )
            else:
                try:
                    ev_dsr = quantize_dsr(ev.get("dsr"))
                except Exception:  # noqa: BLE001
                    ev_dsr = None
                if ev_dsr is None or ev_dsr != dsr:
                    errors.append(
                        "DSR_EVIDENCE_MISMATCH: validation_evidence dsr does "
                        "not match effective_dsr(result)"
                    )
            gate_passed = ev.get("gate_passed")
            if not isinstance(gate_passed, bool):
                errors.append(
                    "INVALID_GATE_EVIDENCE: validation_evidence.gate_passed "
                    "must be boolean"
                )
            else:
                ctx["research_gate_passed"] = gate_passed
                expected_status = "PASSED" if gate_passed else "FAILED"
                if str(result.validation_status) != expected_status:
                    errors.append(
                        "VALIDATION_STATUS_INCONSISTENT: validation_status=%r "
                        "but gate_passed=%r"
                        % (result.validation_status, gate_passed)
                    )
                if gate_passed and (
                        result.status != "PASSED" or not result.is_oos_positive):
                    errors.append(
                        "GATE_EVIDENCE_INCONSISTENT: gate_passed=True but "
                        "result OOS status/positive flag do not match"
                    )

    # initial_equity is needed only for the first OOS bar of each fold; its
    # absence is not fatal (first points excluded, later point-to-point returns
    # are still computable) but must never be replaced with zero/1.0.
    metrics = result.metrics if isinstance(result.metrics, dict) else {}
    init = _to_decimal(metrics.get("initial_equity"))
    if init is not None and init > 0:
        initq = _quantize(init)
        if _fits_field(initq, MAX_EQUITY):
            ctx["initial_equity"] = initq

    folds = result.fold_results
    if not isinstance(folds, list) or not folds:
        errors.append("NO_FOLD_RESULTS: BacktestResult has no fold_results list")
    return ctx, errors


def _process_fold(fold, fold_index, start, end, initial_equity):
    """Validate one fold's curve; return (candidates, excluded Counter, gaps)."""
    excluded = Counter()
    candidates = []
    gaps = 0
    curve = fold.get("oos_curve")
    if not isinstance(curve, list):
        return candidates, excluded, gaps

    # 1) point syntax + UTC + hour alignment + fold test-window boundary policy
    parsed = []
    for pos, entry in enumerate(curve):
        if not isinstance(entry, (list, tuple)) or len(entry) != 2:
            _inc(excluded, "MALFORMED_POINT")
            continue
        ts, ts_err = _parse_utc_timestamp(entry[0])
        if ts_err:
            _inc(excluded, ts_err)
            continue
        # Fold boundary policy: curve timestamp is bar OPEN.
        if not (start <= ts < end and ts + TF_DELTA <= end):
            _inc(excluded, "OUTSIDE_FOLD_TEST_WINDOW")
            continue
        if ts.minute != 0 or ts.second != 0 or ts.microsecond != 0:
            _inc(excluded, "TIMESTAMP_NOT_HOUR_ALIGNED")
            continue
        eq = _to_decimal(entry[1])
        if eq is None:
            _inc(excluded, "INVALID_EQUITY")
            continue
        eqq = _quantize(eq)
        if eqq <= 0:
            _inc(excluded, "NON_POSITIVE_EQUITY")
            continue
        if not _fits_field(eqq, MAX_EQUITY):
            _inc(excluded, "EQUITY_OUT_OF_RANGE")
            continue
        parsed.append({"ts": ts, "equity": eqq, "pos": pos})

    # 2) duplicate timestamps: ambiguous -> exclude ALL occurrences
    counts = Counter(p["ts"] for p in parsed)
    unique = []
    for p in parsed:
        if counts[p["ts"]] > 1:
            _inc(excluded, "DUPLICATE_TIMESTAMP")
        else:
            unique.append(p)
    unique.sort(key=lambda p: p["ts"])

    if not unique:
        return candidates, excluded, gaps

    # 3) cadence evidence: reject fold if multiple points exist but none are
    # adjacent at 1h (e.g. 4h curve mislabeled as 1h / unsupported cadence).
    if len(unique) >= 2:
        diffs = [b["ts"] - a["ts"] for a, b in zip(unique, unique[1:])]
        if not any(d == TF_DELTA for d in diffs):
            for _p in unique:
                _inc(excluded, "TIMEFRAME_SPACING_MISMATCH")
            return candidates, excluded, gaps

    prev = None
    for p in unique:
        if prev is None:
            if p["ts"] == start:
                if initial_equity is None:
                    _inc(excluded, "MISSING_INITIAL_EQUITY")
                else:
                    ok, code, vals = validate_equity_return(
                        initial_equity, p["equity"]
                    )
                    if ok:
                        candidates.append(_Candidate(
                            timestamp=p["ts"] + TF_DELTA,
                            equity_before=vals["equity_before"],
                            equity_after=vals["equity_after"],
                            net_return=vals["net_return"],
                            fold_index=fold_index,
                            source_open_ts=p["ts"],
                        ))
                    else:
                        _inc(excluded, code)
            else:
                # Curve starts later than test_start: no prior OOS equity for
                # this bar; never assume initial_equity across missing bars.
                _inc(excluded, "MISSING_PRIOR_BAR")
            prev = p
            continue

        diff = p["ts"] - prev["ts"]
        if diff == TF_DELTA:
            ok, code, vals = validate_equity_return(
                prev["equity"], p["equity"]
            )
            if ok:
                candidates.append(_Candidate(
                    timestamp=p["ts"] + TF_DELTA,
                    equity_before=vals["equity_before"],
                    equity_after=vals["equity_after"],
                    net_return=vals["net_return"],
                    fold_index=fold_index,
                    source_open_ts=p["ts"],
                ))
            else:
                _inc(excluded, code)
        elif diff > TF_DELTA:
            # Missing bars: return across gap is not a 1h return. Exclude this
            # point, never treat the gap as zero; it becomes the baseline for
            # the next 1h bar.
            _inc(excluded, "GAP_IN_OOS_CURVE")
            gaps += 1
        else:
            _inc(excluded, "TIMESTAMP_ORDER_ERROR")
        prev = p
    return candidates, excluded, gaps


def _existing_matches(candidate, existing, result, version):
    if existing.strategy_version_id != version.pk:
        return False
    if existing.pair_id != result.pair_id:
        return False
    if existing.period != PERIOD:
        return False
    if existing.backtest_result_id != result.pk:
        return False
    if (existing.net_return != candidate.net_return
            or existing.equity_before != candidate.equity_before
            or existing.equity_after != candidate.equity_after):
        return False
    expected_hash = compute_source_hash(
        existing.strategy_version_id, existing.backtest_result_id,
        existing.timestamp, existing.equity_before, existing.equity_after,
    )
    return existing.source_hash == expected_hash


def ingest_oos_observations(result: BacktestResult, *, dry_run: bool = False
                            ) -> OOSIngestReport:
    """Validate OOS curve(s) of one BacktestResult and append observations.

    Idempotent: rerunning on the same BacktestResult returns existing=N,
    created=0 and never updates/deletes rows. Conflicting existing observation
    (same unique key but different provenance/values) fails closed with no
    writes. `dry_run=True` performs all validation and returns would_create.
    """
    report = OOSIngestReport(dry_run=bool(dry_run))
    if result is not None:
        report.backtest_result_id = getattr(result, "pk", None)
        report.timeframe = getattr(result, "timeframe", None)

    # Sealed canonical results must go through the canonical writer (obs-v2),
    # never through the legacy per-fold legacy writer.
    if result is not None and getattr(result, "sealed_at", None) is not None:
        from apps.strategies.oos_provenance import (
            ProvenanceError, write_canonical_observations,
        )
        try:
            wr = write_canonical_observations(result)
        except ProvenanceError as exc:
            report.fatal_errors = [exc.code]
            return report
        report.strategy_version_id = str(result.version_id)
        report.pair_id = result.pair_id
        report.version_status = getattr(result.version, "status", None)
        report.research_gate_passed = bool(
            (result.validation_evidence or {}).get("gate_passed"))
        report.research_scope = "CANONICAL_SEALED"
        report.source_points = wr["source_points"]
        report.valid_points = wr["created"] + wr["existing"]
        report.excluded_points = 0
        report.created = wr["created"]
        report.existing = wr["existing"]
        report.committed = True
        report.created_ids_sample = list(wr.get("created_ids") or [])
        return report

    ctx, fatal = _validate_source(result)
    report.strategy_version_id = ctx.get("strategy_version_id")
    report.pair_id = ctx.get("pair_id")
    report.version_status = ctx.get("version_status")
    report.research_gate_passed = ctx.get("research_gate_passed")
    report.backtest_result_id = ctx.get("backtest_result_id")
    report.timeframe = ctx.get("timeframe")
    if fatal:
        report.fatal_errors = fatal
        return report

    version = ctx["version"]
    folds = result.fold_results

    # Parse fold windows first (domestic boundary policy).
    parsed_folds = []
    errors = Counter()
    excluded = Counter()
    raw_points = 0
    for idx, fold in enumerate(folds):
        if not isinstance(fold, dict):
            _inc(errors, "INVALID_FOLD")
            continue
        curve = fold.get("oos_curve")
        if curve is None:
            _inc(errors, "MISSING_OOS_CURVE")
            continue
        if not isinstance(curve, list):
            _inc(errors, "INVALID_OOS_CURVE")
            continue
        raw_points += len(curve)
        if len(curve) == 0:
            _inc(errors, "EMPTY_OOS_CURVE")
            continue
        start, err_s = _parse_utc_timestamp(fold.get("test_start"))
        end, err_e = _parse_utc_timestamp(fold.get("test_end"))
        if err_s or err_e or end <= start:
            _inc(errors, "INVALID_FOLD_WINDOW")
            _inc(excluded, "INVALID_FOLD_WINDOW", len(curve))
            continue
        parsed_folds.append({
            "index": idx, "fold": fold, "start": start, "end": end,
        })

    report.source_points = raw_points
    report.folds_total = len(folds)
    report.folds_skipped = len(folds) - len(parsed_folds)
    report.fold_errors = dict(sorted(errors.items()))

    # Overlapping fold windows are invalid for OOS (double counting/reset).
    parsed_folds.sort(key=lambda f: (f["start"], f["end"], f["index"]))
    overlaps = []
    prev_end = None
    for f in parsed_folds:
        if prev_end is not None and f["start"] < prev_end:
            overlaps.append((f["index"], f["start"], f["end"]))
        if prev_end is None or f["end"] > prev_end:
            prev_end = f["end"]
    if overlaps:
        report.fatal_errors = [
            "OVERLAPPING_FOLD_WINDOWS: %d overlapping fold window(s) "
            "(fail-closed: no observations written)" % len(overlaps)
        ]
        report.valid_points = 0
        report.excluded_points = raw_points
        report.excluded_reasons = {"OVERLAPPING_FOLD_WINDOWS": raw_points}
        report.folds_skipped = len(folds) - len(parsed_folds) + len(overlaps)
        return report

    initial_equity = ctx["initial_equity"]
    all_candidates = []
    gaps = 0
    folds_used = 0
    for f in parsed_folds:
        cands, excl, fold_gaps = _process_fold(
            f["fold"], f["index"], f["start"], f["end"], initial_equity,
        )
        if f["fold"].get("oos_curve"):
            folds_used += 1
        all_candidates.extend(cands)
        excluded.update(excl)
        gaps += fold_gaps

    # Cross-fold duplicate timestamps (defence in depth; non-overlapping wins
    # normally makes this unreachable). Ambiguous timestamps are all excluded.
    ts_counts = Counter(c.timestamp for c in all_candidates)
    if any(count > 1 for count in ts_counts.values()):
        kept = []
        for c in all_candidates:
            if ts_counts[c.timestamp] > 1:
                _inc(excluded, "DUPLICATE_TIMESTAMP")
            else:
                kept.append(c)
        all_candidates = kept

    all_candidates.sort(key=lambda c: c.timestamp)
    report.valid_points = len(all_candidates)
    report.excluded_points = raw_points - report.valid_points
    report.excluded_reasons = dict(sorted(excluded.items()))
    report.gaps_detected = gaps
    report.folds_used = folds_used

    # DR-08/OOS-04: legacy/unsealed/incomplete results must never create
    # StrategyReturnObservation rows. They remain RESEARCH_ARTIFACT_ONLY
    # quarantine/report metadata; trusted writes go exclusively through the
    # sealed canonical writer (obs-v2).
    report.committed = False
    report.created = 0
    report.existing = 0
    report.conflicts = 0
    report.would_create = 0
    report.fatal_errors = [
        "LEGACY_OR_UNSEALED_SOURCE: unsealed/legacy result receives 0 "
        "observations (RESEARCH_ARTIFACT_ONLY quarantine); seal canonical "
        "wf-oos-v2 evidence for trusted obs-v2 writes."
    ]
    return report
