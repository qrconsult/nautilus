"""Disposable tests for F5-3A central read-only OI-history admission API.

Uses disposable SQLite only; dotenv.load_dotenv is patched to no-op before
Django setup and configured DATABASE_PATH is asserted under the approved proof
root. Migrates market_data to 0012. No production/restored/forensic DB, .env,
network, scheduler, collector, runtime or PAPER/LIVE access.
"""
from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError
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
    os.environ.get("F5_3A_OI_ADMISSION_TEST_RUN_ID")
    or f"20261229-f5-3a-oi-admission-{uuid.uuid4().hex[:8]}"
)
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "oi_admission_tests.sqlite3"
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
from apps.market_data import oi_admission  # noqa: E402
from apps.market_data.models import (  # noqa: E402
    Candle,
    DerivativesMetric,
    FundingHistory,
    OpenInterestHistory,
)
from apps.market_data.oi_admission import (  # noqa: E402
    DEFAULT_ADMISSION_LOOKBACK,
    DERIVED_NOT_APPLICABLE,
    DERIVED_UNAVAILABLE,
    REASON_NOT_APPLICABLE,
    REASON_READ_UNAVAILABLE,
    OIAdmissionPoint,
    OIAdmissionResult,
    admit_oi_records,
    load_admitted_oi,
)
from apps.market_data.oi_contract import (  # noqa: E402
    APPROVED_OI_SCHEMA_VERSION,
    DERIVED_ERROR,
    DERIVED_INCOMPLETE,
    DERIVED_LEGACY_UNTRUSTED,
    DERIVED_MISSING,
    DERIVED_STALE,
    DERIVED_TRUSTED,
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
    REASON_INVALID_STATUS,
    REASON_INVALID_STEP_HOURS,
    REASON_INVALID_VALUE,
    REASON_LEGACY_ROW,
    REASON_MISSING_EVALUATION_TIME,
    REASON_MISSING_EVENT_TIME,
    REASON_MISSING_OPEN_INTEREST,
    REASON_MISSING_SCHEMA_VERSION,
    REASON_MISSING_SOURCE_EXCHANGE,
    REASON_NAIVE_EVENT_TIME,
    REASON_OFF_GRID,
    REASON_STALE_OI,
    REASON_STATUS_ERROR,
    REASON_STATUS_MISSING,
    REASON_UNEXPECTED_VALUE,
    REASON_ZERO_DENOMINATOR,
)

EVENT = datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc)
COLLECTION = datetime(2026, 1, 10, 0, 5, tzinfo=dt_timezone.utc)
EVAL = datetime(2026, 1, 10, 2, 0, tzinfo=dt_timezone.utc)


@pytest.fixture(scope="session", autouse=True)
def _migrate_disposable_db():
    call_command(
        "migrate", "market_data", "0012_openinteresthistory_contract_package_a",
        verbosity=0, interactive=False,
    )
    yield


_counter = 0


def _make_pair(exchange_id: str = "bybit", symbol: str | None = None,
               base_asset: str | None = None):
    global _counter
    _counter += 1
    account = ExchangeAccount.objects.create(
        name=f"F5-3A OI Admission Synthetic {_counter}",
        exchange_id=exchange_id,
        is_testnet=True,
        research_only=True,
        is_active=True,
    )
    if symbol is None:
        symbol = f"F53A{_counter}/USDT:USDT"
    if base_asset is None:
        base_asset = f"F53A{_counter}"
    return TradingPair.objects.create(
        exchange=account,
        symbol=symbol,
        base_asset=base_asset,
        quote_asset="USDT",
        is_active=True,
    )


def _insert_ok(pair, event, *, oi=Decimal("100.5"), usd=Decimal("10000"),
               mark=Decimal("100"), collection=None):
    exchange_id = pair.exchange.exchange_id
    return OpenInterestHistory.objects.create(
        pair=pair,
        timestamp=event,
        event_timestamp=event,
        collection_timestamp=collection or event + timedelta(minutes=5),
        open_interest=oi,
        open_interest_usd=usd,
        mark_price=mark,
        source=exchange_id,
        source_exchange=exchange_id,
        status="OK",
        schema_ingestion_version=APPROVED_OI_SCHEMA_VERSION,
    )


