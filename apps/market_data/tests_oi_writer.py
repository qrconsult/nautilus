"""Disposable tests for the F5-2 manual research OI-history writer contract.

Uses synthetic disposable SQLite only; dotenv.load_dotenv is patched to no-op
before Django setup and configured DATABASE_PATH is asserted under the approved
proof root. No production/restored/forensic DB, .env, network, scheduler,
collector, DerivativesMetric/Candle/FundingHistory fallback, runtime or
PAPER/LIVE access.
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
    os.environ.get("F5_2_OI_TEST_RUN_ID")
    or f"20261229-f5-2-oi-tests-{os.getpid()}"
)
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "oi_tests.sqlite3"
RUN_DIR.mkdir(parents=True, exist_ok=True)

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
from apps.market_data import oi_writer  # noqa: E402
from apps.market_data.models import (  # noqa: E402
    Candle,
    DerivativesMetric,
    FundingHistory,
    OpenInterestHistory,
)
from apps.market_data.oi_contract import (  # noqa: E402
    APPROVED_OI_SCHEMA_VERSION,
    REASON_EVENT_TIME_NOT_UTC,
    REASON_FUTURE_COLLECTION_TIMESTAMP,
    REASON_FUTURE_EVENT_TIMESTAMP,
    REASON_INVALID_EVALUATION_TIME,
    REASON_INVALID_SCHEMA_VERSION,
    REASON_INVALID_SOURCE_EXCHANGE,
    REASON_INVALID_VALUE,
    REASON_MISSING_COLLECTION_TIME,
    REASON_MISSING_EVALUATION_TIME,
    REASON_MISSING_EVENT_TIME,
    REASON_MISSING_OPEN_INTEREST,
    REASON_MISSING_SCHEMA_VERSION,
    REASON_MISSING_SOURCE_EXCHANGE,
    REASON_NAIVE_COLLECTION_TIME,
    REASON_NAIVE_EVENT_TIME,
)
from apps.market_data.oi_writer import (  # noqa: E402
    OBSERVATION_REASON_STATUS_MAP,
    OUTCOME_ACCEPTED,
    OUTCOME_OBSERVATION,
    OUTCOME_REJECTED,
    REASON_DUPLICATE_OI,
    REASON_INVALID_DETAIL,
    REASON_INVALID_PAIR,
    REASON_INVALID_REASON_CODE,
    OIWriteOutcome,
    record_oi_observation,
    write_oi_history,
)

EVENT = datetime(2026, 1, 2, 12, 0, 0, tzinfo=dt_timezone.utc)
COLLECTION = datetime(2026, 1, 2, 12, 5, 0, tzinfo=dt_timezone.utc)
EVAL = datetime(2026, 1, 2, 13, 0, 0, tzinfo=dt_timezone.utc)


@pytest.fixture(scope="session", autouse=True)
def _migrate_disposable_db():
    call_command(
        "migrate", "market_data", "0012_openinteresthistory_contract_package_a",
        verbosity=0, interactive=False,
    )
    yield


_counter = 0


def _make_pair(exchange_id: str = "bybit"):
    global _counter
    _counter += 1
    account = ExchangeAccount.objects.create(
        name=f"F5-2 OI Writer Synthetic {_counter}",
        exchange_id=exchange_id,
        is_testnet=True,
        research_only=True,
        is_active=True,
    )
    return TradingPair.objects.create(
        exchange=account,
        symbol=f"F52OI{_counter}/USDT:USDT",
        base_asset=f"F52OI{_counter}",
        quote_asset="USDT",
    )


_MISSING = object()


def _ok_kwargs(pair, **overrides):
    source_exchange = overrides.pop("source_exchange", _MISSING)
    if source_exchange is _MISSING:
        source_exchange = getattr(
            getattr(pair, "exchange", None), "exchange_id", "bybit",
        )
    schema_version = overrides.pop(
        "schema_ingestion_version", APPROVED_OI_SCHEMA_VERSION,
    )
    detail = overrides.pop("detail", None)
    values = dict(
        pair=pair,
        event_timestamp=EVENT,
        collection_timestamp=COLLECTION,
        evaluation_time=EVAL,
        open_interest=Decimal("100.5"),
        open_interest_usd=Decimal("10000"),
        mark_price=Decimal("100"),
        source_exchange=source_exchange,
        schema_ingestion_version=schema_version,
        detail=detail,
    )
    values.update(overrides)
    return values


def _obs_kwargs(pair, **overrides):
    values = dict(
        pair=pair,
        reason_code=overrides.pop("reason_code", "NO_DATA"),
        collection_timestamp=overrides.pop("collection_timestamp", COLLECTION),
        evaluation_time=overrides.pop("evaluation_time", EVAL),
        event_timestamp=overrides.pop("event_timestamp", None),
        source_exchange=overrides.pop("source_exchange", None),
        schema_ingestion_version=overrides.pop(
            "schema_ingestion_version", None,
        ),
        detail=overrides.pop("detail", None),
    )
    values.update(overrides)
    return values


def _counts():
    return {
        "FundingHistory": FundingHistory.objects.count(),
        "DerivativesMetric": DerivativesMetric.objects.count(),
        "Candle": Candle.objects.count(),
        "OpenInterestHistory": OpenInterestHistory.objects.count(),
    }


def test_write_oi_history_ok_and_explicit_zero_allowed_read_only_other_models():
    pair = _make_pair()
    before_other = {
        "FundingHistory": FundingHistory.objects.count(),
        "DerivativesMetric": DerivativesMetric.objects.count(),
        "Candle": Candle.objects.count(),
    }
    outcome = write_oi_history(**_ok_kwargs(pair))
    assert outcome.outcome == OUTCOME_ACCEPTED
    assert outcome.accepted and not outcome.rejected and not outcome.observation
    assert outcome.manual_research_only is True
    assert outcome.continuous_oi_claimed is False
    assert outcome.oi_id is not None
    assert outcome.status == "OK"
    row = OpenInterestHistory.objects.get(pk=outcome.oi_id)
    assert row.pair_id == pair.id
    assert row.timestamp == EVENT
    assert row.event_timestamp == EVENT
    assert row.collection_timestamp == COLLECTION
    assert row.open_interest == Decimal("100.5")
    assert row.open_interest_usd == Decimal("10000")
    assert row.mark_price == Decimal("100")
    assert row.source == "bybit"
    assert row.source_exchange == "bybit"
    assert row.status == "OK"
    assert row.schema_ingestion_version == APPROVED_OI_SCHEMA_VERSION
    assert row.reason_code is None
    assert row.detail is None

    zero_event = datetime(2026, 1, 2, 10, 0, tzinfo=dt_timezone.utc)
    zero_collection = datetime(2026, 1, 2, 10, 5, tzinfo=dt_timezone.utc)
    zero = write_oi_history(**_ok_kwargs(
        pair,
        event_timestamp=zero_event,
        collection_timestamp=zero_collection,
        open_interest=Decimal("0"),
        open_interest_usd=Decimal("0"),
        mark_price=Decimal("0"),
    ))
    assert zero.outcome == OUTCOME_ACCEPTED
    zero_row = OpenInterestHistory.objects.get(pk=zero.oi_id)
    assert zero_row.open_interest == Decimal("0")
    assert zero_row.open_interest is not None
    assert zero_row.open_interest_usd == Decimal("0")
    assert zero_row.mark_price == Decimal("0")

    null_optional_event = datetime(2026, 1, 2, 11, 0, tzinfo=dt_timezone.utc)
    null_optional = write_oi_history(**_ok_kwargs(
        pair,
        event_timestamp=null_optional_event,
        collection_timestamp=EVENT + timedelta(minutes=10),
        open_interest=Decimal("0"),
        open_interest_usd=None,
        mark_price=None,
    ))
    assert null_optional.outcome == OUTCOME_ACCEPTED
    assert OpenInterestHistory.objects.get(
        pk=null_optional.oi_id,
    ).open_interest_usd is None
    assert FundingHistory.objects.count() == before_other["FundingHistory"]
    assert DerivativesMetric.objects.count() == before_other["DerivativesMetric"]
    assert Candle.objects.count() == before_other["Candle"]


def test_record_oi_observation_mapping_null_values_and_optional_fields():
    pair = _make_pair()
    before_other = {
        "FundingHistory": FundingHistory.objects.count(),
        "DerivativesMetric": DerivativesMetric.objects.count(),
        "Candle": Candle.objects.count(),
    }
    expected_statuses = {
        "NO_DATA": "MISSING",
        "SOURCE_UNAVAILABLE": "ERROR",
        "READ_TIMEOUT": "ERROR",
        "READ_PARSE_ERROR": "ERROR",
        "READ_VALIDATION_ERROR": "ERROR",
        "READ_ERROR": "ERROR",
    }
    assert OBSERVATION_REASON_STATUS_MAP == expected_statuses
    base = datetime(2026, 1, 3, 0, 0, tzinfo=dt_timezone.utc)
    for idx, (reason_code, expected_status) in enumerate(expected_statuses.items()):
        slot = base + timedelta(hours=idx)
        outcome = record_oi_observation(**_obs_kwargs(
            pair,
            reason_code=reason_code,
            collection_timestamp=slot,
            evaluation_time=slot + timedelta(hours=1),
            detail=f"synthetic {reason_code}",
        ))
        assert outcome.outcome == OUTCOME_OBSERVATION
        assert outcome.observation
        assert not outcome.accepted and not outcome.rejected
        assert outcome.manual_research_only is True
        assert outcome.continuous_oi_claimed is False
        assert outcome.status == expected_status
        assert outcome.reason == reason_code
        row = OpenInterestHistory.objects.get(pk=outcome.oi_id)
        assert row.open_interest is None
        assert row.open_interest_usd is None
        assert row.mark_price is None
        assert row.status == expected_status
        assert row.reason_code == reason_code
        assert row.timestamp == slot
        assert row.event_timestamp is None
        assert row.collection_timestamp == slot
        assert row.source_exchange is None
        assert row.schema_ingestion_version is None
        assert row.detail == f"synthetic {reason_code}"

    event = datetime(2026, 1, 3, 12, 0, tzinfo=dt_timezone.utc)
    collection = datetime(2026, 1, 3, 12, 5, tzinfo=dt_timezone.utc)
    with_event = record_oi_observation(**_obs_kwargs(
        pair,
        reason_code="NO_DATA",
        event_timestamp=event,
        collection_timestamp=collection,
        evaluation_time=collection + timedelta(minutes=1),
        source_exchange="bybit",
        schema_ingestion_version=APPROVED_OI_SCHEMA_VERSION,
        detail="explicit slot",
    ))
    assert with_event.outcome == OUTCOME_OBSERVATION
    row = OpenInterestHistory.objects.get(pk=with_event.oi_id)
    assert row.timestamp == event
    assert row.event_timestamp == event
    assert row.collection_timestamp == collection
    assert row.source_exchange == "bybit"
    assert row.schema_ingestion_version == APPROVED_OI_SCHEMA_VERSION
    assert row.open_interest is None
    assert row.open_interest_usd is None
    assert row.mark_price is None
    assert FundingHistory.objects.count() == before_other["FundingHistory"]
    assert DerivativesMetric.objects.count() == before_other["DerivativesMetric"]
    assert Candle.objects.count() == before_other["Candle"]


def test_duplicate_reject_same_source_cross_source_and_legacy_untouched():
    pair = _make_pair()
    first = write_oi_history(**_ok_kwargs(pair))
    assert first.accepted
    original = OpenInterestHistory.objects.get(pk=first.oi_id)
    snapshot = (
        original.pk, original.timestamp, original.open_interest,
        original.open_interest_usd, original.mark_price, original.source,
        original.source_exchange, original.status,
        original.schema_ingestion_version,
    )
    duplicate = write_oi_history(**_ok_kwargs(
        pair, open_interest=Decimal("999"),
    ))
    assert duplicate.outcome == OUTCOME_REJECTED
    assert duplicate.reason == REASON_DUPLICATE_OI
    assert OpenInterestHistory.objects.filter(pair=pair, timestamp=EVENT).count() == 1
    original.refresh_from_db()
    assert (
        original.pk, original.timestamp, original.open_interest,
        original.open_interest_usd, original.mark_price, original.source,
        original.source_exchange, original.status,
        original.schema_ingestion_version,
    ) == snapshot

    # Legacy/cross-source row collision is rejected and left untouched.
    legacy_event = datetime(2026, 1, 1, 0, 0, tzinfo=dt_timezone.utc)
    legacy = OpenInterestHistory.objects.create(
        pair=pair,
        timestamp=legacy_event,
        open_interest=Decimal("0"),
        open_interest_usd=Decimal("10000"),
        mark_price=Decimal("50"),
        source="binance_vision",
    )
    legacy_snapshot = (
        legacy.pk, legacy.timestamp, legacy.open_interest,
        legacy.open_interest_usd, legacy.mark_price, legacy.source,
        legacy.event_timestamp, legacy.collection_timestamp,
        legacy.source_exchange, legacy.status, legacy.schema_ingestion_version,
    )
    collision = write_oi_history(**_ok_kwargs(
        pair,
        event_timestamp=legacy_event,
        collection_timestamp=legacy_event + timedelta(minutes=5),
        open_interest=Decimal("123"),
        open_interest_usd=Decimal("20000"),
        mark_price=Decimal("60"),
    ))
    assert collision.outcome == OUTCOME_REJECTED
    assert collision.reason == REASON_DUPLICATE_OI
    legacy.refresh_from_db()
    assert (
        legacy.pk, legacy.timestamp, legacy.open_interest,
        legacy.open_interest_usd, legacy.mark_price, legacy.source,
        legacy.event_timestamp, legacy.collection_timestamp,
        legacy.source_exchange, legacy.status, legacy.schema_ingestion_version,
    ) == legacy_snapshot

    # ORM unique IntegrityError backstop maps to duplicate rejection.
    race_event = datetime(2026, 1, 1, 4, 0, tzinfo=dt_timezone.utc)
    race = write_oi_history(**_ok_kwargs(
        pair,
        event_timestamp=race_event,
        collection_timestamp=race_event + timedelta(minutes=5),
    ))
    assert race.accepted
    with patch.object(oi_writer, "_find_duplicate_oi", return_value=False):
        race_duplicate = write_oi_history(**_ok_kwargs(
            pair,
            event_timestamp=race_event,
            collection_timestamp=race_event + timedelta(minutes=5),
        ))
    assert race_duplicate.outcome == OUTCOME_REJECTED
    assert race_duplicate.reason == REASON_DUPLICATE_OI

    obs_slot = datetime(2026, 1, 1, 8, 0, tzinfo=dt_timezone.utc)
    obs_first = record_oi_observation(**_obs_kwargs(
        pair, reason_code="NO_DATA",
        collection_timestamp=obs_slot,
        evaluation_time=obs_slot + timedelta(hours=1),
    ))
    assert obs_first.observation
    obs_duplicate = record_oi_observation(**_obs_kwargs(
        pair, reason_code="READ_ERROR",
        collection_timestamp=obs_slot,
        evaluation_time=obs_slot + timedelta(hours=1),
    ))
    assert obs_duplicate.outcome == OUTCOME_REJECTED
    assert obs_duplicate.reason == REASON_DUPLICATE_OI
    obs_legacy_slot = datetime(2026, 1, 1, 10, 0, tzinfo=dt_timezone.utc)
    obs_legacy = OpenInterestHistory.objects.create(
        pair=pair, timestamp=obs_legacy_slot, open_interest=Decimal("0"),
        source="binance_vision",
    )
    obs_legacy_snapshot = (
        obs_legacy.pk, obs_legacy.open_interest, obs_legacy.status,
        obs_legacy.source, obs_legacy.event_timestamp,
    )
    obs_collision = record_oi_observation(**_obs_kwargs(
        pair, reason_code="NO_DATA",
        collection_timestamp=obs_legacy_slot,
        evaluation_time=obs_legacy_slot + timedelta(hours=1),
    ))
    assert obs_collision.outcome == OUTCOME_REJECTED
    assert obs_collision.reason == REASON_DUPLICATE_OI
    obs_legacy.refresh_from_db()
    assert (
        obs_legacy.pk, obs_legacy.open_interest, obs_legacy.status,
        obs_legacy.source, obs_legacy.event_timestamp,
    ) == obs_legacy_snapshot


def test_validation_invalid_pair_source_version_values_and_timestamps():
    pair = _make_pair()
    ExchangeAccount.objects.create(
        name="F5-2 Other Catalog", exchange_id="okx",
        is_testnet=True, research_only=True, is_active=True,
    )
    unsaved_pair = TradingPair(
        exchange=pair.exchange, symbol="F52UNSAVED/USDT:USDT",
        base_asset="F52UNSAVED", quote_asset="USDT",
    )
    invalid_pair = write_oi_history(**_ok_kwargs(unsaved_pair))
    assert invalid_pair.outcome == OUTCOME_REJECTED
    assert invalid_pair.reason == REASON_INVALID_PAIR
    wrong_type = write_oi_history(**_ok_kwargs(
        object(), source_exchange="bybit",
    ))
    assert wrong_type.outcome == OUTCOME_REJECTED
    assert wrong_type.reason == REASON_INVALID_PAIR

    before_count = OpenInterestHistory.objects.filter(pair=pair).count()
    wrong_tz = dt_timezone(timedelta(hours=3))
    future_event = EVAL + timedelta(hours=2)
    cases = [
        ("source_none", dict(source_exchange=None), REASON_MISSING_SOURCE_EXCHANGE),
        ("source_empty", dict(source_exchange=""), REASON_INVALID_SOURCE_EXCHANGE),
        ("source_padded", dict(source_exchange=" bybit "), REASON_INVALID_SOURCE_EXCHANGE),
        ("source_long", dict(source_exchange="x" * 33), REASON_INVALID_SOURCE_EXCHANGE),
        ("source_catalog_match", dict(source_exchange="okx"), REASON_INVALID_SOURCE_EXCHANGE),
        ("source_not_in_catalog", dict(source_exchange="kraken"), REASON_INVALID_SOURCE_EXCHANGE),
        ("source_mismatch", dict(source_exchange="binance"), REASON_INVALID_SOURCE_EXCHANGE),
        ("version_none", dict(schema_ingestion_version=None), REASON_MISSING_SCHEMA_VERSION),
        ("version_wrong", dict(schema_ingestion_version="funding-contract-v1"), REASON_INVALID_SCHEMA_VERSION),
        ("oi_none", dict(open_interest=None), REASON_MISSING_OPEN_INTEREST),
        ("oi_bool", dict(open_interest=True), REASON_INVALID_VALUE),
        ("oi_string", dict(open_interest="100"), REASON_INVALID_VALUE),
        ("oi_nan", dict(open_interest=Decimal("NaN")), REASON_INVALID_VALUE),
        ("oi_inf", dict(open_interest=Decimal("Infinity")), REASON_INVALID_VALUE),
        ("oi_negative", dict(open_interest=Decimal("-1")), REASON_INVALID_VALUE),
        ("usd_invalid", dict(open_interest_usd="100"), REASON_INVALID_VALUE),
        ("usd_negative", dict(open_interest_usd=Decimal("-1")), REASON_INVALID_VALUE),
        ("mark_nan", dict(mark_price=Decimal("NaN")), REASON_INVALID_VALUE),
        ("mark_negative", dict(mark_price=Decimal("-1")), REASON_INVALID_VALUE),
        ("detail_type", dict(detail=123), REASON_INVALID_DETAIL),
        ("eval_none", dict(evaluation_time=None), REASON_MISSING_EVALUATION_TIME),
        ("eval_naive", dict(evaluation_time=datetime(2026, 1, 2, 13, 0)), REASON_INVALID_EVALUATION_TIME),
        ("eval_non_utc", dict(evaluation_time=datetime(2026, 1, 2, 16, 0, tzinfo=wrong_tz)), REASON_INVALID_EVALUATION_TIME),
        ("event_none", dict(event_timestamp=None), REASON_MISSING_EVENT_TIME),
        ("event_naive", dict(event_timestamp=datetime(2026, 1, 2, 12, 0)), REASON_NAIVE_EVENT_TIME),
        ("event_non_utc", dict(event_timestamp=datetime(2026, 1, 2, 15, 0, tzinfo=wrong_tz)), REASON_EVENT_TIME_NOT_UTC),
        ("collection_none", dict(collection_timestamp=None), REASON_MISSING_COLLECTION_TIME),
        ("collection_naive", dict(collection_timestamp=datetime(2026, 1, 2, 12, 5)), REASON_NAIVE_COLLECTION_TIME),
        ("collection_non_utc", dict(collection_timestamp=datetime(2026, 1, 2, 15, 5, tzinfo=wrong_tz)), "COLLECTION_TIME_NOT_UTC"),
        ("future_event", dict(event_timestamp=future_event, collection_timestamp=EVAL), REASON_FUTURE_EVENT_TIMESTAMP),
        ("future_collection", dict(event_timestamp=EVENT, collection_timestamp=EVAL + timedelta(seconds=1)), REASON_FUTURE_COLLECTION_TIMESTAMP),
    ]
    for label, overrides, expected in cases:
        outcome = write_oi_history(**_ok_kwargs(pair, **overrides))
        assert outcome.outcome == OUTCOME_REJECTED, label
        assert expected in outcome.reasons, (label, expected, outcome.reasons)
    assert OpenInterestHistory.objects.filter(pair=pair).count() == before_count

    obs_cases = [
        ("reason_none", dict(reason_code=None), REASON_INVALID_REASON_CODE),
        ("reason_bad", dict(reason_code="BROKEN"), REASON_INVALID_REASON_CODE),
        ("detail_bad", dict(detail=123), REASON_INVALID_DETAIL),
        ("eval_none", dict(evaluation_time=None), REASON_MISSING_EVALUATION_TIME),
        ("eval_naive", dict(evaluation_time=datetime(2026, 1, 2, 13, 0)), REASON_INVALID_EVALUATION_TIME),
        ("collection_none", dict(collection_timestamp=None), REASON_MISSING_COLLECTION_TIME),
        ("collection_naive", dict(collection_timestamp=datetime(2026, 1, 2, 12, 5)), REASON_NAIVE_COLLECTION_TIME),
        ("collection_future", dict(collection_timestamp=EVAL + timedelta(seconds=1)), REASON_FUTURE_COLLECTION_TIMESTAMP),
        ("event_naive", dict(event_timestamp=datetime(2026, 1, 2, 12, 0)), REASON_NAIVE_EVENT_TIME),
        ("event_future", dict(event_timestamp=EVAL + timedelta(hours=1), collection_timestamp=EVAL), REASON_FUTURE_EVENT_TIMESTAMP),
        ("source_mismatch", dict(source_exchange="okx"), REASON_INVALID_SOURCE_EXCHANGE),
        ("version_wrong", dict(schema_ingestion_version="wrong"), REASON_INVALID_SCHEMA_VERSION),
    ]
    for label, overrides, expected in obs_cases:
        kwargs = _obs_kwargs(pair)
        kwargs.update(overrides)
        outcome = record_oi_observation(**kwargs)
        assert outcome.outcome == OUTCOME_REJECTED, label
        assert expected in outcome.reasons, (label, expected, outcome.reasons)
    assert OpenInterestHistory.objects.filter(pair=pair).count() == before_count


def test_outcome_frozen_and_writer_source_has_no_forbidden_imports_or_orm_writes():
    outcome = OIWriteOutcome(outcome=OUTCOME_ACCEPTED)
    assert outcome.manual_research_only is True
    assert outcome.continuous_oi_claimed is False
    with pytest.raises(FrozenInstanceError):
        outcome.outcome = OUTCOME_REJECTED  # type: ignore[misc]
    with pytest.raises(TypeError):
        OIWriteOutcome(
            outcome=OUTCOME_ACCEPTED, manual_research_only=False,
        )  # type: ignore[call-arg]

    source = Path(oi_writer.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported_roots = set()
    imported_modules = set()
    imported_names = set()
    forbidden_attributes = {
        "bulk_create", "bulk_update", "update_or_create", "update", "delete",
        "raw", "extra",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
                imported_modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])
            imported_modules.add(node.module)
            for alias in node.names:
                imported_names.add(alias.name)
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr in forbidden_attributes:
                raise AssertionError(f"forbidden ORM call in OI writer: {node.func.attr}")
            for keyword in node.keywords:
                if keyword.arg == "ignore_conflicts":
                    raise AssertionError("ignore_conflicts is forbidden in OI writer")
    forbidden_roots = {
        "ccxt", "requests", "urllib", "socket", "apscheduler", "scheduler_safety",
    }
    assert not (imported_roots & forbidden_roots)
    assert not any(
        module.endswith((".services", ".tasks", ".historical_importer"))
        for module in imported_modules
    )
    for forbidden in ("DerivativesMetric", "Candle", "FundingHistory"):
        assert forbidden not in imported_names
    assert "timezone.now" not in source
    assert "datetime.now" not in source
    assert "bulk_create" not in source
    assert "ignore_conflicts" not in source
    assert "update_or_create" not in source
    assert ".delete(" not in source
