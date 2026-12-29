"""Disposable tests for the F6-2 DerivativesMetric snapshot writer contract.

Uses synthetic disposable SQLite only (migrated to 0013); dotenv.load_dotenv is
patched to no-op before Django setup and configured DATABASE_PATH is asserted
under the approved proof root. No production/restored/forensic DB, .env,
network, scheduler, collector, PAPER/LIVE or Git access.
"""
from __future__ import annotations

import ast
from dataclasses import fields
from datetime import datetime, timedelta, timezone as dt_timezone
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
RUN_ID = (
    os.environ.get("F6_2_DERIV_WRITER_TEST_RUN_ID")
    or f"20261229-f6-2-deriv-writer-{uuid.uuid4().hex[:8]}"
)
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "derivatives_writer_tests.sqlite3"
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
from apps.market_data import derivatives_writer as dw  # noqa: E402
from apps.market_data.derivatives_contract import (  # noqa: E402
    APPROVED_DERIVATIVES_SCHEMA_VERSION,
    REASON_COLLECTION_TIME_NOT_UTC,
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
    REASON_MISSING_SCHEMA_VERSION,
    REASON_MISSING_SOURCE_EXCHANGE,
    REASON_NAIVE_COLLECTION_TIME,
    REASON_NAIVE_EVENT_TIME,
    REASON_STATUS_ERROR,
    REASON_STATUS_MISSING,
    REASON_UNEXPECTED_VALUE,
)
from apps.market_data.derivatives_writer import (  # noqa: E402
    OUTCOME_ACCEPTED,
    OUTCOME_OBSERVATION,
    OUTCOME_PARTIAL,
    OUTCOME_REJECTED,
    REASON_DUPLICATE_SNAPSHOT,
    REASON_INVALID_DETAIL,
    REASON_INVALID_PAIR,
    REASON_INVALID_REASON_CODE,
    DerivativesWriteOutcome,
    write_derivatives_snapshot,
)
from apps.market_data.models import (  # noqa: E402
    Candle,
    DerivativesMetric,
    FundingHistory,
    OpenInterestHistory,
)

EVENT = datetime(2026, 1, 2, 12, 0, 0, tzinfo=dt_timezone.utc)
COLLECTION = datetime(2026, 1, 2, 12, 5, 0, tzinfo=dt_timezone.utc)
EVAL = datetime(2026, 1, 2, 12, 10, 0, tzinfo=dt_timezone.utc)


@pytest.fixture(scope="session", autouse=True)
def _migrate_disposable_db():
    call_command(
        "migrate", "market_data",
        "0013_derivativesmetric_snapshot_contract_package_a",
        verbosity=0, interactive=False,
    )
    yield


@pytest.fixture(autouse=True)
def _clean_derivatives():
    DerivativesMetric.objects.all().delete()
    yield


_counter = 0


def _make_pair(exchange_id: str = "bybit", symbol: str | None = None):
    global _counter
    _counter += 1
    account = ExchangeAccount.objects.create(
        name=f"F6-2 Deriv Writer Synthetic {_counter}",
        exchange_id=exchange_id,
        is_testnet=True,
        research_only=True,
        is_active=True,
    )
    if symbol is None:
        symbol = f"F62DER{_counter}/USDT:USDT"
    return TradingPair.objects.create(
        exchange=account,
        symbol=symbol,
        base_asset=symbol.split("/")[0],
        quote_asset="USDT",
        is_active=True,
    )


def _ok_kwargs(pair, **overrides):
    values = dict(
        pair=pair,
        event_timestamp=EVENT,
        collection_timestamp=COLLECTION,
        evaluation_time=EVAL,
        funding_status="OK",
        oi_status="OK",
        mark_status="OK",
        spot_status="OK",
        funding_rate=Decimal("0.0001"),
        predicted_funding_rate=Decimal("0.0002"),
        open_interest=Decimal("100.5"),
        open_interest_usd=Decimal("10000"),
        mark_price=Decimal("100"),
        spot_price=Decimal("100"),
        next_funding_time=None,
        source_exchange=getattr(
            getattr(pair, "exchange", None), "exchange_id", "bybit",
        ),
        schema_ingestion_version=APPROVED_DERIVATIVES_SCHEMA_VERSION,
        reason_code=None,
        detail=None,
    )
    values.update(overrides)
    return values


