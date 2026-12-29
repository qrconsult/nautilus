"""Canonical OOS provenance sealing service (slice 2).

Builds canonical OOS result from legacy fold curves / explicit fold descriptors,
computes full manifest/evidence hashes, seals BacktestResult canonical fields.
No DSR/P13/B1/B2 threshold or formula changes; no production migration/DB ops.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from apps.strategies.dsr import TRIALS_MULTIPLICITY, effective_dsr, quantize_dsr
from apps.strategies.models import BacktestResult, StrategyVersion
from apps.strategies.oos_contract import (
    CURVE_EXECUTABLE_ACCOUNT, CURVE_NORMALIZED_INDEX, CURVE_SEMANTICS,
    EVIDENCE_SCHEMA_VERSION, MULTIPLICITY_APPROVED_776,
    MULTIPLICITY_APPROVED_NEW, MULTIPLICITY_PENDING, NUMERIC_D1, NUMERIC_D2,
    OOS_SCHEMA_VERSION, PROTOCOL_APPROVED_FOR_B2, PROTOCOL_P1, PROTOCOL_P2,
    PROTOCOL_P3, PROTOCOL_P4,
    ContractError, build_canonical_oos, canonical_decimal_str, canonical_hash_v2,
    canonical_json_v2, compute_canonical_oos_hash, compute_config_hash_v2,
    compute_data_manifest_hash, compute_evidence_hash,
    compute_experiment_config_hash, compute_fold_curve_hash,
    compute_fold_returns_hash, compute_full_params_hash, compute_trades_hash,
    build_gate_settings_snapshot, expected_grid, parse_utc_timestamp,
    validate_equity_return_v2, validate_fold_curve,
)

SUPPORTED_PROTOCOLS = (PROTOCOL_P1, PROTOCOL_P2, PROTOCOL_P3, PROTOCOL_P4)
DECIMAL_LIKE = (Decimal, float, int)


class ProvenanceError(ContractError):
    pass


APPROVAL_PAYLOAD_DOMAIN = "research.approval.v1"
APPROVAL_REF_KEYS = {
    "protocol": "protocol_approval_ref",
    "multiplicity": "multiplicity_approval_ref",
    "numeric": "numeric_approval_ref",
}


def approval_contract_payloads(protocol_version, multiplicity_contract,
                               numeric_contract) -> dict:
    """Expected approval payloads for currently approved contract statuses.

    Pending/not-approved statuses produce no payload (sealed result remains
    VALIDATED_RESEARCH / fail-closed for gate/B2).
    """
    mc = multiplicity_contract if isinstance(
        multiplicity_contract, dict) else {}
    out = {}
    if mc.get("protocol_eligibility_status") == PROTOCOL_APPROVED_FOR_B2:
        out["protocol"] = {
            "approval_type": "PROTOCOL",
            "payload": {
                "protocol_version": protocol_version,
                "protocol_eligibility_status": PROTOCOL_APPROVED_FOR_B2,
                "p1_protocol_approval": str(
                    mc.get("p1_protocol_approval") or ""),
            },
        }
    mult_status = mc.get("multiplicity_approval_status")
    if mult_status in (MULTIPLICITY_APPROVED_776, MULTIPLICITY_APPROVED_NEW):
        out["multiplicity"] = {
            "approval_type": "MULTIPLICITY",
            "payload": {
                "multiplicity_approval_status": mult_status,
                "trials_multiplicity": TRIALS_MULTIPLICITY,
                "dsr_contract_version": "P13-776-v1",
            },
        }
    if mc.get("numeric_contract_approval_status") == "APPROVED":
        out["numeric"] = {
            "approval_type": "NUMERIC",
            "payload": {
                "numeric_contract": numeric_contract,
                "numeric_contract_approval_status": "APPROVED",
            },
        }
    return out


def approval_contract_errors(protocol_version, multiplicity_contract,
                             numeric_contract) -> list[str]:
    """Verify approved statuses reference active, hash-matching registry rows."""
    from apps.strategies.models import ResearchApprovalRecord

    mc = multiplicity_contract if isinstance(
        multiplicity_contract, dict) else {}
    errors = []
    for slot, spec in approval_contract_payloads(
            protocol_version, mc, numeric_contract).items():
        ref_key = APPROVAL_REF_KEYS[slot]
        ref = str(mc.get(ref_key) or "").strip()
        if not ref:
            errors.append("MISSING_%s_APPROVAL_REF" % slot.upper())
            continue
        rec = ResearchApprovalRecord.objects.filter(
            approval_ref=ref).first()
        if rec is None:
            errors.append("APPROVAL_RECORD_NOT_FOUND_%s" % slot.upper())
            continue
        if (rec.approval_type != spec["approval_type"]
                or rec.status != ResearchApprovalRecord.STATUS_ACTIVE):
            errors.append("APPROVAL_RECORD_INACTIVE_%s" % slot.upper())
            continue
        expected_hash = canonical_hash_v2(
            APPROVAL_PAYLOAD_DOMAIN, spec["payload"])
        if rec.payload_hash != expected_hash:
            errors.append("APPROVAL_RECORD_PAYLOAD_MISMATCH_%s" % slot.upper())
    return errors


def _clean_numbers(value):
    """Convert floats/Decimals to canonical Decimal (no binary floats in JSON)."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ProvenanceError("NON_FINITE_NUMBER")
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ProvenanceError("NON_FINITE_NUMBER")
        return Decimal(repr(value))
    if isinstance(value, str):
        return value
    if isinstance(value, (datetime, date, UUID)):
        return value
    if isinstance(value, dict):
        return {str(k): _clean_numbers(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean_numbers(v) for v in value]
    raise ProvenanceError("UNSUPPORTED_NUMBER_TYPE")


def _json_safe(value):
    """JSONField-safe canonical values (strings for Decimal/datetime/UUID)."""
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value
    if isinstance(value, Decimal):
        return canonical_decimal_str(value)
    if isinstance(value, float):
        return canonical_decimal_str(Decimal(repr(value)))
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ProvenanceError("NAIVE_TIMESTAMP")
        return value.astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value).lower()
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    raise ProvenanceError("UNSUPPORTED_JSON_TYPE", type(value).__name__)


