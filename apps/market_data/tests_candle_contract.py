"""Focused pure-Python tests for apps.market_data.candle_contract (P3-04).

No Django ORM, SQLite, network or production/restored/forensic DB access.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import inspect
import math

import pytest

from apps.market_data.candle_contract import (
    AVAILABILITY_UNAVAILABLE,
    DERIVED_EXCLUDED,
    DERIVED_INCOMPLETE,
    DERIVED_LEGACY_UNTRUSTED,
    DERIVED_MISSING,
    DERIVED_TRUSTED,
    DERIVED_UNAVAILABLE,
    DERIVED_UNTRUSTED,
    EXCLUDED_CANDLE_TIMEFRAMES,
    NOT_AVAILABLE,
    REASON_CANDLE_12H_EXCLUDED,
    REASON_COLLECTION_TIME_NOT_UTC,
    REASON_DUPLICATES,
    REASON_EMPTY_SERIES,
    REASON_EVENT_TIME_NOT_UTC,
    REASON_FUTURE_TIMESTAMP,
    REASON_INVALID_COVERAGE_INPUT,
    REASON_INVALID_VALUE,
    REASON_LEGACY_ROW,
    REASON_MISSED_BARS,
    REASON_MISSING_COLLECTION_TIME,
    REASON_MISSING_EVENT_TIME,
    REASON_MISSING_SOURCE_EXCHANGE,
    REASON_MISSING_STATUS,
    REASON_MISSING_VERSION,
    REASON_MIXED_SCOPE,
    REASON_NAIVE_COLLECTION_TIME,
    REASON_NAIVE_EVENT_TIME,
    REASON_OFF_GRID,
    REASON_OK_REQUIRES_VALUES,
    REASON_READ_UNAVAILABLE,
    REASON_STATUS_ERROR,
    REASON_STATUS_MISSING,
    REASON_UNKNOWN_STATUS,
    REASON_UNSUPPORTED_TIMEFRAME,
    REASON_ZERO_DENOMINATOR,
    SCORE_STATE_NOT_APPLICABLE,
    SCORE_STATE_UNAVAILABLE,
    TRUSTED_CANDLE_TIMEFRAMES,
    CandleRecord,
    compute_coverage,
    evaluate_candle_series,
    is_supported_funding_interval_hours,
    validate_candle_record,
)

NOW = datetime(2026, 1, 2, 12, 0, 0, tzinfo=timezone.utc)
EVENT = datetime(2026, 1, 2, 10, 0, 0, tzinfo=timezone.utc)
COLLECTION = datetime(2026, 1, 2, 10, 5, 0, tzinfo=timezone.utc)


def _record(**overrides):
    values = dict(
        pair="AAA/USDT:USDT",
        timeframe="1h",
        event_time=EVENT,
        collection_time=COLLECTION,
        open=Decimal("100"),
        high=Decimal("110"),
        low=Decimal("90"),
        close=Decimal("105"),
        volume=Decimal("1000"),
        status="OK",
        source_exchange="bybit",
        schema_ingestion_version="candle-contract-v1",
        availability="AVAILABLE",
        is_legacy=False,
    )
    values.update(overrides)
    return CandleRecord(**values)


def test_valid_aligned_record_admitted_trusted_without_claiming_fresh():
    result = validate_candle_record(_record(), evaluation_time=NOW)
    assert result.trusted is True
    assert result.derived_state == DERIVED_TRUSTED
    assert result.reasons == ()
    assert result.provenance_complete is True
    assert result.status_ok is True
    assert result.timeframe_supported is True
    assert result.aligned_grid is True
    assert result.future is False
    assert result.score is None
    assert result.score_state == SCORE_STATE_NOT_APPLICABLE
    assert result.is_fresh is False


def test_true_zero_with_explicit_ok_is_valid():
    result = validate_candle_record(
        _record(open=Decimal("0"), high=Decimal("0"), low=Decimal("0"),
                close=Decimal("0"), volume=Decimal("0")),
        evaluation_time=NOW,
    )
    assert result.trusted is True
    assert result.derived_state == DERIVED_TRUSTED


def test_missing_and_error_status_fail_closed_and_do_not_coerce_zero():
    missing = _record(status="MISSING", open=None, high=None, low=None,
                      close=None, volume=None)
    missing_result = validate_candle_record(missing, evaluation_time=NOW)
    assert missing_result.trusted is False
    assert missing_result.derived_state == DERIVED_UNTRUSTED
    assert REASON_STATUS_MISSING in missing_result.reasons
    assert missing.open is None  # validator does not mutate/coerce

    error = _record(status="ERROR", open=None, high=None, low=None,
                    close=None, volume=None)
    error_result = validate_candle_record(error, evaluation_time=NOW)
    assert error_result.trusted is False
    assert REASON_STATUS_ERROR in error_result.reasons

    unknown = _record(status="UNKNOWN")
    unknown_result = validate_candle_record(unknown, evaluation_time=NOW)
    assert unknown_result.trusted is False
    assert REASON_UNKNOWN_STATUS in unknown_result.reasons

    absent = _record(status=None)
    absent_result = validate_candle_record(absent, evaluation_time=NOW)
    assert absent_result.trusted is False
    assert REASON_MISSING_STATUS in absent_result.reasons

    not_applicable = _record(status="NOT_APPLICABLE")
    na_result = validate_candle_record(not_applicable, evaluation_time=NOW)
    assert na_result.trusted is False
    assert REASON_UNKNOWN_STATUS in na_result.reasons


def test_ok_requires_present_valid_values_and_rejects_invalid_numbers():
    missing_value = validate_candle_record(_record(close=None), evaluation_time=NOW)
    assert missing_value.trusted is False
    assert REASON_OK_REQUIRES_VALUES in missing_value.reasons

    invalid_bool = validate_candle_record(_record(open=True), evaluation_time=NOW)
    assert invalid_bool.trusted is False
    assert REASON_INVALID_VALUE in invalid_bool.reasons

    invalid_nan = validate_candle_record(_record(high=math.nan), evaluation_time=NOW)
    assert invalid_nan.trusted is False
    assert REASON_INVALID_VALUE in invalid_nan.reasons


def test_read_unavailable_is_distinct_from_missing_status():
    unavailable = validate_candle_record(
        _record(availability=AVAILABILITY_UNAVAILABLE),
        evaluation_time=NOW,
    )
    assert unavailable.trusted is False
    assert unavailable.derived_state == DERIVED_UNAVAILABLE
    assert unavailable.reasons == (REASON_READ_UNAVAILABLE,)
    assert REASON_STATUS_MISSING not in unavailable.reasons
    assert unavailable.provenance_complete is True
    assert unavailable.aligned_grid is True
    assert unavailable.future is False

    missing = validate_candle_record(
        _record(status="MISSING", open=None, high=None, low=None, close=None,
                volume=None),
        evaluation_time=NOW,
    )
    assert missing.derived_state == DERIVED_UNTRUSTED
    assert REASON_STATUS_MISSING in missing.reasons
    assert REASON_READ_UNAVAILABLE not in missing.reasons


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"source_exchange": None}, REASON_MISSING_SOURCE_EXCHANGE),
        ({"source_exchange": "   "}, REASON_MISSING_SOURCE_EXCHANGE),
        ({"event_time": None}, REASON_MISSING_EVENT_TIME),
        ({"collection_time": None}, REASON_MISSING_COLLECTION_TIME),
        ({"status": None}, REASON_MISSING_STATUS),
        ({"schema_ingestion_version": None}, REASON_MISSING_VERSION),
        ({"schema_ingestion_version": " "}, REASON_MISSING_VERSION),
    ],
)
def test_each_five_element_provenance_element_is_required(overrides, reason):
    result = validate_candle_record(_record(**overrides), evaluation_time=NOW)
    assert result.trusted is False
    assert result.provenance_complete is False
    assert reason in result.reasons


def test_naive_and_non_utc_timestamps_are_rejected_without_timezone_guessing():
    naive_event = EVENT.replace(tzinfo=None)
    result = validate_candle_record(_record(event_time=naive_event), evaluation_time=NOW)
    assert result.trusted is False
    assert REASON_NAIVE_EVENT_TIME in result.reasons

    naive_collection = COLLECTION.replace(tzinfo=None)
    result = validate_candle_record(
        _record(collection_time=naive_collection), evaluation_time=NOW
    )
    assert result.trusted is False
    assert REASON_NAIVE_COLLECTION_TIME in result.reasons

    non_utc = timezone(timedelta(hours=3))
    result = validate_candle_record(
        _record(event_time=EVENT.astimezone(non_utc)), evaluation_time=NOW
    )
    assert result.trusted is False
    assert REASON_EVENT_TIME_NOT_UTC in result.reasons

    result = validate_candle_record(
        _record(collection_time=COLLECTION.astimezone(non_utc)), evaluation_time=NOW
    )
    assert result.trusted is False
    assert REASON_COLLECTION_TIME_NOT_UTC in result.reasons


def test_event_time_not_collection_time_drives_future_check():
    future_event = NOW + timedelta(hours=1)
    result = validate_candle_record(
        _record(event_time=future_event, collection_time=EVENT),
        evaluation_time=NOW,
    )
    assert result.trusted is False
    assert result.future is True
    assert result.derived_state == DERIVED_INCOMPLETE
    assert REASON_FUTURE_TIMESTAMP in result.reasons


def test_trusted_timeframes_and_candle_only_12h_exclusion():
    for timeframe in TRUSTED_CANDLE_TIMEFRAMES:
        ts = datetime(2026, 1, 2, 0, 0, 0, tzinfo=timezone.utc)
        result = validate_candle_record(
            _record(timeframe=timeframe, event_time=ts), evaluation_time=NOW
        )
        assert result.trusted is True, timeframe
        assert result.timeframe_supported is True
        assert result.aligned_grid is True

    excluded = validate_candle_record(
        _record(timeframe="12h", event_time=datetime(2026, 1, 2, 0, 0, 0,
                                                     tzinfo=timezone.utc)),
        evaluation_time=NOW,
    )
    assert excluded.trusted is False
    assert excluded.derived_state == DERIVED_EXCLUDED
    assert REASON_CANDLE_12H_EXCLUDED in excluded.reasons
    assert excluded.timeframe_supported is False
    assert excluded.aligned_grid is None
    assert excluded.provenance_complete is True

    unsupported = validate_candle_record(
        _record(timeframe="2h"), evaluation_time=NOW
    )
    assert unsupported.trusted is False
    assert unsupported.derived_state == DERIVED_EXCLUDED
    assert REASON_UNSUPPORTED_TIMEFRAME in unsupported.reasons
    assert unsupported.aligned_grid is None

    # The Candle 12h exclusion must not be a global rejection of FundingHistory 12.
    assert EXCLUDED_CANDLE_TIMEFRAMES == ("12h",)
    assert is_supported_funding_interval_hours(12) is True
    assert all(is_supported_funding_interval_hours(h) for h in range(1, 25))
    assert is_supported_funding_interval_hours(0) is False
    assert is_supported_funding_interval_hours(25) is False
    assert is_supported_funding_interval_hours(True) is False


def test_off_grid_record_and_series_report_not_available_without_snapping():
    off_grid_time = datetime(2026, 1, 2, 10, 7, 0, tzinfo=timezone.utc)
    off_grid = _record(event_time=off_grid_time)
    record_result = validate_candle_record(off_grid, evaluation_time=NOW)
    assert record_result.trusted is False
    assert record_result.derived_state == DERIVED_INCOMPLETE
    assert record_result.aligned_grid is False
    assert REASON_OFF_GRID in record_result.reasons
    assert off_grid.event_time == off_grid_time  # no snapping/shift

    series = evaluate_candle_series(
        [_record(), off_grid],
        evaluation_time=NOW,
    )
    assert series.trusted is False
    assert series.derived_state == DERIVED_INCOMPLETE
    assert series.off_grid_rows == 1
    assert REASON_OFF_GRID in series.reasons
    assert series.expected_bars == NOT_AVAILABLE
    assert series.missing_bars == NOT_AVAILABLE
    assert series.coverage_pct == NOT_AVAILABLE
    assert series.diagnostic_only is True


def test_future_record_and_series_are_incomplete_not_available_never_fresh():
    future_time = datetime(2026, 1, 2, 13, 0, 0, tzinfo=timezone.utc)
    future = _record(event_time=future_time)
    record_result = validate_candle_record(future, evaluation_time=NOW)
    assert record_result.trusted is False
    assert record_result.future is True
    assert record_result.derived_state == DERIVED_INCOMPLETE
    assert record_result.score is None
    assert record_result.score_state == SCORE_STATE_UNAVAILABLE
    assert record_result.is_fresh is False
    assert REASON_FUTURE_TIMESTAMP in record_result.reasons

    series = evaluate_candle_series([_record(), future], evaluation_time=NOW)
    assert series.trusted is False
    assert series.derived_state == DERIVED_INCOMPLETE
    assert series.future_rows == 1
    assert REASON_FUTURE_TIMESTAMP in series.reasons
    assert series.expected_bars == NOT_AVAILABLE
    assert series.missing_bars == NOT_AVAILABLE
    assert series.coverage_pct == NOT_AVAILABLE
    assert series.score is None
    assert series.score_state == SCORE_STATE_UNAVAILABLE
    assert series.is_fresh is False
    assert series.derived_state != "FRESH"


def test_duplicates_reported_separately_and_never_count_toward_coverage():
    duplicate_time = datetime(2026, 1, 2, 11, 0, 0, tzinfo=timezone.utc)
    records = [
        _record(),
        _record(),
        _record(event_time=duplicate_time),
    ]
    series = evaluate_candle_series(records, evaluation_time=NOW)
    assert series.raw_rows == 3
    assert series.unique_timestamps == 2
    assert series.duplicates == 1
    assert REASON_DUPLICATES in series.reasons
    assert series.trusted is False
    assert series.derived_state == DERIVED_INCOMPLETE
    assert series.expected_bars == 2
    assert series.missing_bars == 0
    assert series.coverage_pct == 100.0
    assert series.diagnostic_only is True
    assert series.coverage_diagnostic_only is True


def test_duplicates_with_off_grid_or_future_force_not_available():
    off_grid = datetime(2026, 1, 2, 10, 7, 0, tzinfo=timezone.utc)
    series = evaluate_candle_series(
        [_record(event_time=off_grid), _record(event_time=off_grid)],
        evaluation_time=NOW,
    )
    assert series.duplicates == 1
    assert series.off_grid_rows == 2
    assert series.expected_bars == NOT_AVAILABLE
    assert series.missing_bars == NOT_AVAILABLE
    assert series.coverage_pct == NOT_AVAILABLE
    assert REASON_DUPLICATES in series.reasons
    assert REASON_OFF_GRID in series.reasons


def test_empty_no_range_series_is_missing_with_not_available():
    series = evaluate_candle_series([], evaluation_time=NOW)
    assert series.trusted is False
    assert series.derived_state == DERIVED_MISSING
    assert series.reasons == (REASON_EMPTY_SERIES,)
    assert series.expected_bars == NOT_AVAILABLE
    assert series.missing_bars == NOT_AVAILABLE
    assert series.coverage_pct == NOT_AVAILABLE
    assert series.score is None
    assert series.score_state == SCORE_STATE_UNAVAILABLE


def test_zero_or_negative_denominator_is_not_available_never_zero_or_hundred():
    for expected in (0, -1, -100):
        result = compute_coverage(1, expected)
        assert result.expected_bars == NOT_AVAILABLE
        assert result.missing_bars == NOT_AVAILABLE
        assert result.coverage_pct == NOT_AVAILABLE
        assert REASON_ZERO_DENOMINATOR in result.reasons
        assert result.diagnostic_only is True
        assert result.coverage_pct not in (0, 0.0, 100, 100.0)

    empty = compute_coverage(0, 5)
    assert empty.expected_bars == NOT_AVAILABLE
    assert empty.missing_bars == NOT_AVAILABLE
    assert empty.coverage_pct == NOT_AVAILABLE
    assert REASON_EMPTY_SERIES in empty.reasons


@pytest.mark.parametrize(
    ("unique_bars", "expected_bars"),
    [
        (float("nan"), 5),
        (1, float("nan")),
        (float("inf"), 5),
        (1, float("inf")),
        (1.5, 5),
        (1, 1.5),
        (True, 5),
        (1, False),
        ("1", 5),
        (1, "5"),
        (None, 5),
        (1, None),
        (Decimal("1.5"), 5),
        (1, Decimal("5")),
        ([], 5),
        (1, {}),
        (-1, 5),
    ],
)
def test_compute_coverage_rejects_invalid_numeric_inputs(unique_bars, expected_bars):
    result = compute_coverage(unique_bars, expected_bars)
    assert result.expected_bars == NOT_AVAILABLE
    assert result.missing_bars == NOT_AVAILABLE
    assert result.coverage_pct == NOT_AVAILABLE
    assert result.reasons == (REASON_INVALID_COVERAGE_INPUT,)
    assert result.diagnostic_only is True
    assert result.coverage_pct not in (0, 0.0, 100, 100.0)


def test_compute_coverage_cannot_request_trusted_coverage():
    assert "diagnostic_only" not in inspect.signature(compute_coverage).parameters
    result = compute_coverage(1, 2)
    assert result.expected_bars == 2
    assert result.missing_bars == 1
    assert result.coverage_pct == 50.0
    assert result.diagnostic_only is True
    with pytest.raises(TypeError):
        compute_coverage(1, 2, diagnostic_only=False)


def test_gap_series_is_incomplete_and_diagnostic_only_not_trusted():
    t0 = datetime(2026, 1, 2, 8, 0, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 1, 2, 9, 0, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 1, 2, 11, 0, 0, tzinfo=timezone.utc)
    series = evaluate_candle_series(
        [
            _record(event_time=t0),
            _record(event_time=t1),
            _record(event_time=t3),
        ],
        evaluation_time=NOW,
    )
    assert series.trusted is False
    assert series.derived_state == DERIVED_INCOMPLETE
    assert series.unique_timestamps == 3
    assert series.duplicates == 0
    assert series.expected_bars == 4
    assert series.missing_bars == 1
    assert series.coverage_pct == 75.0
    assert REASON_MISSED_BARS in series.reasons
    assert series.diagnostic_only is True
    assert series.coverage_diagnostic_only is True
    assert series.score is None
    assert series.score_state == SCORE_STATE_UNAVAILABLE
    assert series.is_fresh is False


def test_consecutive_aligned_series_is_trusted_but_still_diagnostic_only():
    t0 = datetime(2026, 1, 2, 8, 0, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 1, 2, 9, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 1, 2, 10, 0, 0, tzinfo=timezone.utc)
    series = evaluate_candle_series(
        [
            _record(event_time=t0),
            _record(event_time=t1),
            _record(event_time=t2),
        ],
        evaluation_time=NOW,
    )
    assert series.trusted is True
    assert series.derived_state == DERIVED_TRUSTED
    assert series.unique_timestamps == 3
    assert series.expected_bars == 3
    assert series.missing_bars == 0
    assert series.coverage_pct == 100.0
    assert REASON_MISSED_BARS not in series.reasons
    assert series.diagnostic_only is True
    assert series.coverage_diagnostic_only is True
    assert series.is_fresh is False


def test_legacy_rows_are_untrusted_and_not_repaired_or_mutated():
    legacy = _record(
        is_legacy=True,
        event_time=datetime(2026, 1, 2, 11, 0, 0, tzinfo=timezone.utc),
    )
    snapshot = replace(legacy)
    result = validate_candle_record(legacy, evaluation_time=NOW)
    assert result.trusted is False
    assert result.derived_state == DERIVED_LEGACY_UNTRUSTED
    assert REASON_LEGACY_ROW in result.reasons
    assert result.provenance_complete is True
    assert result.future is False
    assert result.aligned_grid is True
    assert legacy == snapshot

    series = evaluate_candle_series([_record(), legacy], evaluation_time=NOW)
    assert series.trusted is False
    assert series.derived_state == DERIVED_LEGACY_UNTRUSTED
    assert series.legacy_rows == 1
    assert REASON_LEGACY_ROW in series.reasons
    assert series.expected_bars == NOT_AVAILABLE
    assert series.missing_bars == NOT_AVAILABLE
    assert series.coverage_pct == NOT_AVAILABLE


def test_series_12h_is_excluded_from_trusted_inputs():
    ts = datetime(2026, 1, 2, 0, 0, 0, tzinfo=timezone.utc)
    series = evaluate_candle_series(
        [_record(timeframe="12h", event_time=ts)],
        evaluation_time=NOW,
    )
    assert series.trusted is False
    assert series.derived_state == DERIVED_EXCLUDED
    assert REASON_CANDLE_12H_EXCLUDED in series.reasons
    assert series.expected_bars == NOT_AVAILABLE
    assert series.missing_bars == NOT_AVAILABLE
    assert series.coverage_pct == NOT_AVAILABLE


def test_12h_plus_future_preserves_future_and_provenance_diagnostics():
    future_1200 = datetime(2026, 1, 2, 13, 0, 0, tzinfo=timezone.utc)
    record = _record(timeframe="12h", event_time=future_1200)
    result = validate_candle_record(record, evaluation_time=NOW)
    assert result.trusted is False
    assert result.derived_state == DERIVED_EXCLUDED
    assert result.future is True
    assert result.aligned_grid is None
    assert result.provenance_complete is True
    assert REASON_CANDLE_12H_EXCLUDED in result.reasons
    assert REASON_FUTURE_TIMESTAMP in result.reasons

    series = evaluate_candle_series([record], evaluation_time=NOW)
    assert series.trusted is False
    assert series.derived_state == DERIVED_EXCLUDED
    assert series.raw_rows == 1
    assert series.unique_timestamps == 1
    assert series.duplicates == 0
    assert series.future_rows == 1
    assert series.off_grid_rows is None
    assert series.untrusted_rows == 1
    assert REASON_CANDLE_12H_EXCLUDED in series.reasons
    assert REASON_FUTURE_TIMESTAMP in series.reasons
    assert series.expected_bars == NOT_AVAILABLE
    assert series.missing_bars == NOT_AVAILABLE
    assert series.coverage_pct == NOT_AVAILABLE


def test_legacy_plus_future_preserves_future_and_provenance_diagnostics():
    future_time = datetime(2026, 1, 2, 13, 0, 0, tzinfo=timezone.utc)
    record = _record(is_legacy=True, event_time=future_time)
    result = validate_candle_record(record, evaluation_time=NOW)
    assert result.trusted is False
    assert result.derived_state == DERIVED_LEGACY_UNTRUSTED
    assert result.future is True
    assert result.aligned_grid is True
    assert result.provenance_complete is True
    assert REASON_LEGACY_ROW in result.reasons
    assert REASON_FUTURE_TIMESTAMP in result.reasons

    series = evaluate_candle_series([record], evaluation_time=NOW)
    assert series.trusted is False
    assert series.derived_state == DERIVED_LEGACY_UNTRUSTED
    assert series.future_rows == 1
    assert series.legacy_rows == 1
    assert series.unique_timestamps == 1
    assert series.duplicates == 0
    assert series.off_grid_rows == 0
    assert series.untrusted_rows == 1
    assert REASON_LEGACY_ROW in series.reasons
    assert REASON_FUTURE_TIMESTAMP in series.reasons
    assert series.expected_bars == NOT_AVAILABLE
    assert series.missing_bars == NOT_AVAILABLE
    assert series.coverage_pct == NOT_AVAILABLE


def test_unavailable_plus_future_preserves_future_and_provenance_diagnostics():
    future_time = datetime(2026, 1, 2, 13, 0, 0, tzinfo=timezone.utc)
    record = _record(
        availability=AVAILABILITY_UNAVAILABLE,
        event_time=future_time,
    )
    result = validate_candle_record(record, evaluation_time=NOW)
    assert result.trusted is False
    assert result.derived_state == DERIVED_UNAVAILABLE
    assert result.future is True
    assert result.aligned_grid is True
    assert result.provenance_complete is True
    assert REASON_READ_UNAVAILABLE in result.reasons
    assert REASON_FUTURE_TIMESTAMP in result.reasons

    series = evaluate_candle_series([record], evaluation_time=NOW)
    assert series.trusted is False
    assert series.derived_state == DERIVED_UNAVAILABLE
    assert series.future_rows == 1
    assert series.legacy_rows == 0
    assert series.unique_timestamps == 1
    assert series.duplicates == 0
    assert series.off_grid_rows == 0
    assert series.untrusted_rows == 1
    assert REASON_READ_UNAVAILABLE in series.reasons
    assert REASON_FUTURE_TIMESTAMP in series.reasons
    assert series.expected_bars == NOT_AVAILABLE
    assert series.missing_bars == NOT_AVAILABLE
    assert series.coverage_pct == NOT_AVAILABLE


def test_mixed_pairs_same_timestamp_is_not_a_duplicate():
    # Same timestamp on different pairs must not be aggregated as a duplicate.
    second = _record(pair="BBB/USDT:USDT", event_time=EVENT)
    series = evaluate_candle_series([_record(), second], evaluation_time=NOW)
    assert series.trusted is False
    assert series.derived_state == DERIVED_INCOMPLETE
    assert series.reasons == (REASON_MIXED_SCOPE,)
    assert series.raw_rows == 2
    # Unique aggregate is not computable across scopes; duplicates are per-scope.
    assert series.unique_timestamps is None
    assert series.duplicates == 0
    assert series.future_rows == 0
    assert series.off_grid_rows == 0
    assert series.expected_bars == NOT_AVAILABLE
    assert series.missing_bars == NOT_AVAILABLE
    assert series.coverage_pct == NOT_AVAILABLE


def test_mixed_scope_with_duplicates_off_grid_future_preserves_counts():
    duplicate_time = datetime(2026, 1, 2, 10, 0, 0, tzinfo=timezone.utc)
    off_grid_time = datetime(2026, 1, 2, 10, 7, 0, tzinfo=timezone.utc)
    future_time = datetime(2026, 1, 2, 13, 0, 0, tzinfo=timezone.utc)
    records = [
        _record(pair="AAA/USDT:USDT", event_time=duplicate_time),
        _record(pair="AAA/USDT:USDT", event_time=duplicate_time),
        _record(pair="BBB/USDT:USDT", event_time=off_grid_time),
        _record(pair="BBB/USDT:USDT", event_time=future_time),
    ]
    series = evaluate_candle_series(records, evaluation_time=NOW)
    assert series.trusted is False
    assert series.derived_state == DERIVED_INCOMPLETE
    assert REASON_MIXED_SCOPE in series.reasons
    assert REASON_DUPLICATES in series.reasons
    assert REASON_OFF_GRID in series.reasons
    assert REASON_FUTURE_TIMESTAMP in series.reasons
    assert series.raw_rows == 4
    assert series.unique_timestamps is None
    assert series.duplicates == 1
    assert series.off_grid_rows == 1
    assert series.future_rows == 1
    assert series.legacy_rows == 0
    assert series.untrusted_rows == 2
    assert series.expected_bars == NOT_AVAILABLE
    assert series.missing_bars == NOT_AVAILABLE
    assert series.coverage_pct == NOT_AVAILABLE


def test_unavailable_with_missing_status_does_not_conflate_missing():
    record = _record(
        availability=AVAILABILITY_UNAVAILABLE,
        status="MISSING",
        open=None,
        high=None,
        low=None,
        close=None,
        volume=None,
    )
    result = validate_candle_record(record, evaluation_time=NOW)
    assert result.trusted is False
    assert result.derived_state == DERIVED_UNAVAILABLE
    assert result.reasons == (REASON_READ_UNAVAILABLE,)
    assert REASON_STATUS_MISSING not in result.reasons
    assert result.provenance_complete is True
    assert result.future is False
    assert result.aligned_grid is True

    series = evaluate_candle_series([record], evaluation_time=NOW)
    assert series.trusted is False
    assert series.derived_state == DERIVED_UNAVAILABLE
    assert series.reasons == (REASON_READ_UNAVAILABLE,)
    assert REASON_STATUS_MISSING not in series.reasons
    assert series.expected_bars == NOT_AVAILABLE
    assert series.missing_bars == NOT_AVAILABLE
    assert series.coverage_pct == NOT_AVAILABLE


def test_unavailable_with_no_status_does_not_conflate_missing():
    record = _record(availability=AVAILABILITY_UNAVAILABLE, status=None)
    result = validate_candle_record(record, evaluation_time=NOW)
    assert result.trusted is False
    assert result.derived_state == DERIVED_UNAVAILABLE
    assert result.reasons == (REASON_READ_UNAVAILABLE,)
    assert REASON_MISSING_STATUS not in result.reasons
    assert REASON_STATUS_MISSING not in result.reasons
    assert result.provenance_complete is False
    assert result.future is False
    assert result.aligned_grid is True

    series = evaluate_candle_series([record], evaluation_time=NOW)
    assert series.trusted is False
    assert series.derived_state == DERIVED_UNAVAILABLE
    assert series.reasons == (REASON_READ_UNAVAILABLE,)
    assert REASON_MISSING_STATUS not in series.reasons
    assert REASON_STATUS_MISSING not in series.reasons
    assert series.expected_bars == NOT_AVAILABLE
    assert series.missing_bars == NOT_AVAILABLE
    assert series.coverage_pct == NOT_AVAILABLE


def test_unavailable_series_is_not_missing():
    series = evaluate_candle_series(
        [_record(availability=AVAILABILITY_UNAVAILABLE)],
        evaluation_time=NOW,
    )
    assert series.trusted is False
    assert series.derived_state == DERIVED_UNAVAILABLE
    assert REASON_READ_UNAVAILABLE in series.reasons
    assert series.expected_bars == NOT_AVAILABLE
    assert series.missing_bars == NOT_AVAILABLE
    assert series.coverage_pct == NOT_AVAILABLE


def test_untrusted_record_in_series_forces_incomplete_fail_closed():
    series = evaluate_candle_series(
        [_record(source_exchange=None)],
        evaluation_time=NOW,
    )
    assert series.trusted is False
    assert series.derived_state == DERIVED_INCOMPLETE
    assert REASON_MISSING_SOURCE_EXCHANGE in series.reasons
    assert series.untrusted_rows == 1
    assert series.diagnostic_only is True


def test_evaluation_time_must_be_timezone_aware_utc():
    with pytest.raises(ValueError):
        validate_candle_record(_record(), evaluation_time=NOW.replace(tzinfo=None))
    with pytest.raises(ValueError):
        evaluate_candle_series([_record()], evaluation_time=NOW.replace(tzinfo=None))
