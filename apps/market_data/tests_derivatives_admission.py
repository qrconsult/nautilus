"""Disposable tests for F6-3A central read-only derivatives snapshot admission.

Uses synthetic disposable SQLite only (migrated to 0013); dotenv.load_dotenv is
patched to no-op before Django setup and configured DATABASE_PATH is asserted
under the approved proof root. No production/restored/forensic DB, .env,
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
    os.environ.get("F6_3A_DERIV_ADMISSION_TEST_RUN_ID")
    or f"20261229-f6-3a-deriv-admission-{uuid.uuid4().hex[:8]}"
)
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "derivatives_admission_tests.sqlite3"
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
from apps.market_data import derivatives_admission as da  # noqa: E402
from apps.market_data.derivatives_admission import (  # noqa: E402
    DEFAULT_ADMISSION_LOOKBACK,
    DERIVED_NOT_APPLICABLE,
    DERIVED_UNAVAILABLE,
    REASON_INVALID_ADMISSION_LOOKBACK,
    REASON_INVALID_PAIR,
    REASON_INVALID_REQUIRED_FIELDS,
    REASON_MIXED_SCOPE,
    REASON_NOT_APPLICABLE,
    REASON_READ_UNAVAILABLE,
    REASON_REQUIRED_FIELD_UNTRUSTED,
    VALID_REQUIRED_FIELDS,
    DerivativesAdmissionResult,
    DerivativesSnapshotPoint,
    admit_derivatives_records,
    load_admitted_derivatives,
)
from apps.market_data.derivatives_contract import (  # noqa: E402
    APPROVED_DERIVATIVES_SCHEMA_VERSION,
    DERIVED_ERROR,
    DERIVED_INCOMPLETE,
    DERIVED_LEGACY_UNTRUSTED,
    DERIVED_MISSING,
    DERIVED_STALE,
    DERIVED_TRUSTED,
    REASON_DUPLICATES,
    REASON_EMPTY_SERIES,
    REASON_FUTURE_COLLECTION_TIMESTAMP,
    REASON_FUTURE_EVENT_TIMESTAMP,
    REASON_INVALID_EVALUATION_TIME,
    REASON_INVALID_MAX_AGE_MINUTES,
    REASON_INVALID_SCHEMA_VERSION,
    REASON_INVALID_SOURCE_EXCHANGE,
    REASON_LEGACY_ROW,
    REASON_MISSING_EVALUATION_TIME,
    REASON_STALE_SNAPSHOT,
    REASON_STATUS_ERROR,
    REASON_STATUS_FIELD_MISMATCH,
    REASON_STATUS_MISSING,
)
from apps.market_data.models import (  # noqa: E402
    Candle,
    DerivativesMetric,
    FundingHistory,
    OpenInterestHistory,
)

EVENT = datetime(2026, 1, 10, 12, 0, 0, tzinfo=dt_timezone.utc)
COLLECTION = datetime(2026, 1, 10, 12, 5, 0, tzinfo=dt_timezone.utc)
EVAL = datetime(2026, 1, 10, 12, 10, 0, tzinfo=dt_timezone.utc)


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


def _make_pair(exchange_id: str = "bybit", symbol: str | None = None,
               base_asset: str | None = None):
    global _counter
    _counter += 1
    account = ExchangeAccount.objects.create(
        name=f"F6-3A Deriv Admission Synthetic {_counter}",
        exchange_id=exchange_id,
        is_testnet=True,
        research_only=True,
        is_active=True,
    )
    if symbol is None:
        symbol = f"F63A{_counter}/USDT:USDT"
    if base_asset is None:
        base_asset = symbol.split("/")[0]
    return TradingPair.objects.create(
        exchange=account,
        symbol=symbol,
        base_asset=base_asset,
        quote_asset="USDT",
        is_active=True,
    )


def _insert_snapshot(pair, event, *, collection=None, status="OK",
                     funding_status="OK", oi_status="OK", mark_status="OK",
                     spot_status="OK", funding_rate=Decimal("0.0001"),
                     predicted_funding_rate=Decimal("0.0002"),
                     open_interest=Decimal("100.5"),
                     open_interest_usd=Decimal("10000"),
                     mark_price=Decimal("100"), spot_price=Decimal("100"),
                     next_funding_time=None, source_exchange=None,
                     schema_ingestion_version=APPROVED_DERIVATIVES_SCHEMA_VERSION,
                     reason_code=None, detail=None):
    if source_exchange is None:
        source_exchange = pair.exchange.exchange_id
    return DerivativesMetric.objects.create(
        pair=pair,
        timestamp=event,
        event_timestamp=event,
        collection_timestamp=collection or event + timedelta(minutes=5),
        funding_rate=funding_rate,
        predicted_funding_rate=predicted_funding_rate,
        open_interest=open_interest,
        open_interest_usd=open_interest_usd,
        mark_price=mark_price,
        spot_price=spot_price,
        next_funding_time=next_funding_time,
        source_exchange=source_exchange,
        status=status,
        funding_status=funding_status,
        oi_status=oi_status,
        mark_status=mark_status,
        spot_status=spot_status,
        schema_ingestion_version=schema_ingestion_version,
        reason_code=reason_code,
        detail=detail,
    )


def _insert_observation(pair, slot, status, reason_code):
    return DerivativesMetric.objects.create(
        pair=pair,
        timestamp=slot,
        event_timestamp=None,
        collection_timestamp=slot,
        funding_rate=None,
        predicted_funding_rate=None,
        open_interest=None,
        open_interest_usd=None,
        mark_price=None,
        spot_price=None,
        source_exchange=pair.exchange.exchange_id,
        status=status,
        funding_status=status,
        oi_status=status,
        mark_status=status,
        spot_status=status,
        schema_ingestion_version=APPROVED_DERIVATIVES_SCHEMA_VERSION,
        reason_code=reason_code,
        detail="synthetic observation",
    )


def _insert_legacy(pair, event, *, funding_rate=Decimal("0"),
                   open_interest=Decimal("0")):
    return DerivativesMetric.objects.create(
        pair=pair,
        timestamp=event,
        funding_rate=funding_rate,
        open_interest=open_interest,
    )


def _synthetic(pair, **overrides):
    values = dict(
        pk=1,
        pair_id=pair.id,
        timestamp=EVENT,
        event_timestamp=EVENT,
        collection_timestamp=COLLECTION,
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
        source_exchange=pair.exchange.exchange_id,
        schema_ingestion_version=APPROVED_DERIVATIVES_SCHEMA_VERSION,
        reason_code=None,
        detail=None,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _all_counts():
    return {
        "DerivativesMetric": DerivativesMetric.objects.count(),
        "FundingHistory": FundingHistory.objects.count(),
        "OpenInterestHistory": OpenInterestHistory.objects.count(),
        "Candle": Candle.objects.count(),
    }


def test_full_ok_positive_zero_flags_read_only_and_bounded_query():
    pair = _make_pair()
    _insert_snapshot(pair, EVENT)
    second_event = EVENT + timedelta(minutes=5)
    _insert_snapshot(
        pair,
        second_event,
        collection=EVENT + timedelta(minutes=6),
        funding_rate=Decimal("0"),
        predicted_funding_rate=Decimal("0"),
        open_interest=Decimal("0"),
        open_interest_usd=Decimal("0"),
        mark_price=Decimal("0"),
        spot_price=Decimal("0"),
    )
    counts_before = _all_counts()
    with CaptureQueriesContext(connection) as captured:
        result = load_admitted_derivatives(
            pair, evaluation_time=EVAL, lookback=10,
        )
    assert result.trusted is True
    assert result.partial is False
    assert result.derived_state == DERIVED_TRUSTED
    assert result.reasons == ()
    assert result.reason_counts == {}
    assert result.is_spot_pair is False
    assert result.raw_rows == 2
    assert result.trusted_rows == 2
    assert result.partial_rows == 0
    assert result.unique_events == 2
    assert result.duplicates == 0
    assert result.legacy_rows == 0
    assert result.missing_observations == 0
    assert result.error_observations == 0
    assert result.invalid_rows == 0
    assert result.future_events == 0
    assert result.future_collections == 0
    assert result.status_counts == {"OK": 2}
    assert result.stale is False
    assert result.snapshot_age_minutes == pytest.approx(5.0)
    assert result.max_age_minutes == 15.0
    assert result.last_event_timestamp == second_event
    assert result.lookback == 10
    assert result.required_fields is None
    assert result.funding_trusted is True
    assert result.oi_trusted is True
    assert result.mark_trusted is True
    assert result.spot_trusted is True
    assert result.funding_status == "OK"
    assert result.oi_status == "OK"
    assert result.mark_status == "OK"
    assert result.spot_status == "OK"
    assert result.current_snapshot_only is True
    assert result.settled_funding_claimed is False
    assert result.continuous_oi_history_claimed is False
    assert len(result.points) == 2
    assert len(result.rows) == 2
    assert result.latest_point is result.points[-1]
    assert [point.event_timestamp for point in result.points] == [
        EVENT, second_event,
    ]
    zero_point = result.points[-1]
    assert zero_point.funding_rate == Decimal("0")
    assert zero_point.funding_rate is not None
    assert zero_point.predicted_funding_rate == Decimal("0")
    assert zero_point.open_interest == Decimal("0")
    assert zero_point.open_interest_usd == Decimal("0")
    assert zero_point.mark_price == Decimal("0")
    assert zero_point.spot_price == Decimal("0")
    for point in result.points:
        assert point.pair_id == pair.id
        assert point.metric_id is not None
        assert point.source_exchange == "bybit"
        assert point.schema_ingestion_version == APPROVED_DERIVATIVES_SCHEMA_VERSION
        assert point.current_snapshot_only is True
        assert point.settled_funding_claimed is False
        assert point.continuous_oi_history_claimed is False
    diag = result.diagnostics
    assert diag["derived_state"] == DERIVED_TRUSTED
    assert diag["trusted"] is True
    assert diag["partial"] is False
    assert diag["is_spot_pair"] is False
    assert diag["current_snapshot_only"] is True
    assert diag["settled_funding_claimed"] is False
    assert diag["continuous_oi_history_claimed"] is False
    assert diag["required_fields"] is None
    assert diag["max_age_minutes"] == 15.0
    assert _all_counts() == counts_before

    queries = [
        q["sql"].lower() for q in captured
        if "market_data_derivativesmetric" in q["sql"].lower()
    ]
    assert len(queries) == 1
    assert "select" in queries[0]
    assert "limit 10" in queries[0]
    for forbidden in ("insert", "update", "delete", "replace"):
        assert forbidden not in queries[0]

    with pytest.raises(FrozenInstanceError):
        result.trusted = False  # type: ignore[misc]
    with pytest.raises(TypeError):
        DerivativesAdmissionResult(
            pair_id=pair.id, evaluation_time=EVAL, trusted=False,
            derived_state=DERIVED_INCOMPLETE, current_snapshot_only=False,
        )  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        DerivativesSnapshotPoint(
            pair_id=pair.id, metric_id=1,
            event_timestamp=EVENT, collection_timestamp=COLLECTION,
            status="OK", funding_status="OK", oi_status="OK",
            mark_status="OK", spot_status="OK",
            funding_trusted=True, oi_trusted=True,
            mark_trusted=True, spot_trusted=True,
            settled_funding_claimed=True,
        )  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        DerivativesSnapshotPoint(
            funding_trusted=False, funding_rate=Decimal("1"),
        )

    direct = admit_derivatives_records(
        pair, list(DerivativesMetric.objects.order_by("timestamp")),
        evaluation_time=EVAL, lookback=10,
    )
    assert direct.trusted is True
    assert direct.derived_state == DERIVED_TRUSTED
    assert len(direct.points) == 2


def test_partial_admission_flags_none_and_required_fields():
    pair = _make_pair()
    _insert_snapshot(
        pair,
        EVENT,
        status="PARTIAL",
        funding_status="OK",
        oi_status="ERROR",
        mark_status="OK",
        spot_status="NOT_APPLICABLE",
        open_interest=None,
        open_interest_usd=None,
        spot_price=None,
        reason_code="OI_ERROR",
        detail="oi failed",
    )
    result = load_admitted_derivatives(pair, evaluation_time=EVAL)
    assert result.trusted is True
    assert result.partial is True
    assert result.derived_state == "PARTIAL"
    assert result.reasons == ()
    assert result.partial_rows == 1
    assert result.trusted_rows == 1
    assert result.funding_trusted is True
    assert result.oi_trusted is False
    assert result.mark_trusted is True
    assert result.spot_trusted is False
    assert result.funding_status == "OK"
    assert result.oi_status == "ERROR"
    assert result.mark_status == "OK"
    assert result.spot_status == "NOT_APPLICABLE"
    point = result.latest_point
    assert point is result.points[0]
    assert point.status == "PARTIAL"
    assert point.funding_rate == Decimal("0.0001")
    assert point.mark_price == Decimal("100")
    assert point.open_interest is None
    assert point.open_interest_usd is None
    assert point.spot_price is None
    assert point.oi_trusted is False
    assert point.spot_trusted is False
    assert point.reason_code == "OI_ERROR"

    satisfied = load_admitted_derivatives(
        pair, evaluation_time=EVAL, required_fields=("funding", "mark"),
    )
    assert satisfied.trusted is True
    assert satisfied.derived_state == "PARTIAL"
    assert satisfied.required_fields == ("funding", "mark")
    assert len(satisfied.points) == 1
    assert satisfied.latest_point is satisfied.points[0]

    unsatisfied = load_admitted_derivatives(
        pair, evaluation_time=EVAL, required_fields=("oi",),
    )
    assert unsatisfied.trusted is False
    assert unsatisfied.partial is True
    assert unsatisfied.derived_state == DERIVED_ERROR
    assert REASON_REQUIRED_FIELD_UNTRUSTED in unsatisfied.reasons
    assert REASON_REQUIRED_FIELD_UNTRUSTED in unsatisfied.reason_counts
    assert unsatisfied.oi_status == "ERROR"
    assert unsatisfied.points == ()
    assert unsatisfied.rows == ()
    assert unsatisfied.latest_point is None
    assert unsatisfied.partial_rows == 1

    missing_pair = _make_pair()
    event2 = EVENT + timedelta(minutes=1)
    _insert_snapshot(
        missing_pair,
        event2,
        collection=event2 + timedelta(minutes=1),
        status="PARTIAL",
        funding_status="OK",
        oi_status="MISSING",
        mark_status="OK",
        spot_status="OK",
        open_interest=None,
        open_interest_usd=None,
        reason_code="NO_DATA",
    )
    missing_required = load_admitted_derivatives(
        missing_pair, evaluation_time=EVAL, required_fields=("oi",),
    )
    assert missing_required.trusted is False
    assert missing_required.derived_state == DERIVED_MISSING
    assert REASON_REQUIRED_FIELD_UNTRUSTED in missing_required.reasons
    assert missing_required.points == ()


def test_spot_pairs_not_applicable_and_reject_funding_oi_ok():
    spot_pair = _make_pair(symbol="BTC/USDT", base_asset="BTC")
    _insert_snapshot(
        spot_pair,
        EVENT,
        funding_status="NOT_APPLICABLE",
        oi_status="NOT_APPLICABLE",
        funding_rate=None,
        predicted_funding_rate=None,
        open_interest=None,
        open_interest_usd=None,
        mark_price=Decimal("50000"),
        spot_price=Decimal("50000"),
    )
    for required in (("funding",), ("oi",), ("mark", "funding")):
        with CaptureQueriesContext(connection) as captured:
            not_applicable = load_admitted_derivatives(
                spot_pair, evaluation_time=EVAL, required_fields=required,
            )
        assert not_applicable.trusted is False
        assert not_applicable.is_spot_pair is True
        assert not_applicable.derived_state == DERIVED_NOT_APPLICABLE
        assert not_applicable.reasons == (REASON_NOT_APPLICABLE,)
        assert not_applicable.rows == ()
        assert not_applicable.points == ()
        assert not_applicable.raw_rows == 0
        assert len(captured) == 0

    admitted = load_admitted_derivatives(
        spot_pair, evaluation_time=EVAL, required_fields=("mark",),
    )
    assert admitted.trusted is True
    assert admitted.is_spot_pair is True
    assert admitted.derived_state == DERIVED_TRUSTED
    assert admitted.funding_trusted is False
    assert admitted.oi_trusted is False
    assert admitted.mark_trusted is True
    assert admitted.spot_trusted is True
    assert admitted.funding_status == "NOT_APPLICABLE"
    assert admitted.oi_status == "NOT_APPLICABLE"
    point = admitted.latest_point
    assert point.funding_rate is None
    assert point.predicted_funding_rate is None
    assert point.open_interest is None
    assert point.open_interest_usd is None
    assert point.mark_price == Decimal("50000")
    assert point.spot_price == Decimal("50000")
    assert point.funding_trusted is False
    assert point.oi_trusted is False

    admitted_none = load_admitted_derivatives(
        spot_pair, evaluation_time=EVAL,
    )
    assert admitted_none.trusted is True
    assert admitted_none.funding_trusted is False
    assert admitted_none.oi_trusted is False
    assert admitted_none.latest_point.funding_rate is None
    assert admitted_none.latest_point.open_interest is None
    assert admitted_none.diagnostics["funding_trusted"] is False
    assert admitted_none.diagnostics["oi_trusted"] is False

    spot_na_pair = _make_pair(symbol="ETH/USDT", base_asset="ETH")
    _insert_snapshot(
        spot_na_pair,
        EVENT,
        funding_status="NOT_APPLICABLE",
        oi_status="NOT_APPLICABLE",
        funding_rate=None,
        predicted_funding_rate=None,
        open_interest=None,
        open_interest_usd=None,
        mark_status="OK",
        mark_price=Decimal("3000"),
        spot_status="NOT_APPLICABLE",
        spot_price=None,
    )
    spot_required = load_admitted_derivatives(
        spot_na_pair, evaluation_time=EVAL, required_fields=("spot",),
    )
    assert spot_required.trusted is False
    assert spot_required.derived_state == DERIVED_NOT_APPLICABLE
    assert REASON_REQUIRED_FIELD_UNTRUSTED in spot_required.reasons
    assert spot_required.points == ()

    base_spot_kwargs = dict(
        funding_status="NOT_APPLICABLE",
        oi_status="NOT_APPLICABLE",
        funding_rate=None,
        predicted_funding_rate=None,
        open_interest=None,
        open_interest_usd=None,
        mark_price=Decimal("50000"),
        spot_price=Decimal("50000"),
    )
    for label, status_overrides in (
        ("funding_ok", dict(funding_status="OK",
                            funding_rate=Decimal("0.0001"))),
        ("oi_ok", dict(oi_status="OK",
                       open_interest=Decimal("10"),
                       open_interest_usd=Decimal("500000"))),
    ):
        pair = _make_pair(symbol="BTC/USDT", base_asset="BTC")
        kwargs = {**base_spot_kwargs, **status_overrides}
        _insert_snapshot(pair, EVENT, **kwargs)
        before = _all_counts()
        rejected = load_admitted_derivatives(pair, evaluation_time=EVAL)
        assert rejected.trusted is False, label
        assert rejected.points == () and rejected.rows == (), label
        assert rejected.invalid_rows >= 1, label
        assert REASON_STATUS_FIELD_MISMATCH in rejected.reasons, label
        assert _all_counts() == before


def test_missing_error_unavailable_empty_legacy_states_are_distinct():
    legacy_pair = _make_pair()
    legacy = _insert_legacy(legacy_pair, EVENT)
    legacy_snapshot = (
        legacy.pk, legacy.timestamp, legacy.funding_rate,
        legacy.open_interest, legacy.status, legacy.event_timestamp,
        legacy.collection_timestamp, legacy.source_exchange,
        legacy.schema_ingestion_version,
    )
    counts_before = _all_counts()
    legacy_result = load_admitted_derivatives(
        legacy_pair, evaluation_time=EVAL,
    )
    assert legacy_result.trusted is False
    assert legacy_result.derived_state == DERIVED_LEGACY_UNTRUSTED
    assert REASON_LEGACY_ROW in legacy_result.reasons
    assert legacy_result.legacy_rows == 1
    assert legacy_result.invalid_rows == 0
    assert legacy_result.rows == () and legacy_result.points == ()
    legacy.refresh_from_db()
    assert (
        legacy.pk, legacy.timestamp, legacy.funding_rate,
        legacy.open_interest, legacy.status, legacy.event_timestamp,
        legacy.collection_timestamp, legacy.source_exchange,
        legacy.schema_ingestion_version,
    ) == legacy_snapshot
    assert _all_counts() == counts_before

    missing_pair = _make_pair()
    _insert_observation(missing_pair, EVENT, "MISSING", "NO_DATA")
    missing = load_admitted_derivatives(missing_pair, evaluation_time=EVAL)
    assert missing.trusted is False
    assert missing.derived_state == DERIVED_MISSING
    assert REASON_STATUS_MISSING in missing.reasons
    assert missing.missing_observations == 1
    assert missing.error_observations == 0
    assert missing.derived_state not in (DERIVED_ERROR, DERIVED_UNAVAILABLE)
    assert missing.points == () and missing.rows == ()

    error_pair = _make_pair()
    _insert_observation(error_pair, EVENT, "ERROR", "READ_ERROR")
    error = load_admitted_derivatives(error_pair, evaluation_time=EVAL)
    assert error.trusted is False
    assert error.derived_state == DERIVED_ERROR
    assert REASON_STATUS_ERROR in error.reasons
    assert error.error_observations == 1
    assert error.missing_observations == 0
    assert error.derived_state not in (DERIVED_MISSING, DERIVED_UNAVAILABLE)
    assert error.points == () and error.rows == ()

    empty_pair = _make_pair()
    empty = load_admitted_derivatives(empty_pair, evaluation_time=EVAL)
    assert empty.trusted is False
    assert empty.derived_state == DERIVED_INCOMPLETE
    assert empty.reasons == (REASON_EMPTY_SERIES,)
    assert empty.reason_counts == {REASON_EMPTY_SERIES: 1}
    assert empty.raw_rows == 0
    assert empty.derived_state not in (DERIVED_UNAVAILABLE, DERIVED_MISSING)

    unavailable_pair = _make_pair()
    _insert_snapshot(unavailable_pair, EVENT)
    counts_before = _all_counts()
    with patch.object(
        DerivativesMetric.objects, "filter",
        side_effect=RuntimeError("synthetic derivatives read failure"),
    ):
        unavailable = load_admitted_derivatives(
            unavailable_pair, evaluation_time=EVAL,
        )
    assert unavailable.trusted is False
    assert unavailable.derived_state == DERIVED_UNAVAILABLE
    assert unavailable.reasons == (REASON_READ_UNAVAILABLE,)
    assert unavailable.reason_counts == {REASON_READ_UNAVAILABLE: 1}
    assert unavailable.derived_state not in (
        DERIVED_MISSING, DERIVED_ERROR, DERIVED_INCOMPLETE,
    )
    assert unavailable.rows == () and unavailable.points == ()
    assert _all_counts() == counts_before


def test_staleness_future_invalid_args_pair_source_schema_duplicates_and_mixed():
    pair = _make_pair()
    _insert_snapshot(pair, EVENT)
    fresh = load_admitted_derivatives(pair, evaluation_time=EVAL)
    assert fresh.trusted is True
    assert fresh.stale is False
    assert fresh.snapshot_age_minutes == pytest.approx(10.0)
    assert fresh.max_age_minutes == 15.0

    boundary = load_admitted_derivatives(
        pair, evaluation_time=EVAL, max_age_minutes=10,
    )
    assert boundary.trusted is True
    assert boundary.stale is False
    assert boundary.max_age_minutes == 10.0

    stale = load_admitted_derivatives(
        pair, evaluation_time=EVAL, max_age_minutes=5,
    )
    assert stale.trusted is False
    assert stale.stale is True
    assert stale.derived_state == DERIVED_STALE
    assert REASON_STALE_SNAPSHOT in stale.reasons
    assert stale.snapshot_age_minutes == pytest.approx(10.0)
    assert stale.max_age_minutes == 5.0
    assert stale.points == () and stale.rows == ()

    custom_fresh = load_admitted_derivatives(
        pair, evaluation_time=EVAL, max_age_minutes=20,
    )
    assert custom_fresh.trusted is True
    assert custom_fresh.max_age_minutes == 20.0

    future_pair = _make_pair()
    future_event = EVAL + timedelta(hours=1)
    future_collection = future_event + timedelta(minutes=5)
    _insert_snapshot(
        future_pair, future_event, collection=future_collection,
    )
    future = load_admitted_derivatives(future_pair, evaluation_time=EVAL)
    assert future.trusted is False
    assert future.derived_state == DERIVED_INCOMPLETE
    assert future.future_events == 1
    assert future.future_collections == 1
    assert REASON_FUTURE_EVENT_TIMESTAMP in future.reasons
    assert REASON_FUTURE_COLLECTION_TIMESTAMP in future.reasons
    assert future.points == ()

    wrong_tz = dt_timezone(timedelta(hours=3))
    for bad_eval, expected in (
        (None, REASON_MISSING_EVALUATION_TIME),
        (datetime(2026, 1, 10, 12, 10), REASON_INVALID_EVALUATION_TIME),
        (datetime(2026, 1, 10, 15, 10, tzinfo=wrong_tz),
         REASON_INVALID_EVALUATION_TIME),
    ):
        bad = admit_derivatives_records(
            pair, [_synthetic(pair)], evaluation_time=bad_eval,
        )
        assert bad.trusted is False
        assert expected in bad.reasons
        assert bad.derived_state == DERIVED_INCOMPLETE

    for bad_lookback in (True, False, 0, -1, 501, "bad"):
        bad = admit_derivatives_records(
            pair, [_synthetic(pair)], evaluation_time=EVAL,
            lookback=bad_lookback,
        )
        assert bad.trusted is False
        assert REASON_INVALID_ADMISSION_LOOKBACK in bad.reasons, bad_lookback

    for bad_age in (0, -1, True, "2", float("nan"), float("inf")):
        bad = admit_derivatives_records(
            pair, [_synthetic(pair)], evaluation_time=EVAL,
            max_age_minutes=bad_age,
        )
        assert bad.trusted is False
        assert REASON_INVALID_MAX_AGE_MINUTES in bad.reasons, bad_age

    for bad_required in (
        "funding", b"funding", ["price"], [1], ("funding", "bad"),
    ):
        bad = admit_derivatives_records(
            pair, [_synthetic(pair)], evaluation_time=EVAL,
            required_fields=bad_required,
        )
        assert bad.trusted is False, bad_required
        assert REASON_INVALID_REQUIRED_FIELDS in bad.reasons, bad_required
    assert VALID_REQUIRED_FIELDS == ("funding", "oi", "mark", "spot")
    assert DEFAULT_ADMISSION_LOOKBACK == 20

    account = ExchangeAccount.objects.create(
        name="F6-3A Unsaved Exchange", exchange_id="bybit",
        is_testnet=True, research_only=True, is_active=True,
    )
    unsaved_pair = TradingPair(
        exchange=account, symbol="F63AUNSAVED/USDT:USDT",
        base_asset="F63AUNSAVED", quote_asset="USDT",
    )
    for invalid_pair in (unsaved_pair, None, object()):
        invalid = admit_derivatives_records(
            invalid_pair,
            [_synthetic(pair)] if invalid_pair is None else [],
            evaluation_time=EVAL,
        )
        assert invalid.trusted is False
        assert REASON_INVALID_PAIR in invalid.reasons

    source_bad = admit_derivatives_records(
        pair, [_synthetic(pair, source_exchange="binance")],
        evaluation_time=EVAL,
    )
    assert source_bad.trusted is False
    assert REASON_INVALID_SOURCE_EXCHANGE in source_bad.reasons
    assert source_bad.invalid_rows >= 1
    assert source_bad.points == ()

    version_bad = admit_derivatives_records(
        pair, [_synthetic(pair, schema_ingestion_version="deriv-snapshot-contract-v0")],
        evaluation_time=EVAL,
    )
    assert version_bad.trusted is False
    assert REASON_INVALID_SCHEMA_VERSION in version_bad.reasons
    assert version_bad.points == ()

    duplicate = admit_derivatives_records(
        pair,
        [_synthetic(pair, pk=1), _synthetic(pair, pk=2)],
        evaluation_time=EVAL,
    )
    assert duplicate.trusted is False
    assert duplicate.duplicates == 1
    assert duplicate.trusted_rows == 2
    assert duplicate.unique_events == 1
    assert REASON_DUPLICATES in duplicate.reasons
    assert duplicate.derived_state == DERIVED_INCOMPLETE
    assert duplicate.points == () and duplicate.rows == ()

    other_pair = _make_pair()
    mixed = admit_derivatives_records(
        pair,
        [
            _synthetic(pair, pk=1),
            _synthetic(
                other_pair, pk=2,
                event_timestamp=EVENT + timedelta(minutes=1),
                timestamp=EVENT + timedelta(minutes=1),
                collection_timestamp=COLLECTION + timedelta(minutes=1),
            ),
        ],
        evaluation_time=EVAL,
    )
    assert mixed.trusted is False
    assert REASON_MIXED_SCOPE in mixed.reasons
    assert mixed.points == () and mixed.rows == ()
    assert mixed.invalid_rows >= 1


def test_module_is_read_only_no_forbidden_imports_or_clock_fallback():
    source = Path(da.__file__).read_text(encoding="utf-8")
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
                raise AssertionError(
                    f"write/upsert ORM call in derivatives admission: {node.func.attr}"
                )
    forbidden_roots = {
        "ccxt", "requests", "urllib", "socket", "httpx", "aiohttp",
        "apscheduler", "scheduler_safety",
    }
    roots = {module.split(".")[0] for module in imported_modules}
    assert not (roots & forbidden_roots)
    for forbidden_module in (
        "apps.market_data.services",
        "apps.market_data.tasks",
        "apps.market_data.historical_importer",
        "apps.market_data.funding_admission",
        "apps.market_data.oi_admission",
    ):
        assert forbidden_module not in imported_modules
    for forbidden in ("Candle", "FundingHistory", "OpenInterestHistory"):
        assert forbidden not in imported_names
    assert "timezone.now" not in source
    assert "datetime.now" not in source
    assert "date.today" not in source
    assert "time.time(" not in source
    assert "current_snapshot_only: bool = field(default=True, init=False)" in source
    assert "settled_funding_claimed: bool = field(default=False, init=False)" in source
    assert "continuous_oi_history_claimed: bool = field(default=False, init=False)" in source
    assert DEFAULT_ADMISSION_LOOKBACK == 20
    assert da.MAX_ADMISSION_LOOKBACK == 500
