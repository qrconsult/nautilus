"""Disposable tests for the F4-2 FundingHistory writer contract.

Uses synthetic disposable SQLite only; dotenv.load_dotenv is patched to no-op
before Django setup and configured DATABASE_PATH is asserted under the
approved proof root. No production/restored/forensic DB, .env, network,
scheduler, collector, runtime or PAPER/LIVE access.
"""
from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
import os
from pathlib import Path
import sys
from unittest.mock import patch
import uuid

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

PROOF_ROOT = Path("C:/Users/user/AppData/Local/Temp/nautilus-p3-05a-proof")
RUN_ID = (
    os.environ.get("F4_2_WRITER_TEST_RUN_ID")
    or f"20261228-f4-2-writer-{uuid.uuid4().hex[:8]}"
)
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "funding_writer_tests.sqlite3"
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

configured_db = Path(settings.DATABASES["default"]["NAME"]).resolve()
assert configured_db == DB_PATH.resolve(), (configured_db, DB_PATH)
assert PROOF_ROOT.resolve() in configured_db.parents
assert "db.sqlite3" not in configured_db.name.lower()

from apps.exchanges.models import ExchangeAccount, TradingPair  # noqa: E402
from apps.market_data import funding_writer  # noqa: E402
from apps.market_data.funding_contract import (  # noqa: E402
    APPROVED_FUNDING_SCHEMA_VERSION,
    REASON_EVENT_TIME_NOT_UTC,
    REASON_FUTURE_TIMESTAMP,
    REASON_INVALID_EVALUATION_TIME,
    REASON_INVALID_INTERVAL,
    REASON_INVALID_RATE,
    REASON_INVALID_SCHEMA_VERSION,
    REASON_INVALID_SOURCE_EXCHANGE,
    REASON_INVALID_STATUS,
    REASON_MISSING_COLLECTION_TIME,
    REASON_MISSING_EVALUATION_TIME,
    REASON_MISSING_EVENT_TIME,
    REASON_MISSING_RATE,
    REASON_MISSING_SCHEMA_VERSION,
    REASON_MISSING_SOURCE_EXCHANGE,
    REASON_NAIVE_COLLECTION_TIME,
    REASON_NAIVE_EVENT_TIME,
    REASON_OFF_GRID,
    REASON_TS_MIRROR_MISMATCH,
)
from apps.market_data.funding_writer import (  # noqa: E402
    FundingWriteOutcome,
    OUTCOME_ACCEPTED,
    OUTCOME_OBSERVATION,
    OUTCOME_REJECTED,
    REASON_DUPLICATE_FUNDING,
    REASON_INVALID_DETAIL,
    REASON_INVALID_PAIR,
    REASON_INVALID_REASON_CODE,
    record_funding_observation,
    write_funding_rate,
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
        "migrate", "market_data", "0011_fundinghistory_contract_package_a",
        verbosity=0, interactive=False,
    )
    yield


_counter = 0


def _make_pair(exchange_id: str = "bybit"):
    global _counter
    _counter += 1
    account = ExchangeAccount.objects.create(
        name=f"F4-2 Writer Synthetic {_counter}",
        exchange_id=exchange_id,
        is_testnet=True,
        research_only=True,
        is_active=True,
    )
    return TradingPair.objects.create(
        exchange=account,
        symbol=f"F42W{_counter}/USDT:USDT",
        base_asset=f"F42W{_counter}",
        quote_asset="USDT",
    )


def _ok_kwargs(pair, **overrides):
    default_source = getattr(getattr(pair, "exchange", None), "exchange_id", "bybit")
    values = dict(
        pair=pair,
        event_timestamp=EVENT,
        collection_timestamp=COLLECTION,
        evaluation_time=EVAL,
        rate=Decimal("0.0001"),
        interval_hours=12,
        source_exchange=overrides.pop("source_exchange", default_source),
        schema_ingestion_version=overrides.pop(
            "schema_ingestion_version", APPROVED_FUNDING_SCHEMA_VERSION,
        ),
    )
    values.update(overrides)
    return values