def build_canonical_from_result(result: BacktestResult, *,
                                curve_semantics=CURVE_NORMALIZED_INDEX):
    """Build CanonicalOOSResult from BacktestResult.fold_results[].oos_curve."""
    if result.timeframe != "1h":
        raise ProvenanceError("UNSUPPORTED_TIMEFRAME", "canonical observations only 1h")
    folds = result.fold_results
    if not isinstance(folds, list) or not folds:
        raise ProvenanceError("NO_FOLD_RESULTS")
    metrics = result.metrics if isinstance(result.metrics, dict) else {}
    init = metrics.get("initial_equity", 100.0)
    if isinstance(init, bool) or not isinstance(init, DECIMAL_LIKE):
        raise ProvenanceError("MISSING_INITIAL_EQUITY")
    descriptors = []
    for idx, fold in enumerate(folds):
        if not isinstance(fold, dict):
            raise ProvenanceError("INVALID_FOLD")
        curve = fold.get("oos_curve")
        if not isinstance(curve, list) or not curve:
            raise ProvenanceError("MISSING_OOS_CURVE")
        points = []
        for entry in curve:
            if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                raise ProvenanceError("MALFORMED_POINT")
            points.append((entry[0], entry[1]))
        descriptors.append({
            "fold_index": idx,
            "test_start": fold.get("test_start"),
            "test_end": fold.get("test_end"),
            "points": points,
            "equity_start": fold.get("equity_start", init),
        })
    return build_canonical_oos(
        descriptors, initial_equity=init,
        curve_semantics=curve_semantics, period="1h",
        require_contiguous=True,
    )


def _fold_manifest(result: BacktestResult, canonical):
    folds = result.fold_results
    manifest = []
    for idx, fold in enumerate(folds):
        curve = fold.get("oos_curve") or []
        start = parse_utc_timestamp(fold.get("test_start"))
        end = parse_utc_timestamp(fold.get("test_end"))
        init = fold.get("equity_start",
                        (result.metrics or {}).get("initial_equity", 100.0))
        points = []
        for ts, eq in curve:
            points.append((parse_utc_timestamp(ts), eq))
        params = _clean_numbers(fold.get("params") or {})
        params_hash = canonical_hash_v2("wf.fold.params.v2", {
            "fold_index": idx, "params": params,
        })
        # build fold returns/hashes from canonical segment/fold
        seg = canonical.segments[idx] if (canonical.segments and idx < len(canonical.segments)) else None
        if seg is not None:
            raw_rets = [(parse_utc_timestamp(r["timestamp"]), r["net_return"])
                        for r in seg.get("returns", [])]
        elif canonical.canonical_returns:
            # contiguous canonical: take fold window returns by timestamp range
            raw_rets = [(ts, nr) for ts, nr in canonical.canonical_returns
                        if start + timedelta(hours=1) <= ts <= end]
        else:
            raw_rets = []
        # fold curve hash: use validated points; if canonical fold is complete
        val = validate_fold_curve(fold.get("test_start"), fold.get("test_end"),
                                  curve, period="1h")
        if val.status == "COMPLETE":
            curve_hash = compute_fold_curve_hash(
                idx, start, end, init,
                [(p["ts"], p["equity"]) for p in val.points])
        else:
            curve_hash = ""
        returns_hash = compute_fold_returns_hash(raw_rets) if raw_rets else ""
        trades_hash = compute_trades_hash(
            idx, _clean_numbers(fold.get("oos_trade_list") or []))
        manifest.append({
            "fold_index": idx,
            "train_start": fold.get("train_start"),
            "train_end": fold.get("train_end"),
            "test_start": start, "test_end": end,
            "expected_bars": len(expected_grid(start, end, "1h")),
            "actual_bars": len(curve),
            "coverage_status": val.status,
            "equity_start": _clean_numbers(init),
            "params": params,
            "params_hash": params_hash,
            "trials": fold.get("trials"),
            "warmup_policy": fold.get("warmup_policy"),
            "warmup_start": fold.get("warmup_start"),
            "warmup_bar_count": fold.get("warmup_bar_count"),
            "purge_embargo_bars": fold.get("purge_embargo_bars"),
            "fold_curve_hash": curve_hash,
            "fold_returns_hash": returns_hash,
            "trades_hash": trades_hash,
        })
    return manifest