def _counts():
    return {
        "DerivativesMetric": DerivativesMetric.objects.count(),
        "FundingHistory": FundingHistory.objects.count(),
        "OpenInterestHistory": OpenInterestHistory.objects.count(),
        "Candle": Candle.objects.count(),
    }


def test_write_full_ok_derivative_snapshot_flags_and_non_overridable_semantics():
    pair = _make_pair()
    before_other = _counts()
    next_funding = EVENT + timedelta(hours=8)
    outcome = write_derivatives_snapshot(**_ok_kwargs(
        pair, next_funding_time=next_funding, detail="synthetic full ok",
    ))
    assert isinstance(outcome, DerivativesWriteOutcome)
    assert outcome.outcome == OUTCOME_ACCEPTED
    assert outcome.accepted and not outcome.rejected and not outcome.observation
    assert outcome.status == "OK"
    assert outcome.reason is None
    assert outcome.reasons == ()
    assert outcome.metric_id is not None
    assert outcome.funding_status == "OK"
    assert outcome.oi_status == "OK"
    assert outcome.mark_status == "OK"
    assert outcome.spot_status == "OK"
    assert outcome.detail == "synthetic full ok"
    assert outcome.current_snapshot_only is True
    assert outcome.settled_funding_claimed is False
    assert outcome.continuous_oi_history_claimed is False
    field_map = {field.name: field for field in fields(DerivativesWriteOutcome)}
    for name in (
        "current_snapshot_only", "settled_funding_claimed",
        "continuous_oi_history_claimed",
    ):
        assert field_map[name].init is False
    with pytest.raises(TypeError):
        DerivativesWriteOutcome(outcome=OUTCOME_ACCEPTED, current_snapshot_only=False)

    row = DerivativesMetric.objects.get(pk=outcome.metric_id)
    assert row.pair_id == pair.id
    assert row.timestamp == EVENT
    assert row.event_timestamp == EVENT
    assert row.collection_timestamp == COLLECTION
    assert row.timestamp == row.event_timestamp
    assert row.funding_rate == Decimal("0.0001")
    assert row.predicted_funding_rate == Decimal("0.0002")
    assert row.open_interest == Decimal("100.5")
    assert row.open_interest_usd == Decimal("10000")
    assert row.mark_price == Decimal("100")
    assert row.spot_price == Decimal("100")
    assert row.next_funding_time == next_funding
    assert row.source_exchange == "bybit"
    assert row.status == "OK"
    assert row.funding_status == "OK"
    assert row.oi_status == "OK"
    assert row.mark_status == "OK"
    assert row.spot_status == "OK"
    assert row.schema_ingestion_version == APPROVED_DERIVATIVES_SCHEMA_VERSION
    assert row.reason_code is None
    assert row.detail == "synthetic full ok"
    after = _counts()
    assert after["FundingHistory"] == before_other["FundingHistory"]
    assert after["OpenInterestHistory"] == before_other["OpenInterestHistory"]
    assert after["Candle"] == before_other["Candle"]