def _observation_kwargs(pair, **overrides):
    values = dict(
        pair=pair,
        interval_hours=12,
        timestamp=EVENT,
        collection_timestamp=COLLECTION,
        evaluation_time=EVAL,
        status="MISSING",
        reason_code="NO_DATA",
        event_timestamp=None,
        source_exchange=None,
        schema_ingestion_version=None,
        detail=None,
    )
    values.update(overrides)
    return values


def _counts():
    return {
        "Candle": Candle.objects.count(),
        "CandleObservation": CandleObservation.objects.count(),
        "OpenInterestHistory": OpenInterestHistory.objects.count(),
        "DerivativesMetric": DerivativesMetric.objects.count(),
    }


def test_write_funding_rate_accepts_interval_12_and_mirrors_legacy_fields():
    pair = _make_pair("bybit")
    before_other = _counts()
    outcome = write_funding_rate(**_ok_kwargs(pair))
    assert outcome.outcome == OUTCOME_ACCEPTED
    assert outcome.accepted and not outcome.rejected and not outcome.observation
    assert outcome.funding_id is not None
    assert outcome.status == "OK"
    row = FundingHistory.objects.get(pk=outcome.funding_id)
    assert row.pair_id == pair.id
    assert row.timestamp == EVENT
    assert row.event_timestamp == EVENT
    assert row.collection_timestamp == COLLECTION
    assert row.rate == Decimal("0.0001")
    assert row.interval_hours == 12
    assert row.source == "bybit"
    assert row.source_exchange == "bybit"
    assert row.status == "OK"
    assert row.schema_ingestion_version == APPROVED_FUNDING_SCHEMA_VERSION
    assert row.reason_code is None
    assert row.detail is None
    assert _counts() == before_other


def test_accepts_negative_and_explicit_zero_rates_but_not_null_ok_rate():
    pair = _make_pair("bybit")
    negative_event = datetime(2026, 1, 1, 0, 0, tzinfo=dt_timezone.utc)
    negative = write_funding_rate(**_ok_kwargs(
        pair, event_timestamp=negative_event, rate=Decimal("-0.0002"),
    ))
    assert negative.outcome == OUTCOME_ACCEPTED
    assert FundingHistory.objects.get(pk=negative.funding_id).rate == Decimal("-0.0002")

    zero_event = datetime(2026, 1, 1, 12, 0, tzinfo=dt_timezone.utc)
    zero = write_funding_rate(**_ok_kwargs(
        pair, event_timestamp=zero_event, rate=Decimal("0"),
    ))
    assert zero.outcome == OUTCOME_ACCEPTED
    zero_row = FundingHistory.objects.get(pk=zero.funding_id)
    assert zero_row.rate == Decimal("0")
    assert zero_row.rate is not None

    null_event = datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc)
    missing = write_funding_rate(**_ok_kwargs(
        pair, event_timestamp=null_event, rate=None,
    ))
    assert missing.outcome == OUTCOME_REJECTED
    assert REASON_MISSING_RATE in missing.reasons
    assert not FundingHistory.objects.filter(pair=pair, timestamp=null_event).exists()


def test_intervals_1_12_24_and_12h_are_accepted_boundaries():
    pair = _make_pair("bybit")
    accepted_events = {
        1: datetime(2026, 1, 2, 3, 0, tzinfo=dt_timezone.utc),
        12: datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc),
        24: datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc),
    }
    for interval, event in accepted_events.items():
        outcome = write_funding_rate(**_ok_kwargs(
            pair, event_timestamp=event, collection_timestamp=COLLECTION,
            evaluation_time=EVAL, interval_hours=interval,
        ))
        assert outcome.outcome == OUTCOME_ACCEPTED, (interval, outcome)
        assert FundingHistory.objects.get(pk=outcome.funding_id).interval_hours == interval