def seal_backtest_result(result: BacktestResult, *, experiment_config=None,
                         data_manifest=None, gate_settings=None,
                         protocol_version=PROTOCOL_P2,
                         curve_semantics=CURVE_NORMALIZED_INDEX,
                         numeric_contract=NUMERIC_D1,
                         multiplicity_contract=None):
    """Validate and seal canonical provenance/evidence onto BacktestResult.

    Requires linked StrategyVersion, linked ResearchGate evidence snapshot,
    complete contiguous canonical curve, and no prior seal.
    """
    if result is None or result.pk is None:
        raise ProvenanceError("MISSING_RESULT")
    if result.sealed_at is not None:
        raise ProvenanceError("ALREADY_SEALED")
    if protocol_version not in SUPPORTED_PROTOCOLS:
        raise ProvenanceError("INVALID_PROTOCOL")
    if curve_semantics not in CURVE_SEMANTICS:
        raise ProvenanceError("INVALID_CURVE_SEMANTICS")
    if numeric_contract not in (NUMERIC_D1, NUMERIC_D2):
        raise ProvenanceError("INVALID_NUMERIC_CONTRACT")
    if result.version_id is None:
        raise ProvenanceError("MISSING_VERSION_LINKAGE")
    version = StrategyVersion.objects.select_related("strategy").filter(
        pk=result.version_id).first()
    if version is None:
        raise ProvenanceError("VERSION_NOT_FOUND")
    if result.strategy != version.strategy.key:
        raise ProvenanceError("STRATEGY_VERSION_MISMATCH")
    if result.pair_id is None:
        raise ProvenanceError("PAIR_MISSING")
    if result.timeframe != "1h":
        raise ProvenanceError("UNSUPPORTED_TIMEFRAME")
    ev = result.validation_evidence if isinstance(result.validation_evidence, dict) else {}
    required = ("config_hash", "dsr", "trials", "min_dsr",
                "gate_passed", "gate_reason")
    if not all(k in ev for k in required):
        raise ProvenanceError("MISSING_RESEARCH_GATE_EVIDENCE")
    if str(ev.get("config_hash")) != str(version.config_hash):
        raise ProvenanceError("CONFIG_HASH_MISMATCH")
    if ev.get("trials") != TRIALS_MULTIPLICITY:
        raise ProvenanceError("TRIALS_MISMATCH")
    if result.deflated_sharpe_trials != TRIALS_MULTIPLICITY:
        raise ProvenanceError("TRIALS_MISMATCH")
    dsr = effective_dsr(result)
    if dsr is None:
        raise ProvenanceError("EFFECTIVE_DSR_UNAVAILABLE")
    try:
        ev_dsr = quantize_dsr(ev.get("dsr"))
    except Exception:  # noqa: BLE001
        ev_dsr = None
    if ev_dsr != dsr:
        raise ProvenanceError("DSR_EVIDENCE_MISMATCH")
    gate_passed = ev.get("gate_passed")
    if not isinstance(gate_passed, bool):
        raise ProvenanceError("INVALID_GATE_EVIDENCE")
    expected_status = "PASSED" if gate_passed else "FAILED"
    if result.validation_status != expected_status:
        raise ProvenanceError("VALIDATION_STATUS_INCONSISTENT")
    if gate_passed and (result.status != "PASSED" or not result.is_oos_positive):
        raise ProvenanceError("GATE_EVIDENCE_INCONSISTENT")
    mc = multiplicity_contract if isinstance(multiplicity_contract, dict) else {}
    if not mc:
        raise ProvenanceError("MISSING_MULTIPLICITY_CONTRACT")
    approval_errors = approval_contract_errors(
        protocol_version, mc, numeric_contract)
    if approval_errors:
        raise ProvenanceError(
            "APPROVAL_RECORD_REQUIRED", ",".join(approval_errors))

    canonical = build_canonical_from_result(
        result, curve_semantics=curve_semantics)
    if canonical.coverage_status != "COMPLETE" or not canonical.gate_eligible:
        raise ProvenanceError(
            "INCOMPLETE_CANONICAL_COVERAGE",
            ";".join(str(e) for e in canonical.errors[:3]))
    if not canonical.canonical_oos_hash:
        raise ProvenanceError("MISSING_CANONICAL_HASH")

    fold_manifest = _fold_manifest(result, canonical)
    coverage_manifest = {
        "schema_version": OOS_SCHEMA_VERSION,
        "status": "COMPLETE",
        "period": "1h",
        "folds": [{
            "fold_index": f["fold_index"],
            "test_start": f["test_start"], "test_end": f["test_end"],
            "expected_bars": f["expected_bars"], "actual_bars": f["actual_bars"],
            "coverage_status": f["coverage_status"],
        } for f in fold_manifest],
        "expected_bars_total": sum(f["expected_bars"] for f in fold_manifest),
        "actual_bars_total": sum(f["actual_bars"] for f in fold_manifest),
        "gaps": [],
    }
    coverage_hash = canonical_hash_v2("wf.coverage.v2", _clean_numbers(coverage_manifest))
    if data_manifest is None or not isinstance(data_manifest, dict) or not data_manifest:
        raise ProvenanceError("MISSING_DATA_MANIFEST")
    clean_data_manifest = _clean_numbers(data_manifest)
    data_hash = compute_data_manifest_hash(clean_data_manifest)
    if experiment_config is None:
        experiment_config = {
            "schema_version": "wf-experiment-v2",
            "strategy": result.strategy,
            "timeframe": result.timeframe,
            "pair_id": result.pair_id,
            "pair_symbol": result.pair.symbol,
            "engine_version": result.engine_version,
            "protocol_version": protocol_version,
            "curve_semantics": curve_semantics,
            "numeric_contract": numeric_contract,
            "period": "1h",
            "strategy_config_hash": version.config_hash,
            "initial_equity": _clean_numbers(
                (result.metrics or {}).get("initial_equity", 100.0)),
            "folds": [{
                "fold_index": f["fold_index"],
                "train_start": f["train_start"],
                "test_start": f["test_start"], "test_end": f["test_end"],
                "params_hash": f["params_hash"],
            } for f in fold_manifest],
        }
    clean_experiment = _clean_numbers(experiment_config)
    experiment_hash = compute_experiment_config_hash(clean_experiment)
    full_params_hash = compute_full_params_hash(
        [{"fold_index": f["fold_index"],
          "train_start": f["train_start"], "test_start": f["test_start"],
          "params": f["params"], "params_hash": f["params_hash"]}
         for f in fold_manifest])
    trades_manifest_hash = canonical_hash_v2(
        "wf.trades_manifest.v2",
        [{"fold_index": f["fold_index"], "trades_hash": f["trades_hash"]}
         for f in fold_manifest])
    fold_manifest_hash = canonical_hash_v2(
        "wf.fold_manifest.v2", _clean_numbers(fold_manifest))
    canonical_provenance = {
        "engine_version": result.engine_version,
        "strategy_config_hash": version.config_hash,
        "experiment_config_hash": experiment_hash,
        "full_params_hash": full_params_hash,
        "pair_id": result.pair_id,
        "timeframe": result.timeframe,
        "period": "1h",
        "data_manifest_hash": data_hash,
        "coverage_manifest_hash": coverage_hash,
        "fold_manifest_hash": fold_manifest_hash,
        "trades_manifest_hash": trades_manifest_hash,
    }
    canonical.canonical_oos_hash = compute_canonical_oos_hash(
        canonical, canonical_provenance)
    manifest_payload = {
        "schema_version": OOS_SCHEMA_VERSION,
        "curve_semantics": curve_semantics,
        "protocol_version": protocol_version,
        "numeric_contract": numeric_contract,
        "strategy": result.strategy,
        "timeframe": result.timeframe,
        "pair_id": result.pair_id,
        "engine_version": result.engine_version,
        "strategy_config_hash": version.config_hash,
        "experiment_config_hash": experiment_hash,
        "full_params_hash": full_params_hash,
        "data_manifest_hash": data_hash,
        "coverage_manifest_hash": coverage_hash,
        "fold_manifest_hash": fold_manifest_hash,
        "trades_manifest_hash": trades_manifest_hash,
        "canonical_oos_hash": canonical.canonical_oos_hash,
        "initial_equity": _clean_numbers(
            (result.metrics or {}).get("initial_equity", 100.0)),
    }
    manifest_hash = canonical_hash_v2("wf.manifest.v2", manifest_payload)

    if gate_settings is None:
        # read-only settings read; do not call get_settings() (get_or_create)
        from apps.accounts.models import SystemGlobalSettings
        gate_settings = SystemGlobalSettings.objects.order_by("pk").first()
    gate_snapshot = build_gate_settings_snapshot(gate_settings)
    if not gate_snapshot:
        raise ProvenanceError("MISSING_GATE_SETTINGS")
    gate_hash = canonical_hash_v2("wf.gate_settings.v2", _clean_numbers(gate_snapshot))
    required_gate_keys = (
        "min_deflated_sharpe", "min_oos_trades", "max_oos_drawdown_pct",
        "research_max_age_days", "require_research_approval",
        "trials_multiplicity", "dsr_contract_version", "gate_engine_version",
        "dsr_impl_hash",
    )
    if any(gate_snapshot.get(k) is None for k in required_gate_keys):
        raise ProvenanceError("INCOMPLETE_GATE_SETTINGS_SNAPSHOT")

    last_close = canonical.canonical_returns[-1][0]
    sealed_at = timezone.now()
    evidence_payload = {
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "version_id": str(version.pk),
        "version_config_hash": version.config_hash,
        "strategy": result.strategy,
        "backtest_result_id": result.pk,
        "pair_id": result.pair_id,
        "pair_symbol": result.pair.symbol,
        "timeframe": result.timeframe,
        "period": "1h",
        "engine_version": result.engine_version,
        "protocol_version": protocol_version,
        "curve_semantics": curve_semantics,
        "numeric_contract": numeric_contract,
        "experiment_config_hash": experiment_hash,
        "full_params_hash": full_params_hash,
        "data_manifest_hash": data_hash,
        "coverage_manifest_hash": coverage_hash,
        "fold_manifest_hash": fold_manifest_hash,
        "trades_manifest_hash": trades_manifest_hash,
        "canonical_oos_hash": canonical.canonical_oos_hash,
        "manifest_hash": manifest_hash,
        "multiplicity_contract": _clean_numbers(mc),
        "gate_settings_snapshot": _clean_numbers(gate_snapshot),
        "gate_settings_hash": gate_hash,
        "oos_net_return_pct": _clean_numbers(result.oos_net_return_pct),
        "oos_max_drawdown_pct": _clean_numbers(result.oos_max_drawdown_pct),
        "oos_sharpe": _clean_numbers(result.oos_sharpe),
        "oos_trades": result.oos_trades,
        "dsr_stored": _clean_numbers(result.deflated_sharpe),
        "dsr_multiplicity": _clean_numbers(result.deflated_sharpe_multiplicity),
        "dsr_trials": result.deflated_sharpe_trials,
        "effective_dsr": str(dsr),
        "min_dsr": str(ev.get("min_dsr")),
        "gate_passed": gate_passed,
        "gate_reason": str(ev.get("gate_reason") or ""),
        "validation_status": result.validation_status,
        "result_status": result.status,
        "is_oos_positive": bool(result.is_oos_positive),
        "approved_for_live": bool(result.approved_for_live),
        "data_start": result.data_start,
        "data_end": last_close,
        "sealed_at": sealed_at,
        "validation_evidence": _clean_numbers(ev),
        "fold_results_hash": canonical_hash_v2(
            "wf.fold_results.v2", _clean_numbers(result.fold_results)),
        "params_hash": canonical_hash_v2(
            "wf.result_params.v2", _clean_numbers(result.params)),
        "metrics_hash": canonical_hash_v2(
            "wf.result_metrics.v2", _clean_numbers(result.metrics)),
        "data_fingerprint": result.data_fingerprint,
        "folds": result.folds,
    }
    evidence_hash = compute_evidence_hash(evidence_payload)

    fields_to_update = [
        "evidence_schema_version", "curve_semantics", "protocol_version",
        "numeric_contract", "multiplicity_contract", "experiment_config",
        "experiment_config_hash", "full_params_hash", "data_manifest",
        "data_manifest_hash", "coverage_manifest", "coverage_manifest_hash",
        "canonical_oos_hash", "fold_manifest_hash", "trades_manifest_hash",
        "manifest_hash", "gate_settings_snapshot", "gate_settings_hash",
        "evidence_hash", "sealed_at", "data_end",
    ]
    with transaction.atomic():
        locked = BacktestResult.objects.select_for_update().get(pk=result.pk)
        if locked.sealed_at is not None:
            raise ProvenanceError("ALREADY_SEALED")
        locked.evidence_schema_version = EVIDENCE_SCHEMA_VERSION
        locked.curve_semantics = curve_semantics
        locked.protocol_version = protocol_version
        locked.numeric_contract = numeric_contract
        locked.multiplicity_contract = _json_safe(mc)
        locked.experiment_config = _json_safe(clean_experiment)
        locked.experiment_config_hash = experiment_hash
        locked.full_params_hash = full_params_hash
        locked.data_manifest = _json_safe(clean_data_manifest)
        locked.data_manifest_hash = data_hash
        locked.coverage_manifest = _json_safe(coverage_manifest)
        locked.coverage_manifest_hash = coverage_hash
        locked.canonical_oos_hash = canonical.canonical_oos_hash
        locked.fold_manifest_hash = fold_manifest_hash
        locked.trades_manifest_hash = trades_manifest_hash
        locked.manifest_hash = manifest_hash
        locked.gate_settings_snapshot = _json_safe(gate_snapshot)
        locked.gate_settings_hash = gate_hash
        locked.evidence_hash = evidence_hash
        locked.sealed_at = sealed_at
        locked.data_end = last_close
        locked.save(update_fields=fields_to_update)
    result.refresh_from_db()
    return result