def test_explicit_zero_and_negative_funding_accepted_only_with_ok_status():
    pair = _make_pair()
    zero = write_derivatives_snapshot(**_ok_kwargs(
        pair,
        funding_rate=Decimal("0"),
        predicted_funding_rate=Decimal("0"),
        open_interest=Decimal("0"),
        open_interest_usd=Decimal("0"),
        mark_price=Decimal("0"),
        spot_price=Decimal("0"),
    ))
    assert zero.outcome == OUTCOME_ACCEPTED
    row = DerivativesMetric.objects.get(pk=zero.metric_id)
    assert row.funding_rate == Decimal("0")
    assert row.funding_rate is not None
    assert row.predicted_funding_rate == Decimal("0")
    assert row.open_interest == Decimal("0")
    assert row.open_interest_usd == Decimal("0")
    assert row.mark_price == Decimal("0")
    assert row.spot_price == Decimal("0")

    negative_event = EVENT + timedelta(hours=1)
    negative_collection = negative_event + timedelta(minutes=5)
    negative_eval = negative_event + timedelta(minutes=10)
    negative = write_derivatives_snapshot(**_ok_kwargs(
        pair,
        event_timestamp=negative_event,
        collection_timestamp=negative_collection,
        evaluation_time=negative_eval,
        funding_rate=Decimal("-0.0002"),
        predicted_funding_rate=Decimal("-0.0001"),
    ))
    assert negative.outcome == OUTCOME_ACCEPTED
    row = DerivativesMetric.objects.get(pk=negative.metric_id)
    assert row.funding_rate == Decimal("-0.0002")

    zero_cases = [
        dict(funding_status="ERROR", funding_rate=Decimal("0"),
             predicted_funding_rate=None, reason_code="ERR"),
        dict(funding_status="NOT_APPLICABLE", funding_rate=Decimal("0"),
             predicted_funding_rate=None, reason_code="NA"),
        dict(oi_status="ERROR", open_interest=Decimal("0"),
             open_interest_usd=None, reason_code="ERR"),
        dict(mark_status="MISSING", mark_price=Decimal("0"),
             reason_code="NO_DATA"),
        dict(spot_status="ERROR", spot_price=Decimal("0"),
             reason_code="ERR"),
    ]
    for idx, overrides in enumerate(zero_cases, start=1):
        event = EVENT + timedelta(hours=2 + idx)
        outcome = write_derivatives_snapshot(**_ok_kwargs(
            pair,
            event_timestamp=event,
            collection_timestamp=event + timedelta(minutes=5),
            evaluation_time=event + timedelta(minutes=10),
            **overrides,
        ))
        assert outcome.outcome == OUTCOME_REJECTED, overrides
        assert REASON_UNEXPECTED_VALUE in outcome.reasons, (overrides, outcome.reasons)
        assert not DerivativesMetric.objects.filter(
            pair=pair, event_timestamp=event,
        ).exists()


def test_partial_isolation_and_spot_not_applicable_without_fake_zeros():
    pair = _make_pair()
    partial = write_derivatives_snapshot(**_ok_kwargs(
        pair,
        oi_status="ERROR",
        open_interest=None,
        open_interest_usd=None,
        spot_status="NOT_APPLICABLE",
        spot_price=None,
        reason_code="OI_ERROR",
        detail="oi failed",
    ))
    assert partial.outcome == OUTCOME_PARTIAL
    assert partial.partial is True
    assert not partial.accepted and not partial.rejected and not partial.observation
    assert partial.status == "PARTIAL"
    assert partial.reason == "OI_ERROR"
    assert partial.reasons == ("OI_ERROR",)
    assert partial.funding_status == "OK"
    assert partial.oi_status == "ERROR"
    assert partial.mark_status == "OK"
    assert partial.spot_status == "NOT_APPLICABLE"
    row = DerivativesMetric.objects.get(pk=partial.metric_id)
    assert row.status == "PARTIAL"
    assert row.funding_rate == Decimal("0.0001")
    assert row.open_interest is None
    assert row.open_interest_usd is None
    assert row.mark_price == Decimal("100")
    assert row.spot_price is None
    assert row.reason_code == "OI_ERROR"
    assert row.timestamp == row.event_timestamp == EVENT

    spot_pair = _make_pair(symbol="BTC/USDT")
    spot = write_derivatives_snapshot(**_ok_kwargs(
        spot_pair,
        funding_status="NOT_APPLICABLE",
        oi_status="NOT_APPLICABLE",
        funding_rate=None,
        predicted_funding_rate=None,
        open_interest=None,
        open_interest_usd=None,
        mark_price=Decimal("50000"),
        spot_price=Decimal("50000"),
    ))
    assert spot.outcome == OUTCOME_ACCEPTED
    spot_row = DerivativesMetric.objects.get(pk=spot.metric_id)
    assert spot_row.status == "OK"
    assert spot_row.funding_status == "NOT_APPLICABLE"
    assert spot_row.oi_status == "NOT_APPLICABLE"
    assert spot_row.funding_rate is None
    assert spot_row.predicted_funding_rate is None
    assert spot_row.open_interest is None
    assert spot_row.open_interest_usd is None
    assert spot_row.mark_price == Decimal("50000")
    assert spot_row.spot_price == Decimal("50000")

    for label, override in (
        ("funding_ok", dict(funding_status="OK", funding_rate=Decimal("0.0001"))),
        ("oi_ok", dict(oi_status="OK", open_interest=Decimal("10"))),
        ("funding_missing", dict(
            funding_status="MISSING", funding_rate=None,
            predicted_funding_rate=None, reason_code="NO_DATA",
        )),
    ):
        event = EVENT + timedelta(hours=5 + len(label))
        kwargs = _ok_kwargs(
            spot_pair,
            event_timestamp=event,
            collection_timestamp=event + timedelta(minutes=5),
            evaluation_time=event + timedelta(minutes=10),
            funding_status="NOT_APPLICABLE",
            oi_status="NOT_APPLICABLE",
            funding_rate=None,
            predicted_funding_rate=None,
            open_interest=None,
            open_interest_usd=None,
        )
        kwargs.update(override)
        outcome = write_derivatives_snapshot(**kwargs)
        assert outcome.outcome == OUTCOME_REJECTED, label
        assert not DerivativesMetric.objects.filter(
            pair=spot_pair, event_timestamp=event,
        ).exists()

    # Spot zero is still rejected when the sub-feed is NOT_APPLICABLE.
    zero_spot = write_derivatives_snapshot(**_ok_kwargs(
        spot_pair,
        funding_status="NOT_APPLICABLE",
        oi_status="NOT_APPLICABLE",
        funding_rate=Decimal("0"),
        predicted_funding_rate=None,
        open_interest=None,
        open_interest_usd=None,
    ))
    assert zero_spot.outcome == OUTCOME_REJECTED
    assert REASON_UNEXPECTED_VALUE in zero_spot.reasons