def test_invalid_or_missing_intervals_are_rejected_without_default_8_promotion():
    pair = _make_pair("bybit")
    before = FundingHistory.objects.filter(pair=pair).count()
    event = datetime(2026, 1, 2, 8, 0, tzinfo=dt_timezone.utc)
    invalid_values = [0, 25, -1, True, False, "8", 8.0, None, Decimal("12")]
    for bad in invalid_values:
        outcome = write_funding_rate(**_ok_kwargs(
            pair, event_timestamp=event, interval_hours=bad,
        ))
        assert outcome.outcome == OUTCOME_REJECTED, bad
        assert REASON_INVALID_INTERVAL in outcome.reasons, (bad, outcome.reasons)
    assert FundingHistory.objects.filter(pair=pair).count() == before


def test_rejects_missing_invalid_and_future_provenance_timestamps():
    pair = _make_pair("bybit")
    before = FundingHistory.objects.filter(pair=pair).count()
    wrong_tz = dt_timezone(timedelta(hours=3))

    cases = [
        ("missing_eval", dict(evaluation_time=None), REASON_MISSING_EVALUATION_TIME),
        ("naive_eval", dict(evaluation_time=datetime(2026, 1, 2, 13, 0)), REASON_INVALID_EVALUATION_TIME),
        ("non_utc_eval", dict(evaluation_time=datetime(2026, 1, 2, 16, 0, tzinfo=wrong_tz)), REASON_INVALID_EVALUATION_TIME),
        ("missing_event", dict(event_timestamp=None), REASON_MISSING_EVENT_TIME),
        ("naive_event", dict(event_timestamp=datetime(2026, 1, 2, 12, 0)), REASON_NAIVE_EVENT_TIME),
        ("non_utc_event", dict(event_timestamp=datetime(2026, 1, 2, 15, 0, tzinfo=wrong_tz)), REASON_EVENT_TIME_NOT_UTC),
        ("missing_collection", dict(collection_timestamp=None), REASON_MISSING_COLLECTION_TIME),
        ("naive_collection", dict(collection_timestamp=datetime(2026, 1, 2, 12, 5)), REASON_NAIVE_COLLECTION_TIME),
        ("non_utc_collection", dict(collection_timestamp=datetime(2026, 1, 2, 15, 5, tzinfo=wrong_tz)), "COLLECTION_TIME_NOT_UTC"),
        ("missing_source", dict(source_exchange=None), REASON_MISSING_SOURCE_EXCHANGE),
        ("empty_source", dict(source_exchange=""), REASON_INVALID_SOURCE_EXCHANGE),
        ("padded_source", dict(source_exchange=" bybit "), REASON_INVALID_SOURCE_EXCHANGE),
        ("long_source", dict(source_exchange="x" * 33), REASON_INVALID_SOURCE_EXCHANGE),
        ("mismatch_source", dict(source_exchange="binance"), REASON_INVALID_SOURCE_EXCHANGE),
        ("missing_version", dict(schema_ingestion_version=None), REASON_MISSING_SCHEMA_VERSION),
        ("wrong_version", dict(schema_ingestion_version="funding-contract-v2"), REASON_INVALID_SCHEMA_VERSION),
        ("future_event", dict(
            event_timestamp=datetime(2026, 1, 3, 12, 0, tzinfo=dt_timezone.utc),
            evaluation_time=datetime(2026, 1, 3, 0, 0, tzinfo=dt_timezone.utc),
        ), REASON_FUTURE_TIMESTAMP),
        ("off_grid", dict(event_timestamp=datetime(2026, 1, 2, 12, 30, tzinfo=dt_timezone.utc)), REASON_OFF_GRID),
        ("detail_type", dict(detail=123), REASON_INVALID_DETAIL),
    ]
    for label, overrides, expected in cases:
        outcome = write_funding_rate(**_ok_kwargs(pair, **overrides))
        assert outcome.outcome == OUTCOME_REJECTED, (label, outcome)
        assert expected in outcome.reasons, (label, expected, outcome.reasons)
    assert FundingHistory.objects.filter(pair=pair).count() == before


