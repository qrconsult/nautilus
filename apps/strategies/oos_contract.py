"""Canonical OOS/provenance/trust contract (OOS remediation Rev.3, slice 1).

Pure, deterministic contract helpers; no DB writes, no threshold/DSR/B1/B2 math
changes. New code paths use schema versions wf-oos-v2/obs-v2; legacy rows remain
quarantined research artifacts (missing canonical provenance).
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from uuid import UUID

OOS_SCHEMA_VERSION = "wf-oos-v2"
EVIDENCE_SCHEMA_VERSION = "wf-oos-v2-evidence"
OBS_SCHEMA_VERSION = "obs-v2"
SEGMENTS_SCHEMA_VERSION = "oos-segments-v2"
SEGMENT_AGGREGATION_POLICY = "NO_CROSS_GAP_AGGREGATION"
STRATEGY_CONFIG_SCHEMA = "strategy-config-v2"

CURVE_NORMALIZED_INDEX = "NORMALIZED_WALK_FORWARD_RETURN_INDEX"
CURVE_EXECUTABLE_ACCOUNT = "EXECUTABLE_CONTINUOUS_ACCOUNT"
CURVE_SEMANTICS = (CURVE_NORMALIZED_INDEX, CURVE_EXECUTABLE_ACCOUNT)

PROTOCOL_P1 = "P1_ROLLING_ADAPTIVE"
PROTOCOL_P2 = "P2_FROZEN_TRAIN_CONTIGUOUS_V2"
PROTOCOL_P3 = "P3_SEQUENTIAL_DISJOINT_V2"
PROTOCOL_P4 = "P4_CPCV_PURGED_V2"
PROTOCOL_APPROVED_FOR_B2 = "APPROVED_FOR_B2"
PROTOCOL_PENDING = "PENDING_MATH_APPROVAL"
PROTOCOL_NOT_ELIGIBLE = "PROTOCOL_NOT_B2_ELIGIBLE"

MULTIPLICITY_PENDING = "PENDING_MATH_APPROVAL"
MULTIPLICITY_APPROVED_776 = "APPROVED_WITH_776"
MULTIPLICITY_APPROVED_NEW = "APPROVED_NEW_CONTRACT"
NUMERIC_D1 = "float_sim+canonical_decimal_boundary_v2"
NUMERIC_D2 = "decimal_engine_v2"

TRUST_RESEARCH = "RESEARCH_ARTIFACT_ONLY"
TRUST_VALIDATED = "VALIDATED_RESEARCH"
TRUST_B2 = "B2_ELIGIBLE"
TRUST_PAPER_RESEARCH = "PAPER_RESEARCH_SIMULATION"
TRUST_PAPER_LAUNCH = "PAPER_LAUNCH_ELIGIBLE"

PAPER_MODE_RESEARCH = "RESEARCH_ONLY"
PAPER_MODE_LAUNCH = "LAUNCH"

PERIODS = ("1h",)
PERIOD_DELTA = {"1h": timedelta(hours=1)}

QUANT = Decimal("0.00000001")
EQUITY_MAX_DIGITS = 18
RETURN_MAX_DIGITS = 14
DECIMAL_PLACES = 8
MAX_EQUITY = Decimal(10) ** (EQUITY_MAX_DIGITS - DECIMAL_PLACES) - QUANT
MAX_RETURN_FIELD = Decimal(10) ** (RETURN_MAX_DIGITS - DECIMAL_PLACES) - QUANT
ZERO = Decimal("0.00000000")
EQUITY_QUANTUM = Decimal("0.00000001")


class ContractError(ValueError):
    """Base canonical OOS contract error."""

    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(f"{code}: {message}" if message else code)


class CanonicalSerializationError(ContractError):
    pass


class CanonicalCurveError(ContractError):
    pass


class MissingNowUtcError(ContractError):
    def __init__(self, message: str = "now_utc is required"):
        super().__init__("MISSING_NOW_UTC", message)


# ---------------------------------------------------------------------------
# Canonical JSON / hashing
# ---------------------------------------------------------------------------

def _canonical_string(value: str) -> str:
    return unicodedata.normalize("NFC", value)


def _canonical_datetime(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise CanonicalSerializationError("NAIVE_TIMESTAMP", "timestamp must be UTC-aware")
    utc = value.astimezone(timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def canonical_decimal_str(value: Decimal, places: int = DECIMAL_PLACES) -> str:
    q = quantize_decimal(value, places=places)
    fmt = "{:.%df}" % places
    return fmt.format(q)


def _canonical_value(value):
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        raise CanonicalSerializationError(
            "FLOAT_FORBIDDEN", "canonical JSON forbids binary floats")
    if isinstance(value, Decimal):
        return canonical_decimal_str(value)
    if isinstance(value, str):
        return _canonical_string(value)
    if isinstance(value, datetime):
        return _canonical_datetime(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value).lower()
    if isinstance(value, dict):
        out = {}
        for key, val in value.items():
            if not isinstance(key, str):
                raise CanonicalSerializationError("NON_STRING_KEY", "object keys must be strings")
            norm_key = _canonical_string(key)
            if norm_key in out:
                raise CanonicalSerializationError("DUPLICATE_KEY", norm_key)
            out[norm_key] = _canonical_value(val)
        return {k: out[k] for k in sorted(out)}
    if isinstance(value, (list, tuple)):
        return [_canonical_value(v) for v in value]
    raise CanonicalSerializationError(
        "UNSUPPORTED_TYPE", type(value).__name__)


def canonical_json_v2(payload) -> str:
    return json.dumps(
        _canonical_value(payload), ensure_ascii=False, separators=(",", ":"),
        allow_nan=False,
    )


def canonical_hash_v2(domain: str, payload) -> str:
    domain_b = _canonical_string(domain).encode("utf-8")
    data = domain_b + b"\n" + canonical_json_v2(payload).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Decimal boundary contract
# ---------------------------------------------------------------------------

def _quantize_decimal(value: Decimal, places: int = DECIMAL_PLACES) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ContractError("INVALID_DECIMAL", "finite Decimal required")
    quantum = Decimal(1).scaleb(-places)
    # magnitude check before quantize avoids InvalidOperation on huge finite values
    try:
        adjusted = value.adjusted()
    except Exception as exc:  # noqa: BLE001
        raise ContractError("DECIMAL_INVALID_OR_QUANTIZE_ERROR", str(exc))
    max_adjusted = EQUITY_MAX_DIGITS - DECIMAL_PLACES - 1
    if adjusted > max_adjusted:
        raise ContractError("DECIMAL_OUT_OF_RANGE", "magnitude too large")
    try:
        with localcontext() as ctx:
            ctx.prec = max(50, len(value.as_tuple().digits) + places + 10)
            q = value.quantize(quantum, rounding=ROUND_HALF_EVEN)
    except (InvalidOperation, Overflow, ValueError) as exc:
        raise ContractError("DECIMAL_INVALID_OR_QUANTIZE_ERROR", str(exc))
    return ZERO if q == 0 else q


def quantize_decimal(value: Decimal, places: int = DECIMAL_PLACES) -> Decimal:
    return _quantize_decimal(value, places)


def _to_decimal_v2(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return Decimal(repr(value))
    return None


@dataclass(frozen=True)
class DecimalValidation:
    ok: bool
    code: str | None = None
    equity_before: Decimal | None = None
    equity_after: Decimal | None = None
    net_return: Decimal | None = None


def validate_equity_return_v2(equity_before, equity_after, net_return=None,
                              *, allow_tolerance: bool = False) -> DecimalValidation:
    """Canonical D1 boundary validation (no fixed return-scale tolerance).

    Canonical equity is authoritative; net_return is derived from canonical
    equity. Explicit source return must equal derived return exactly by default;
    optional operator-approved equity-space tolerance:
    TOL_EQ = 1e-8 + |equity_before_q| * 5e-9.
    """
    eb_raw = _to_decimal_v2(equity_before)
    ea_raw = _to_decimal_v2(equity_after)
    if eb_raw is None or ea_raw is None:
        return DecimalValidation(False, "INVALID_EQUITY")
    if eb_raw <= 0 or ea_raw <= 0:
        return DecimalValidation(False, "NON_POSITIVE_EQUITY")
    try:
        eb = _quantize_decimal(eb_raw)
        ea = _quantize_decimal(ea_raw)
    except ContractError as exc:
        return DecimalValidation(False, exc.code)
    if eb <= 0 or ea <= 0:
        return DecimalValidation(False, "NON_POSITIVE_EQUITY")
    if ea > MAX_EQUITY or eb > MAX_EQUITY:
        return DecimalValidation(False, "EQUITY_OUT_OF_RANGE")
    try:
        with localcontext() as ctx:
            ctx.prec = 50
            raw_ret = ea / eb - Decimal(1)
    except (InvalidOperation, ZeroDivisionError) as exc:
        return DecimalValidation(False, "INVALID_RETURN")
    if not raw_ret.is_finite():
        return DecimalValidation(False, "INVALID_RETURN")
    if raw_ret <= Decimal(-1) or raw_ret >= Decimal(10):
        return DecimalValidation(False, "RETURN_OUT_OF_RANGE")
    try:
        r_canon = _quantize_decimal(raw_ret)
    except ContractError as exc:
        return DecimalValidation(False, exc.code)
    if r_canon <= Decimal(-1) or r_canon >= Decimal(10):
        return DecimalValidation(False, "RETURN_OUT_OF_RANGE")
    if abs(r_canon) > MAX_RETURN_FIELD:
        return DecimalValidation(False, "RETURN_OUT_OF_RANGE")
    if net_return is not None:
        nr_raw = _to_decimal_v2(net_return)
        if nr_raw is None:
            return DecimalValidation(False, "INVALID_RETURN")
        if nr_raw <= Decimal(-1) or nr_raw >= Decimal(10):
            return DecimalValidation(False, "RETURN_OUT_OF_RANGE")
        try:
            nr = _quantize_decimal(nr_raw)
        except ContractError as exc:
            return DecimalValidation(False, exc.code)
        if nr != r_canon:
            if not allow_tolerance:
                return DecimalValidation(False, "EQUITY_RETURN_MISMATCH")
            try:
                with localcontext() as ctx:
                    ctx.prec = 50
                    implied = _quantize_decimal(eb * (Decimal(1) + nr))
                    tol = EQUITY_QUANTUM + abs(eb) * Decimal("0.000000005")
                    diff = abs(implied - ea)
            except ContractError as exc:
                return DecimalValidation(False, exc.code)
            if diff > tol:
                return DecimalValidation(False, "EQUITY_RETURN_MISMATCH")
    return DecimalValidation(True, None, eb, ea, r_canon)


# ---------------------------------------------------------------------------
# Calendar / canonical curve contract
# ---------------------------------------------------------------------------

def parse_utc_timestamp(raw) -> datetime:
    if isinstance(raw, datetime):
        if raw.tzinfo is None or raw.utcoffset() is None:
            raise ContractError("NAIVE_TIMESTAMP")
        return raw.astimezone(timezone.utc)
    if isinstance(raw, str):
        text = raw.strip()
        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            raise ContractError("INVALID_TIMESTAMP")
        if dt.tzinfo is None or dt.utcoffset() is None:
            raise ContractError("NAIVE_TIMESTAMP")
        return dt.astimezone(timezone.utc)
    raise ContractError("INVALID_TIMESTAMP")


def expected_grid(test_start, test_end, period="1h") -> list[datetime]:
    if period not in PERIOD_DELTA:
        raise ContractError("UNSUPPORTED_PERIOD", period)
    start = parse_utc_timestamp(test_start)
    end = parse_utc_timestamp(test_end)
    delta = PERIOD_DELTA[period]
    if end <= start or (end - start) % delta != timedelta(0):
        raise ContractError("INVALID_FOLD_WINDOW")
    n = int((end - start) / delta)
    if n <= 0:
        raise ContractError("INVALID_FOLD_WINDOW")
    return [start + delta * i for i in range(n)]


def closed_candle_cutoff(now_utc: datetime, period="1h") -> datetime:
    if now_utc is None:
        raise MissingNowUtcError()
    if now_utc.tzinfo is None or now_utc.utcoffset() is None:
        raise ContractError("NAIVE_NOW_UTC")
    now = now_utc.astimezone(timezone.utc)
    if period not in PERIOD_DELTA:
        raise ContractError("UNSUPPORTED_PERIOD", period)
    if period == "1h":
        return now.replace(minute=0, second=0, microsecond=0)
    raise ContractError("UNSUPPORTED_PERIOD", period)


@dataclass
class FoldValidation:
    status: str
    reasons: list[str] = field(default_factory=list)
    expected_bars: int = 0
    actual_bars: int = 0
    test_start: datetime | None = None
    test_end: datetime | None = None
    points: list[dict] = field(default_factory=list)
    returns: list[tuple] = field(default_factory=list)


def validate_fold_curve(test_start, test_end, points, *, period="1h"):
    """Strict OOS fold validation: expected grid, ordering, no gaps/dups."""
    result = FoldValidation(status="INCOMPLETE")
    try:
        start = parse_utc_timestamp(test_start)
        end = parse_utc_timestamp(test_end)
        grid = expected_grid(start, end, period)
    except ContractError as exc:
        result.reasons.append(exc.code)
        return result
    result.test_start, result.test_end = start, end
    result.expected_bars = len(grid)
    if not isinstance(points, (list, tuple)):
        result.reasons.append("INVALID_CURVE")
        return result
    parsed = []
    for item in points:
        try:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                ts_raw, eq_raw = item
            elif isinstance(item, dict) and "ts" in item and "equity" in item:
                ts_raw, eq_raw = item["ts"], item["equity"]
            else:
                raise ContractError("MALFORMED_POINT")
            ts = parse_utc_timestamp(ts_raw)
            eq = _to_decimal_v2(eq_raw)
            if eq is None:
                raise ContractError("INVALID_EQUITY")
            eqq = _quantize_decimal(eq)
            if eqq <= 0:
                raise ContractError("NON_POSITIVE_EQUITY")
            parsed.append((ts, eqq))
        except ContractError as exc:
            result.reasons.append(exc.code)
    result.actual_bars = len(parsed)
    if not parsed:
        result.reasons.append("EMPTY_OR_MISSING_OOS_CURVE")
        return result
    # Any malformed/invalid point rejects the fold (no silent partial grid).
    if result.reasons:
        result.reasons = list(dict.fromkeys(result.reasons))
        return result
    # duplicate timestamps
    timestamps = [p[0] for p in parsed]
    if len(set(timestamps)) != len(timestamps):
        result.reasons.append("DUPLICATE_TIMESTAMP")
        return result
    parsed.sort(key=lambda p: p[0])
    outside = [ts for ts, _ in parsed if not (start <= ts < end)]
    if outside:
        result.reasons.append("OUT_OF_WINDOW")
    if parsed[0][0] > start:
        result.reasons.append("LEADING_GAP")
    if parsed[-1][0] != grid[-1]:
        result.reasons.append("TRAILING_GAP")
    grid_set = set(grid)
    for ts, _ in parsed:
        if ts not in grid_set:
            result.reasons.append("INTERNAL_GAP")
            break
    if result.reasons or parsed[0][0] != start or parsed[-1][0] != grid[-1] or outside or any(
            ts not in grid_set for ts, _ in parsed):
        if not result.reasons:
            result.reasons.append("INCOMPLETE_COVERAGE")
        # Deduplicate reasons preserving order.
        result.reasons = list(dict.fromkeys(result.reasons))
        return result
    if len(parsed) != len(grid):
        result.reasons.append("INTERNAL_GAP")
        return result
    result.points = [{"ts": ts, "equity": eq} for ts, eq in parsed]
    result.reasons = []
    result.status = "COMPLETE"
    return result


def build_fold_returns(fold_points, test_start, test_end, equity_start,
                       period="1h"):
    """Build canonical per-bar returns from COMPLETE fold points + equity_start."""
    try:
        start = parse_utc_timestamp(test_start)
        end = parse_utc_timestamp(test_end)
    except ContractError as exc:
        raise CanonicalCurveError(exc.code)
    grid = expected_grid(start, end, period)
    if not isinstance(fold_points, (list, tuple)) or len(fold_points) != len(grid):
        raise CanonicalCurveError("INCOMPLETE_FOLD")
    es = _to_decimal_v2(equity_start)
    if es is None or es <= 0:
        raise CanonicalCurveError("INVALID_INITIAL_EQUITY")
    esq = _quantize_decimal(es)
    returns = []
    prev = esq
    delta = PERIOD_DELTA[period]
    for idx, (ts, eq) in enumerate(fold_points):
        if parse_utc_timestamp(ts) != grid[idx]:
            raise CanonicalCurveError("INCOMPLETE_FOLD")
        eqq = _quantize_decimal(eq) if isinstance(eq, Decimal) else _quantize_decimal(_to_decimal_v2(eq))
        res = validate_equity_return_v2(prev, eqq)
        if not res.ok:
            raise CanonicalCurveError(res.code or "INVALID_RETURN")
        returns.append((grid[idx] + delta, res.equity_before, res.equity_after,
                        res.net_return, grid[idx]))
        prev = res.equity_after
    return returns


def validate_canonical_curve(curve, *, period="1h",
                             semantics=CURVE_NORMALIZED_INDEX):
    """Validate contiguous canonical equity curve (boundary point + bars)."""
    if semantics not in CURVE_SEMANTICS:
        raise CanonicalCurveError("INVALID_CURVE_SEMANTICS")
    if not isinstance(curve, (list, tuple)) or len(curve) < 2:
        raise CanonicalCurveError("EMPTY_CANONICAL_CURVE")
    delta = PERIOD_DELTA.get(period)
    if delta is None:
        raise CanonicalCurveError("UNSUPPORTED_PERIOD")
    parsed = []
    for item in curve:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise CanonicalCurveError("MALFORMED_CANONICAL_POINT")
        ts = parse_utc_timestamp(item[0])
        eq = _to_decimal_v2(item[1])
        if eq is None or eq <= 0:
            raise CanonicalCurveError("INVALID_EQUITY")
        parsed.append((ts, _quantize_decimal(eq)))
    # boundary first interval and every subsequent interval must be exactly delta
    for a, b in zip(parsed, parsed[1:]):
        if b[0] - a[0] != delta:
            raise CanonicalCurveError("GAP_IN_CANONICAL_CURVE")
    return parsed


def curve_returns_strict(curve, *, period="1h",
                         semantics=CURVE_NORMALIZED_INDEX):
    parsed = validate_canonical_curve(curve, period=period, semantics=semantics)
    returns = []
    for (_, prev_eq), (ts, eq) in zip(parsed, parsed[1:]):
        res = validate_equity_return_v2(prev_eq, eq)
        if not res.ok:
            raise CanonicalCurveError(res.code or "INVALID_RETURN")
        returns.append((ts, res.net_return))
    return returns


@dataclass
class CanonicalOOSResult:
    schema_version: str = OOS_SCHEMA_VERSION
    curve_semantics: str = CURVE_NORMALIZED_INDEX
    segments: list = field(default_factory=list)
    canonical_returns: list = field(default_factory=list)
    canonical_curve: list | None = None
    canonical_oos_hash: str = ""
    gate_eligible: bool = False
    coverage_status: str = "COMPLETE"
    errors: list = field(default_factory=list)


def build_canonical_oos(folds, *, initial_equity, curve_semantics=CURVE_NORMALIZED_INDEX,
                        period="1h", require_contiguous=True):
    """Build canonical OOS result from fold descriptors.

    Each fold: {test_start, test_end, points:[(open_ts, equity), ...],
    equity_start (optional, default initial_equity)}.
    Trusted canonical requires ALL folds COMPLETE and test windows contiguous.
    Otherwise segmented research result is returned with gate_eligible=False.
    """
    if curve_semantics not in CURVE_SEMANTICS:
        raise CanonicalCurveError("INVALID_CURVE_SEMANTICS")
    init = _to_decimal_v2(initial_equity)
    if init is None or init <= 0:
        raise CanonicalCurveError("INVALID_INITIAL_EQUITY")
    initq = _quantize_decimal(init)
    res = CanonicalOOSResult(curve_semantics=curve_semantics)
    if not isinstance(folds, (list, tuple)) or not folds:
        raise CanonicalCurveError("NO_FOLDS")
    parsed_folds = []
    for idx, fold in enumerate(folds):
        if not isinstance(fold, dict):
            raise CanonicalCurveError("INVALID_FOLD")
        val = validate_fold_curve(fold.get("test_start"), fold.get("test_end"),
                                  fold.get("points"), period=period)
        es = _to_decimal_v2(fold.get("equity_start", initial_equity))
        if val.status != "COMPLETE" or es is None or es <= 0:
            res.errors.append({"fold_index": idx, "reasons": val.reasons or ["INCOMPLETE_COVERAGE"]})
            res.coverage_status = "INCOMPLETE"
            continue
        esq = _quantize_decimal(es)
        try:
            rets = build_fold_returns(
                [(p["ts"], p["equity"]) for p in val.points],
                val.test_start, val.test_end, esq, period=period)
        except ContractError as exc:
            res.errors.append({"fold_index": idx, "reasons": [exc.code]})
            res.coverage_status = "INCOMPLETE"
            continue
        parsed_folds.append({
            "fold_index": idx, "test_start": val.test_start,
            "test_end": val.test_end, "equity_start": esq,
            "points": val.points, "returns": rets,
        })
    if not parsed_folds or res.coverage_status != "COMPLETE":
        res.gate_eligible = False
        return res
    parsed_folds.sort(key=lambda f: (f["test_start"], f["fold_index"]))
    for a, b in zip(parsed_folds, parsed_folds[1:]):
        if b["test_start"] != a["test_end"]:
            res.errors.append({"gap_between_folds": True,
                               "codes": ["GAP_BETWEEN_FOLDS"]})
            res.coverage_status = "SEGMENTED"
            break
    if res.coverage_status != "COMPLETE":
        # Segmented research representation, no cross-gap curve.
        for f in parsed_folds:
            seg_returns = []
            for close_ts, eb, ea, nr, open_ts in f["returns"]:
                seg_returns.append({"timestamp": close_ts, "net_return": nr,
                                    "equity_before": eb, "equity_after": ea})
            res.segments.append({
                "segment_index": f["fold_index"],
                "start_open_ts": f["test_start"], "end_close_ts": f["test_end"],
                "bars": len(f["returns"]), "coverage_status": "COMPLETE",
                "returns": seg_returns, "gate_eligible": False,
            })
        res.gate_eligible = False
        return res
    # contiguous trusted canonical: compound returns, no extra zero boundary
    equity = initq
    curve = [(parsed_folds[0]["test_start"], equity)]
    all_returns = []
    for f in parsed_folds:
        for close_ts, eb, ea, nr, open_ts in f["returns"]:
            with localcontext() as ctx:
                ctx.prec = 50
                equity = _quantize_decimal(equity * (Decimal(1) + nr))
            curve.append((close_ts, equity))
            all_returns.append((close_ts, nr))
    res.canonical_returns = all_returns
    res.canonical_curve = curve
    res.canonical_oos_hash = compute_canonical_oos_hash(res)
    res.gate_eligible = True
    return res


def compute_canonical_oos_hash(canonical, provenance: dict | None = None) -> str:
    """Canonical OOS hash (wf-oos-v2 §6.3).

    Includes canonical curve/returns plus optional provenance hashes
    (engine/config/experiment/full-params/data/coverage/fold/trades) when the
    sealed result manifest is available.
    """
    if canonical is None or not canonical.canonical_curve or not canonical.canonical_returns:
        raise CanonicalCurveError("NO_CANONICAL_CURVE")
    initial = canonical.canonical_curve[0][1]
    payload = {
        "schema_version": canonical.schema_version,
        "curve_semantics": canonical.curve_semantics,
        "period": "1h",
        "initial_equity": _quantize_decimal(_to_decimal_v2(initial)),
        "returns": [{"timestamp": ts, "net_return": nr}
                    for ts, nr in canonical.canonical_returns],
        "curve": [{"timestamp": ts, "equity": eq}
                  for ts, eq in canonical.canonical_curve],
    }
    if provenance:
        merged = dict(provenance)
        # Never allow caller provenance to override canonical payload keys.
        for protected in ("schema_version", "curve_semantics", "period",
                          "initial_equity", "returns", "curve"):
            merged.pop(protected, None)
        payload.update(merged)
    return canonical_hash_v2("oos.canonical_curve.v2", payload)


def _segment_metrics(returns):
    """Per-segment metrics without any cross-gap aggregation."""
    equity = Decimal(1)
    peak = Decimal(1)
    max_dd = Decimal(0)
    net_returns = []
    for item in returns:
        nr = item["net_return"] if isinstance(item, dict) else item
        nr = _quantize_decimal(_to_decimal_v2(nr))
        net_returns.append(nr)
        with localcontext() as ctx:
            ctx.prec = 50
            equity = _quantize_decimal(equity * (Decimal(1) + nr))
        if equity > peak:
            peak = equity
        if peak > 0:
            dd = (peak - equity) / peak * Decimal(100)
            if dd > max_dd:
                max_dd = dd
    net_pct = (equity - Decimal(1)) * Decimal(100)
    return {
        "bars": len(net_returns),
        "net_return_pct": _quantize_decimal(net_pct),
        "max_drawdown_pct": _quantize_decimal(max_dd),
        "returns_hash": compute_fold_returns_hash(
            [(dict(item).get("timestamp") if isinstance(item, dict) else None, nr)
             for item, nr in zip(returns, net_returns)]
        ) if returns and isinstance(returns[0], dict) else "",
    }


def build_segmented_oos_result(folds, *, initial_equity,
                               curve_semantics=CURVE_NORMALIZED_INDEX,
                               period="1h",
                               aggregation_policy=SEGMENT_AGGREGATION_POLICY):
    """Build gap-aware segmented research output (oos-segments-v2).

    No cross-gap returns/net/DD; default aggregation policy explicitly denies
    cross-gap aggregation and gate/B2 eligibility. Per-segment metrics are
    computed independently for diagnostics only.
    """
    if aggregation_policy != SEGMENT_AGGREGATION_POLICY:
        raise CanonicalCurveError("UNAPPROVED_SEGMENT_AGGREGATION_POLICY")
    canonical = build_canonical_oos(
        folds, initial_equity=initial_equity,
        curve_semantics=curve_semantics, period=period,
    )
    segments = []
    if canonical.coverage_status == "COMPLETE" and canonical.canonical_returns:
        segments.append({
            "segment_index": 0,
            "coverage_status": "COMPLETE",
            "returns": [{"timestamp": ts, "net_return": nr}
                        for ts, nr in canonical.canonical_returns],
            "gate_eligible": False,
        })
    else:
        for seg in canonical.segments:
            segments.append({
                "segment_index": seg["segment_index"],
                "start_open_ts": seg["start_open_ts"],
                "end_close_ts": seg["end_close_ts"],
                "bars": seg["bars"],
                "coverage_status": seg["coverage_status"],
                "returns": [{"timestamp": r["timestamp"],
                             "net_return": r["net_return"]}
                            for r in seg.get("returns", [])],
                "gate_eligible": False,
            })
    built_segments = []
    for seg in segments:
        metrics = _segment_metrics(seg["returns"])
        metrics.pop("returns_hash", None)
        seg_payload = {
            "segment_index": seg.get("segment_index", 0),
            "start_open_ts": seg.get("start_open_ts"),
            "end_close_ts": seg.get("end_close_ts"),
            "bars": seg["bars"] if "bars" in seg else len(seg["returns"]),
            "coverage_status": seg.get("coverage_status", "COMPLETE"),
            "returns": seg["returns"],
            "metrics": metrics,
            "gate_eligible": False,
        }
        seg_payload["segment_hash"] = canonical_hash_v2(
            "oos.segment.v2", seg_payload)
        built_segments.append(seg_payload)
    aggregation_hash = canonical_hash_v2(
        "oos.segments.aggregation.v2",
        {"schema_version": SEGMENTS_SCHEMA_VERSION,
         "aggregation_policy": aggregation_policy, "approved": False})
    segments_payload = {
        "schema_version": SEGMENTS_SCHEMA_VERSION,
        "curve_semantics": curve_semantics,
        "period": period,
        "coverage_status": canonical.coverage_status,
        "aggregation_policy": aggregation_policy,
        "aggregation_policy_hash": aggregation_hash,
        "segments": [{
            "segment_index": s["segment_index"],
            "start_open_ts": s.get("start_open_ts"),
            "end_close_ts": s.get("end_close_ts"),
            "bars": s["bars"],
            "coverage_status": s["coverage_status"],
            "metrics": s["metrics"],
            "segment_hash": s["segment_hash"],
        } for s in built_segments],
    }
    return {
        "schema_version": SEGMENTS_SCHEMA_VERSION,
        "segments": built_segments,
        "aggregation_policy": aggregation_policy,
        "aggregation_policy_hash": aggregation_hash,
        "segments_manifest_hash": canonical_hash_v2(
            "oos.segments.manifest.v2", segments_payload),
        "gate_eligible": False,
        "errors": canonical.errors,
        "coverage_status": canonical.coverage_status,
    }


def compute_observation_source_hash_v2(*, version_id, backtest_result_id,
                                       pair_id, timestamp, period,
                                       equity_before, equity_after,
                                       net_return, canonical_oos_hash,
                                       fold_curve_hash,
                                       source_evidence_hash) -> str:
    """Canonical obs-v2 source hash (§11.2): canonical strings + provenance."""
    payload = {
        "schema_version": OBS_SCHEMA_VERSION,
        "strategy_version_id": str(version_id),
        "backtest_result_id": int(backtest_result_id),
        "pair_id": int(pair_id),
        "timestamp": parse_utc_timestamp(timestamp),
        "period": period,
        "equity_before": _quantize_decimal(_to_decimal_v2(equity_before)),
        "equity_after": _quantize_decimal(_to_decimal_v2(equity_after)),
        "net_return": _quantize_decimal(_to_decimal_v2(net_return)),
        "canonical_oos_hash": canonical_oos_hash,
        "fold_curve_hash": fold_curve_hash,
        "source_evidence_hash": source_evidence_hash,
    }
    return canonical_hash_v2("wf.observation.v2", payload)


# ---------------------------------------------------------------------------
# Provenance/manifest hashes
# ---------------------------------------------------------------------------

def compute_config_hash_v2(config_payload: dict) -> str:
    return canonical_hash_v2("strategy.config.v2", config_payload)


def compute_experiment_config_hash(experiment_config: dict) -> str:
    return canonical_hash_v2("wf.experiment.v2", experiment_config)


def compute_full_params_hash(fold_params: list) -> str:
    return canonical_hash_v2("wf.params.v2", fold_params)


def compute_data_manifest_hash(manifest: dict) -> str:
    return canonical_hash_v2("wf.data.v2", manifest)


def compute_fold_curve_hash(fold_index, test_start, test_end, equity_start,
                            points) -> str:
    payload = {
        "fold_index": fold_index,
        "test_start": parse_utc_timestamp(test_start),
        "test_end": parse_utc_timestamp(test_end),
        "equity_start": _quantize_decimal(_to_decimal_v2(equity_start)),
        "points": [
            {"ts": parse_utc_timestamp(ts), "equity": _quantize_decimal(_to_decimal_v2(eq))}
            for ts, eq in points
        ],
    }
    return canonical_hash_v2("wf.fold.curve.v2", payload)


def compute_fold_returns_hash(returns) -> str:
    payload = [{"close_ts": parse_utc_timestamp(ts), "net_return": _quantize_decimal(nr)}
               for ts, nr in returns]
    return canonical_hash_v2("wf.fold.returns.v2", payload)


def compute_trades_hash(fold_index, trades) -> str:
    return canonical_hash_v2("wf.trades.raw.v2", {"fold_index": fold_index, "trades": trades})


def compute_evidence_hash(evidence_payload: dict) -> str:
    return canonical_hash_v2("wf.evidence.v2", evidence_payload)


def build_gate_settings_snapshot(settings) -> dict:
    """Full snapshot of ResearchGate inputs (no threshold changes)."""
    if settings is None:
        return {}
    fields = (
        "min_deflated_sharpe", "min_oos_trades", "max_oos_drawdown_pct",
        "research_max_age_days", "require_research_approval", "strategy_mode",
        "execution_mode", "allow_live_trading",
    )
    snap = {}
    had_any = False
    for f in fields:
        val = getattr(settings, f, None)
        if val is not None:
            had_any = True
        if isinstance(val, bool) or val is None:
            snap[f] = val
        elif isinstance(val, int):
            snap[f] = val
        elif isinstance(val, (Decimal, float, str)):
            try:
                snap[f] = canonical_decimal_str(
                    Decimal(str(val)) if not isinstance(val, Decimal) else val,
                    places=4,
                )
            except Exception:  # noqa: BLE001
                snap[f] = str(val)
        else:
            snap[f] = str(val)
    if not had_any:
        return {}
    # Include immutable math/gate implementation identifiers (no threshold change).
    try:
        import apps.strategies.dsr as dsr_module
        from apps.strategies.dsr import TRIALS_MULTIPLICITY
        from apps.strategies.gate import ResearchGate
        snap["trials_multiplicity"] = TRIALS_MULTIPLICITY
        snap["dsr_contract_version"] = "P13-776-v1"
        snap["gate_engine_version"] = ResearchGate.ENGINE_VERSION
        dsr_path = getattr(dsr_module, "__file__", None)
        if dsr_path and os.path.exists(dsr_path):
            with open(dsr_path, "rb") as fh:
                snap["dsr_impl_hash"] = hashlib.sha256(
                    fh.read()).hexdigest()
        else:
            snap["dsr_impl_hash"] = ""
    except Exception:  # noqa: BLE001
        pass
    return snap


# ---------------------------------------------------------------------------
# Trust/eligibility contract
# ---------------------------------------------------------------------------

def validate_freshness_v2(data_end, now_utc, max_age_days, *, period="1h"):
    """Return (ok, code). 0 <= now - data_end <= max_age; no future data."""
    if now_utc is None:
        raise MissingNowUtcError()
    if data_end is None:
        return False, "MISSING_DATA_END"
    if max_age_days is None or isinstance(max_age_days, bool) or int(max_age_days) <= 0:
        return False, "INVALID_MAX_AGE"
    try:
        end = parse_utc_timestamp(data_end)
        now = parse_utc_timestamp(now_utc)
        cutoff = closed_candle_cutoff(now, period=period)
    except ContractError as exc:
        return False, exc.code
    if end > cutoff or end > now:
        return False, "FUTURE_DATA"
    age = now - end
    if age < timedelta(0):
        return False, "FUTURE_DATA"
    if age > timedelta(days=int(max_age_days)):
        return False, "STALE_DATA"
    return True, None


def validate_evidence_timestamps_v2(sealed_at, evaluated_at, now_utc,
                                    *, period="1h"):
    """Sealed/evaluated timestamps must not be in the future (0 skew default)."""
    if now_utc is None:
        raise MissingNowUtcError()
    now = parse_utc_timestamp(now_utc)
    for label, value in (("sealed_at", sealed_at), ("evaluated_at", evaluated_at)):
        if value is None:
            continue
        try:
            ts = parse_utc_timestamp(value)
        except ContractError as exc:
            return False, "INVALID_%s" % label.upper(), exc.code
        if ts > now:
            return False, "FUTURE_%s" % label.upper(), None
    return True, None, None


def validate_timestamps_not_future(timestamps, now_utc, *, period="1h"):
    if now_utc is None:
        raise MissingNowUtcError()
    cutoff = closed_candle_cutoff(parse_utc_timestamp(now_utc), period=period)
    for ts in timestamps or []:
        t = parse_utc_timestamp(ts)
        if t > cutoff or t > parse_utc_timestamp(now_utc):
            return False, "FUTURE_OBSERVATION"
    return True, None


def protocol_b2_eligible(protocol_version, protocol_eligibility_status=None,
                         multiplicity_approval_status=None,
                         *, approved_protocols=None):
    """Deterministic protocol eligibility; P1 fail-closed by default."""
    if multiplicity_approval_status not in (
            MULTIPLICITY_APPROVED_776, MULTIPLICITY_APPROVED_NEW):
        return False, "MULTIPLICITY_NOT_APPROVED"
    approved = set(approved_protocols or {})
    if protocol_version == PROTOCOL_P1:
        if protocol_version not in approved or protocol_eligibility_status != PROTOCOL_APPROVED_FOR_B2:
            return False, PROTOCOL_NOT_ELIGIBLE
        return True, None
    if protocol_version not in (PROTOCOL_P2, PROTOCOL_P3, PROTOCOL_P4):
        return False, PROTOCOL_NOT_ELIGIBLE
    if protocol_version not in approved:
        return False, PROTOCOL_NOT_ELIGIBLE
    if protocol_eligibility_status != PROTOCOL_APPROVED_FOR_B2:
        return False, protocol_eligibility_status or PROTOCOL_PENDING
    return True, None


def classify_tier(*, integrity_ok: bool, legacy_or_quarantined: bool,
                  canonical_complete: bool, sealed_evidence_valid: bool,
                  gate_passed: bool, version_passed_or_active: bool,
                  protocol_version: str, protocol_eligibility_status: str | None,
                  multiplicity_approval_status: str | None,
                  numeric_contract: str, numeric_contract_approval_status: str | None,
                  curve_semantics: str, data_end, now_utc, max_age_days: int,
                  paper_mode: str | None = None,
                  window_contiguous_720: bool = False,
                  portfolio_ready: bool = False,
                  approved_protocols=None) -> tuple[str, list[str]]:
    """Deterministic tier precedence (no overlapping tiers)."""
    if now_utc is None:
        raise MissingNowUtcError()
    if legacy_or_quarantined or not integrity_ok or not canonical_complete or not sealed_evidence_valid:
        return TRUST_RESEARCH, ["INTEGRITY_OR_LEGACY_QUARANTINE"]
    reasons = []
    fresh_ok = True
    try:
        fresh_ok, fresh_code = validate_freshness_v2(
            data_end, now_utc, max_age_days)
        if not fresh_ok:
            reasons.append(fresh_code or "STALE_OR_FUTURE")
    except ContractError as exc:
        fresh_ok = False
        reasons.append(exc.code)
    proto_ok, proto_code = protocol_b2_eligible(
        protocol_version, protocol_eligibility_status,
        multiplicity_approval_status, approved_protocols=approved_protocols)
    if not proto_ok:
        reasons.append(proto_code)
    numeric_approved = (
        numeric_contract in (NUMERIC_D1, NUMERIC_D2)
        and numeric_contract_approval_status == "APPROVED"
    )
    if not numeric_approved:
        reasons.append("NUMERIC_CONTRACT_NOT_APPROVED")
    if not gate_passed or not version_passed_or_active:
        reasons.append("GATE_OR_VERSION_NOT_ELIGIBLE")
    if reasons:
        return TRUST_VALIDATED, reasons
    if curve_semantics == CURVE_NORMALIZED_INDEX:
        if paper_mode == PAPER_MODE_LAUNCH:
            return TRUST_VALIDATED, ["NORMALIZED_INDEX_NOT_LAUNCH_EXECUTABLE"]
        if window_contiguous_720 and paper_mode == PAPER_MODE_RESEARCH:
            return TRUST_PAPER_RESEARCH, ["NON_EXECUTABLE_RESEARCH_SIMULATION"]
        return TRUST_B2, []
    if curve_semantics == CURVE_EXECUTABLE_ACCOUNT:
        if (paper_mode == PAPER_MODE_LAUNCH and window_contiguous_720
                and portfolio_ready):
            return TRUST_PAPER_LAUNCH, []
        if window_contiguous_720 and paper_mode == PAPER_MODE_RESEARCH:
            return TRUST_PAPER_RESEARCH, []
        return TRUST_B2, []
    return TRUST_VALIDATED, ["UNKNOWN_CURVE_SEMANTICS"]