def test_full_missing_and_error_observations_mirror_collection_and_nulls():
    pair = _make_pair()
    missing_event = EVENT + timedelta(hours=1)
    missing_collection = missing_event + timedelta(minutes=5)
    missing_eval = missing_event + timedelta(minutes=10)
    missing = write_derivatives_snapshot(**_ok_kwargs(
        pair,
        event_timestamp=None,
        collection_timestamp=missing_collection,
        evaluation_time=missing_eval,
        funding_status="MISSING",
        oi_status="MISSING",
        mark_status="MISSING",
        spot_status="MISSING",
        funding_rate=None,
        predicted_funding_rate=None,
        open_interest=None,
        open_interest_usd=None,
        mark_price=None,
        spot_price=None,
        reason_code="NO_DATA",
        detail="all missing",
    ))
    assert missing.outcome == OUTCOME_OBSERVATION
    assert missing.observation is True
    assert missing.status == "MISSING"
    assert missing.reason == "NO_DATA"
    assert missing.reasons == ("NO_DATA",)
    row = DerivativesMetric.objects.get(pk=missing.metric_id)
    assert row.timestamp == missing_collection
    assert row.event_timestamp is None
    assert row.collection_timestamp == missing_collection
    assert row.status == "MISSING"
    assert row.funding_status == "MISSING"
    assert row.oi_status == "MISSING"
    assert row.mark_status == "MISSING"
    assert row.spot_status == "MISSING"
    assert row.funding_rate is None
    assert row.predicted_funding_rate is None
    assert row.open_interest is None
    assert row.open_interest_usd is None
    assert row.mark_price is None
    assert row.spot_price is None
    assert row.next_funding_time is None
    assert row.reason_code == "NO_DATA"
    assert row.source_exchange == "bybit"
    assert row.schema_ingestion_version == APPROVED_DERIVATIVES_SCHEMA_VERSION

    error_event = EVENT + timedelta(hours=2)
    error_collection = error_event + timedelta(minutes=5)
    error_eval = error_event + timedelta(minutes=10)
    error = write_derivatives_snapshot(**_ok_kwargs(
        pair,
        event_timestamp=None,
        collection_timestamp=error_collection,
        evaluation_time=error_eval,
        funding_status="ERROR",
        oi_status="ERROR",
        mark_status="ERROR",
        spot_status="ERROR",
        funding_rate=None,
        predicted_funding_rate=None,
        open_interest=None,
        open_interest_usd=None,
        mark_price=None,
        spot_price=None,
        reason_code="READ_ERROR",
    ))
    assert error.outcome == OUTCOME_OBSERVATION
    assert error.status == "ERROR"
    row = DerivativesMetric.objects.get(pk=error.metric_id)
    assert row.timestamp == error_collection
    assert row.event_timestamp is None
    assert row.funding_rate is None
    assert row.open_interest is None
    assert row.mark_price is None
    assert row.spot_price is None
    assert row.reason_code == "READ_ERROR"

    explicit_event = EVENT + timedelta(hours=3)
    explicit_collection = explicit_event + timedelta(minutes=5)
    explicit_eval = explicit_event + timedelta(minutes=10)
    with_event = write_derivatives_snapshot(**_ok_kwargs(
        pair,
        event_timestamp=explicit_event,
        collection_timestamp=explicit_collection,
        evaluation_time=explicit_eval,
        funding_status="MISSING",
        oi_status="MISSING",
        mark_status="MISSING",
        spot_status="MISSING",
        funding_rate=None,
        predicted_funding_rate=None,
        open_interest=None,
        open_interest_usd=None,
        mark_price=None,
        spot_price=None,
        reason_code="NO_DATA",
    ))
    assert with_event.outcome == OUTCOME_OBSERVATION
    row = DerivativesMetric.objects.get(pk=with_event.metric_id)
    assert row.timestamp == explicit_event
    assert row.event_timestamp == explicit_event
    assert row.collection_timestamp == explicit_collection

    bad_obs = write_derivatives_snapshot(**_ok_kwargs(
        pair,
        event_timestamp=None,
        collection_timestamp=error_collection + timedelta(hours=1),
        evaluation_time=error_eval + timedelta(hours=1),
        funding_status="MISSING",
        oi_status="MISSING",
        mark_status="MISSING",
        spot_status="MISSING",
        funding_rate=None,
        predicted_funding_rate=None,
        open_interest=None,
        open_interest_usd=None,
        mark_price=None,
        spot_price=None,
        reason_code=None,
    ))
    assert bad_obs.outcome == OUTCOME_REJECTED
    assert REASON_INVALID_REASON_CODE in bad_obs.reasons