def test_invalid_pair_and_invalid_rate_types_rejected_without_writes():
    account = ExchangeAccount.objects.create(
        name="F4-2 Unsaved Pair Exchange", exchange_id="bybit",
        is_testnet=True, research_only=True, is_active=True,
    )
    unsaved_pair = TradingPair(
        exchange=account, symbol="F42UNSAVED/USDT:USDT",
        base_asset="F42UNSAVED", quote_asset="USDT",
    )
    outcome = write_funding_rate(**_ok_kwargs(
        unsaved_pair, source_exchange="bybit",
    ))
    assert outcome.outcome == OUTCOME_REJECTED
    assert outcome.reason == REASON_INVALID_PAIR
    wrong_type = write_funding_rate(**_ok_kwargs(
        object(), source_exchange="bybit",
    ))
    assert wrong_type.outcome == OUTCOME_REJECTED
    assert wrong_type.reason == REASON_INVALID_PAIR

    pair = _make_pair("bybit")
    before = FundingHistory.objects.filter(pair=pair).count()
    for bad_rate, expected in [
        (float("nan"), REASON_INVALID_RATE),
        (Decimal("Infinity"), REASON_INVALID_RATE),
        ("0.0001", REASON_INVALID_RATE),
        (True, REASON_INVALID_RATE),
        (None, REASON_MISSING_RATE),
    ]:
        outcome = write_funding_rate(**_ok_kwargs(pair, rate=bad_rate))
        assert outcome.outcome == OUTCOME_REJECTED, bad_rate
        assert expected in outcome.reasons, (bad_rate, outcome.reasons)
    assert FundingHistory.objects.filter(pair=pair).count() == before


def test_duplicate_fail_closed_preserves_original_rows_and_legacy_collision():
    pair = _make_pair("bybit")
    first = write_funding_rate(**_ok_kwargs(pair))
    assert first.accepted
    original = FundingHistory.objects.get(pk=first.funding_id)
    snapshot = (
        original.pk, original.timestamp, original.rate, original.interval_hours,
        original.source, original.source_exchange, original.status,
    )

    duplicate = write_funding_rate(**_ok_kwargs(
        pair, rate=Decimal("0.5"), interval_hours=1,
        collection_timestamp=datetime(2026, 1, 2, 12, 6, tzinfo=dt_timezone.utc),
    ))
    assert duplicate.outcome == OUTCOME_REJECTED
    assert duplicate.reason == REASON_DUPLICATE_FUNDING
    assert FundingHistory.objects.filter(pair=pair, timestamp=EVENT).count() == 1
    refreshed = FundingHistory.objects.get(pk=first.funding_id)
    assert (
        refreshed.pk, refreshed.timestamp, refreshed.rate, refreshed.interval_hours,
        refreshed.source, refreshed.source_exchange, refreshed.status,
    ) == snapshot

    # Force ORM-level unique IntegrityError mapping as backstop.
    race_event = datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc)
    with patch.object(funding_writer, "_find_duplicate_funding", return_value=False):
        race = write_funding_rate(**_ok_kwargs(pair, event_timestamp=race_event))
    assert race.outcome == OUTCOME_ACCEPTED
    with patch.object(funding_writer, "_find_duplicate_funding", return_value=False):
        race_duplicate = write_funding_rate(**_ok_kwargs(pair, event_timestamp=race_event))
    assert race_duplicate.outcome == OUTCOME_REJECTED
    assert race_duplicate.reason == REASON_DUPLICATE_FUNDING

    legacy_ts = datetime(2026, 1, 1, 0, 0, tzinfo=dt_timezone.utc)
    legacy = FundingHistory.objects.create(
        pair=pair, timestamp=legacy_ts, rate=Decimal("0.111"),
        interval_hours=8, source="bybit",
    )
    legacy_snapshot = (
        legacy.pk, legacy.timestamp, legacy.rate, legacy.interval_hours,
        legacy.source, legacy.event_timestamp, legacy.collection_timestamp,
        legacy.source_exchange, legacy.status, legacy.schema_ingestion_version,
        legacy.reason_code, legacy.detail,
    )
    collision = write_funding_rate(**_ok_kwargs(pair, event_timestamp=legacy_ts))
    assert collision.outcome == OUTCOME_REJECTED
    assert collision.reason == REASON_DUPLICATE_FUNDING
    legacy.refresh_from_db()
    assert (
        legacy.pk, legacy.timestamp, legacy.rate, legacy.interval_hours,
        legacy.source, legacy.event_timestamp, legacy.collection_timestamp,
        legacy.source_exchange, legacy.status, legacy.schema_ingestion_version,
        legacy.reason_code, legacy.detail,
    ) == legacy_snapshot