def write_canonical_observations(result: BacktestResult) -> dict:
    """CanonicalTrustedWriter: append obs-v2 observations from a sealed result.

    Idempotent; conflicts (existing legacy/different values) fail closed without
    overwriting or deleting any observation.
    """
    from apps.strategies.models import StrategyReturnObservation
    from apps.strategies.oos_contract import OBS_SCHEMA_VERSION

    ok, errors = verify_sealed_result(result)
    if not ok:
        raise ProvenanceError("SEALED_EVIDENCE_INVALID", ",".join(errors))
    canonical = build_canonical_from_result(
        result, curve_semantics=result.curve_semantics or CURVE_NORMALIZED_INDEX)
    if canonical.coverage_status != "COMPLETE" or not canonical.canonical_curve:
        raise ProvenanceError("INCOMPLETE_CANONICAL_COVERAGE")
    if result.version_id is None or result.pair_id is None:
        raise ProvenanceError("MISSING_PROVENANCE_FK")
    fold_manifest = _fold_manifest(result, canonical)
    fold_ranges = [
        (f["test_start"], f["test_end"], f["fold_curve_hash"])
        for f in fold_manifest
    ]

    def _fold_hash_for(close_ts):
        for start, end, h in fold_ranges:
            if start < close_ts <= end:
                return h
        return ""

    curve = canonical.canonical_curve
    returns = canonical.canonical_returns
    candidates = []
    for i, (close_ts, nr) in enumerate(returns):
        eb = curve[i][1]
        ea = curve[i + 1][1]
        check = validate_equity_return_v2(eb, ea, nr)
        if not check.ok:
            raise ProvenanceError(check.code or "INVALID_CANONICAL_BAR")
        candidates.append({
            "timestamp": close_ts,
            "net_return": check.net_return,
            "equity_before": check.equity_before,
            "equity_after": check.equity_after,
            "fold_curve_hash": _fold_hash_for(close_ts),
        })
    timestamps = [c["timestamp"] for c in candidates]
    existing = list(StrategyReturnObservation.objects.filter(
        strategy_version_id=result.version_id, pair_id=result.pair_id,
        period="1h", timestamp__in=timestamps))
    by_ts = {o.timestamp: o for o in existing}
    existing_count = 0
    missing = []
    for c in candidates:
        o = by_ts.get(c["timestamp"])
        if o is None:
            missing.append(c)
            continue
        if (o.observation_schema_version == OBS_SCHEMA_VERSION
                and o.backtest_result_id == result.pk
                and o.canonical_oos_hash == result.canonical_oos_hash
                and o.source_evidence_hash == result.evidence_hash
                and o.net_return == c["net_return"]
                and o.equity_before == c["equity_before"]
                and o.equity_after == c["equity_after"]):
            existing_count += 1
        else:
            raise ProvenanceError(
                "OBSERVATION_CONFLICT",
                "existing observation differs at %s" % c["timestamp"].isoformat())
    created = []
    with transaction.atomic():
        for c in missing:
            obs = StrategyReturnObservation.objects.create(
                strategy_version_id=result.version_id,
                backtest_result=result, pair_id=result.pair_id,
                timestamp=c["timestamp"], period="1h",
                net_return=c["net_return"], equity_before=c["equity_before"],
                equity_after=c["equity_after"],
                observation_schema_version=OBS_SCHEMA_VERSION,
                canonical_oos_hash=result.canonical_oos_hash,
                fold_curve_hash=c["fold_curve_hash"],
                source_evidence_hash=result.evidence_hash,
            )
            created.append(obs.pk)
    return {
        "result_id": result.pk,
        "source_points": len(returns),
        "created": len(created),
        "existing": existing_count,
        "conflicts": 0,
        "created_ids": created[:5],
    }