def test_duplicate_reject_same_source_cross_source_legacy_and_observation_collision():
    pair = _make_pair()
    first = write_derivatives_snapshot(**_ok_kwargs(pair))
    assert first.outcome == OUTCOME_ACCEPTED
    original = DerivativesMetric.objects.get(pk=first.metric_id)
    snapshot = (
        original.pk, original.timestamp, original.event_timestamp,
        original.collection_timestamp, original.funding_rate,
        original.predicted_funding_rate, original.open_interest,
        original.open_interest_usd, original.mark_price, original.spot_price,
        original.source_exchange, original.status, original.funding_status,
        original.oi_status, original.mark_status, original.spot_status,
        original.schema_ingestion_version, original.reason_code,
        original.detail,
    )
    duplicate = write_derivatives_snapshot(**_ok_kwargs(
        pair, funding_rate=Decimal("999"),
    ))
    assert duplicate.outcome == OUTCOME_REJECTED
    assert duplicate.reason == REASON_DUPLICATE_SNAPSHOT
    assert DerivativesMetric.objects.filter(pair=pair, timestamp=EVENT).count() == 1
    original.refresh_from_db()
    assert (
        original.pk, original.timestamp, original.event_timestamp,
        original.collection_timestamp, original.funding_rate,
        original.predicted_funding_rate, original.open_interest,
        original.open_interest_usd, original.mark_price, original.spot_price,
        original.source_exchange, original.status, original.funding_status,
        original.oi_status, original.mark_status, original.spot_status,
        original.schema_ingestion_version, original.reason_code,
        original.detail,
    ) == snapshot

    # Cross-source existing row with same pair/timestamp is still a duplicate.
    cross_ts = EVENT + timedelta(hours=1)
    cross_row = DerivativesMetric.objects.create(
        pair=pair,
        timestamp=cross_ts,
        event_timestamp=cross_ts,
        collection_timestamp=cross_ts + timedelta(minutes=5),
        funding_rate=Decimal("0.0005"),
        open_interest=Decimal("5"),
        mark_price=Decimal("10"),
        source_exchange="binance",
        status="OK",
        funding_status="OK",
        oi_status="OK",
        mark_status="OK",
        spot_status="NOT_APPLICABLE",
        schema_ingestion_version=APPROVED_DERIVATIVES_SCHEMA_VERSION,
    )
    cross_snapshot = (
        cross_row.pk, cross_row.funding_rate, cross_row.open_interest,
        cross_row.source_exchange, cross_row.status,
    )
    cross = write_derivatives_snapshot(**_ok_kwargs(
        pair,
        event_timestamp=cross_ts,
        collection_timestamp=cross_ts + timedelta(minutes=5),
        evaluation_time=cross_ts + timedelta(minutes=10),
        spot_status="NOT_APPLICABLE",
        spot_price=None,
    ))
    assert cross.outcome == OUTCOME_REJECTED
    assert cross.reason == REASON_DUPLICATE_SNAPSHOT
    cross_row.refresh_from_db()
    assert (
        cross_row.pk, cross_row.funding_rate, cross_row.open_interest,
        cross_row.source_exchange, cross_row.status,
    ) == cross_snapshot

    # Legacy row collision on (pair, timestamp) is rejected and untouched.
    legacy_ts = EVENT + timedelta(hours=2)
    legacy = DerivativesMetric.objects.create(
        pair=pair,
        timestamp=legacy_ts,
        funding_rate=Decimal("0"),
        open_interest=Decimal("0"),
    )
    legacy_snapshot = (
        legacy.pk, legacy.timestamp, legacy.funding_rate, legacy.open_interest,
        legacy.status, legacy.event_timestamp, legacy.collection_timestamp,
        legacy.source_exchange, legacy.schema_ingestion_version,
    )
    legacy_dup = write_derivatives_snapshot(**_ok_kwargs(
        pair,
        event_timestamp=legacy_ts,
        collection_timestamp=legacy_ts + timedelta(minutes=5),
        evaluation_time=legacy_ts + timedelta(minutes=10),
    ))
    assert legacy_dup.outcome == OUTCOME_REJECTED
    assert legacy_dup.reason == REASON_DUPLICATE_SNAPSHOT
    legacy.refresh_from_db()
    assert (
        legacy.pk, legacy.timestamp, legacy.funding_rate, legacy.open_interest,
        legacy.status, legacy.event_timestamp, legacy.collection_timestamp,
        legacy.source_exchange, legacy.schema_ingestion_version,
    ) == legacy_snapshot

    # Full MISSING observation collision on (pair, timestamp=collection).
    obs_slot = EVENT + timedelta(hours=3)
    obs_first = write_derivatives_snapshot(**_ok_kwargs(
        pair,
        event_timestamp=None,
        collection_timestamp=obs_slot,
        evaluation_time=obs_slot + timedelta(minutes=5),
        funding_status="MISSING",
        oi_status="MISSING",
        mark_status="MISSING",
        spot_status="MISSING",
        funding_rate=None,
        predicted_funding_rate=None,
        open_interest=None,
        open_interest_usd=None,
        mark_price=None,
        spot_price=None,
        reason_code="NO_DATA",
    ))
    assert obs_first.outcome == OUTCOME_OBSERVATION
    obs_dup = write_derivatives_snapshot(**_ok_kwargs(
        pair,
        event_timestamp=None,
        collection_timestamp=obs_slot,
        evaluation_time=obs_slot + timedelta(minutes=10),
        funding_status="ERROR",
        oi_status="ERROR",
        mark_status="ERROR",
        spot_status="ERROR",
        funding_rate=None,
        predicted_funding_rate=None,
        open_interest=None,
        open_interest_usd=None,
        mark_price=None,
        spot_price=None,
        reason_code="READ_ERROR",
    ))
    assert obs_dup.outcome == OUTCOME_REJECTED
    assert obs_dup.reason == REASON_DUPLICATE_SNAPSHOT