def test_observations_store_explicit_missing_error_with_null_rate():
    pair = _make_pair("bybit")
    before_other = _counts()
    before_count = FundingHistory.objects.filter(pair=pair).count()
    missing = record_funding_observation(**_observation_kwargs(pair))
    assert missing.outcome == OUTCOME_OBSERVATION
    assert missing.observation and not missing.accepted and not missing.rejected
    assert missing.status == "MISSING"
    assert missing.reason == "NO_DATA"
    missing_row = FundingHistory.objects.get(pk=missing.funding_id)
    assert missing_row.rate is None
    assert missing_row.status == "MISSING"
    assert missing_row.reason_code == "NO_DATA"
    assert missing_row.timestamp == EVENT
    assert missing_row.event_timestamp is None
    assert missing_row.collection_timestamp == COLLECTION
    assert missing_row.source_exchange is None
    assert missing_row.schema_ingestion_version is None
    assert missing_row.interval_hours == 12

    error_event = datetime(2026, 1, 3, 0, 0, tzinfo=dt_timezone.utc)
    error = record_funding_observation(**_observation_kwargs(
        pair,
        status="ERROR",
        reason_code="READ_ERROR",
        timestamp=error_event,
        event_timestamp=error_event,
        collection_timestamp=datetime(2026, 1, 3, 0, 5, tzinfo=dt_timezone.utc),
        evaluation_time=datetime(2026, 1, 3, 1, 0, tzinfo=dt_timezone.utc),
        source_exchange="bybit",
        schema_ingestion_version=APPROVED_FUNDING_SCHEMA_VERSION,
        detail="synthetic read error",
        interval_hours=8,
    ))
    assert error.outcome == OUTCOME_OBSERVATION
    error_row = FundingHistory.objects.get(pk=error.funding_id)
    assert error_row.rate is None
    assert error_row.status == "ERROR"
    assert error_row.reason_code == "READ_ERROR"
    assert error_row.event_timestamp == error_event
    assert error_row.source_exchange == "bybit"
    assert error_row.schema_ingestion_version == APPROVED_FUNDING_SCHEMA_VERSION
    assert error_row.detail == "synthetic read error"
    assert FundingHistory.objects.filter(pair=pair).count() == before_count + 2
    assert _counts() == before_other