def verify_sealed_result(result: BacktestResult) -> tuple[bool, list[str]]:
    """Recompute sealed hashes and validate result integrity (read-only).

    Verifies canonical curve, fold/trades/data/experiment/coverage/full-params,
    manifest, gate settings, evidence snapshot/hash and sealed field consistency.
    """
    errors = []
    if result is None or result.sealed_at is None or not result.evidence_hash:
        return False, ["UNSEALED_RESULT"]
    if result.evidence_schema_version != EVIDENCE_SCHEMA_VERSION:
        errors.append("EVIDENCE_SCHEMA_MISMATCH")
    if not result.canonical_oos_hash or not result.manifest_hash:
        errors.append("MISSING_HASHES")
    if result.version_id is None or result.pair_id is None:
        return False, errors + ["MISSING_PROVENANCE_FK"]
    try:
        version = StrategyVersion.objects.select_related("strategy").get(
            pk=result.version_id)
    except StrategyVersion.DoesNotExist:
        return False, errors + ["VERSION_NOT_FOUND"]
    if result.strategy != version.strategy.key:
        errors.append("STRATEGY_VERSION_MISMATCH")
    try:
        pair_symbol = result.pair.symbol
    except Exception:  # noqa: BLE001
        return False, errors + ["PAIR_NOT_FOUND"]
    if result.timeframe != "1h":
        errors.append("UNSUPPORTED_TIMEFRAME")
    canonical = None
    try:
        canonical = build_canonical_from_result(
            result, curve_semantics=result.curve_semantics or CURVE_NORMALIZED_INDEX)
        if canonical.coverage_status != "COMPLETE" or not canonical.gate_eligible:
            errors.append("INCOMPLETE_COVERAGE")
    except ContractError as exc:
        errors.append(exc.code)
    if canonical is None or canonical.coverage_status != "COMPLETE":
        return False, list(dict.fromkeys(errors))
    try:
        fold_manifest = _fold_manifest(result, canonical)
    except Exception:  # noqa: BLE001
        return False, list(dict.fromkeys(errors + ["FOLD_MANIFEST_UNAVAILABLE"]))
    computed_fold_hash = canonical_hash_v2(
        "wf.fold_manifest.v2", _clean_numbers(fold_manifest))
    if computed_fold_hash != result.fold_manifest_hash:
        errors.append("FOLD_MANIFEST_HASH_MISMATCH")
    computed_trades_hash = canonical_hash_v2(
        "wf.trades_manifest.v2",
        [{"fold_index": f["fold_index"], "trades_hash": f["trades_hash"]}
         for f in fold_manifest])
    if computed_trades_hash != result.trades_manifest_hash:
        errors.append("TRADES_MANIFEST_HASH_MISMATCH")
    computed_full_params_hash = compute_full_params_hash(
        [{"fold_index": f["fold_index"],
          "train_start": f["train_start"], "test_start": f["test_start"],
          "params": f["params"], "params_hash": f["params_hash"]}
         for f in fold_manifest])
    if computed_full_params_hash != result.full_params_hash:
        errors.append("FULL_PARAMS_HASH_MISMATCH")
    coverage_manifest = {
        "schema_version": OOS_SCHEMA_VERSION,
        "status": "COMPLETE",
        "period": "1h",
        "folds": [{
            "fold_index": f["fold_index"],
            "test_start": f["test_start"], "test_end": f["test_end"],
            "expected_bars": f["expected_bars"], "actual_bars": f["actual_bars"],
            "coverage_status": f["coverage_status"],
        } for f in fold_manifest],
        "expected_bars_total": sum(f["expected_bars"] for f in fold_manifest),
        "actual_bars_total": sum(f["actual_bars"] for f in fold_manifest),
        "gaps": [],
    }
    computed_coverage_hash = canonical_hash_v2(
        "wf.coverage.v2", _clean_numbers(coverage_manifest))
    if computed_coverage_hash != result.coverage_manifest_hash:
        errors.append("COVERAGE_MANIFEST_HASH_MISMATCH")
    if result.coverage_manifest:
        try:
            if canonical_json_v2(_clean_numbers(result.coverage_manifest)) != canonical_json_v2(
                    _clean_numbers(coverage_manifest)):
                errors.append("COVERAGE_MANIFEST_MISMATCH")
        except Exception:  # noqa: BLE001
            errors.append("COVERAGE_MANIFEST_INVALID")
    if result.data_manifest:
        computed_data_hash = compute_data_manifest_hash(
            _clean_numbers(result.data_manifest))
        if computed_data_hash != result.data_manifest_hash:
            errors.append("DATA_MANIFEST_HASH_MISMATCH")
    else:
        computed_data_hash = ""
        errors.append("MISSING_DATA_MANIFEST")
    if result.experiment_config:
        computed_experiment_hash = compute_experiment_config_hash(
            _clean_numbers(result.experiment_config))
        if computed_experiment_hash != result.experiment_config_hash:
            errors.append("EXPERIMENT_CONFIG_HASH_MISMATCH")
        exp = result.experiment_config if isinstance(result.experiment_config, dict) else {}
        if (exp.get("pair_id") != result.pair_id
                or exp.get("timeframe") != result.timeframe
                or exp.get("strategy") != result.strategy
                or exp.get("engine_version") != result.engine_version
                or exp.get("protocol_version") != result.protocol_version
                or str(exp.get("strategy_config_hash")) != str(version.config_hash)):
            errors.append("EXPERIMENT_CONFIG_LINKAGE_MISMATCH")
    else:
        computed_experiment_hash = ""
        errors.append("MISSING_EXPERIMENT_CONFIG")
    canonical_provenance = {
        "engine_version": result.engine_version,
        "strategy_config_hash": version.config_hash,
        "experiment_config_hash": computed_experiment_hash,
        "full_params_hash": computed_full_params_hash,
        "pair_id": result.pair_id,
        "timeframe": result.timeframe,
        "period": "1h",
        "data_manifest_hash": computed_data_hash,
        "coverage_manifest_hash": computed_coverage_hash,
        "fold_manifest_hash": computed_fold_hash,
        "trades_manifest_hash": computed_trades_hash,
    }
    computed_canonical_hash = compute_canonical_oos_hash(
        canonical, canonical_provenance)
    if computed_canonical_hash != result.canonical_oos_hash:
        errors.append("CANONICAL_HASH_MISMATCH")
    gate_snapshot = result.gate_settings_snapshot if isinstance(
        result.gate_settings_snapshot, dict) else {}
    required_gate_keys = (
        "min_deflated_sharpe", "min_oos_trades", "max_oos_drawdown_pct",
        "research_max_age_days", "require_research_approval",
        "trials_multiplicity", "dsr_contract_version", "gate_engine_version",
        "dsr_impl_hash",
    )
    if any(gate_snapshot.get(k) is None for k in required_gate_keys):
        errors.append("INCOMPLETE_GATE_SETTINGS_SNAPSHOT")
    computed_gate_hash = canonical_hash_v2(
        "wf.gate_settings.v2", _clean_numbers(gate_snapshot))
    if computed_gate_hash != result.gate_settings_hash:
        errors.append("GATE_SETTINGS_HASH_MISMATCH")
    manifest_payload = {
        "schema_version": OOS_SCHEMA_VERSION,
        "curve_semantics": result.curve_semantics,
        "protocol_version": result.protocol_version,
        "numeric_contract": result.numeric_contract,
        "strategy": result.strategy,
        "timeframe": result.timeframe,
        "pair_id": result.pair_id,
        "engine_version": result.engine_version,
        "strategy_config_hash": version.config_hash,
        "experiment_config_hash": computed_experiment_hash,
        "full_params_hash": computed_full_params_hash,
        "data_manifest_hash": computed_data_hash,
        "coverage_manifest_hash": computed_coverage_hash,
        "fold_manifest_hash": computed_fold_hash,
        "trades_manifest_hash": computed_trades_hash,
        "canonical_oos_hash": computed_canonical_hash,
        "initial_equity": _clean_numbers(
            (result.metrics or {}).get("initial_equity", 100.0)),
    }
    computed_manifest_hash = canonical_hash_v2(
        "wf.manifest.v2", manifest_payload)
    if computed_manifest_hash != result.manifest_hash:
        errors.append("MANIFEST_HASH_MISMATCH")
    last_close = canonical.canonical_returns[-1][0]
    if result.data_end != last_close:
        errors.append("DATA_END_MISMATCH")
    ev = result.validation_evidence if isinstance(
        result.validation_evidence, dict) else {}
    gate_passed = ev.get("gate_passed")
    if not isinstance(gate_passed, bool):
        errors.append("INVALID_GATE_EVIDENCE")
        gate_passed = False
    expected_validation_status = "PASSED" if gate_passed else "FAILED"
    if result.validation_status != expected_validation_status:
        errors.append("VALIDATION_STATUS_INCONSISTENT")
    dsr = effective_dsr(result)
    if dsr is None:
        errors.append("EFFECTIVE_DSR_UNAVAILABLE")
    evidence_payload = {
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "version_id": str(version.pk),
        "version_config_hash": version.config_hash,
        "strategy": result.strategy,
        "backtest_result_id": result.pk,
        "pair_id": result.pair_id,
        "pair_symbol": pair_symbol,
        "timeframe": result.timeframe,
        "period": "1h",
        "engine_version": result.engine_version,
        "protocol_version": result.protocol_version,
        "curve_semantics": result.curve_semantics,
        "numeric_contract": result.numeric_contract,
        "experiment_config_hash": computed_experiment_hash,
        "full_params_hash": computed_full_params_hash,
        "data_manifest_hash": computed_data_hash,
        "coverage_manifest_hash": computed_coverage_hash,
        "fold_manifest_hash": computed_fold_hash,
        "trades_manifest_hash": computed_trades_hash,
        "canonical_oos_hash": computed_canonical_hash,
        "manifest_hash": computed_manifest_hash,
        "multiplicity_contract": _clean_numbers(result.multiplicity_contract),
        "gate_settings_snapshot": _clean_numbers(gate_snapshot),
        "gate_settings_hash": computed_gate_hash,
        "oos_net_return_pct": _clean_numbers(result.oos_net_return_pct),
        "oos_max_drawdown_pct": _clean_numbers(result.oos_max_drawdown_pct),
        "oos_sharpe": _clean_numbers(result.oos_sharpe),
        "oos_trades": result.oos_trades,
        "dsr_stored": _clean_numbers(result.deflated_sharpe),
        "dsr_multiplicity": _clean_numbers(result.deflated_sharpe_multiplicity),
        "dsr_trials": result.deflated_sharpe_trials,
        "effective_dsr": str(dsr) if dsr is not None else None,
        "min_dsr": str(ev.get("min_dsr")),
        "gate_passed": gate_passed,
        "gate_reason": str(ev.get("gate_reason") or ""),
        "validation_status": result.validation_status,
        "result_status": result.status,
        "is_oos_positive": bool(result.is_oos_positive),
        "approved_for_live": bool(result.approved_for_live),
        "data_start": result.data_start,
        "data_end": result.data_end,
        "sealed_at": result.sealed_at,
        "validation_evidence": _clean_numbers(ev),
        "fold_results_hash": canonical_hash_v2(
            "wf.fold_results.v2", _clean_numbers(result.fold_results)),
        "params_hash": canonical_hash_v2(
            "wf.result_params.v2", _clean_numbers(result.params)),
        "metrics_hash": canonical_hash_v2(
            "wf.result_metrics.v2", _clean_numbers(result.metrics)),
        "data_fingerprint": result.data_fingerprint,
        "folds": result.folds,
    }
    computed_evidence_hash = compute_evidence_hash(evidence_payload)
    if computed_evidence_hash != result.evidence_hash:
        errors.append("EVIDENCE_HASH_MISMATCH")
    errors.extend(approval_contract_errors(
        result.protocol_version, result.multiplicity_contract,
        result.numeric_contract))
    return not errors, list(dict.fromkeys(errors))
