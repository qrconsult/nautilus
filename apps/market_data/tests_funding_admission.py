"""Disposable tests for F4-3A central FundingHistory admission API.

Uses synthetic disposable SQLite only; dotenv.load_dotenv is patched to no-op
before Django setup and configured DATABASE_PATH is asserted under the
approved proof root. Uses the accepted 0013 migration schema. No
production/restored/forensic DB, .env, network, scheduler, collector,
DerivativesMetric/OI fallback, runtime or PAPER/LIVE access.
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch
import uuid

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

PROOF_ROOT = Path("C:/Users/user/AppData/Local/Temp/nautilus-p3-05a-proof")
RUN_ID = (
    os.environ.get("F4_3A_ADMISSION_TEST_RUN_ID")
    or f"20261228-f4-3a-admission-{uuid.uuid4().hex[:8]}"
)
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "funding_admission_tests.sqlite3"
RUN_DIR.mkdir(parents=True, exist_ok=False)

import dotenv  # noqa: E402

dotenv.load_dotenv = lambda *args, **kwargs: False
os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings"
os.environ["DB_ENGINE"] = "sqlite"
os.environ["DATABASE_PATH"] = str(DB_PATH.resolve())
os.environ.setdefault("DEBUG", "True")

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402
from django.core.management import call_command  # noqa: E402
from django.db import connection  # noqa: E402
from django.test.utils import CaptureQueriesContext  # noqa: E402

configured_db = Path(settings.DATABASES["default"]["NAME"]).resolve()
assert configured_db == DB_PATH.resolve(), (configured_db, DB_PATH)
assert PROOF_ROOT.resolve() in configured_db.parents
assert "db.sqlite3" not in configured_db.name.lower()

from apps.exchanges.models import ExchangeAccount, TradingPair  # noqa: E402
from apps.market_data import funding_admission  # noqa: E402
from apps.market_data.funding_admission import (  # noqa: E402
    DERIVED_NOT_APPLICABLE,
    DERIVED_UNAVAILABLE,
    REASON_NOT_APPLICABLE,
    REASON_READ_UNAVAILABLE,
    admit_funding_records,
    load_admitted_funding,
)
from apps.market_data.funding_contract import (  # noqa: E402
    APPROVED_FUNDING_SCHEMA_VERSION,
    DERIVED_ERROR,
    DERIVED_INCOMPLETE,
    DERIVED_LEGACY_UNTRUSTED,
    DERIVED_MISSING,
    DERIVED_STALE,
    DERIVED_TRUSTED,
    NOT_AVAILABLE,
    REASON_DUPLICATES,
    REASON_EMPTY_SERIES,
    REASON_FUTURE_TIMESTAMP,
    REASON_GAPS,
    REASON_INVALID_EVALUATION_TIME,
    REASON_INVALID_INTERVAL,
    REASON_INVALID_RATE,
    REASON_INVALID_SCHEMA_VERSION,
    REASON_INVALID_SOURCE_EXCHANGE,
    REASON_INVALID_STATUS,
    REASON_LEGACY_ROW,
    REASON_MISSING_COLLECTION_TIME,
    REASON_MISSING_EVALUATION_TIME,
    REASON_MISSING_EVENT_TIME,
    REASON_MISSING_RATE,
    REASON_MISSING_SCHEMA_VERSION,
    REASON_MISSING_SOURCE_EXCHANGE,
    REASON_NAIVE_COLLECTION_TIME,
    REASON_NAIVE_EVENT_TIME,
    REASON_OFF_GRID,
    REASON_STALE_FUNDING,
    REASON_STATUS_ERROR,
    REASON_STATUS_MISSING,
    REASON_TS_MIRROR_MISMATCH,
    REASON_ZERO_DENOMINATOR,
)
from apps.market_data.models import (  # noqa: E402
    Candle,
    CandleObservation,
    DerivativesMetric,
    FundingHistory,
    OpenInterestHistory,
)

EVENT = datetime(2026, 1, 2, 12, 0, 0, tzinfo=dt_timezone.utc)
COLLECTION = datetime(2026, 1, 2, 12, 5, 0, tzinfo=dt_timezone.utc)
EVAL = datetime(2026, 1, 2, 13, 0, 0, tzinfo=dt_timezone.utc)


@pytest.fixture(scope="session", autouse=True)
def _migrate_disposable_db():
    call_command(
        "migrate", "market_data", "0013_derivativesmetric_snapshot_contract_package_a",
        verbosity=0, interactive=False,
    )
    yield


_counter = 0


def _make_pair(exchange_id: str = "bybit", symbol: str | None = None):
    global _counter
    _counter += 1
    account = ExchangeAccount.objects.create(
        name=f"F4-3A Admission Synthetic {_counter}",
        exchange_id=exchange_id,
        is_testnet=True,
        research_only=True,
        is_active=True,
    )
    if symbol is None:
        symbol = f"F43A{_counter}/USDT:USDT"
    return TradingPair.objects.create(
        exchange=account,
        symbol=symbol,
        base_asset=f"F43A{_counter}",
        quote_asset="USDT",
    )


def _insert_ok(pair, event, *, rate=Decimal("0.0001"), interval=12,
               collection=None, source_exchange=None, version=APPROVED_FUNDING_SCHEMA_VERSION):
    exchange_id = pair.exchange.exchange_id
    return FundingHistory.objects.create(
        pair=pair,
        timestamp=event,
        event_timestamp=event,
        collection_timestamp=collection or event + timedelta(minutes=5),
        rate=rate,
        interval_hours=interval,
        source=source_exchange or exchange_id,
        source_exchange=source_exchange or exchange_id,
        status="OK",
        schema_ingestion_version=version,
    )


def _insert_observation(pair, slot, *, status, reason_code, interval=12,
                        event_timestamp=None, collection=None,
                        source_exchange=None, version=None):
    return FundingHistory.objects.create(
        pair=pair,
        timestamp=slot,
        event_timestamp=event_timestamp,
        collection_timestamp=collection or slot + timedelta(minutes=5),
        rate=None,
        interval_hours=interval,
        source=pair.exchange.exchange_id,
        source_exchange=source_exchange,
        status=status,
        schema_ingestion_version=version,
        reason_code=reason_code,
        detail=f"synthetic {status.lower()}",
    )


def _synthetic(pair, **overrides):
    values = dict(
        pk=None,
        pair_id=pair.id,
        timestamp=EVENT,
        event_timestamp=EVENT,
        collection_timestamp=COLLECTION,
        rate=Decimal("0.0001"),
        interval_hours=12,
        source_exchange=pair.exchange.exchange_id,
        status="OK",
        schema_ingestion_version=APPROVED_FUNDING_SCHEMA_VERSION,
        reason_code=None,
        detail=None,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _all_counts():
    return {
        "FundingHistory": FundingHistory.objects.count(),
        "Candle": Candle.objects.count(),
        "CandleObservation": CandleObservation.objects.count(),
        "DerivativesMetric": DerivativesMetric.objects.count(),
        "OpenInterestHistory": OpenInterestHistory.objects.count(),
    }


def test_trusted_ok_rows_points_and_diagnostics_read_only():
    pair = _make_pair("bybit")
    first = _insert_ok(pair, datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc))
    second = _insert_ok(pair, EVENT)
    counts_before = _all_counts()

    result = load_admitted_funding(pair, lookback=10, evaluation_time=EVAL)

    assert result.trusted is True
    assert result.derived_state == DERIVED_TRUSTED
    assert result.reasons == ()
    assert result.raw_rows == 2
    assert result.trusted_rows == 2
    assert result.trusted_events == 2
    assert result.unique_events == 2
    assert result.duplicates == 0
    assert result.legacy_rows == 0
    assert result.missing_observations == 0
    assert result.error_observations == 0
    assert result.invalid_rows == 0
    assert result.future_rows == 0
    assert result.off_grid is False
    assert result.off_grid_rows == 0
    assert result.stale is False
    assert result.status_counts == {"OK": 2}
    assert result.expected_events == 2
    assert result.missing_events == 0
    assert result.coverage_pct == 100.0
    assert result.gap_count == 0
    assert result.gaps == ()
    assert result.intervals == (12,)
    assert result.interval_hours == 12
    assert result.max_age_hours == 24.0
    assert result.funding_age_hours == pytest.approx(1.0)
    assert result.last_event_timestamp == EVENT
    assert result.lookback == 10
    assert result.score is None
    assert result.score_state == "UNAVAILABLE"
    assert len(result.points) == 2
    assert [row.pk for row in result.rows] == [first.pk, second.pk]
    assert [point.event_timestamp for point in result.points] == [
        datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc),
        EVENT,
    ]
    for point in result.points:
        assert point.pair_id == pair.id
        assert point.rate == Decimal("0.0001")
        assert point.interval_hours == 12
        assert point.source_exchange == "bybit"
        assert point.schema_ingestion_version == APPROVED_FUNDING_SCHEMA_VERSION
        assert point.collection_timestamp == point.event_timestamp + timedelta(minutes=5)
    diagnostics = result.diagnostics
    assert diagnostics["derived_state"] == DERIVED_TRUSTED
    assert diagnostics["trusted"] is True
    assert diagnostics["coverage_pct"] == 100.0
    assert _all_counts() == counts_before


def test_explicit_zero_and_negative_rates_are_actual_ok_values():
    pair = _make_pair("bybit")
    _insert_ok(
        pair, datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc),
        rate=Decimal("0"),
    )
    _insert_ok(pair, EVENT, rate=Decimal("-0.0002"))
    result = load_admitted_funding(pair, evaluation_time=EVAL)
    assert result.trusted is True
    assert result.derived_state == DERIVED_TRUSTED
    assert [point.rate for point in result.points] == [
        Decimal("0"), Decimal("-0.0002"),
    ]
    assert result.coverage_pct == 100.0


def test_interval_boundaries_1_12_24_and_invalid_values_not_promoted():
    expected_policy = {1: 24.0, 12: 24.0, 24: 48.0}
    latest_by_interval = {
        1: datetime(2026, 1, 2, 23, 0, tzinfo=dt_timezone.utc),
        12: datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc),
        24: datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc),
    }
    eval_time = datetime(2026, 1, 3, 0, 0, tzinfo=dt_timezone.utc)
    for interval in (1, 12, 24):
        pair = _make_pair("bybit")
        _insert_ok(pair, latest_by_interval[interval], interval=interval)
        result = load_admitted_funding(pair, evaluation_time=eval_time)
        assert result.trusted is True, (interval, result.reasons)
        assert result.derived_state == DERIVED_TRUSTED
        assert result.interval_hours == interval
        assert result.intervals == (interval,)
        assert result.max_age_hours == expected_policy[interval]
        assert result.points[0].interval_hours == interval

    pair = _make_pair("bybit")
    counts_before = _all_counts()
    for bad_interval in (None, 0, 25, -1, True, "8", 8.0):
        result = admit_funding_records(
            pair, [_synthetic(pair, interval_hours=bad_interval)],
            evaluation_time=EVAL,
        )
        assert result.trusted is False, bad_interval
        assert REASON_INVALID_INTERVAL in result.reasons, (bad_interval, result.reasons)
        assert result.rows == () and result.points == ()
        assert result.expected_events == NOT_AVAILABLE
        assert result.coverage_pct == NOT_AVAILABLE
    assert _all_counts() == counts_before


def test_legacy_rows_remain_untrusted_unchanged_and_never_trusted_coverage():
    pair = _make_pair("bybit")
    legacy = FundingHistory.objects.create(
        pair=pair,
        timestamp=EVENT,
        rate=Decimal("0.0001"),
        interval_hours=8,
        source="bybit",
    )
    legacy_snapshot = (
        legacy.pk, legacy.timestamp, legacy.rate, legacy.interval_hours, legacy.source,
        legacy.event_timestamp, legacy.collection_timestamp, legacy.source_exchange,
        legacy.status, legacy.schema_ingestion_version, legacy.reason_code, legacy.detail,
    )
    result = load_admitted_funding(pair, evaluation_time=EVAL)
    assert result.trusted is False
    assert result.derived_state == DERIVED_LEGACY_UNTRUSTED
    assert REASON_LEGACY_ROW in result.reasons
    assert REASON_ZERO_DENOMINATOR in result.reasons
    assert result.legacy_rows == 1
    assert result.raw_rows == 1
    assert result.trusted_rows == 0
    assert result.unique_events == 0
    assert result.rows == () and result.points == ()
    assert result.expected_events == NOT_AVAILABLE
    assert result.missing_events == NOT_AVAILABLE
    assert result.coverage_pct == NOT_AVAILABLE
    legacy.refresh_from_db()
    assert (
        legacy.pk, legacy.timestamp, legacy.rate, legacy.interval_hours, legacy.source,
        legacy.event_timestamp, legacy.collection_timestamp, legacy.source_exchange,
        legacy.status, legacy.schema_ingestion_version, legacy.reason_code, legacy.detail,
    ) == legacy_snapshot

    # Legacy row alongside a trusted OK row still fails closed overall.
    mixed_pair = _make_pair("bybit")
    _insert_ok(mixed_pair, EVENT)
    FundingHistory.objects.create(
        pair=mixed_pair,
        timestamp=datetime(2026, 1, 1, 0, 0, tzinfo=dt_timezone.utc),
        rate=Decimal("0.0001"),
        interval_hours=8,
        source="bybit",
    )
    mixed = load_admitted_funding(mixed_pair, evaluation_time=EVAL)
    assert mixed.trusted is False
    assert mixed.derived_state == DERIVED_LEGACY_UNTRUSTED
    assert REASON_LEGACY_ROW in mixed.reasons
    assert mixed.legacy_rows == 1
    assert mixed.trusted_rows == 1
    assert mixed.rows == () and mixed.points == ()


def test_missing_and_error_observations_never_trusted_or_zero():
    missing_pair = _make_pair("bybit")
    missing_row = _insert_observation(
        missing_pair, EVENT, status="MISSING", reason_code="NO_DATA",
        source_exchange="bybit", version=APPROVED_FUNDING_SCHEMA_VERSION,
    )
    result = load_admitted_funding(missing_pair, evaluation_time=EVAL)
    assert result.trusted is False
    assert result.derived_state == DERIVED_MISSING
    assert REASON_STATUS_MISSING in result.reasons
    assert REASON_ZERO_DENOMINATOR in result.reasons
    assert result.missing_observations == 1
    assert result.error_observations == 0
    assert result.status_counts == {"MISSING": 1}
    assert result.trusted_rows == 0
    assert result.unique_events == 0
    assert result.rows == () and result.points == ()
    assert result.expected_events == NOT_AVAILABLE
    assert result.missing_events == NOT_AVAILABLE
    assert result.coverage_pct == NOT_AVAILABLE
    missing_row.refresh_from_db()
    assert missing_row.rate is None

    error_pair = _make_pair("bybit")
    error_slot = datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc)
    _insert_observation(
        error_pair, error_slot, status="ERROR", reason_code="READ_ERROR",
    )
    error_result = load_admitted_funding(error_pair, evaluation_time=EVAL)
    assert error_result.trusted is False
    assert error_result.derived_state == DERIVED_ERROR
    assert REASON_STATUS_ERROR in error_result.reasons
    assert error_result.error_observations == 1
    assert error_result.missing_observations == 0
    assert error_result.points == ()
    assert error_result.coverage_pct == NOT_AVAILABLE

    both_pair = _make_pair("bybit")
    _insert_observation(both_pair, EVENT, status="MISSING", reason_code="NO_DATA")
    _insert_observation(
        both_pair, datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc),
        status="ERROR", reason_code="READ_ERROR",
    )
    both = load_admitted_funding(both_pair, evaluation_time=EVAL)
    assert both.trusted is False
    assert both.derived_state == DERIVED_ERROR
    assert both.missing_observations == 1
    assert both.error_observations == 1
    assert both.status_counts == {"MISSING": 1, "ERROR": 1}
    assert both.points == ()


def test_every_missing_invalid_or_mismatched_provenance_element_rejected():
    pair = _make_pair("bybit")
    counts_before = _all_counts()
    wrong_tz = dt_timezone(timedelta(hours=3))
    future_event = datetime(2026, 1, 5, 0, 0, tzinfo=dt_timezone.utc)
    off_grid_event = datetime(2026, 1, 2, 12, 30, tzinfo=dt_timezone.utc)
    cases = [
        ("status_none", dict(status=None), REASON_INVALID_STATUS),
        ("status_unknown", dict(status="BROKEN"), REASON_INVALID_STATUS),
        ("event_missing", dict(event_timestamp=None), REASON_MISSING_EVENT_TIME),
        ("event_naive", dict(event_timestamp=datetime(2026, 1, 2, 12, 0)), REASON_NAIVE_EVENT_TIME),
        ("event_non_utc", dict(event_timestamp=datetime(2026, 1, 2, 15, 0, tzinfo=wrong_tz)), "EVENT_TIME_NOT_UTC"),
        ("mirror_mismatch", dict(timestamp=datetime(2026, 1, 2, 11, 0, tzinfo=dt_timezone.utc)), REASON_TS_MIRROR_MISMATCH),
        ("collection_missing", dict(collection_timestamp=None), REASON_MISSING_COLLECTION_TIME),
        ("collection_naive", dict(collection_timestamp=datetime(2026, 1, 2, 12, 5)), REASON_NAIVE_COLLECTION_TIME),
        ("collection_non_utc", dict(collection_timestamp=datetime(2026, 1, 2, 15, 5, tzinfo=wrong_tz)), "COLLECTION_TIME_NOT_UTC"),
        ("source_missing", dict(source_exchange=None), REASON_MISSING_SOURCE_EXCHANGE),
        ("source_empty", dict(source_exchange=""), REASON_INVALID_SOURCE_EXCHANGE),
        ("source_padded", dict(source_exchange=" bybit "), REASON_INVALID_SOURCE_EXCHANGE),
        ("source_too_long", dict(source_exchange="x" * 33), REASON_INVALID_SOURCE_EXCHANGE),
        ("source_exchange_mismatch", dict(source_exchange="binance"), REASON_INVALID_SOURCE_EXCHANGE),
        ("version_missing", dict(schema_ingestion_version=None), REASON_MISSING_SCHEMA_VERSION),
        ("version_wrong", dict(schema_ingestion_version="funding-contract-v2"), REASON_INVALID_SCHEMA_VERSION),
        ("rate_missing", dict(rate=None), REASON_MISSING_RATE),
        ("rate_nan", dict(rate=Decimal("NaN")), REASON_INVALID_RATE),
        ("rate_inf", dict(rate=Decimal("Infinity")), REASON_INVALID_RATE),
        ("rate_string", dict(rate="0.0001"), REASON_INVALID_RATE),
        ("rate_bool", dict(rate=True), REASON_INVALID_RATE),
        ("interval_missing", dict(interval_hours=None), REASON_INVALID_INTERVAL),
        ("interval_zero", dict(interval_hours=0), REASON_INVALID_INTERVAL),
        ("interval_25", dict(interval_hours=25), REASON_INVALID_INTERVAL),
        ("future_event", dict(
            timestamp=future_event, event_timestamp=future_event,
            collection_timestamp=datetime(2026, 1, 5, 0, 5, tzinfo=dt_timezone.utc),
        ), REASON_FUTURE_TIMESTAMP),
        ("off_grid", dict(
            timestamp=off_grid_event, event_timestamp=off_grid_event,
            collection_timestamp=datetime(2026, 1, 2, 12, 35, tzinfo=dt_timezone.utc),
        ), REASON_OFF_GRID),
    ]
    for label, overrides, expected_reason in cases:
        result = admit_funding_records(
            pair, [_synthetic(pair, **overrides)],
            evaluation_time=EVAL, lookback=10,
        )
        assert result.trusted is False, label
        assert result.derived_state != DERIVED_TRUSTED, label
        assert expected_reason in result.reasons, (label, expected_reason, result.reasons)
        assert result.rows == () and result.points == (), label
        assert result.raw_rows == 1, label
        assert result.lookback == 10, label
    assert _all_counts() == counts_before

    # DB partial non-legacy row (status NULL) is invalid, not legacy-trusted.
    partial_pair = _make_pair("bybit")
    FundingHistory.objects.create(
        pair=partial_pair,
        timestamp=EVENT,
        event_timestamp=EVENT,
        collection_timestamp=None,
        rate=Decimal("0.0001"),
        interval_hours=8,
        source="bybit",
        source_exchange=None,
        status=None,
        schema_ingestion_version=None,
    )
    partial = load_admitted_funding(partial_pair, evaluation_time=EVAL)
    assert partial.trusted is False
    assert partial.derived_state == DERIVED_INCOMPLETE
    assert REASON_INVALID_STATUS in partial.reasons
    assert partial.legacy_rows == 0
    assert partial.invalid_rows == 1
    assert partial.rows == () and partial.points == ()


def test_stale_future_and_explicit_freshness_policy_fail_closed():
    pair = _make_pair("bybit")
    event = datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc)
    _insert_ok(pair, event, collection=COLLECTION)

    fresh_boundary = load_admitted_funding(
        pair, evaluation_time=event + timedelta(hours=24),
    )
    assert fresh_boundary.trusted is True
    assert fresh_boundary.stale is False
    assert fresh_boundary.max_age_hours == 24.0
    assert fresh_boundary.funding_age_hours == pytest.approx(24.0)

    stale = load_admitted_funding(
        pair, evaluation_time=event + timedelta(hours=24, seconds=1),
    )
    assert stale.trusted is False
    assert stale.derived_state == DERIVED_STALE
    assert stale.stale is True
    assert REASON_STALE_FUNDING in stale.reasons
    assert stale.rows == () and stale.points == ()
    assert stale.max_age_hours == 24.0

    policy_fresh = load_admitted_funding(
        pair, evaluation_time=event + timedelta(hours=12),
        max_age_hours=12,
    )
    assert policy_fresh.trusted is True
    assert policy_fresh.max_age_hours == 12.0

    policy_stale = load_admitted_funding(
        pair, evaluation_time=event + timedelta(hours=12, seconds=1),
        max_age_hours=12,
    )
    assert policy_stale.trusted is False
    assert policy_stale.derived_state == DERIVED_STALE
    assert policy_stale.stale is True
    assert REASON_STALE_FUNDING in policy_stale.reasons
    assert policy_stale.points == ()

    future_pair = _make_pair("bybit")
    future_event = datetime(2026, 1, 5, 0, 0, tzinfo=dt_timezone.utc)
    _insert_ok(future_pair, future_event)
    future = load_admitted_funding(future_pair, evaluation_time=EVAL)
    assert future.trusted is False
    assert future.derived_state == DERIVED_INCOMPLETE
    assert future.future_rows == 1
    assert REASON_FUTURE_TIMESTAMP in future.reasons
    assert future.expected_events == NOT_AVAILABLE
    assert future.missing_events == NOT_AVAILABLE
    assert future.coverage_pct == NOT_AVAILABLE
    assert future.points == ()


def test_off_grid_gaps_duplicates_and_zero_denominator_diagnostics():
    off_grid_pair = _make_pair("bybit")
    off_event = datetime(2026, 1, 2, 12, 30, tzinfo=dt_timezone.utc)
    _insert_ok(off_grid_pair, off_event)
    off_grid = load_admitted_funding(off_grid_pair, evaluation_time=EVAL)
    assert off_grid.trusted is False
    assert off_grid.derived_state == DERIVED_INCOMPLETE
    assert off_grid.off_grid is True
    assert off_grid.off_grid_rows == 1
    assert REASON_OFF_GRID in off_grid.reasons
    assert off_grid.expected_events == NOT_AVAILABLE
    assert off_grid.missing_events == NOT_AVAILABLE
    assert off_grid.coverage_pct == NOT_AVAILABLE
    assert off_grid.points == () and off_grid.rows == ()

    gap_pair = _make_pair("bybit")
    gap_events = [
        datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc),
        datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc),
        datetime(2026, 1, 4, 0, 0, tzinfo=dt_timezone.utc),
    ]
    for event in gap_events:
        _insert_ok(gap_pair, event)
    gap_result = load_admitted_funding(
        gap_pair, evaluation_time=datetime(2026, 1, 4, 6, 0, tzinfo=dt_timezone.utc),
    )
    assert gap_result.trusted is False
    assert gap_result.derived_state == DERIVED_INCOMPLETE
    assert REASON_GAPS in gap_result.reasons
    assert gap_result.unique_events == 3
    assert gap_result.expected_events == 5
    assert gap_result.missing_events == 2
    assert gap_result.gap_count == 1
    assert gap_result.gaps[0]["missing"] == 2
    assert gap_result.coverage_pct == 60.0
    assert 0.0 <= gap_result.coverage_pct <= 100.0
    assert gap_result.points == () and gap_result.rows == ()

    duplicate_pair = _make_pair("bybit")
    counts_before = _all_counts()
    dup_rows = [
        _synthetic(duplicate_pair, pk=1, event_timestamp=EVENT, timestamp=EVENT),
        _synthetic(duplicate_pair, pk=2, event_timestamp=EVENT, timestamp=EVENT),
    ]
    duplicate = admit_funding_records(
        duplicate_pair, dup_rows, evaluation_time=EVAL, lookback=10,
    )
    assert duplicate.trusted is False
    assert duplicate.derived_state == DERIVED_INCOMPLETE
    assert REASON_DUPLICATES in duplicate.reasons
    assert duplicate.duplicates == 1
    assert duplicate.trusted_rows == 2
    assert duplicate.unique_events == 1
    assert duplicate.expected_events == 1
    assert duplicate.coverage_pct == 100.0
    assert duplicate.points == () and duplicate.rows == ()
    assert _all_counts() == counts_before

    # Duplicate identity plus a second unique event never inflates expected/coverage.
    second_event = datetime(2026, 1, 3, 0, 0, tzinfo=dt_timezone.utc)
    dup_two_rows = [
        _synthetic(duplicate_pair, pk=3, event_timestamp=EVENT, timestamp=EVENT,
                   collection_timestamp=COLLECTION),
        _synthetic(duplicate_pair, pk=4, event_timestamp=EVENT, timestamp=EVENT,
                   collection_timestamp=COLLECTION),
        _synthetic(duplicate_pair, pk=5, event_timestamp=second_event,
                   timestamp=second_event,
                   collection_timestamp=second_event + timedelta(minutes=5)),
    ]
    dup_two = admit_funding_records(
        duplicate_pair, dup_two_rows,
        evaluation_time=second_event + timedelta(hours=1),
    )
    assert dup_two.trusted is False
    assert REASON_DUPLICATES in dup_two.reasons
    assert dup_two.duplicates == 1
    assert dup_two.unique_events == 2
    assert dup_two.expected_events == 2
    assert dup_two.coverage_pct == 100.0
    assert dup_two.points == ()

    empty_pair = _make_pair("bybit")
    empty = load_admitted_funding(empty_pair, evaluation_time=EVAL)
    assert empty.trusted is False
    assert empty.derived_state == DERIVED_INCOMPLETE
    assert empty.raw_rows == 0
    assert empty.trusted_rows == 0
    assert empty.unique_events == 0
    assert REASON_EMPTY_SERIES in empty.reasons
    assert REASON_ZERO_DENOMINATOR in empty.reasons
    assert empty.expected_events == NOT_AVAILABLE
    assert empty.missing_events == NOT_AVAILABLE
    assert empty.coverage_pct == NOT_AVAILABLE
    assert empty.points == ()


def test_spot_not_applicable_and_no_snapshot_or_oi_fallback():
    spot_pair = _make_pair("bybit", symbol="F43ASPOT/USDT")
    DerivativesMetric.objects.create(
        pair=spot_pair,
        timestamp=EVENT,
        funding_rate=Decimal("0.0001"),
        open_interest=Decimal("100"),
        open_interest_usd=Decimal("10000"),
        mark_price=Decimal("100"),
    )
    OpenInterestHistory.objects.create(
        pair=spot_pair,
        timestamp=EVENT,
        open_interest=Decimal("100"),
        open_interest_usd=Decimal("10000"),
        source="bybit",
    )
    counts_before = _all_counts()
    with CaptureQueriesContext(connection) as captured:
        spot = load_admitted_funding(spot_pair, evaluation_time=EVAL)
    assert spot.trusted is False
    assert spot.derived_state == DERIVED_NOT_APPLICABLE
    assert spot.reasons == (REASON_NOT_APPLICABLE,)
    assert spot.rows == () and spot.points == ()
    assert spot.raw_rows == 0
    assert len(captured) == 0
    assert _all_counts() == counts_before

    derivative_pair = _make_pair("bybit")
    DerivativesMetric.objects.create(
        pair=derivative_pair,
        timestamp=EVENT,
        funding_rate=Decimal("0.0005"),
        open_interest=Decimal("100"),
        open_interest_usd=Decimal("10000"),
        mark_price=Decimal("100"),
    )
    OpenInterestHistory.objects.create(
        pair=derivative_pair,
        timestamp=EVENT,
        open_interest=Decimal("100"),
        open_interest_usd=Decimal("10000"),
        source="bybit",
    )
    derivative = load_admitted_funding(derivative_pair, evaluation_time=EVAL)
    assert derivative.trusted is False
    assert derivative.derived_state == DERIVED_INCOMPLETE
    assert derivative.raw_rows == 0
    assert derivative.rows == () and derivative.points == ()
    assert REASON_EMPTY_SERIES in derivative.reasons
    assert REASON_ZERO_DENOMINATOR in derivative.reasons
    assert derivative.coverage_pct == NOT_AVAILABLE


def test_read_failure_unavailable_and_precheck_fail_closed():
    pair = _make_pair("bybit")
    _insert_ok(pair, EVENT)
    counts_before = _all_counts()
    with patch.object(
        FundingHistory.objects, "filter",
        side_effect=RuntimeError("synthetic query failure"),
    ):
        failed = load_admitted_funding(pair, evaluation_time=EVAL)
    assert failed.trusted is False
    assert failed.derived_state == DERIVED_UNAVAILABLE
    assert failed.reasons == (REASON_READ_UNAVAILABLE,)
    assert failed.rows == () and failed.points == ()
    assert failed.expected_events == NOT_AVAILABLE
    assert failed.coverage_pct == NOT_AVAILABLE
    assert _all_counts() == counts_before

    with CaptureQueriesContext(connection) as captured:
        missing_eval = load_admitted_funding(pair)
    assert missing_eval.trusted is False
    assert missing_eval.derived_state == DERIVED_INCOMPLETE
    assert REASON_MISSING_EVALUATION_TIME in missing_eval.reasons
    assert len(captured) == 0

    naive_eval = load_admitted_funding(
        pair, evaluation_time=datetime(2026, 1, 2, 13, 0),
    )
    assert REASON_INVALID_EVALUATION_TIME in naive_eval.reasons
    non_utc_eval = load_admitted_funding(
        pair, evaluation_time=datetime(2026, 1, 2, 16, 0, tzinfo=dt_timezone(timedelta(hours=3))),
    )
    assert REASON_INVALID_EVALUATION_TIME in non_utc_eval.reasons
    assert naive_eval.trusted is False and non_utc_eval.trusted is False

    for bad_lookback in (True, 0, -1, 5001, "abc"):
        bad = load_admitted_funding(
            pair, lookback=bad_lookback, evaluation_time=EVAL,
        )
        assert bad.trusted is False
        assert "INVALID_ADMISSION_LOOKBACK" in bad.reasons, bad_lookback
    for bad_age in (0, -1, float("nan"), float("inf"), True, "2"):
        bad = load_admitted_funding(
            pair, evaluation_time=EVAL, max_age_hours=bad_age,
        )
        assert bad.trusted is False
        assert "INVALID_MAX_AGE_HOURS" in bad.reasons, bad_age

    account = ExchangeAccount.objects.create(
        name="F4-3A Unsaved Pair Exchange", exchange_id="bybit",
        is_testnet=True, research_only=True, is_active=True,
    )
    unsaved_pair = TradingPair(
        exchange=account, symbol="F43AUNSAVED/USDT:USDT",
        base_asset="F43AUNSAVED", quote_asset="USDT",
    )
    for invalid_pair in (unsaved_pair, None, object()):
        invalid = admit_funding_records(
            invalid_pair, [], evaluation_time=EVAL,
        )
        assert invalid.trusted is False
        assert "INVALID_PAIR" in invalid.reasons


def test_bounded_read_only_query_and_no_write_sql():
    pair = _make_pair("bybit")
    start = datetime(2026, 1, 1, 0, 0, tzinfo=dt_timezone.utc)
    events = [start + timedelta(hours=8 * i) for i in range(8)]
    for event in events:
        _insert_ok(pair, event, interval=8)
    eval_time = events[-1] + timedelta(hours=4)
    before_counts = _all_counts()

    with CaptureQueriesContext(connection) as captured:
        result = load_admitted_funding(pair, lookback=3, evaluation_time=eval_time)

    assert result.trusted is True
    assert result.raw_rows == 3
    assert result.lookback == 3
    assert len(result.points) == 3
    assert len(result.rows) == 3
    assert [point.event_timestamp for point in result.points] == events[-3:]
    assert result.coverage_pct == 100.0
    assert result.gap_count == 0
    assert len(captured) == 1
    sql = captured[0]["sql"].lower()
    assert "market_data_fundinghistory" in sql
    assert "select" in sql
    assert "limit 3" in sql
    for forbidden in ("insert", "update", "delete", "replace"):
        assert forbidden not in sql
    assert _all_counts() == before_counts


def test_module_is_read_only_no_network_or_snapshot_fallback_imports():
    source = Path(funding_admission.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported_modules = set()
    imported_names = set()
    forbidden_attributes = {
        "create", "save", "update", "delete", "bulk_create", "bulk_update",
        "update_or_create", "get_or_create", "raw", "extra",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module)
            for alias in node.names:
                imported_names.add(alias.name)
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr in forbidden_attributes:
                raise AssertionError(f"write/upsert ORM call in admission: {node.func.attr}")
    forbidden_roots = {
        "ccxt", "requests", "urllib", "socket", "apscheduler", "scheduler_safety",
    }
    roots = {module.split(".")[0] for module in imported_modules}
    assert not (roots & forbidden_roots)
    for forbidden_module in (
        "apps.market_data.services",
        "apps.market_data.candle_writer",
        "apps.market_data.funding_writer",
    ):
        assert forbidden_module not in imported_modules
    assert "DerivativesMetric" not in imported_names
    assert "OpenInterestHistory" not in imported_names
    assert "timezone.now" not in source
    assert "datetime.now" not in source
    assert "TradingPair.market_type" not in source