def test_observation_rejects_invalid_status_code_timestamp_and_interval():
    pair = _make_pair("bybit")
    before = FundingHistory.objects.filter(pair=pair).count()
    wrong_tz = dt_timezone(timedelta(hours=3))

    cases = [
        ("ok_status", dict(status="OK"), REASON_INVALID_STATUS),
        ("bad_status", dict(status="BROKEN"), REASON_INVALID_STATUS),
        ("none_status", dict(status=None), REASON_INVALID_STATUS),
        ("empty_reason", dict(reason_code=""), REASON_INVALID_REASON_CODE),
        ("spaced_reason", dict(reason_code=" NO_DATA "), REASON_INVALID_REASON_CODE),
        ("long_reason", dict(reason_code="X" * 65), REASON_INVALID_REASON_CODE),
        ("none_reason", dict(reason_code=None), REASON_INVALID_REASON_CODE),
        ("bad_detail", dict(detail=1), REASON_INVALID_DETAIL),
        ("missing_eval", dict(evaluation_time=None), REASON_MISSING_EVALUATION_TIME),
        ("bad_eval", dict(evaluation_time=datetime(2026, 1, 2, 13, 0)), REASON_INVALID_EVALUATION_TIME),
        ("missing_timestamp", dict(timestamp=None), REASON_MISSING_EVENT_TIME),
        ("naive_timestamp", dict(timestamp=datetime(2026, 1, 2, 12, 0)), REASON_NAIVE_EVENT_TIME),
        ("non_utc_timestamp", dict(timestamp=datetime(2026, 1, 2, 15, 0, tzinfo=wrong_tz)), REASON_EVENT_TIME_NOT_UTC),
        ("missing_collection", dict(collection_timestamp=None), REASON_MISSING_COLLECTION_TIME),
        ("naive_collection", dict(collection_timestamp=datetime(2026, 1, 2, 12, 5)), REASON_NAIVE_COLLECTION_TIME),
        ("bad_interval", dict(interval_hours=25), REASON_INVALID_INTERVAL),
        ("missing_interval", dict(interval_hours=None), REASON_INVALID_INTERVAL),
        ("event_mirror_mismatch", dict(event_timestamp=datetime(2026, 1, 2, 13, 0, tzinfo=dt_timezone.utc)), REASON_TS_MIRROR_MISMATCH),
        ("event_future", dict(
            timestamp=datetime(2026, 1, 5, 0, 0, tzinfo=dt_timezone.utc),
            event_timestamp=datetime(2026, 1, 5, 0, 0, tzinfo=dt_timezone.utc),
            evaluation_time=datetime(2026, 1, 4, 0, 0, tzinfo=dt_timezone.utc),
        ), REASON_FUTURE_TIMESTAMP),
        ("event_off_grid", dict(
            timestamp=datetime(2026, 1, 2, 0, 30, tzinfo=dt_timezone.utc),
            event_timestamp=datetime(2026, 1, 2, 0, 30, tzinfo=dt_timezone.utc),
            interval_hours=1,
        ), REASON_OFF_GRID),
        ("source_mismatch", dict(source_exchange="binance"), REASON_INVALID_SOURCE_EXCHANGE),
        ("bad_version", dict(schema_ingestion_version="funding-contract-v2"), REASON_INVALID_SCHEMA_VERSION),
    ]
    for label, overrides, expected in cases:
        outcome = record_funding_observation(**_observation_kwargs(pair, **overrides))
        assert outcome.outcome == OUTCOME_REJECTED, (label, outcome)
        assert expected in outcome.reasons, (label, expected, outcome.reasons)
    assert FundingHistory.objects.filter(pair=pair).count() == before


def test_observation_duplicates_fail_closed_and_keep_original():
    pair = _make_pair("bybit")
    first = record_funding_observation(**_observation_kwargs(pair))
    assert first.outcome == OUTCOME_OBSERVATION
    original = FundingHistory.objects.get(pk=first.funding_id)
    snapshot = (original.pk, original.status, original.reason_code, original.rate)

    duplicate = record_funding_observation(**_observation_kwargs(
        pair, status="ERROR", reason_code="READ_ERROR",
    ))
    assert duplicate.outcome == OUTCOME_REJECTED
    assert duplicate.reason == REASON_DUPLICATE_FUNDING
    assert FundingHistory.objects.filter(pair=pair, timestamp=EVENT).count() == 1
    refreshed = FundingHistory.objects.get(pk=first.funding_id)
    assert (refreshed.pk, refreshed.status, refreshed.reason_code, refreshed.rate) == snapshot

    legacy_ts = datetime(2026, 1, 6, 0, 0, tzinfo=dt_timezone.utc)
    legacy = FundingHistory.objects.create(
        pair=pair, timestamp=legacy_ts, rate=Decimal("0.2"),
        interval_hours=8, source="bybit",
    )
    legacy_snapshot = (
        legacy.pk, legacy.rate, legacy.status, legacy.event_timestamp,
        legacy.collection_timestamp, legacy.source_exchange,
    )
    collision = record_funding_observation(**_observation_kwargs(
        pair, timestamp=legacy_ts,
    ))
    assert collision.outcome == OUTCOME_REJECTED
    assert collision.reason == REASON_DUPLICATE_FUNDING
    legacy.refresh_from_db()
    assert (
        legacy.pk, legacy.rate, legacy.status, legacy.event_timestamp,
        legacy.collection_timestamp, legacy.source_exchange,
    ) == legacy_snapshot


