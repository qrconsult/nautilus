"""Disposable tests for the P3-06A core Candle writer contract.

Uses synthetic disposable SQLite only; dotenv.load_dotenv is patched to no-op
before Django setup and configured DATABASE_PATH is asserted under the
approved proof root. No production/restored/forensic DB, .env, network,
scheduler or collector access.
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
from pathlib import Path
import sys
import uuid

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

PROOF_ROOT = Path("C:/Users/user/AppData/Local/Temp/nautilus-p3-05a-proof")
RUN_ID = os.environ.get("P3_06A_TEST_RUN_ID") or f"20261228-p3-06a-tests-{uuid.uuid4().hex[:8]}"
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "writer_tests.sqlite3"
RUN_DIR.mkdir(parents=True, exist_ok=False)

# Patch dotenv before Django settings import to guarantee no .env access.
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
from apps.market_data import candle_writer  # noqa: E402
from apps.market_data.candle_writer import (  # noqa: E402
    OUTCOME_ACCEPTED,
    OUTCOME_OBSERVATION,
    OUTCOME_REJECTED,
    REASON_CANDLE_NOT_CLOSED_A1,
    REASON_CODE_STATUS_MAP,
    REASON_DUPLICATE_CANDLE,
    REASON_INVALID_PAIR,
    REASON_MISSING_EVALUATION_TIME,
    REASON_INVALID_REASON_CODE,
    REASON_INVALID_SCHEMA_INGESTION_VERSION,
    REASON_INVALID_SOURCE_EXCHANGE,
    record_candle_observation,
    write_candle,
)
from apps.market_data.models import Candle, CandleObservation  # noqa: E402

EVENT = datetime(2026, 1, 2, 10, 0, 0, tzinfo=timezone.utc)
COLLECTION = datetime(2026, 1, 2, 10, 5, 0, tzinfo=timezone.utc)
ACCEPT_COLLECTION = datetime(2026, 1, 2, 11, 5, 0, tzinfo=timezone.utc)
DEFAULT_EVAL_TIME = datetime(2026, 1, 2, 12, 5, 0, tzinfo=timezone.utc)


@pytest.fixture(scope="session", autouse=True)
def _migrate_disposable_db():
    call_command(
        "migrate", "market_data", "0010_candle_contract_package_a",
        verbosity=0, interactive=False,
    )
    yield


_counter = 0


def _make_pair(exchange_id: str = "bybit"):
    global _counter
    _counter += 1
    account = ExchangeAccount.objects.create(
        name=f"P3-06A Synthetic {_counter}",
        exchange_id=exchange_id,
        is_testnet=True,
        research_only=True,
        is_active=True,
    )
    return TradingPair.objects.create(
        exchange=account,
        symbol=f"P306A{_counter}/USDT:USDT",
        base_asset=f"P306A{_counter}",
        quote_asset="USDT",
    )


def _ensure_exchange(exchange_id: str):
    if not ExchangeAccount.objects.filter(exchange_id=exchange_id).exists():
        ExchangeAccount.objects.create(
            name=f"P3-06A Catalog {exchange_id}",
            exchange_id=exchange_id,
            is_testnet=True,
            research_only=True,
            is_active=True,
        )


def _kwargs(pair, *, event=EVENT, collection=ACCEPT_COLLECTION,
            evaluation_time=DEFAULT_EVAL_TIME, timeframe="1h",
            values=None, source="bybit", version="candle-contract-v1"):
    if values is None:
        values = dict(
            open=Decimal("100"), high=Decimal("110"), low=Decimal("90"),
            close=Decimal("105"), volume=Decimal("1000"),
        )
    return dict(
        pair=pair,
        timeframe=timeframe,
        event_timestamp=event,
        collection_timestamp=collection,
        evaluation_time=evaluation_time,
        source_exchange=source,
        schema_ingestion_version=version,
        **values,
    )


def test_valid_trusted_candle_accepted_with_option_a_mirror():
    pair = _make_pair()
    outcome = write_candle(**_kwargs(pair))
    assert outcome.outcome == OUTCOME_ACCEPTED
    assert outcome.accepted is True and outcome.rejected is False
    assert outcome.candle_id is not None
    candle = Candle.objects.get(pk=outcome.candle_id)
    assert candle.pair_id == pair.id
    assert candle.timeframe == "1h"
    assert candle.status == "OK"
    assert candle.timestamp == EVENT
    assert candle.event_timestamp == EVENT
    assert candle.collection_timestamp == ACCEPT_COLLECTION
    assert candle.source_exchange == "bybit"
    assert candle.schema_ingestion_version == "candle-contract-v1"
    assert candle.open == Decimal("100")
    assert candle.high == Decimal("110")
    assert candle.low == Decimal("90")
    assert candle.close == Decimal("105")
    assert candle.volume == Decimal("1000")
    assert CandleObservation.objects.filter(pair=pair).count() == 0


def test_real_zero_with_explicit_ok_is_accepted():
    pair = _make_pair()
    zeros = dict(
        open=Decimal("0"), high=Decimal("0"), low=Decimal("0"),
        close=Decimal("0"), volume=Decimal("0"),
    )
    outcome = write_candle(**_kwargs(pair, values=zeros))
    assert outcome.outcome == OUTCOME_ACCEPTED
    candle = Candle.objects.get(pk=outcome.candle_id)
    assert candle.status == "OK"
    assert candle.open == Decimal("0")
    assert candle.volume == Decimal("0")


def test_missing_and_error_observations_never_write_candle_or_zero():
    pair = _make_pair()
    missing = record_candle_observation(
        pair=pair,
        timeframe="1h",
        reason_code="NO_DATA",
        collection_timestamp=COLLECTION,
        event_timestamp=None,
        source_exchange=None,
        schema_ingestion_version=None,
        detail="synthetic no data",
    )
    assert missing.outcome == OUTCOME_OBSERVATION
    assert missing.observation is True
    assert missing.observation_status == "MISSING"
    assert missing.reason == "NO_DATA"
    assert missing.observation_id is not None
    obs = CandleObservation.objects.get(pk=missing.observation_id)
    assert obs.status == "MISSING"
    assert obs.reason_code == "NO_DATA"
    assert obs.collection_timestamp == COLLECTION
    assert obs.event_timestamp is None
    assert obs.source_exchange is None
    assert obs.schema_ingestion_version is None
    assert obs.detail == "synthetic no data"
    assert not hasattr(obs, "open") and not hasattr(obs, "volume")

    for reason_code in (
        "SOURCE_UNAVAILABLE", "READ_TIMEOUT", "READ_PARSE_ERROR",
        "READ_VALIDATION_ERROR", "READ_ERROR",
    ):
        outcome = record_candle_observation(
            pair=pair,
            timeframe="1h",
            reason_code=reason_code,
            collection_timestamp=COLLECTION,
            event_timestamp=EVENT,
            source_exchange="bybit",
            schema_ingestion_version="candle-contract-v1",
        )
        assert outcome.outcome == OUTCOME_OBSERVATION
        assert outcome.observation_status == "ERROR"
        assert outcome.reason == reason_code
        obs = CandleObservation.objects.get(pk=outcome.observation_id)
        assert obs.status == "ERROR"
        assert obs.reason_code == reason_code
        assert obs.event_timestamp == EVENT
        assert obs.source_exchange == "bybit"
        assert obs.schema_ingestion_version == "candle-contract-v1"

    assert Candle.objects.filter(pair=pair).count() == 0
    assert CandleObservation.objects.filter(pair=pair).count() == 6
    assert set(REASON_CODE_STATUS_MAP.values()) == {"MISSING", "ERROR"}


def test_observation_rejects_invalid_reason_code_timestamps_and_provenance():
    pair = _make_pair()
    before_candles = Candle.objects.filter(pair=pair).count()
    before_obs = CandleObservation.objects.filter(pair=pair).count()

    invalid_reason = record_candle_observation(
        pair=pair, timeframe="1h", reason_code="UNKNOWN_REASON",
        collection_timestamp=COLLECTION,
    )
    assert invalid_reason.outcome == OUTCOME_REJECTED
    assert invalid_reason.reason == REASON_INVALID_REASON_CODE

    missing_collection = record_candle_observation(
        pair=pair, timeframe="1h", reason_code="NO_DATA",
        collection_timestamp=None,
    )
    assert missing_collection.outcome == OUTCOME_REJECTED

    naive_collection = record_candle_observation(
        pair=pair, timeframe="1h", reason_code="NO_DATA",
        collection_timestamp=COLLECTION.replace(tzinfo=None),
    )
    assert naive_collection.outcome == OUTCOME_REJECTED

    non_utc_collection = record_candle_observation(
        pair=pair, timeframe="1h", reason_code="NO_DATA",
        collection_timestamp=COLLECTION.astimezone(timezone(timedelta(hours=3))),
    )
    assert non_utc_collection.outcome == OUTCOME_REJECTED

    invalid_source = record_candle_observation(
        pair=pair, timeframe="1h", reason_code="NO_DATA",
        collection_timestamp=COLLECTION, source_exchange="not-in-exchange-catalog",
    )
    assert invalid_source.outcome == OUTCOME_REJECTED
    assert invalid_source.reason == REASON_INVALID_SOURCE_EXCHANGE

    invalid_version = record_candle_observation(
        pair=pair, timeframe="1h", reason_code="NO_DATA",
        collection_timestamp=COLLECTION, schema_ingestion_version="candle-contract-v0",
    )
    assert invalid_version.outcome == OUTCOME_REJECTED
    assert invalid_version.reason == REASON_INVALID_SCHEMA_INGESTION_VERSION

    assert Candle.objects.filter(pair=pair).count() == before_candles
    assert CandleObservation.objects.filter(pair=pair).count() == before_obs


def test_duplicate_reject_same_source_different_source_different_version():
    pair = _make_pair("bybit")
    _ensure_exchange("binance")
    first = write_candle(**_kwargs(pair))
    assert first.outcome == OUTCOME_ACCEPTED
    original_id = first.candle_id
    original = Candle.objects.get(pk=original_id)

    same = write_candle(
        **_kwargs(pair, collection=datetime(2026, 1, 2, 11, 6, tzinfo=timezone.utc))
    )
    assert same.outcome == OUTCOME_REJECTED
    assert same.reason == REASON_DUPLICATE_CANDLE
    assert same.candle_id is None

    # Existing stored row with different source_exchange (direct schema row)
    # still participates in effective canonical duplicate identity.
    pair_existing_cross_source = _make_pair("bybit")
    Candle.objects.create(
        pair=pair_existing_cross_source,
        timeframe="1h",
        timestamp=EVENT,
        open=Decimal("100"), high=Decimal("110"), low=Decimal("90"),
        close=Decimal("105"), volume=Decimal("1000"),
        event_timestamp=EVENT,
        collection_timestamp=COLLECTION,
        source_exchange="binance",
        status="OK",
        schema_ingestion_version="candle-contract-v1",
    )
    cross_source = write_candle(
        **_kwargs(pair_existing_cross_source, source="bybit",
                  collection=datetime(2026, 1, 2, 11, 7, tzinfo=timezone.utc))
    )
    assert cross_source.outcome == OUTCOME_REJECTED
    assert cross_source.reason == REASON_DUPLICATE_CANDLE
    assert Candle.objects.filter(pair=pair_existing_cross_source).count() == 1
    assert Candle.objects.get(pair=pair_existing_cross_source).source_exchange == "binance"

    cross_version = write_candle(
        **_kwargs(pair, version="candle-contract-v2",
                  collection=datetime(2026, 1, 2, 11, 8, tzinfo=timezone.utc))
    )
    assert cross_version.outcome == OUTCOME_REJECTED
    assert cross_version.reason == REASON_DUPLICATE_CANDLE

    assert Candle.objects.filter(pair=pair, timeframe="1h").count() == 1
    preserved = Candle.objects.get(pk=original_id)
    assert preserved.open == original.open
    assert preserved.source_exchange == "bybit"
    assert preserved.schema_ingestion_version == "candle-contract-v1"

    next_event = datetime(2026, 1, 2, 11, 0, tzinfo=timezone.utc)
    next_collection = datetime(2026, 1, 2, 12, 5, tzinfo=timezone.utc)
    next_outcome = write_candle(**_kwargs(pair, event=next_event, collection=next_collection))
    assert next_outcome.outcome == OUTCOME_ACCEPTED
    assert Candle.objects.filter(pair=pair, timeframe="1h").count() == 2


def test_legacy_rows_remain_unchanged_and_block_trusted_collision():
    pair = _make_pair()
    legacy = Candle.objects.create(
        pair=pair,
        timeframe="1h",
        timestamp=EVENT,
        open=Decimal("1"), high=Decimal("2"), low=Decimal("1"),
        close=Decimal("2"), volume=Decimal("3"),
    )
    legacy_id = legacy.pk
    collision = write_candle(**_kwargs(pair))
    assert collision.outcome == OUTCOME_REJECTED
    assert collision.reason == REASON_DUPLICATE_CANDLE
    legacy_after = Candle.objects.get(pk=legacy_id)
    assert legacy_after.timestamp == EVENT
    assert legacy_after.event_timestamp is None
    assert legacy_after.collection_timestamp is None
    assert legacy_after.source_exchange is None
    assert legacy_after.status is None
    assert legacy_after.schema_ingestion_version is None
    assert legacy_after.open == Decimal("1")
    assert legacy_after.close == Decimal("2")

    next_event = datetime(2026, 1, 2, 11, 0, tzinfo=timezone.utc)
    next_collection = datetime(2026, 1, 2, 12, 5, tzinfo=timezone.utc)
    accepted = write_candle(**_kwargs(pair, event=next_event, collection=next_collection))
    assert accepted.outcome == OUTCOME_ACCEPTED
    legacy_after_two = Candle.objects.get(pk=legacy_id)
    assert legacy_after_two.event_timestamp is None
    assert legacy_after_two.status is None
    assert legacy_after_two.open == Decimal("1")


def test_candle_12h_excluded_without_fallback_or_observation():
    pair = _make_pair()
    outcome = write_candle(**_kwargs(pair, timeframe="12h"))
    assert outcome.outcome == OUTCOME_REJECTED
    assert "CANDLE_12H_EXCLUDED" in outcome.reasons
    obs = record_candle_observation(
        pair=pair, timeframe="12h", reason_code="NO_DATA",
        collection_timestamp=COLLECTION,
    )
    assert obs.outcome == OUTCOME_REJECTED
    assert "CANDLE_12H_EXCLUDED" in obs.reasons
    unsupported = write_candle(**_kwargs(pair, timeframe="2h"))
    assert unsupported.outcome == OUTCOME_REJECTED
    assert Candle.objects.filter(pair=pair).count() == 0
    assert CandleObservation.objects.filter(pair=pair).count() == 0


def test_naive_and_non_utc_timestamps_rejected_strictly():
    pair = _make_pair()
    cases = [
        dict(event=EVENT.replace(tzinfo=None), collection=COLLECTION),
        dict(event=EVENT, collection=COLLECTION.replace(tzinfo=None)),
        dict(event=EVENT.astimezone(timezone(timedelta(hours=3))), collection=COLLECTION),
        dict(event=EVENT, collection=COLLECTION.astimezone(timezone(timedelta(hours=3)))),
    ]
    for overrides in cases:
        outcome = write_candle(**_kwargs(pair, **overrides))
        assert outcome.outcome == OUTCOME_REJECTED
    assert Candle.objects.filter(pair=pair).count() == 0
    assert CandleObservation.objects.filter(pair=pair).count() == 0


def test_invalid_provenance_source_version_values_rejected():
    pair = _make_pair()
    _ensure_exchange("bybit")
    cases = [
        (_kwargs(pair, source="unknown-exchange"), REASON_INVALID_SOURCE_EXCHANGE),
        (_kwargs(pair, source="BYBIT"), REASON_INVALID_SOURCE_EXCHANGE),
        (_kwargs(pair, source=""), None),
        (_kwargs(pair, version="candle-contract-v0"), REASON_INVALID_SCHEMA_INGESTION_VERSION),
        (_kwargs(pair, version="candle-contract-v01"), REASON_INVALID_SCHEMA_INGESTION_VERSION),
        (_kwargs(pair, version="bad"), REASON_INVALID_SCHEMA_INGESTION_VERSION),
        (_kwargs(pair, version=None), None),
        (_kwargs(pair, values=dict(open=None, high=Decimal("1"), low=Decimal("1"),
                                   close=Decimal("1"), volume=Decimal("1"))), None),
        (_kwargs(pair, values=dict(open=True, high=Decimal("1"), low=Decimal("1"),
                                   close=Decimal("1"), volume=Decimal("1"))), None),
        (_kwargs(pair, event=datetime(2026, 1, 3, 0, 0, tzinfo=timezone.utc),
                  collection=COLLECTION), None),
    ]
    for kwargs, expected_reason in cases:
        outcome = write_candle(**kwargs)
        assert outcome.outcome == OUTCOME_REJECTED
        if expected_reason is not None:
            assert expected_reason in outcome.reasons
    assert Candle.objects.filter(pair=pair).count() == 0


def test_source_error_isolation_and_unrelated_valid_writes():
    pair_a = _make_pair("bybit")
    pair_b = _make_pair("bybit")
    _ensure_exchange("bybit")

    # Failed/missing read for source A records observation only.
    obs = record_candle_observation(
        pair=pair_a, timeframe="1h", reason_code="SOURCE_UNAVAILABLE",
        collection_timestamp=COLLECTION,
        event_timestamp=EVENT,
        source_exchange="bybit",
        schema_ingestion_version="candle-contract-v1",
    )
    assert obs.outcome == OUTCOME_OBSERVATION
    assert Candle.objects.filter(pair=pair_a).count() == 0

    # Invalid write for pair A must not block valid writes for pair B or later pair A.
    invalid = write_candle(**_kwargs(pair_a, source="not-in-catalog"))
    assert invalid.outcome == OUTCOME_REJECTED
    assert Candle.objects.filter(pair=pair_a).count() == 0

    accepted_b = write_candle(**_kwargs(pair_b))
    assert accepted_b.outcome == OUTCOME_ACCEPTED
    assert Candle.objects.filter(pair=pair_b).count() == 1

    next_event = datetime(2026, 1, 2, 11, 0, tzinfo=timezone.utc)
    next_collection = datetime(2026, 1, 2, 12, 5, tzinfo=timezone.utc)
    accepted_a = write_candle(**_kwargs(pair_a, event=next_event, collection=next_collection))
    assert accepted_a.outcome == OUTCOME_ACCEPTED
    assert Candle.objects.filter(pair=pair_a).count() == 1
    assert CandleObservation.objects.filter(pair=pair_a).count() == 1


def test_pair_source_exchange_mismatch_rejected():
    pair = _make_pair("bybit")
    _ensure_exchange("binance")
    event = datetime(2026, 1, 2, 11, 0, tzinfo=timezone.utc)
    collection = datetime(2026, 1, 2, 12, 5, tzinfo=timezone.utc)
    outcome = write_candle(
        **_kwargs(pair, event=event, collection=collection, source="binance")
    )
    assert outcome.outcome == OUTCOME_REJECTED
    assert outcome.reason == REASON_INVALID_SOURCE_EXCHANGE
    assert outcome.candle_id is None
    assert Candle.objects.filter(pair=pair).count() == 0


def test_pair_with_null_exchange_rejected():
    pair = TradingPair.objects.create(
        exchange=None,
        symbol=f"NOEX{uuid.uuid4().hex[:8]}/USDT:USDT",
        base_asset="NOEX",
        quote_asset="USDT",
    )
    outcome = write_candle(**_kwargs(pair))
    assert outcome.outcome == OUTCOME_REJECTED
    assert outcome.reason == REASON_INVALID_PAIR
    assert Candle.objects.filter(pair=pair).count() == 0

    obs = record_candle_observation(
        pair=pair,
        timeframe="1h",
        reason_code="NO_DATA",
        collection_timestamp=COLLECTION,
    )
    assert obs.outcome == OUTCOME_REJECTED
    assert obs.reason == REASON_INVALID_PAIR
    assert CandleObservation.objects.filter(pair=pair).count() == 0


def test_unsaved_pair_rejected_without_exception_both_apis():
    saved_pair = _make_pair("bybit")
    unsaved_pair = TradingPair(
        symbol=f"UNSAVED{uuid.uuid4().hex[:8]}/USDT:USDT",
        base_asset="UNSAVED",
        quote_asset="USDT",
        exchange=saved_pair.exchange,
    )
    assert unsaved_pair.pk is None
    before_candles = Candle.objects.count()
    before_observations = CandleObservation.objects.count()

    outcome = write_candle(**_kwargs(unsaved_pair))
    assert outcome.outcome == OUTCOME_REJECTED
    assert outcome.reason == REASON_INVALID_PAIR
    assert outcome.candle_id is None

    obs = record_candle_observation(
        pair=unsaved_pair,
        timeframe="1h",
        reason_code="NO_DATA",
        collection_timestamp=COLLECTION,
    )
    assert obs.outcome == OUTCOME_REJECTED
    assert obs.reason == REASON_INVALID_PAIR
    assert obs.observation_id is None

    assert Candle.objects.count() == before_candles
    assert CandleObservation.objects.count() == before_observations


def test_observation_pair_source_mismatch_rejected():
    pair = _make_pair("bybit")
    _ensure_exchange("binance")
    before_observations = CandleObservation.objects.filter(pair=pair).count()
    outcome = record_candle_observation(
        pair=pair,
        timeframe="1h",
        reason_code="NO_DATA",
        collection_timestamp=COLLECTION,
        source_exchange="binance",
        schema_ingestion_version="candle-contract-v1",
    )
    assert outcome.outcome == OUTCOME_REJECTED
    assert outcome.reason == REASON_INVALID_SOURCE_EXCHANGE
    assert outcome.observation_id is None
    assert CandleObservation.objects.filter(pair=pair).count() == before_observations


def test_a1_aligned_not_closed_rejected():
    pair = _make_pair()
    outcome = write_candle(
        **_kwargs(
            pair,
            event=datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc),
            collection=datetime(2026, 1, 2, 10, 5, tzinfo=timezone.utc),
            evaluation_time=datetime(2026, 1, 2, 10, 5, tzinfo=timezone.utc),
        )
    )
    assert outcome.outcome == OUTCOME_REJECTED
    assert outcome.reason == REASON_CANDLE_NOT_CLOSED_A1
    assert outcome.candle_id is None
    assert Candle.objects.filter(pair=pair).count() == 0
    assert CandleObservation.objects.filter(pair=pair).count() == 0


def test_a1_aligned_closed_accepted():
    pair = _make_pair()
    event = datetime(2026, 1, 2, 9, 0, tzinfo=timezone.utc)
    collection = datetime(2026, 1, 2, 10, 5, tzinfo=timezone.utc)
    outcome = write_candle(
        **_kwargs(
            pair, event=event, collection=collection,
            evaluation_time=datetime(2026, 1, 2, 10, 5, tzinfo=timezone.utc),
        )
    )
    assert outcome.outcome == OUTCOME_ACCEPTED
    candle = Candle.objects.get(pk=outcome.candle_id)
    assert candle.event_timestamp == event
    assert candle.timestamp == event
    assert candle.collection_timestamp == collection


def test_a1_aligned_boundary_equality_rejected():
    pair = _make_pair()
    event = datetime(2026, 1, 2, 9, 0, tzinfo=timezone.utc)
    collection = datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc)
    outcome = write_candle(
        **_kwargs(
            pair, event=event, collection=collection,
            evaluation_time=datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc),
        )
    )
    assert outcome.outcome == OUTCOME_REJECTED
    assert outcome.reason == REASON_CANDLE_NOT_CLOSED_A1
    assert Candle.objects.filter(pair=pair).count() == 0
    assert CandleObservation.objects.filter(pair=pair).count() == 0


def test_a1_explicit_evaluation_time_controls_cutoff():
    event = datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc)
    collection = datetime(2026, 1, 2, 10, 5, tzinfo=timezone.utc)
    eval_closed = datetime(2026, 1, 2, 11, 5, tzinfo=timezone.utc)
    pair_closed = _make_pair()
    accepted = write_candle(
        **_kwargs(
            pair_closed,
            event=event,
            collection=collection,
            evaluation_time=eval_closed,
        ),
    )
    assert accepted.outcome == OUTCOME_ACCEPTED
    assert Candle.objects.filter(pair=pair_closed).count() == 1

    pair_not_closed = _make_pair()
    collection_late = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
    eval_not_closed = datetime(2026, 1, 2, 10, 5, tzinfo=timezone.utc)
    rejected = write_candle(
        **_kwargs(
            pair_not_closed,
            event=event,
            collection=collection_late,
            evaluation_time=eval_not_closed,
        ),
    )
    assert rejected.outcome == OUTCOME_REJECTED
    assert rejected.reason == REASON_CANDLE_NOT_CLOSED_A1
    assert Candle.objects.filter(pair=pair_not_closed).count() == 0


def test_write_candle_requires_explicit_evaluation_time_no_collection_fallback():
    pair = _make_pair()
    kwargs = _kwargs(
        pair,
        event=datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc),
        collection=datetime(2026, 1, 2, 11, 5, tzinfo=timezone.utc),
    )
    kwargs.pop("evaluation_time")
    outcome = write_candle(**kwargs)
    assert outcome.outcome == OUTCOME_REJECTED
    assert outcome.reason == REASON_MISSING_EVALUATION_TIME
    assert outcome.candle_id is None
    assert Candle.objects.filter(pair=pair).count() == 0
    assert CandleObservation.objects.filter(pair=pair).count() == 0


def test_a1_timeframe_deltas_and_off_grid_not_snapped():
    pair = _make_pair("bybit")
    # 15m: equality at E+D=T must be rejected.
    eq_15 = write_candle(
        **_kwargs(
            pair,
            timeframe="15m",
            event=datetime(2026, 1, 2, 9, 45, tzinfo=timezone.utc),
            collection=datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc),
            evaluation_time=datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc),
        )
    )
    assert eq_15.outcome == OUTCOME_REJECTED
    assert eq_15.reason == REASON_CANDLE_NOT_CLOSED_A1

    # 15m: E+D<T (09:30 + 15m = 09:45 < 10:00) accepted.
    closed_15 = write_candle(
        **_kwargs(
            pair,
            timeframe="15m",
            event=datetime(2026, 1, 2, 9, 30, tzinfo=timezone.utc),
            collection=datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc),
            evaluation_time=datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc),
        )
    )
    assert closed_15.outcome == OUTCOME_ACCEPTED
    assert Candle.objects.filter(pair=pair, timeframe="15m").count() == 1

    # 5m exact delta: 09:50 + 5m = 09:55 < 10:00 accepted; equality 09:55 rejected.
    closed_5 = write_candle(
        **_kwargs(
            pair,
            timeframe="5m",
            event=datetime(2026, 1, 2, 9, 50, tzinfo=timezone.utc),
            collection=datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc),
            evaluation_time=datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc),
        )
    )
    assert closed_5.outcome == OUTCOME_ACCEPTED
    eq_5 = write_candle(
        **_kwargs(
            pair,
            timeframe="5m",
            event=datetime(2026, 1, 2, 9, 55, tzinfo=timezone.utc),
            collection=datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc),
            evaluation_time=datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc),
        )
    )
    assert eq_5.outcome == OUTCOME_REJECTED
    assert eq_5.reason == REASON_CANDLE_NOT_CLOSED_A1

    # Off-grid 1h input would satisfy time math but must not be snapped/accepted.
    off_grid = write_candle(
        **_kwargs(
            pair,
            timeframe="1h",
            event=datetime(2026, 1, 2, 9, 30, tzinfo=timezone.utc),
            collection=datetime(2026, 1, 2, 11, 0, tzinfo=timezone.utc),
            evaluation_time=datetime(2026, 1, 2, 11, 0, tzinfo=timezone.utc),
        )
    )
    assert off_grid.outcome == OUTCOME_REJECTED
    assert "OFF_GRID_TIMESTAMPS" in off_grid.reasons
    assert Candle.objects.filter(pair=pair, timeframe="1h").count() == 0


def test_no_scheduler_collector_network_imports_in_writer_module():
    source = Path(candle_writer.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported_roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])
    forbidden = {"ccxt", "requests", "urllib", "socket", "apscheduler", "scheduler_safety"}
    assert not (imported_roots & forbidden)
    assert "tasks" not in source and "services" not in source
    assert not hasattr(candle_writer, "requests")
    assert not hasattr(candle_writer, "ccxt")
