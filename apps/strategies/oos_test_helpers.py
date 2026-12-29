"""Shared test fixture helpers for sealed canonical OOS sources (obs-v2).

Not a Django test module (name does not start with ``test``); used by legacy
B2/PAPER tests to create valid sealed wf-oos-v2 BacktestResult + obs-v2
StrategyReturnObservation rows through the production writer.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_EVEN

from apps.accounts.models import SystemGlobalSettings
from apps.strategies.dsr import TRIALS_MULTIPLICITY, quantize_dsr
from apps.strategies.gate import ResearchGate
from apps.strategies.models import (
    BacktestResult, ResearchApprovalRecord, Strategy, StrategyVersion,
)
from apps.strategies.oos_contract import (
    CURVE_NORMALIZED_INDEX,
    MULTIPLICITY_APPROVED_776,
    NUMERIC_D1,
    PROTOCOL_APPROVED_FOR_B2,
    PROTOCOL_P2,
    canonical_decimal_str,
    canonical_hash_v2,
)
from apps.strategies.oos_provenance import (
    APPROVAL_REF_KEYS,
    approval_contract_payloads,
    seal_backtest_result,
    write_canonical_observations,
)

EQUITY_QUANT = Decimal("0.00000001")


def _quant_eq(value: Decimal) -> Decimal:
    q = value.quantize(EQUITY_QUANT, rounding=ROUND_HALF_EVEN)
    return Decimal("0.00000000") if q == 0 else q


def _default_settings(settings):
    if settings is not None:
        return settings
    row = SystemGlobalSettings.objects.order_by("pk").first()
    return row if row is not None else SystemGlobalSettings()


def ensure_test_approvals(protocol_version, multiplicity_contract,
                          numeric_contract):
    """Create TEST_FIXTURE_ONLY approval registry rows and bind refs.

    Production code must never create approval records; operator approval is
    an external action. This helper exists solely for test fixtures.
    """
    mc = dict(multiplicity_contract or {})
    for slot, spec in approval_contract_payloads(
            protocol_version, mc, numeric_contract).items():
        ref = "TEST_FIXTURE-%s-%s" % (
            spec["approval_type"],
            canonical_hash_v2("test.approval.ref.v1", spec["payload"])[:16],
        )
        if ResearchApprovalRecord.objects.filter(approval_ref=ref).exists():
            rec = ResearchApprovalRecord.objects.get(approval_ref=ref)
            if rec.payload_hash != canonical_hash_v2(
                    "research.approval.v1", spec["payload"]):
                raise AssertionError("test approval record payload mismatch")
        else:
            ResearchApprovalRecord.objects.create(
                approval_type=spec["approval_type"],
                approval_ref=ref,
                status=ResearchApprovalRecord.STATUS_ACTIVE,
                payload=spec["payload"],
                approved_by="TEST_FIXTURE_ONLY",
            )
        mc[APPROVAL_REF_KEYS[slot]] = ref
    return mc


def make_sealed_source(
    *,
    pair,
    strategy_key,
    returns,
    timestamps=None,
    end_ts=None,
    version=None,
    version_number=1,
    version_status="PASSED",
    config_snapshot=None,
    score="0.9682",
    min_dsr="0.9500",
    trials=TRIALS_MULTIPLICITY,
    gate_passed=True,
    protocol_version=PROTOCOL_P2,
    curve_semantics=CURVE_NORMALIZED_INDEX,
    numeric_contract=NUMERIC_D1,
    multiplicity_contract=None,
    settings=None,
    initial_equity=Decimal("100"),
    seal=True,
    write_observations=True,
    result_kwargs=None,
    fold_kwargs=None,
):
    """Create (version, result) with sealed canonical source and obs-v2 rows.

    ``returns`` are per-bar returns aligned to closed-bar timestamps. If
    ``timestamps`` is omitted, ``end_ts`` is the last closed timestamp and the
    series occupies the preceding holes consecutively. Returns may be empty
    only when ``seal=False``.
    """
    returns = [Decimal(str(r)) for r in returns]
    if timestamps is not None:
        closed = [
            ts.astimezone(timezone.utc) if isinstance(ts, datetime)
            else datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(timezone.utc)
            for ts in timestamps
        ]
    elif end_ts is not None:
        end = (
            end_ts.astimezone(timezone.utc)
            if isinstance(end_ts, datetime)
            else datetime.fromisoformat(str(end_ts).replace("Z", "+00:00")).astimezone(timezone.utc)
        )
        closed = [end - timedelta(hours=len(returns) - 1 - i)
                  for i in range(len(returns))]
    else:
        raise ValueError("timestamps or end_ts is required")
    if len(closed) != len(returns):
        raise ValueError("timestamps length must match returns length")
    for a, b in zip(closed, closed[1:]):
        if b - a != timedelta(hours=1):
            raise ValueError("sealed test series must be contiguous hourly")

    if version is None:
        strategy = Strategy.objects.create(key=strategy_key, name=strategy_key)
        config = (
            dict(config_snapshot) if config_snapshot is not None
            else {"timeframe": "1h", "study_pair": pair.symbol}
        )
        version = StrategyVersion.objects.create(
            strategy=strategy,
            version_number=version_number,
            config_snapshot=config,
            status=version_status,
        )

    if closed:
        start_open = closed[0] - timedelta(hours=1)
        test_end = closed[-1]
    else:
        start_open = _default_end = None
        test_end = None

    eq = _quant_eq(Decimal(str(initial_equity)))
    points = []
    data_start = start_open
    for ts, r in zip(closed, returns):
        eq = _quant_eq(eq * (Decimal(1) + r))
        open_ts = ts - timedelta(hours=1)
        points.append([open_ts.isoformat(), float(eq)])

    fold = {
        "train_start": (start_open - timedelta(days=90)).isoformat()
        if start_open is not None else None,
        "train_end": start_open.isoformat() if start_open is not None else None,
        "test_start": start_open.isoformat() if start_open is not None else None,
        "test_end": test_end.isoformat() if test_end is not None else None,
        "oos_curve": points,
        "params": {"strategy": strategy_key, "atr_stop_mult": 1.5},
        "trials": 16,
        "oos_trade_list": [],
    }
    if fold_kwargs:
        fold.update(fold_kwargs)

    score_q = quantize_dsr(score)
    ev = {
        "config_hash": version.config_hash,
        "dsr": str(score_q),
        "trials": trials,
        "min_dsr": str(min_dsr),
        "gate_passed": bool(gate_passed),
        "gate_reason": (
            "Research gate пройден" if gate_passed
            else "Research gate не пройден"
        ),
    }
    defaults = dict(
        pair=pair,
        strategy=strategy_key,
        version=version,
        timeframe="1h",
        engine_version=ResearchGate.ENGINE_VERSION,
        status="PASSED" if gate_passed else "FAILED",
        is_oos_positive=bool(gate_passed),
        oos_trades=50 if gate_passed else 10,
        oos_net_return_pct=Decimal("3") if gate_passed else Decimal("-5"),
        oos_max_drawdown_pct=Decimal("5") if gate_passed else Decimal("30"),
        oos_sharpe=Decimal("1.2"),
        deflated_sharpe=Decimal(str(score)),
        deflated_sharpe_multiplicity=Decimal(str(score)),
        deflated_sharpe_trials=trials,
        validation_status="PASSED" if gate_passed else "FAILED",
        validation_evidence=ev,
        fold_results=[fold] if closed else [],
        metrics={"initial_equity": float(initial_equity)},
        data_start=data_start,
        data_end=test_end,
    )
    if result_kwargs:
        defaults.update(result_kwargs)
    result = BacktestResult.objects.create(**defaults)
    if not seal:
        return version, result

    mc = multiplicity_contract
    if mc is None:
        mc = {
            "protocol_eligibility_status": PROTOCOL_APPROVED_FOR_B2,
            "multiplicity_approval_status": MULTIPLICITY_APPROVED_776,
            "numeric_contract_approval_status": "APPROVED",
        }
    mc = ensure_test_approvals(protocol_version, mc, numeric_contract)
    settings_obj = _default_settings(settings)
    data_manifest = {
        "schema_version": "df-v2",
        "candles_hash": "a" * 64,
        "bars": len(closed),
        "data_start": canonical_decimal_str(Decimal("0")),
        "data_end": canonical_decimal_str(Decimal("0")),
    }
    sealed = seal_backtest_result(
        result,
        data_manifest=data_manifest,
        gate_settings=settings_obj,
        protocol_version=protocol_version,
        curve_semantics=curve_semantics,
        numeric_contract=numeric_contract,
        multiplicity_contract=mc,
    )
    if write_observations:
        write_canonical_observations(sealed)
    return version, sealed