def test_writer_leaves_legacy_rows_and_other_models_unchanged():
    pair = _make_pair("bybit")
    legacy_a = FundingHistory.objects.create(
        pair=pair, timestamp=datetime(2026, 1, 1, 0, 0, tzinfo=dt_timezone.utc),
        rate=Decimal("0.0003"), interval_hours=8, source="bybit",
    )
    legacy_b = FundingHistory.objects.create(
        pair=pair, timestamp=datetime(2026, 1, 1, 8, 0, tzinfo=dt_timezone.utc),
        rate=Decimal("0"), interval_hours=12, source="bybit",
    )
    legacy_ids = [legacy_a.pk, legacy_b.pk]
    snapshot = list(
        FundingHistory.objects.filter(pk__in=legacy_ids)
        .order_by("id")
        .values_list(
            "id", "pair_id", "timestamp", "rate", "interval_hours", "source",
            "event_timestamp", "collection_timestamp", "source_exchange",
            "status", "schema_ingestion_version", "reason_code", "detail",
        )
    )
    other_before = _counts()
    ok = write_funding_rate(**_ok_kwargs(pair))
    obs = record_funding_observation(**_observation_kwargs(
        pair,
        timestamp=datetime(2026, 1, 4, 0, 0, tzinfo=dt_timezone.utc),
        collection_timestamp=datetime(2026, 1, 4, 0, 5, tzinfo=dt_timezone.utc),
        evaluation_time=datetime(2026, 1, 4, 1, 0, tzinfo=dt_timezone.utc),
    ))
    assert ok.accepted and obs.observation
    after_snapshot = list(
        FundingHistory.objects.filter(pk__in=legacy_ids)
        .order_by("id")
        .values_list(
            "id", "pair_id", "timestamp", "rate", "interval_hours", "source",
            "event_timestamp", "collection_timestamp", "source_exchange",
            "status", "schema_ingestion_version", "reason_code", "detail",
        )
    )
    assert after_snapshot == snapshot
    assert all(row[6:] == (None, None, None, None, None, None, None) for row in after_snapshot)
    assert _counts() == other_before
    assert FundingHistory.objects.filter(pair=pair).count() == 4


def test_outcome_is_frozen_and_writer_has_no_forbidden_network_or_upsert_use():
    outcome = FundingWriteOutcome(outcome=OUTCOME_ACCEPTED)
    with pytest.raises(FrozenInstanceError):
        outcome.outcome = OUTCOME_REJECTED  # type: ignore[misc]

    source = Path(funding_writer.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported_modules = set()
    forbidden_attributes = {
        "bulk_create", "bulk_update", "update_or_create", "update", "delete",
        "raw", "extra",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module)
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr in forbidden_attributes:
                raise AssertionError(f"forbidden ORM call in writer: {node.func.attr}")
            for keyword in node.keywords:
                if keyword.arg == "ignore_conflicts":
                    raise AssertionError("ignore_conflicts is forbidden in writer")
    forbidden_roots = {
        "ccxt", "requests", "urllib", "socket", "apscheduler", "scheduler_safety",
    }
    roots = {module.split(".")[0] for module in imported_modules}
    assert not (roots & forbidden_roots)
    assert not any(module.endswith((".services", ".tasks")) for module in imported_modules)
    for token in (
        "update_or_create", "bulk_create", "bulk_update", "ignore_conflicts",
        ".delete(", ".update(", ".raw(",
    ):
        assert token not in source