def test_reject_pair_source_schema_reason_detail_and_timestamp_validation():
    pair = _make_pair("bybit")
    unsaved_pair = TradingPair(
        exchange=ExchangeAccount(
            name="unsaved", exchange_id="bybit",
        ),
        symbol="F62UNSAVED/USDT:USDT",
        base_asset="F62UNSAVED",
        quote_asset="USDT",
    )
    outcome = write_derivatives_snapshot(**_ok_kwargs(unsaved_pair))
    assert outcome.outcome == OUTCOME_REJECTED
    assert outcome.reason == REASON_INVALID_PAIR

    for label, value, expected in (
        ("none", None, REASON_MISSING_SOURCE_EXCHANGE),
        ("empty", "", REASON_INVALID_SOURCE_EXCHANGE),
        ("padded", " bybit ", REASON_INVALID_SOURCE_EXCHANGE),
        ("long", "x" * 33, REASON_INVALID_SOURCE_EXCHANGE),
        ("mismatch", "binance", REASON_INVALID_SOURCE_EXCHANGE),
        ("case", "Bybit", REASON_INVALID_SOURCE_EXCHANGE),
    ):
        out = write_derivatives_snapshot(**_ok_kwargs(
            pair, source_exchange=value,
        ))
        assert out.outcome == OUTCOME_REJECTED, label
        assert expected in out.reasons, (label, out.reasons)

    for label, value, expected in (
        ("none", None, REASON_MISSING_SCHEMA_VERSION),
        ("wrong", "deriv-snapshot-contract-v0", REASON_INVALID_SCHEMA_VERSION),
    ):
        out = write_derivatives_snapshot(**_ok_kwargs(
            pair, schema_ingestion_version=value,
        ))
        assert out.outcome == OUTCOME_REJECTED, label
        assert expected in out.reasons, (label, out.reasons)

    for label, override, expected in (
        ("eval_none", dict(evaluation_time=None), REASON_MISSING_EVALUATION_TIME),
        ("eval_naive", dict(evaluation_time=datetime(2026, 1, 2, 12, 10)),
         REASON_INVALID_EVALUATION_TIME),
        ("eval_non_utc", dict(
            evaluation_time=datetime(
                2026, 1, 2, 15, 10, tzinfo=dt_timezone(timedelta(hours=3)),
            ),
        ), REASON_INVALID_EVALUATION_TIME),
        ("collection_none", dict(collection_timestamp=None),
         REASON_MISSING_COLLECTION_TIME),
        ("collection_naive", dict(
            collection_timestamp=datetime(2026, 1, 2, 12, 5),
        ), REASON_NAIVE_COLLECTION_TIME),
        ("collection_non_utc", dict(
            collection_timestamp=datetime(
                2026, 1, 2, 15, 5, tzinfo=dt_timezone(timedelta(hours=3)),
            ),
        ), REASON_COLLECTION_TIME_NOT_UTC),
        ("collection_future", dict(
            collection_timestamp=EVAL + timedelta(seconds=1),
        ), REASON_FUTURE_COLLECTION_TIMESTAMP),
        ("event_none", dict(event_timestamp=None), REASON_MISSING_EVENT_TIME),
        ("event_naive", dict(
            event_timestamp=datetime(2026, 1, 2, 12, 0),
        ), REASON_NAIVE_EVENT_TIME),
        ("event_non_utc", dict(
            event_timestamp=datetime(
                2026, 1, 2, 15, 0, tzinfo=dt_timezone(timedelta(hours=3)),
            ),
        ), REASON_EVENT_TIME_NOT_UTC),
        ("event_future", dict(
            event_timestamp=EVAL + timedelta(seconds=1),
        ), REASON_FUTURE_EVENT_TIMESTAMP),
    ):
        out = write_derivatives_snapshot(**_ok_kwargs(pair, **override))
        assert out.outcome == OUTCOME_REJECTED, label
        assert expected in out.reasons, (label, out.reasons)
        assert DerivativesMetric.objects.count() == 0, label

    for override in (
        dict(oi_status="ERROR", open_interest=None, open_interest_usd=None,
             reason_code=None),
        dict(oi_status="ERROR", open_interest=None, open_interest_usd=None,
             reason_code=""),
        dict(oi_status="ERROR", open_interest=None, open_interest_usd=None,
             reason_code=" padded "),
        dict(oi_status="ERROR", open_interest=None, open_interest_usd=None,
             reason_code="x" * 65),
    ):
        out = write_derivatives_snapshot(**_ok_kwargs(pair, **override))
        assert out.outcome == OUTCOME_REJECTED
        assert REASON_INVALID_REASON_CODE in out.reasons
    detail_bad = write_derivatives_snapshot(**_ok_kwargs(pair, detail=123))
    assert detail_bad.outcome == OUTCOME_REJECTED
    assert REASON_INVALID_DETAIL in detail_bad.reasons


