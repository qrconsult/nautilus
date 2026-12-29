"""F6-1 pure in-memory tests for DerivativesMetric snapshot contract.

No Django ORM, database, network, writer, collector or runtime access. The
snapshot contract is current-snapshot-only and never claims settled funding or
continuous OI history.
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from pathlib import Path

import pytest

from apps.market_data import derivatives_contract as dc


NOW = datetime(2026, 1, 2, 12, 0, 0, tzinfo=dt_timezone.utc)
EVENT = NOW - timedelta(minutes=5)
COLLECTION = NOW - timedelta(minutes=4)


def _record(**overrides):
    defaults = dict(
        pair="BTC/USDT:USDT",
        timestamp=EVENT,
        event_time=EVENT,
        collection_time=COLLECTION,
        funding_rate=Decimal("0.0001"),
        predicted_funding_rate=Decimal("0.0002"),
        open_interest=Decimal("100.5"),
        open_interest_usd=Decimal("10000"),
        mark_price=Decimal("100"),
        spot_price=Decimal("100"),
        next_funding_time=None,
        status="OK",
        funding_status="OK",
        oi_status="OK",
        mark_status="OK",
        spot_status="OK",
        source_exchange="bybit",
        schema_ingestion_version="deriv-snapshot-contract-v1",
        reason_code=None,
        detail=None,
        is_legacy=None,
    )
    defaults.update(overrides)
    if "event_time" in overrides and "timestamp" not in overrides:
        defaults["timestamp"] = overrides["event_time"]
    return dc.DerivativesRecord(**defaults)


def _observation(status="MISSING", **overrides):
    values = dict(
        timestamp=EVENT,
        event_time=None,
        collection_time=COLLECTION,
        funding_rate=None,
        predicted_funding_rate=None,
        open_interest=None,
        open_interest_usd=None,
        mark_price=None,
        spot_price=None,
        status=status,
        funding_status=status,
        oi_status=status,
        mark_status=status,
        spot_status=status,
        source_exchange=None,
        schema_ingestion_version=None,
        reason_code="NO_DATA" if status == "MISSING" else "READ_ERROR",
        detail="synthetic observation",
    )
    values.update(overrides)
    if overrides.get("event_time") is not None and "timestamp" not in overrides:
        values["timestamp"] = overrides["event_time"]
    return _record(**values)


def test_module_is_pure_dependency_free_and_has_explicit_non_claims():
    source = Path(dc.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported_roots = set()
    imported_modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
                imported_modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])
            imported_modules.add(node.module)
    assert "django" not in imported_roots
    assert "apps" not in imported_roots
    forbidden_roots = {
        "requests", "urllib", "socket", "ccxt", "apscheduler",
        "scheduler_safety",
    }
    assert not (imported_roots & forbidden_roots)
    for forbidden in (
        "DerivativesMetric", "Candle", "FundingHistory",
        "OpenInterestHistory", "funding_contract", "oi_contract",
    ):
        assert all(forbidden not in module for module in imported_modules)
    assert "timezone.now" not in source
    assert "datetime.now" not in source
    assert "time.time(" not in source

    assert dc.APPROVED_DERIVATIVES_SCHEMA_VERSION == "deriv-snapshot-contract-v1"
    assert dc.DEFAULT_DERIV_MAX_AGE_MINUTES == 15.0
    assert dc.CURRENT_SNAPSHOT_ONLY is True
    assert dc.SETTLED_FUNDING_CLAIMED is False
    assert dc.CONTINUOUS_OI_HISTORY_CLAIMED is False


def test_full_ok_snapshot_trusted_explicit_zero_allowed_and_flags_present():
    result = dc.validate_derivatives_snapshot(_record(), evaluation_time=NOW)
    assert result.trusted is True
    assert result.derived_state == dc.DERIVED_TRUSTED
    assert result.reasons == ()
    assert result.provenance_complete is True
    assert result.status_ok is True
    assert result.partial is False
    assert result.field_statuses_valid is True
    assert result.funding_trusted is True
    assert result.oi_trusted is True
    assert result.mark_trusted is True
    assert result.spot_trusted is True
    assert result.event_time_valid is True
    assert result.collection_time_valid is True
    assert result.future_event is False
    assert result.future_collection is False
    assert result.stale is False
    assert result.legacy is False
    assert result.is_fresh is True
    assert result.max_age_minutes == 15.0
    assert result.snapshot_age_minutes == pytest.approx(5.0)
    assert result.current_snapshot_only is True
    assert result.settled_funding_claimed is False
    assert result.continuous_oi_history_claimed is False
    assert result.score is None
    assert result.score_state == dc.SCORE_STATE_UNAVAILABLE

    zero = dc.validate_derivatives_snapshot(
        _record(
            funding_rate=Decimal("0"),
            predicted_funding_rate=Decimal("0"),
            open_interest=Decimal("0"),
            open_interest_usd=Decimal("0"),
            mark_price=Decimal("0"),
            spot_price=Decimal("0"),
        ),
        evaluation_time=NOW,
    )
    assert zero.trusted is True, zero.reasons
    assert zero.derived_state == dc.DERIVED_TRUSTED
    assert zero.funding_trusted is True
    assert zero.oi_trusted is True
    assert zero.mark_trusted is True
    assert zero.spot_trusted is True

    negative_funding = dc.validate_derivatives_snapshot(
        _record(funding_rate=Decimal("-0.0002")), evaluation_time=NOW,
    )
    assert negative_funding.trusted is True, negative_funding.reasons


def test_spot_not_applicable_without_fake_zeros_is_valid_trusted_ok():
    spot = _record(
        pair="BTC/USDT",
        funding_rate=None,
        predicted_funding_rate=None,
        open_interest=None,
        open_interest_usd=None,
        funding_status="NOT_APPLICABLE",
        oi_status="NOT_APPLICABLE",
        mark_price=Decimal("50000"),
        mark_status="OK",
        spot_price=Decimal("50000"),
        spot_status="OK",
    )
    result = dc.validate_derivatives_snapshot(spot, evaluation_time=NOW)
    assert result.trusted is True, result.reasons
    assert result.derived_state == dc.DERIVED_TRUSTED
    assert result.funding_trusted is False
    assert result.oi_trusted is False
    assert result.mark_trusted is True
    assert result.spot_trusted is True
    assert result.reasons == ()

    spot_without_spot_feed = dc.validate_derivatives_snapshot(
        _record(
            pair="BTC/USDT",
            funding_rate=None,
            predicted_funding_rate=None,
            open_interest=None,
            open_interest_usd=None,
            funding_status="NOT_APPLICABLE",
            oi_status="NOT_APPLICABLE",
            mark_price=Decimal("50000"),
            mark_status="OK",
            spot_price=None,
            spot_status="NOT_APPLICABLE",
        ),
        evaluation_time=NOW,
    )
    assert spot_without_spot_feed.trusted is True
    assert spot_without_spot_feed.spot_trusted is False

    fake_zero = dc.validate_derivatives_snapshot(
        _record(
            pair="BTC/USDT",
            funding_rate=Decimal("0"),
            funding_status="NOT_APPLICABLE",
            oi_status="NOT_APPLICABLE",
            open_interest=None,
            open_interest_usd=None,
        ),
        evaluation_time=NOW,
    )
    assert fake_zero.trusted is False
    assert dc.REASON_UNEXPECTED_VALUE in fake_zero.reasons
    assert fake_zero.funding_trusted is False


def test_partial_error_missing_isolation_null_enforcement_and_field_flags():
    partial = _record(
        status="PARTIAL",
        funding_status="ERROR",
        funding_rate=None,
        predicted_funding_rate=None,
    )
    result = dc.validate_derivatives_snapshot(partial, evaluation_time=NOW)
    assert result.trusted is True, result.reasons
    assert result.derived_state == dc.DERIVED_PARTIAL
    assert result.partial is True
    assert result.status_ok is False
    assert result.funding_trusted is False
    assert result.oi_trusted is True
    assert result.mark_trusted is True
    assert result.spot_trusted is True
    assert result.reasons == ()

    partial_missing_oi = _record(
        status="PARTIAL",
        oi_status="MISSING",
        open_interest=None,
        open_interest_usd=None,
    )
    oi_missing = dc.validate_derivatives_snapshot(
        partial_missing_oi, evaluation_time=NOW,
    )
    assert oi_missing.trusted is True, oi_missing.reasons
    assert oi_missing.oi_trusted is False
    assert oi_missing.funding_trusted is True
    assert oi_missing.mark_trusted is True
    assert oi_missing.spot_trusted is True

    failed_with_zero = dc.validate_derivatives_snapshot(
        _record(
            status="PARTIAL",
            funding_status="ERROR",
            funding_rate=Decimal("0"),
            predicted_funding_rate=None,
        ),
        evaluation_time=NOW,
    )
    assert failed_with_zero.trusted is False
    assert dc.REASON_UNEXPECTED_VALUE in failed_with_zero.reasons
    assert failed_with_zero.funding_trusted is False

    failed_with_predicted_zero = dc.validate_derivatives_snapshot(
        _record(
            status="PARTIAL",
            funding_status="MISSING",
            funding_rate=None,
            predicted_funding_rate=Decimal("0"),
        ),
        evaluation_time=NOW,
    )
    assert failed_with_predicted_zero.trusted is False
    assert dc.REASON_UNEXPECTED_VALUE in failed_with_predicted_zero.reasons

    partial_zero_ok_isolated = dc.validate_derivatives_snapshot(
        _record(
            status="PARTIAL",
            funding_status="ERROR",
            funding_rate=None,
            predicted_funding_rate=None,
            open_interest=Decimal("0"),
            open_interest_usd=Decimal("0"),
        ),
        evaluation_time=NOW,
    )
    assert partial_zero_ok_isolated.trusted is True
    assert partial_zero_ok_isolated.oi_trusted is True
    assert partial_zero_ok_isolated.funding_trusted is False


def test_missing_and_error_observations_require_null_and_valid_statuses():
    clean_missing = _observation()
    missing = dc.validate_derivatives_snapshot(clean_missing, evaluation_time=NOW)
    assert missing.trusted is False
    assert missing.derived_state == dc.DERIVED_MISSING
    assert dc.REASON_STATUS_MISSING in missing.reasons
    assert missing.funding_trusted is False
    assert missing.oi_trusted is False
    assert missing.mark_trusted is False
    assert missing.spot_trusted is False
    assert missing.legacy is False

    clean_error = _observation(status="ERROR")
    error = dc.validate_derivatives_snapshot(clean_error, evaluation_time=NOW)
    assert error.trusted is False
    assert error.derived_state == dc.DERIVED_ERROR
    assert dc.REASON_STATUS_ERROR in error.reasons

    for status in ("MISSING", "ERROR"):
        for field in (
            "funding_rate", "predicted_funding_rate", "open_interest",
            "open_interest_usd", "mark_price", "spot_price",
        ):
            bad = dc.validate_derivatives_snapshot(
                _observation(status=status, **{field: Decimal("0")}),
                evaluation_time=NOW,
            )
            assert bad.trusted is False, (status, field)
            assert dc.REASON_UNEXPECTED_VALUE in bad.reasons, (status, field)

    no_collection = dc.validate_derivatives_snapshot(
        _observation(collection_time=None), evaluation_time=NOW,
    )
    assert no_collection.trusted is False
    assert dc.REASON_MISSING_COLLECTION_TIME in no_collection.reasons

    no_field_status = dc.validate_derivatives_snapshot(
        _observation(funding_status=None), evaluation_time=NOW,
    )
    assert no_field_status.trusted is False
    assert dc.REASON_INVALID_FIELD_STATUS in no_field_status.reasons


def test_legacy_rows_untrusted_never_promoted_even_with_zero_defaults():
    legacy = dc.DerivativesRecord(
        pair="BTC/USDT:USDT",
        timestamp=EVENT,
        event_time=None,
        collection_time=None,
        funding_rate=Decimal("0"),
        predicted_funding_rate=None,
        open_interest=Decimal("0"),
        open_interest_usd=Decimal("0"),
        mark_price=Decimal("0"),
        spot_price=Decimal("0"),
        status=None,
        funding_status=None,
        oi_status=None,
        mark_status=None,
        spot_status=None,
        source_exchange=None,
        schema_ingestion_version=None,
    )
    assert dc.is_legacy_derivatives_record(legacy) is True
    result = dc.validate_derivatives_snapshot(legacy, evaluation_time=NOW)
    assert result.trusted is False
    assert result.derived_state == dc.DERIVED_LEGACY_UNTRUSTED
    assert result.reasons == (dc.REASON_LEGACY_ROW,)
    assert result.legacy is True
    assert result.funding_trusted is False
    assert result.oi_trusted is False
    assert result.mark_trusted is False
    assert result.spot_trusted is False
    assert result.current_snapshot_only is True
    assert result.settled_funding_claimed is False
    assert result.continuous_oi_history_claimed is False
    assert result.score is None
    assert result.score_state == dc.SCORE_STATE_UNAVAILABLE


def test_future_naive_non_utc_evaluation_and_timestamps_fail_closed():
    wrong_tz = dt_timezone(timedelta(hours=3))
    future_event_time = NOW + timedelta(hours=1)
    cases = [
        (_record(), None, dc.REASON_MISSING_EVALUATION_TIME),
        (_record(), NOW.replace(tzinfo=None), dc.REASON_INVALID_EVALUATION_TIME),
        (_record(), NOW.astimezone(wrong_tz), dc.REASON_INVALID_EVALUATION_TIME),
        (
            _record(event_time=EVENT.replace(tzinfo=None)),
            NOW, dc.REASON_NAIVE_EVENT_TIME,
        ),
        (
            _record(event_time=EVENT.astimezone(wrong_tz)),
            NOW, dc.REASON_EVENT_TIME_NOT_UTC,
        ),
        (
            _record(collection_time=COLLECTION.replace(tzinfo=None)),
            NOW, dc.REASON_NAIVE_COLLECTION_TIME,
        ),
        (
            _record(collection_time=COLLECTION.astimezone(wrong_tz)),
            NOW, dc.REASON_COLLECTION_TIME_NOT_UTC,
        ),
        (
            _record(
                event_time=future_event_time,
                collection_time=NOW - timedelta(minutes=1),
            ),
            NOW, dc.REASON_FUTURE_EVENT_TIMESTAMP,
        ),
        (
            _record(collection_time=NOW + timedelta(seconds=1)),
            NOW, dc.REASON_FUTURE_COLLECTION_TIMESTAMP,
        ),
    ]
    for record, evaluation, expected in cases:
        result = dc.validate_derivatives_snapshot(
            record, evaluation_time=evaluation,
        )
        assert result.trusted is False, (expected, result.reasons)
        assert expected in result.reasons, (expected, result.reasons)

    future_event = dc.validate_derivatives_snapshot(
        _record(
            event_time=future_event_time,
            collection_time=NOW - timedelta(minutes=1),
        ),
        evaluation_time=NOW,
    )
    assert future_event.future_event is True
    assert future_event.derived_state == dc.DERIVED_INCOMPLETE

    future_collection = dc.validate_derivatives_snapshot(
        _record(collection_time=NOW + timedelta(seconds=1)),
        evaluation_time=NOW,
    )
    assert future_collection.future_collection is True
    assert future_collection.derived_state == dc.DERIVED_INCOMPLETE

    boundary = dc.validate_derivatives_snapshot(
        _record(event_time=NOW, collection_time=NOW),
        evaluation_time=NOW,
    )
    assert boundary.trusted is True, boundary.reasons
    assert boundary.future_event is False
    assert boundary.future_collection is False


def test_stale_and_custom_max_age_minutes_policy():
    exactly_fifteen = dc.validate_derivatives_snapshot(
        _record(
            event_time=NOW - timedelta(minutes=15),
            collection_time=NOW - timedelta(minutes=14),
        ),
        evaluation_time=NOW,
    )
    assert exactly_fifteen.trusted is True, exactly_fifteen.reasons
    assert exactly_fifteen.stale is False
    assert exactly_fifteen.max_age_minutes == 15.0

    stale = dc.validate_derivatives_snapshot(
        _record(
            event_time=NOW - timedelta(minutes=15, seconds=1),
            collection_time=NOW - timedelta(minutes=14),
        ),
        evaluation_time=NOW,
    )
    assert stale.trusted is False
    assert stale.stale is True
    assert stale.derived_state == dc.DERIVED_STALE
    assert dc.REASON_STALE_SNAPSHOT in stale.reasons

    custom_fresh = dc.validate_derivatives_snapshot(
        _record(
            event_time=NOW - timedelta(minutes=30),
            collection_time=NOW - timedelta(minutes=29),
        ),
        evaluation_time=NOW,
        max_age_minutes=60,
    )
    assert custom_fresh.trusted is True, custom_fresh.reasons
    assert custom_fresh.stale is False
    assert custom_fresh.max_age_minutes == 60.0

    custom_stale = dc.validate_derivatives_snapshot(
        _record(
            event_time=NOW - timedelta(minutes=61),
            collection_time=NOW - timedelta(minutes=60),
        ),
        evaluation_time=NOW,
        max_age_minutes=60,
    )
    assert custom_stale.trusted is False
    assert custom_stale.stale is True
    assert dc.REASON_STALE_SNAPSHOT in custom_stale.reasons

    for bad_age in (0, -1, True, "15", float("nan"), float("inf")):
        bad = dc.validate_derivatives_snapshot(
            _record(), evaluation_time=NOW, max_age_minutes=bad_age,
        )
        assert bad.trusted is False, bad_age
        assert dc.REASON_INVALID_MAX_AGE_MINUTES in bad.reasons, bad_age
        assert bad.max_age_minutes is None


def test_mirror_provenance_source_version_and_status_checks():
    cases = [
        ("mirror_mismatch", _record(timestamp=EVENT + timedelta(minutes=1)),
         dc.REASON_TS_MIRROR_MISMATCH),
        ("missing_event", _record(event_time=None),
         dc.REASON_MISSING_EVENT_TIME),
        ("missing_collection", _record(collection_time=None),
         dc.REASON_MISSING_COLLECTION_TIME),
        ("missing_source", _record(source_exchange=None),
         dc.REASON_MISSING_SOURCE_EXCHANGE),
        ("empty_source", _record(source_exchange=""),
         dc.REASON_INVALID_SOURCE_EXCHANGE),
        ("padded_source", _record(source_exchange=" bybit "),
         dc.REASON_INVALID_SOURCE_EXCHANGE),
        ("long_source", _record(source_exchange="x" * 33),
         dc.REASON_INVALID_SOURCE_EXCHANGE),
        ("missing_version", _record(schema_ingestion_version=None),
         dc.REASON_MISSING_SCHEMA_VERSION),
        ("wrong_version", _record(schema_ingestion_version="funding-contract-v1"),
         dc.REASON_INVALID_SCHEMA_VERSION),
        ("status_none", _record(status=None),
         dc.REASON_INVALID_STATUS),
        ("status_broken", _record(status="BROKEN"),
         dc.REASON_INVALID_STATUS),
        ("field_status_broken", _record(funding_status="BROKEN"),
         dc.REASON_INVALID_FIELD_STATUS),
        ("field_status_none", _record(oi_status=None),
         dc.REASON_INVALID_FIELD_STATUS),
    ]
    for label, record, expected in cases:
        result = dc.validate_derivatives_snapshot(record, evaluation_time=NOW)
        assert result.trusted is False, label
        assert expected in result.reasons, (label, result.reasons)
        if label in {
            "missing_event", "missing_collection", "missing_source",
            "missing_version", "mirror_mismatch",
        }:
            assert result.provenance_complete is False, label

    invalid_status = dc.validate_derivatives_snapshot(
        _record(status="BROKEN"), evaluation_time=NOW,
    )
    assert invalid_status.derived_state != dc.DERIVED_TRUSTED


def test_status_consistency_and_numeric_value_validation():
    inconsistent_cases = [
        _record(funding_status="ERROR", funding_rate=None,
                predicted_funding_rate=None),
        _record(
            funding_status="NOT_APPLICABLE", funding_rate=None,
            predicted_funding_rate=None, oi_status="NOT_APPLICABLE",
            open_interest=None, open_interest_usd=None,
            mark_status="NOT_APPLICABLE", mark_price=None,
            spot_status="NOT_APPLICABLE", spot_price=None,
        ),
        _record(status="PARTIAL"),
        _record(
            status="MISSING", funding_status="MISSING", oi_status="OK",
            open_interest=Decimal("100"), open_interest_usd=None,
            mark_status="MISSING", mark_price=None,
            spot_status="MISSING", spot_price=None,
            funding_rate=None, predicted_funding_rate=None,
        ),
    ]
    for record in inconsistent_cases:
        result = dc.validate_derivatives_snapshot(record, evaluation_time=NOW)
        assert result.trusted is False
        assert dc.REASON_STATUS_FIELD_MISMATCH in result.reasons

    missing_value_cases = [
        (_record(funding_rate=None), dc.REASON_MISSING_FUNDING_RATE),
        (_record(open_interest=None), dc.REASON_MISSING_OPEN_INTEREST),
        (_record(mark_price=None), dc.REASON_MISSING_MARK_PRICE),
        (_record(spot_price=None), dc.REASON_MISSING_SPOT_PRICE),
    ]
    for record, expected in missing_value_cases:
        result = dc.validate_derivatives_snapshot(record, evaluation_time=NOW)
        assert result.trusted is False
        assert expected in result.reasons

    invalid_value_cases = [
        _record(funding_rate="0.0001"),
        _record(funding_rate=True),
        _record(funding_rate=Decimal("NaN")),
        _record(predicted_funding_rate=float("inf")),
        _record(open_interest=Decimal("-1")),
        _record(open_interest_usd=Decimal("-1")),
        _record(open_interest=False),
        _record(mark_price=Decimal("-2")),
        _record(spot_price=float("nan")),
    ]
    for record in invalid_value_cases:
        result = dc.validate_derivatives_snapshot(record, evaluation_time=NOW)
        assert result.trusted is False
        assert dc.REASON_INVALID_VALUE in result.reasons


def test_duplicate_trusted_identities_detected_in_batch():
    first = _record(event_time=EVENT, collection_time=COLLECTION)
    second = _record(event_time=EVENT, collection_time=COLLECTION)
    duplicate = dc.evaluate_derivatives_snapshots(
        [first, second], evaluation_time=NOW,
    )
    assert duplicate.trusted is False
    assert duplicate.duplicates == 1
    assert duplicate.unique_events == 1
    assert duplicate.reasons == (dc.REASON_DUPLICATES,) or (
        dc.REASON_DUPLICATES in duplicate.reasons
    )
    assert dc.REASON_DUPLICATES in duplicate.reasons
    assert duplicate.derived_state == dc.DERIVED_INCOMPLETE

    clean = dc.evaluate_derivatives_snapshots([first], evaluation_time=NOW)
    assert clean.trusted is True
    assert clean.duplicates == 0
    assert clean.unique_events == 1
    assert clean.derived_state == dc.DERIVED_TRUSTED

    different_pair = _record(
        pair="ETH/USDT:USDT", event_time=EVENT, collection_time=COLLECTION,
    )
    distinct = dc.evaluate_derivatives_snapshots(
        [first, different_pair], evaluation_time=NOW,
    )
    assert distinct.trusted is True
    assert distinct.duplicates == 0
    assert distinct.unique_events == 2


def test_batch_evaluation_aggregates_flags_and_empty_series():
    event_a = NOW - timedelta(minutes=10)
    event_b = NOW - timedelta(minutes=2)
    records = [
        _record(event_time=event_a, collection_time=event_a + timedelta(minutes=1)),
        _record(
            status="PARTIAL",
            funding_status="ERROR",
            funding_rate=None,
            predicted_funding_rate=None,
            event_time=event_b,
            collection_time=event_b + timedelta(minutes=1),
        ),
    ]
    batch = dc.evaluate_derivatives_snapshots(
        records, evaluation_time=NOW, max_age_minutes=30,
    )
    assert batch.trusted is True, batch.reasons
    assert batch.records == 2
    assert batch.trusted_records == 2
    assert batch.unique_events == 2
    assert batch.duplicates == 0
    assert batch.legacy_records == 0
    assert batch.status_counts == {"OK": 1, "PARTIAL": 1}
    assert batch.funding_trusted_records == 1
    assert batch.oi_trusted_records == 2
    assert batch.mark_trusted_records == 2
    assert batch.spot_trusted_records == 2
    assert batch.last_event_timestamp == event_b
    assert batch.max_age_minutes == 30.0
    assert batch.current_snapshot_only is True
    assert batch.settled_funding_claimed is False
    assert batch.continuous_oi_history_claimed is False
    assert batch.derived_state == dc.DERIVED_PARTIAL

    stale_batch = dc.evaluate_derivatives_snapshots(
        [_record(
            event_time=NOW - timedelta(minutes=20),
            collection_time=NOW - timedelta(minutes=19),
        )],
        evaluation_time=NOW,
    )
    assert stale_batch.trusted is False
    assert stale_batch.stale is True
    assert stale_batch.derived_state == dc.DERIVED_STALE

    empty = dc.evaluate_derivatives_snapshots([], evaluation_time=NOW)
    assert empty.trusted is False
    assert empty.records == 0
    assert empty.trusted_records == 0
    assert empty.derived_state == dc.DERIVED_INCOMPLETE
    assert dc.REASON_EMPTY_SERIES in empty.reasons