def _insert_observation(pair, slot, status, reason_code, *, collection=None):
    return OpenInterestHistory.objects.create(
        pair=pair,
        timestamp=slot,
        event_timestamp=None,
        collection_timestamp=collection or slot + timedelta(minutes=5),
        open_interest=None,
        open_interest_usd=None,
        mark_price=None,
        source=pair.exchange.exchange_id,
        source_exchange=None,
        status=status,
        schema_ingestion_version=None,
        reason_code=reason_code,
        detail="synthetic observation",
    )


def _insert_legacy(pair, event, *, oi=Decimal("0"), usd=Decimal("5000"),
                   mark=Decimal("50")):
    return OpenInterestHistory.objects.create(
        pair=pair,
        timestamp=event,
        open_interest=oi,
        open_interest_usd=usd,
        mark_price=mark,
        source="binance_vision",
    )


def _synthetic(pair, **overrides):
    values = dict(
        pk=None,
        pair_id=pair.id,
        timestamp=EVENT,
        event_timestamp=EVENT,
        collection_timestamp=COLLECTION,
        open_interest=Decimal("100.5"),
        open_interest_usd=Decimal("10000"),
        mark_price=Decimal("100"),
        status="OK",
        source_exchange=pair.exchange.exchange_id,
        schema_ingestion_version=APPROVED_OI_SCHEMA_VERSION,
        reason_code=None,
        detail=None,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _all_counts():
    return {
        "FundingHistory": FundingHistory.objects.count(),
        "DerivativesMetric": DerivativesMetric.objects.count(),
        "Candle": Candle.objects.count(),
        "OpenInterestHistory": OpenInterestHistory.objects.count(),
    }


def test_trusted_positive_zero_optional_grid_flags_and_read_only():
    pair = _make_pair()
    _insert_ok(pair, EVENT, oi=Decimal("100.5"))
    _insert_ok(
        pair, EVENT + timedelta(hours=1),
        oi=Decimal("0"), usd=None, mark=None,
    )
    counts_before = _all_counts()
    with CaptureQueriesContext(connection) as captured:
        result = load_admitted_oi(
            pair, evaluation_time=EVAL, lookback=10, expected_step_hours=1,
        )
    assert result.trusted is True
    assert result.derived_state == DERIVED_TRUSTED
    assert result.reasons == ()
    assert result.raw_rows == 2
    assert result.trusted_rows == 2
    assert result.unique_events == 2
    assert result.duplicates == 0
    assert result.legacy_rows == 0
    assert result.missing_observations == 0
    assert result.error_observations == 0
    assert result.invalid_rows == 0
    assert result.future_events == 0
    assert result.future_collections == 0
    assert result.off_grid is False
    assert result.stale is False
    assert result.expected_events == 2
    assert result.missing_events == 0
    assert result.coverage_pct == 100.0
    assert result.gap_count == 0
    assert result.grid_policy_supplied is True
    assert result.grid_step_hours == 1.0
    assert result.max_age_hours == 24.0
    assert result.oi_age_hours == pytest.approx(1.0)
    assert result.last_event_timestamp == EVENT + timedelta(hours=1)
    assert result.lookback == 10
    assert result.manual_research_only is True
    assert result.continuous_oi_claimed is False
    assert len(result.rows) == 2
    assert len(result.points) == 2
    assert [point.open_interest for point in result.points] == [
        Decimal("100.5"), Decimal("0"),
    ]
    assert result.points[1].open_interest is not None
    for point in result.points:
        assert point.pair_id == pair.id
        assert point.source_exchange == "bybit"
        assert point.schema_ingestion_version == APPROVED_OI_SCHEMA_VERSION
        assert point.manual_research_only is True
        assert point.continuous_oi_claimed is False
    diag = result.diagnostics
    assert diag["derived_state"] == DERIVED_TRUSTED
    assert diag["manual_research_only"] is True
    assert diag["continuous_oi_claimed"] is False
    assert _all_counts() == counts_before

    oi_queries = [
        q["sql"] for q in captured
        if "market_data_openinteresthistory" in q["sql"].lower()
    ]
    assert len(oi_queries) == 1
    sql = oi_queries[0].lower()
    assert "select" in sql
    assert "limit 10" in sql
    for forbidden in ("insert", "update", "delete", "replace"):
        assert forbidden not in sql

    without_grid = load_admitted_oi(pair, evaluation_time=EVAL, lookback=10)
    assert without_grid.trusted is True
    assert without_grid.grid_policy_supplied is False
    assert without_grid.grid_step_hours is None
    assert without_grid.expected_events == NOT_AVAILABLE
    assert without_grid.missing_events == NOT_AVAILABLE
    assert without_grid.coverage_pct == NOT_AVAILABLE
    assert without_grid.off_grid is False
    assert without_grid.gap_count == 0
    assert without_grid.continuous_oi_claimed is False
    assert without_grid.manual_research_only is True

    with pytest.raises(FrozenInstanceError):
        result.trusted = False  # type: ignore[misc]
    with pytest.raises(TypeError):
        OIAdmissionResult(
            pair_id=pair.id, evaluation_time=EVAL, trusted=False,
            derived_state=DERIVED_INCOMPLETE, manual_research_only=False,
        )  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        OIAdmissionPoint(
            pair_id=pair.id, event_timestamp=EVENT,
            collection_timestamp=COLLECTION, open_interest=Decimal("1"),
            open_interest_usd=None, mark_price=None,
            source_exchange="bybit",
            schema_ingestion_version=APPROVED_OI_SCHEMA_VERSION,
            continuous_oi_claimed=True,
        )  # type: ignore[call-arg]


def test_spot_not_applicable_and_db_unavailable_distinct_from_missing():
    spot_pair = _make_pair(symbol="F53ASPOT/USDT", base_asset="F53ASPOT")
    counts_before = _all_counts()
    with CaptureQueriesContext(connection) as captured:
        spot = load_admitted_oi(spot_pair, evaluation_time=EVAL)
    assert spot.trusted is False
    assert spot.derived_state == DERIVED_NOT_APPLICABLE
    assert spot.reasons == (REASON_NOT_APPLICABLE,)
    assert spot.rows == () and spot.points == ()
    assert spot.raw_rows == 0
    assert spot.manual_research_only is True
    assert spot.continuous_oi_claimed is False
    assert len(captured) == 0
    assert _all_counts() == counts_before

    pair = _make_pair()
    _insert_ok(pair, EVENT)
    counts_before = _all_counts()
    with patch.object(
        OpenInterestHistory.objects, "filter",
        side_effect=RuntimeError("synthetic OI read failure"),
    ):
        failed = load_admitted_oi(pair, evaluation_time=EVAL)
    assert failed.trusted is False
    assert failed.derived_state == DERIVED_UNAVAILABLE
    assert failed.reasons == (REASON_READ_UNAVAILABLE,)
    assert failed.derived_state != DERIVED_MISSING
    assert failed.rows == () and failed.points == ()
    assert failed.expected_events == NOT_AVAILABLE
    assert failed.coverage_pct == NOT_AVAILABLE
    assert failed.manual_research_only is True
    assert failed.continuous_oi_claimed is False
    assert _all_counts() == counts_before

    empty_pair = _make_pair()
    empty = load_admitted_oi(empty_pair, evaluation_time=EVAL)
    assert empty.trusted is False
    assert empty.derived_state == DERIVED_INCOMPLETE
    assert empty.derived_state not in (DERIVED_UNAVAILABLE, DERIVED_MISSING)
    assert empty.reasons == (REASON_EMPTY_SERIES, REASON_ZERO_DENOMINATOR)
    assert empty.raw_rows == 0
    assert empty.expected_events == NOT_AVAILABLE
    assert empty.missing_events == NOT_AVAILABLE
    assert empty.coverage_pct == NOT_AVAILABLE
    assert empty.points == ()


def test_legacy_excluded_untouched_and_observations_never_zero():
    pair = _make_pair()
    legacy_a = _insert_legacy(
        pair, EVENT, oi=Decimal("0"), usd=Decimal("5000"), mark=Decimal("50"),
    )
    legacy_b = _insert_legacy(
        pair, EVENT + timedelta(hours=1), oi=Decimal("123.45"),
        usd=Decimal("9999"), mark=Decimal("101"),
    )
    legacy_ids = [legacy_a.pk, legacy_b.pk]
    snapshot = list(
        OpenInterestHistory.objects.filter(pk__in=legacy_ids)
        .order_by("id")
        .values_list(
            "id", "timestamp", "open_interest", "open_interest_usd",
            "mark_price", "source", "event_timestamp",
            "collection_timestamp", "source_exchange", "status",
            "schema_ingestion_version", "reason_code", "detail",
        )
    )
    counts_before = _all_counts()
    result = load_admitted_oi(pair, evaluation_time=EVAL)
    assert result.trusted is False
    assert result.derived_state == DERIVED_LEGACY_UNTRUSTED
    assert REASON_LEGACY_ROW in result.reasons
    assert REASON_ZERO_DENOMINATOR in result.reasons
    assert result.legacy_rows == 2
    assert result.raw_rows == 2
    assert result.trusted_rows == 0
    assert result.rows == () and result.points == ()
    assert result.expected_events == NOT_AVAILABLE
    assert result.coverage_pct == NOT_AVAILABLE
    assert _all_counts() == counts_before
    after = list(
        OpenInterestHistory.objects.filter(pk__in=legacy_ids)
        .order_by("id")
        .values_list(
            "id", "timestamp", "open_interest", "open_interest_usd",
            "mark_price", "source", "event_timestamp",
            "collection_timestamp", "source_exchange", "status",
            "schema_ingestion_version", "reason_code", "detail",
        )
    )
    assert after == snapshot
    assert all(row[6:] == (None, None, None, None, None, None, None) for row in after)

    mixed_pair = _make_pair()
    _insert_ok(mixed_pair, EVENT)
    _insert_legacy(mixed_pair, EVENT + timedelta(hours=1))
    mixed = load_admitted_oi(mixed_pair, evaluation_time=EVAL)
    assert mixed.trusted is False
    assert mixed.derived_state == DERIVED_LEGACY_UNTRUSTED
    assert mixed.legacy_rows == 1
    assert mixed.trusted_rows == 1
    assert mixed.rows == () and mixed.points == ()

    missing_pair = _make_pair()
    missing_row = _insert_observation(
        missing_pair, EVENT, "MISSING", "NO_DATA",
    )
    missing = load_admitted_oi(missing_pair, evaluation_time=EVAL)
    assert missing.trusted is False
    assert missing.derived_state == DERIVED_MISSING
    assert missing.missing_observations == 1
    assert missing.error_observations == 0
    assert missing.status_counts == {"MISSING": 1}
    assert REASON_STATUS_MISSING in missing.reasons
    assert REASON_ZERO_DENOMINATOR in missing.reasons
    assert missing.rows == () and missing.points == ()
    assert missing.coverage_pct == NOT_AVAILABLE
    missing_row.refresh_from_db()
    assert missing_row.open_interest is None
    assert missing_row.open_interest_usd is None
    assert missing_row.mark_price is None

    error_pair = _make_pair()
    _insert_observation(error_pair, EVENT, "ERROR", "READ_TIMEOUT")
    error = load_admitted_oi(error_pair, evaluation_time=EVAL)
    assert error.trusted is False
    assert error.derived_state == DERIVED_ERROR
    assert error.error_observations == 1
    assert error.missing_observations == 0
    assert REASON_STATUS_ERROR in error.reasons
    assert error.points == ()
    assert error.coverage_pct == NOT_AVAILABLE


def test_stale_custom_max_age_future_and_explicit_utc_prechecks():
    pair = _make_pair()
    _insert_ok(pair, EVENT)
    fresh_boundary = load_admitted_oi(
        pair, evaluation_time=EVENT + timedelta(hours=24),
    )
    assert fresh_boundary.trusted is True
    assert fresh_boundary.stale is False
    assert fresh_boundary.max_age_hours == 24.0
    assert fresh_boundary.oi_age_hours == pytest.approx(24.0)

    stale = load_admitted_oi(
        pair, evaluation_time=EVENT + timedelta(hours=24, seconds=1),
    )
    assert stale.trusted is False
    assert stale.derived_state == DERIVED_STALE
    assert stale.stale is True
    assert REASON_STALE_OI in stale.reasons
    assert stale.rows == () and stale.points == ()

    custom_fresh = load_admitted_oi(
        pair, evaluation_time=EVENT + timedelta(hours=25),
        max_age_hours=30,
    )
    assert custom_fresh.trusted is True
    assert custom_fresh.max_age_hours == 30.0

    custom_stale = load_admitted_oi(
        pair, evaluation_time=EVENT + timedelta(hours=3),
        max_age_hours=2,
    )
    assert custom_stale.trusted is False
    assert custom_stale.derived_state == DERIVED_STALE
    assert REASON_STALE_OI in custom_stale.reasons
    assert custom_stale.points == ()

    future_pair = _make_pair()
    future_event = EVENT + timedelta(hours=5)
    future_coll = EVENT + timedelta(hours=5, minutes=5)
    OpenInterestHistory.objects.create(
        pair=future_pair, timestamp=future_event,
        event_timestamp=future_event, collection_timestamp=future_coll,
        open_interest=Decimal("100"), source="bybit",
        source_exchange="bybit", status="OK",
        schema_ingestion_version=APPROVED_OI_SCHEMA_VERSION,
    )
    future = load_admitted_oi(future_pair, evaluation_time=EVAL)
    assert future.trusted is False
    assert future.derived_state == DERIVED_INCOMPLETE
    assert future.future_events == 1
    assert future.future_collections == 1
    assert REASON_FUTURE_EVENT_TIMESTAMP in future.reasons
    assert REASON_FUTURE_COLLECTION_TIMESTAMP in future.reasons
    assert future.expected_events == NOT_AVAILABLE
    assert future.missing_events == NOT_AVAILABLE
    assert future.coverage_pct == NOT_AVAILABLE
    assert future.points == ()

    wrong_tz = dt_timezone(timedelta(hours=3))
    for bad_eval, expected in [
        (None, REASON_MISSING_EVALUATION_TIME),
        (datetime(2026, 1, 10, 2, 0), REASON_INVALID_EVALUATION_TIME),
        (datetime(2026, 1, 10, 5, 0, tzinfo=wrong_tz), REASON_INVALID_EVALUATION_TIME),
    ]:
        bad = admit_oi_records(
            pair, [_synthetic(pair)], evaluation_time=bad_eval,
        )
        assert bad.trusted is False
        assert expected in bad.reasons
    for bad_lookback in (True, False, 0, -1, 5001, "bad"):
        bad = admit_oi_records(
            pair, [_synthetic(pair)], evaluation_time=EVAL,
            lookback=bad_lookback,
        )
        assert bad.trusted is False
        assert "INVALID_ADMISSION_LOOKBACK" in bad.reasons, bad_lookback
    for bad_age in (0, -1, True, "2", float("nan"), float("inf")):
        bad = admit_oi_records(
            pair, [_synthetic(pair)], evaluation_time=EVAL,
            max_age_hours=bad_age,
        )
        assert bad.trusted is False
        assert REASON_INVALID_MAX_AGE_HOURS in bad.reasons, bad_age
    for bad_step in (0, -1, True, "8", float("nan"), float("inf"), 1e-9):
        bad = admit_oi_records(
            pair, [_synthetic(pair)], evaluation_time=EVAL,
            expected_step_hours=bad_step,
        )
        assert bad.trusted is False
        assert REASON_INVALID_STEP_HOURS in bad.reasons, bad_step
        assert bad.expected_events == NOT_AVAILABLE

    account = ExchangeAccount.objects.create(
        name="F5-3A Unsaved Pair Exchange", exchange_id="bybit",
        is_testnet=True, research_only=True, is_active=True,
    )
    unsaved_pair = TradingPair(
        exchange=account, symbol="F53AUNSAVED/USDT:USDT",
        base_asset="F53AUNSAVED", quote_asset="USDT",
    )
    for invalid_pair in (unsaved_pair, None, object()):
        invalid = admit_oi_records(
            invalid_pair, [_synthetic(pair)] if invalid_pair is None else [],
            evaluation_time=EVAL,
        )
        assert invalid.trusted is False
        assert "INVALID_PAIR" in invalid.reasons


def test_wrong_exchange_version_values_and_timestamps_rejected():
    pair = _make_pair()
    counts_before = _all_counts()
    eval_time = EVAL
    wrong_tz = dt_timezone(timedelta(hours=3))
    future_event = eval_time + timedelta(hours=2)
    future_collection = eval_time + timedelta(hours=2, minutes=5)
    cases = [
        ("source_mismatch", dict(source_exchange="binance"), REASON_INVALID_SOURCE_EXCHANGE),
        ("source_missing", dict(source_exchange=None), REASON_MISSING_SOURCE_EXCHANGE),
        ("version_wrong", dict(schema_ingestion_version="funding-contract-v1"), REASON_INVALID_SCHEMA_VERSION),
        ("version_missing", dict(schema_ingestion_version=None), REASON_MISSING_SCHEMA_VERSION),
        ("oi_missing", dict(open_interest=None), REASON_MISSING_OPEN_INTEREST),
        ("oi_zero_status_missing", dict(status="MISSING", open_interest=Decimal("0")), REASON_UNEXPECTED_VALUE),
        ("oi_negative", dict(open_interest=Decimal("-1")), REASON_INVALID_VALUE),
        ("oi_bool", dict(open_interest=True), REASON_INVALID_VALUE),
        ("oi_nan", dict(open_interest=Decimal("NaN")), REASON_INVALID_VALUE),
        ("oi_inf", dict(open_interest=Decimal("Infinity")), REASON_INVALID_VALUE),
        ("usd_negative", dict(open_interest_usd=Decimal("-5")), REASON_INVALID_VALUE),
        ("mark_negative", dict(mark_price=Decimal("-5")), REASON_INVALID_VALUE),
        ("status_none", dict(status=None), REASON_INVALID_STATUS),
        ("status_broken", dict(status="BROKEN"), REASON_INVALID_STATUS),
        ("event_missing", dict(event_timestamp=None), REASON_MISSING_EVENT_TIME),
        ("event_naive", dict(event_timestamp=datetime(2026, 1, 10, 0, 0)), REASON_NAIVE_EVENT_TIME),
        ("event_non_utc", dict(event_timestamp=datetime(2026, 1, 10, 3, 0, tzinfo=wrong_tz)), "EVENT_TIME_NOT_UTC"),
        ("collection_naive", dict(collection_timestamp=datetime(2026, 1, 10, 0, 5)), "NAIVE_COLLECTION_TIME"),
        ("collection_non_utc", dict(collection_timestamp=datetime(2026, 1, 10, 3, 5, tzinfo=wrong_tz)), "COLLECTION_TIME_NOT_UTC"),
        ("future_event", dict(
            event_timestamp=future_event, timestamp=future_event,
            collection_timestamp=future_collection,
        ), REASON_FUTURE_EVENT_TIMESTAMP),
        ("future_collection", dict(
            collection_timestamp=eval_time + timedelta(seconds=1),
        ), REASON_FUTURE_COLLECTION_TIMESTAMP),
    ]
    for label, overrides, expected in cases:
        result = admit_oi_records(
            pair, [_synthetic(pair, **overrides)],
            evaluation_time=eval_time, lookback=10,
        )
        assert result.trusted is False, label
        assert expected in result.reasons, (label, expected, result.reasons)
        assert result.rows == () and result.points == (), label
        assert result.raw_rows == 1, label
        assert result.lookback == 10, label
    assert _all_counts() == counts_before


def test_off_grid_gaps_duplicates_and_zero_denominator_diagnostics():
    off_grid_pair = _make_pair()
    off_event = datetime(2026, 1, 10, 1, 0, tzinfo=dt_timezone.utc)
    _insert_ok(off_grid_pair, off_event)
    off_grid = load_admitted_oi(
        off_grid_pair, evaluation_time=EVAL, expected_step_hours=8,
    )
    assert off_grid.trusted is False
    assert off_grid.derived_state == DERIVED_INCOMPLETE
    assert off_grid.off_grid is True
    assert off_grid.off_grid_rows == 1
    assert REASON_OFF_GRID in off_grid.reasons
    assert off_grid.expected_events == NOT_AVAILABLE
    assert off_grid.missing_events == NOT_AVAILABLE
    assert off_grid.coverage_pct == NOT_AVAILABLE
    assert off_grid.points == () and off_grid.rows == ()
    no_grid = load_admitted_oi(off_grid_pair, evaluation_time=EVAL)
    assert no_grid.trusted is True
    assert no_grid.off_grid is False
    assert no_grid.grid_policy_supplied is False
    assert no_grid.expected_events == NOT_AVAILABLE
    assert no_grid.coverage_pct == NOT_AVAILABLE

    gap_pair = _make_pair()
    _insert_ok(gap_pair, datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc))
    _insert_ok(gap_pair, datetime(2026, 1, 10, 16, 0, tzinfo=dt_timezone.utc))
    gap = load_admitted_oi(
        gap_pair, evaluation_time=datetime(2026, 1, 10, 17, 0, tzinfo=dt_timezone.utc),
        expected_step_hours=8,
    )
    assert gap.trusted is False
    assert gap.derived_state == DERIVED_INCOMPLETE
    assert REASON_GAPS in gap.reasons
    assert gap.unique_events == 2
    assert gap.expected_events == 3
    assert gap.missing_events == 1
    assert gap.gap_count == 1
    assert gap.gaps[0]["missing"] == 1
    assert gap.coverage_pct == 66.7
    assert 0.0 <= gap.coverage_pct <= 100.0
    assert gap.points == () and gap.rows == ()
    assert gap.continuous_oi_claimed is False

    duplicate_pair = _make_pair()
    dup_rows = [
        _synthetic(duplicate_pair, pk=1),
        _synthetic(duplicate_pair, pk=2),
    ]
    duplicate = admit_oi_records(
        duplicate_pair, dup_rows, evaluation_time=EVAL,
        lookback=10, expected_step_hours=8,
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

    empty = admit_oi_records(
        duplicate_pair, [], evaluation_time=EVAL, lookback=10,
    )
    assert empty.trusted is False
    assert empty.derived_state == DERIVED_INCOMPLETE
    assert REASON_EMPTY_SERIES in empty.reasons
    assert REASON_ZERO_DENOMINATOR in empty.reasons
    assert empty.expected_events == NOT_AVAILABLE
    assert empty.missing_events == NOT_AVAILABLE
    assert empty.coverage_pct == NOT_AVAILABLE
    assert empty.manual_research_only is True
    assert empty.continuous_oi_claimed is False


def test_bounded_read_only_query_and_no_write_sql():
    pair = _make_pair()
    start = datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc)
    events = [start + timedelta(hours=i) for i in range(8)]
    for event in events:
        _insert_ok(pair, event, oi=Decimal(str(100 + len(event.isoformat()))))
    eval_time = events[-1] + timedelta(hours=1)
    before_counts = _all_counts()

    with CaptureQueriesContext(connection) as captured:
        result = load_admitted_oi(
            pair, evaluation_time=eval_time, lookback=3, expected_step_hours=1,
        )
    assert result.trusted is True
    assert result.raw_rows == 3
    assert result.lookback == 3
    assert len(result.points) == 3
    assert len(result.rows) == 3
    assert [point.event_timestamp for point in result.points] == events[-3:]
    assert result.expected_events == 3
    assert result.coverage_pct == 100.0
    assert result.gap_count == 0
    assert len(captured) == 1
    sql = captured[0]["sql"].lower()
    assert "market_data_openinteresthistory" in sql
    assert "select" in sql
    assert "limit 3" in sql
    for forbidden in ("insert", "update", "delete", "replace"):
        assert forbidden not in sql
    assert _all_counts() == before_counts


def test_module_is_read_only_no_forbidden_imports_or_clock_fallback():
    source = Path(oi_admission.__file__).read_text(encoding="utf-8")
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
                raise AssertionError(f"write/upsert ORM call in OI admission: {node.func.attr}")
    forbidden_roots = {
        "ccxt", "requests", "urllib", "socket", "apscheduler", "scheduler_safety",
    }
    roots = {module.split(".")[0] for module in imported_modules}
    assert not (roots & forbidden_roots)
    for forbidden_module in (
        "apps.market_data.services",
        "apps.market_data.tasks",
        "apps.market_data.historical_importer",
        "apps.market_data.funding_admission",
    ):
        assert forbidden_module not in imported_modules
    for forbidden in ("DerivativesMetric", "Candle", "FundingHistory"):
        assert forbidden not in imported_names
    assert "timezone.now" not in source
    assert "datetime.now" not in source
    assert "date.today" not in source
    assert "time.time(" not in source
    assert "manual_research_only: bool = field(default=True, init=False)" in source
    assert "continuous_oi_claimed: bool = field(default=False, init=False)" in source
    assert DEFAULT_ADMISSION_LOOKBACK == 300