def test_reject_invalid_values_negative_values_unexpected_nulls_and_next_funding():
    pair = _make_pair()
    before = DerivativesMetric.objects.count()
    invalid_value_cases = [
        ("oi_negative", dict(open_interest=Decimal("-1"))),
        ("oi_usd_negative", dict(open_interest_usd=Decimal("-1"))),
        ("mark_negative", dict(mark_price=Decimal("-1"))),
        ("spot_negative", dict(spot_price=Decimal("-1"))),
        ("funding_bool", dict(funding_rate=True)),
        ("funding_string", dict(funding_rate="0.0001")),
        ("funding_nan", dict(funding_rate=Decimal("NaN"))),
        ("funding_inf", dict(funding_rate=float("inf"))),
        ("predicted_nan", dict(predicted_funding_rate=Decimal("NaN"))),
        ("oi_bool", dict(open_interest=False)),
        ("oi_nan", dict(open_interest=float("nan"))),
        ("mark_inf", dict(mark_price=Decimal("Infinity"))),
        ("spot_string", dict(spot_price="100")),
    ]
    for label, overrides in invalid_value_cases:
        out = write_derivatives_snapshot(**_ok_kwargs(pair, **overrides))
        assert out.outcome == OUTCOME_REJECTED, label
        assert REASON_INVALID_VALUE in out.reasons, (label, out.reasons)

    unexpected_cases = [
        dict(funding_status="ERROR", funding_rate=Decimal("1"),
             predicted_funding_rate=None, reason_code="ERR"),
        dict(funding_status="MISSING", funding_rate=None,
             predicted_funding_rate=Decimal("1"), reason_code="NO_DATA"),
        dict(funding_status="NOT_APPLICABLE", funding_rate=None,
             predicted_funding_rate=None, next_funding_time=EVENT + timedelta(hours=1),
             reason_code="NA"),
        dict(oi_status="MISSING", open_interest=None,
             open_interest_usd=Decimal("0"), reason_code="NO_DATA"),
        dict(oi_status="NOT_APPLICABLE", open_interest=Decimal("0"),
             open_interest_usd=None, reason_code="NA"),
        dict(mark_status="ERROR", mark_price=Decimal("1"), reason_code="ERR"),
        dict(spot_status="NOT_APPLICABLE", spot_price=Decimal("0"),
             reason_code="NA"),
    ]
    for overrides in unexpected_cases:
        out = write_derivatives_snapshot(**_ok_kwargs(pair, **overrides))
        assert out.outcome == OUTCOME_REJECTED, overrides
        assert REASON_UNEXPECTED_VALUE in out.reasons, (overrides, out.reasons)
    assert DerivativesMetric.objects.count() == before

    naive_next = write_derivatives_snapshot(**_ok_kwargs(
        pair, next_funding_time=datetime(2026, 1, 2, 20, 0),
    ))
    assert naive_next.outcome == OUTCOME_REJECTED
    assert (
        "INVALID_NEXT_FUNDING_TIME" in naive_next.reasons
        or REASON_INVALID_VALUE in naive_next.reasons
    )
    non_utc_next = write_derivatives_snapshot(**_ok_kwargs(
        pair,
        next_funding_time=datetime(
            2026, 1, 2, 23, 0, tzinfo=dt_timezone(timedelta(hours=3)),
        ),
    ))
    assert non_utc_next.outcome == OUTCOME_REJECTED
    assert (
        "INVALID_NEXT_FUNDING_TIME" in non_utc_next.reasons
        or REASON_INVALID_VALUE in non_utc_next.reasons
    )
    ok_next = write_derivatives_snapshot(**_ok_kwargs(
        pair, next_funding_time=EVENT + timedelta(hours=8),
    ))
    assert ok_next.outcome == OUTCOME_ACCEPTED


def test_writer_module_imports_are_pure_and_forbidden_imports_absent():
    source = Path(dw.__file__).read_text(encoding="utf-8")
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
    forbidden_roots = {
        "ccxt", "requests", "urllib", "httpx", "aiohttp", "tasks",
        "scheduler", "scheduler_safety", "timezone",
    }
    assert not (imported_roots & forbidden_roots)
    assert "django.utils.timezone" not in imported_modules
    for forbidden in (
        "Candle", "FundingHistory", "OpenInterestHistory",
    ):
        assert all(forbidden not in module for module in imported_modules)
    assert "timezone.now" not in source
    assert "datetime.now" not in source
