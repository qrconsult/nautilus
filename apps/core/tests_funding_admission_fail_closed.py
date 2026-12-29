"""Disposable fail-closed tests for F4-3C Market Intelligence funding consumer.

Uses synthetic disposable SQLite only (accepted market_data 0011 schema via
full migrations); dotenv.load_dotenv is patched to no-op before Django setup
and DATABASE_PATH is asserted under the approved proof root. No production/
restored/forensic DB, .env, network, scheduler, collector, PAPER/LIVE or Git
access.
"""
from __future__ import annotations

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
    os.environ.get("F4_3C_TEST_RUN_ID")
    or f"20261228-f4-3c-mitests-{uuid.uuid4().hex[:8]}"
)
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "mi_funding_fail_closed.sqlite3"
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
from django.contrib.auth.models import User  # noqa: E402
from django.core.management import call_command  # noqa: E402
from django.db import connection  # noqa: E402
from django.test import Client, override_settings  # noqa: E402
from django.test.utils import CaptureQueriesContext, setup_test_environment  # noqa: E402

setup_test_environment()

configured_db = Path(settings.DATABASES["default"]["NAME"]).resolve()
assert configured_db == DB_PATH.resolve(), (configured_db, DB_PATH)
assert PROOF_ROOT.resolve() in configured_db.parents
assert "db.sqlite3" not in configured_db.name.lower()

from apps.core.market_intelligence import (  # noqa: E402
    FUNDING_OVERVIEW_LOOKBACK,
    _data_quality,
    _overview,
    _overview_cards,
)
from apps.exchanges.models import ExchangeAccount, TradingPair  # noqa: E402
from apps.market_data.funding_admission import FundingAdmissionResult  # noqa: E402
from apps.market_data.funding_contract import (  # noqa: E402
    APPROVED_FUNDING_SCHEMA_VERSION,
    DERIVED_INCOMPLETE,
    REASON_DUPLICATES,
    REASON_EMPTY_SERIES,
    REASON_FUTURE_TIMESTAMP,
    REASON_GAPS,
    REASON_LEGACY_ROW,
    REASON_OFF_GRID,
    REASON_STALE_FUNDING,
    REASON_STATUS_ERROR,
    REASON_STATUS_MISSING,
    REASON_ZERO_DENOMINATOR,
)
from apps.market_data.models import (  # noqa: E402
    Candle,
    DerivativesMetric,
    FundingHistory,
    OpenInterestHistory,
)

NOW = datetime(2026, 1, 10, 13, 0, 0, tzinfo=dt_timezone.utc)


@pytest.fixture(scope="session", autouse=True)
def _migrate_disposable_db():
    call_command("migrate", verbosity=0, interactive=False)
    yield


@pytest.fixture(autouse=True)
def _clean_funding_tables():
    FundingHistory.objects.all().delete()
    DerivativesMetric.objects.all().delete()
    OpenInterestHistory.objects.all().delete()
    Candle.objects.all().delete()
    TradingPair.objects.all().delete()
    ExchangeAccount.objects.all().delete()
    yield


_counter = 0


def _make_pair(exchange_id: str = "bybit", symbol: str | None = None,
               base_asset: str | None = None):
    global _counter
    _counter += 1
    account = ExchangeAccount.objects.create(
        name=f"F4-3C Synthetic {_counter}",
        exchange_id=exchange_id,
        is_testnet=True,
        research_only=True,
        is_active=True,
    )
    if symbol is None:
        symbol = f"F43C{_counter}/USDT:USDT"
    if base_asset is None:
        base_asset = f"F43C{_counter}"
    return TradingPair.objects.create(
        exchange=account,
        symbol=symbol,
        base_asset=base_asset,
        quote_asset="USDT",
        is_active=True,
    )


def _insert_trusted(pair, event, rate=Decimal("0.0001"), interval=12,
                    collection=None):
    exchange_id = pair.exchange.exchange_id
    return FundingHistory.objects.create(
        pair=pair,
        timestamp=event,
        event_timestamp=event,
        collection_timestamp=collection or event + timedelta(minutes=5),
        rate=rate,
        interval_hours=interval,
        source=exchange_id,
        source_exchange=exchange_id,
        status="OK",
        schema_ingestion_version=APPROVED_FUNDING_SCHEMA_VERSION,
    )


def _insert_legacy(pair, event, rate=Decimal("0.0005")):
    return FundingHistory.objects.create(
        pair=pair,
        timestamp=event,
        rate=rate,
        interval_hours=8,
        source="bybit",
    )


def _insert_observation(pair, slot, status, reason_code):
    return FundingHistory.objects.create(
        pair=pair,
        timestamp=slot,
        event_timestamp=None,
        collection_timestamp=slot + timedelta(minutes=5),
        rate=None,
        interval_hours=12,
        source=pair.exchange.exchange_id,
        source_exchange=None,
        status=status,
        schema_ingestion_version=None,
        reason_code=reason_code,
        detail="synthetic observation",
    )


def _insert_metric_and_oi(pair, timestamp):
    DerivativesMetric.objects.create(
        pair=pair,
        timestamp=timestamp,
        funding_rate=Decimal("0.0005"),
        open_interest=Decimal("100"),
        open_interest_usd=Decimal("10000"),
        mark_price=Decimal("100"),
    )
    OpenInterestHistory.objects.create(
        pair=pair,
        timestamp=timestamp - timedelta(hours=24),
        open_interest=Decimal("100"),
        open_interest_usd=Decimal("10000"),
        source=pair.exchange.exchange_id,
    )
    OpenInterestHistory.objects.create(
        pair=pair,
        timestamp=timestamp - timedelta(hours=1),
        open_interest=Decimal("120"),
        open_interest_usd=Decimal("12000"),
        source=pair.exchange.exchange_id,
    )


def _all_counts():
    return {
        "FundingHistory": FundingHistory.objects.count(),
        "DerivativesMetric": DerivativesMetric.objects.count(),
        "OpenInterestHistory": OpenInterestHistory.objects.count(),
        "Candle": Candle.objects.count(),
        "TradingPair": TradingPair.objects.count(),
        "ExchangeAccount": ExchangeAccount.objects.count(),
    }


def _funding_card(cards):
    return next(card for card in cards if card["label"] == "FundingHistory (пары)")


def _funding_dq(now, ov):
    items, _missing = _data_quality(now, ov, {})
    return next(item for item in items if item["name"] == "FundingHistory")


def test_overview_trusted_interval12_zero_negative_and_bounded_readonly():
    pair = _make_pair()
    _insert_trusted(
        pair, datetime(2026, 1, 9, 0, 0, tzinfo=dt_timezone.utc),
        rate=Decimal("0"), interval=12,
    )
    _insert_trusted(
        pair, datetime(2026, 1, 9, 12, 0, tzinfo=dt_timezone.utc),
        rate=Decimal("0.0008"), interval=12,
    )
    _insert_trusted(
        pair, datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc),
        rate=Decimal("-0.0002"), interval=12,
    )
    counts_before = _all_counts()
    with CaptureQueriesContext(connection) as captured:
        ov = _overview(NOW)
    assert ov["funding_trusted_pairs"] == 1
    assert ov["funding_pairs"] == 1
    assert ov["funding_last"] == datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc)
    assert ov["funding_applicable_pairs"] == 1
    assert ov["funding_not_applicable_pairs"] == 0
    assert ov["funding_state_counts"] == {"TRUSTED": 1}
    assert ov["funding_reason_counts"] == {}
    diagnostics = ov["funding_diagnostics"]
    assert diagnostics["states"] == {"TRUSTED": 1}
    assert diagnostics["trusted_pairs"] == 1
    assert diagnostics["pair_states"][0]["derived_state"] == "TRUSTED"
    assert diagnostics["pair_states"][0]["trusted"] is True
    pair_diag = diagnostics["pair_states"][0]["diagnostics"]
    assert pair_diag["unique_events"] == 3
    assert pair_diag["interval_hours"] == 12
    assert pair_diag["coverage_pct"] == 100.0
    assert pair_diag["legacy_rows"] == 0
    assert pair_diag["legacy_rows"] == 0

    card = _funding_card(_overview_cards(ov, NOW))
    assert card["available"] is True
    assert card["value"] == "1"
    assert "100.0%" in card["meta"]
    assert "TRUSTED=1" in card["meta"]

    dq = _funding_dq(NOW, ov)
    assert dq["status"] == "FRESH"
    assert "1 / 1" in dq["coverage"]
    assert "TRUSTED=1" in dq["note"]
    assert dq["funding_state_counts"] == {"TRUSTED": 1}
    assert dq["funding_diagnostics"]["states"] == {"TRUSTED": 1}
    assert _all_counts() == counts_before

    funding_queries = [
        q["sql"] for q in captured
        if "market_data_fundinghistory" in q["sql"].lower()
    ]
    assert len(funding_queries) == 1
    sql = funding_queries[0].lower()
    assert "select" in sql
    assert "limit 300" in sql
    assert f"limit {FUNDING_OVERVIEW_LOOKBACK}" in sql
    for forbidden in ("insert", "update", "delete", "replace"):
        assert forbidden not in sql


def test_overview_spot_not_applicable_and_no_metric_oi_fallback():
    spot_pair = _make_pair(symbol="F43CSPOT/USDT", base_asset="F43CSPOT")
    _insert_metric_and_oi(
        spot_pair, datetime(2026, 1, 10, 12, 0, tzinfo=dt_timezone.utc),
    )
    counts_before = _all_counts()
    ov = _overview(NOW)
    assert ov["funding_trusted_pairs"] == 0
    assert ov["funding_pairs"] is None
    assert ov["funding_last"] is None
    assert ov["funding_applicable_pairs"] == 0
    assert ov["funding_not_applicable_pairs"] == 1
    assert ov["funding_state_counts"] == {"NOT_APPLICABLE": 1}
    assert ov["funding_reason_counts"] == {"NOT_APPLICABLE": 1}
    card = _funding_card(_overview_cards(ov, NOW))
    assert card["available"] is False
    assert "NOT_APPLICABLE" in card["meta"]
    dq = _funding_dq(NOW, ov)
    assert dq["status"] == "UNAVAILABLE"
    assert dq["coverage"] is None
    assert "NOT_APPLICABLE" in dq["note"]
    assert dq["funding_state_counts"] == {"NOT_APPLICABLE": 1}
    assert _all_counts() == counts_before


def test_overview_empty_derivative_with_metric_oi_no_fallback():
    pair = _make_pair()
    _insert_metric_and_oi(
        pair, datetime(2026, 1, 10, 12, 0, tzinfo=dt_timezone.utc),
    )
    counts_before = _all_counts()
    ov = _overview(NOW)
    assert ov["funding_trusted_pairs"] == 0
    assert ov["funding_pairs"] is None
    assert ov["funding_last"] is None
    assert ov["funding_state_counts"] == {"INCOMPLETE": 1}
    assert REASON_EMPTY_SERIES in ov["funding_reason_counts"]
    assert REASON_ZERO_DENOMINATOR in ov["funding_reason_counts"]
    dq = _funding_dq(NOW, ov)
    assert dq["status"] == "UNAVAILABLE"
    assert "INCOMPLETE=1" in dq["note"]
    assert _all_counts() == counts_before


def test_overview_legacy_rows_untrusted_unchanged_and_no_zero():
    pair = _make_pair()
    legacy = _insert_legacy(
        pair, datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc),
        Decimal("0.0005"),
    )
    _insert_metric_and_oi(
        pair, datetime(2026, 1, 10, 12, 0, tzinfo=dt_timezone.utc),
    )
    snapshot = (
        legacy.pk, legacy.timestamp, legacy.rate, legacy.interval_hours,
        legacy.source, legacy.event_timestamp, legacy.collection_timestamp,
        legacy.source_exchange, legacy.status, legacy.schema_ingestion_version,
    )
    counts_before = _all_counts()
    ov = _overview(NOW)
    assert ov["funding_trusted_pairs"] == 0
    assert ov["funding_pairs"] is None
    assert ov["funding_last"] is None
    assert ov["funding_state_counts"] == {"LEGACY_UNTRUSTED": 1}
    assert REASON_LEGACY_ROW in ov["funding_reason_counts"]
    dq = _funding_dq(NOW, ov)
    assert dq["status"] == "UNAVAILABLE"
    assert dq["coverage"] is None
    assert "LEGACY_UNTRUSTED=1" in dq["note"]
    pair_diag = ov["funding_diagnostics"]["pair_states"][0]["diagnostics"]
    assert pair_diag["legacy_rows"] == 1
    legacy.refresh_from_db()
    assert (
        legacy.pk, legacy.timestamp, legacy.rate, legacy.interval_hours,
        legacy.source, legacy.event_timestamp, legacy.collection_timestamp,
        legacy.source_exchange, legacy.status, legacy.schema_ingestion_version,
    ) == snapshot
    assert _all_counts() == counts_before


def test_overview_missing_and_error_observations_states():
    missing_pair = _make_pair()
    error_pair = _make_pair()
    _insert_observation(
        missing_pair, datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc),
        "MISSING", "NO_DATA",
    )
    _insert_observation(
        error_pair, datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc),
        "ERROR", "READ_ERROR",
    )
    counts_before = _all_counts()
    ov = _overview(NOW)
    assert ov["funding_trusted_pairs"] == 0
    assert ov["funding_pairs"] is None
    assert ov["funding_last"] is None
    assert ov["funding_state_counts"] == {"MISSING": 1, "ERROR": 1}
    assert REASON_STATUS_MISSING in ov["funding_reason_counts"]
    assert REASON_STATUS_ERROR in ov["funding_reason_counts"]
    card = _funding_card(_overview_cards(ov, NOW))
    assert card["available"] is False
    assert "MISSING=1" in card["meta"]
    assert "ERROR=1" in card["meta"]
    dq = _funding_dq(NOW, ov)
    assert dq["status"] == "UNAVAILABLE"
    assert "MISSING=1" in dq["note"]
    assert "ERROR=1" in dq["note"]
    assert FundingHistory.objects.filter(
        pair__in=[missing_pair, error_pair], rate__isnull=False,
    ).count() == 0
    assert _all_counts() == counts_before


def test_overview_read_failure_unavailable_and_consumer_exception():
    pair = _make_pair()
    _insert_trusted(
        pair, datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc),
        rate=Decimal("0.0008"), interval=12,
    )
    counts_before = _all_counts()
    with patch.object(
        FundingHistory.objects, "filter",
        side_effect=RuntimeError("synthetic funding read failure"),
    ):
        failed = _overview(NOW)
    assert failed["funding_trusted_pairs"] == 0
    assert failed["funding_pairs"] is None
    assert failed["funding_last"] is None
    assert failed["funding_state_counts"] == {"UNAVAILABLE": 1}
    assert failed["funding_reason_counts"] == {"READ_UNAVAILABLE": 1}
    dq = _funding_dq(NOW, failed)
    assert dq["status"] == "UNAVAILABLE"
    assert dq["coverage"] is None
    assert "UNAVAILABLE=1" in dq["note"]
    assert failed["funding_diagnostics"]["pair_states"][0]["derived_state"] == "UNAVAILABLE"
    assert _all_counts() == counts_before

    with patch(
        "apps.core.market_intelligence.load_admitted_funding",
        side_effect=RuntimeError("consumer admission exception"),
    ):
        failed_consumer = _overview(NOW)
    assert failed_consumer["funding_state_counts"] == {"UNAVAILABLE": 1}
    assert failed_consumer["funding_pairs"] is None
    assert failed_consumer["funding_diagnostics"]["pair_states"][0]["reasons"] == [
        "READ_UNAVAILABLE",
    ]
    assert _all_counts() == counts_before


def test_overview_stale_future_offgrid_gap_and_duplicates_fail_closed():
    stale_pair = _make_pair()
    _insert_trusted(
        stale_pair, datetime(2026, 1, 7, 0, 0, tzinfo=dt_timezone.utc),
        rate=Decimal("0.0008"), interval=12,
    )
    future_pair = _make_pair()
    _insert_trusted(
        future_pair, datetime(2026, 1, 11, 0, 0, tzinfo=dt_timezone.utc),
        rate=Decimal("0.0008"), interval=12,
    )
    offgrid_pair = _make_pair()
    _insert_trusted(
        offgrid_pair, datetime(2026, 1, 10, 6, 30, tzinfo=dt_timezone.utc),
        rate=Decimal("0.0008"), interval=12,
    )
    gap_pair = _make_pair()
    _insert_trusted(
        gap_pair, datetime(2026, 1, 9, 0, 0, tzinfo=dt_timezone.utc),
        rate=Decimal("0.0001"), interval=12,
    )
    _insert_trusted(
        gap_pair, datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc),
        rate=Decimal("0.0008"), interval=12,
    )
    _insert_metric_and_oi(
        stale_pair, datetime(2026, 1, 10, 12, 0, tzinfo=dt_timezone.utc),
    )
    counts_before = _all_counts()
    ov = _overview(NOW)
    assert ov["funding_trusted_pairs"] == 0
    assert ov["funding_pairs"] is None
    assert ov["funding_last"] is None
    assert ov["funding_state_counts"] == {"STALE": 1, "INCOMPLETE": 3}
    for reason in (
        REASON_STALE_FUNDING, REASON_FUTURE_TIMESTAMP, REASON_OFF_GRID, REASON_GAPS,
    ):
        assert reason in ov["funding_reason_counts"], reason
    states_by_symbol = {
        item["symbol"]: item
        for item in ov["funding_diagnostics"]["pair_states"]
    }
    assert states_by_symbol[stale_pair.symbol]["derived_state"] == "STALE"
    assert states_by_symbol[future_pair.symbol]["derived_state"] == "INCOMPLETE"
    assert states_by_symbol[offgrid_pair.symbol]["diagnostics"]["off_grid"] is True
    gap_diag = states_by_symbol[gap_pair.symbol]["diagnostics"]
    assert gap_diag["expected_events"] == 3
    assert gap_diag["missing_events"] == 1
    assert gap_diag["coverage_pct"] < 100.0
    dq = _funding_dq(NOW, ov)
    assert dq["status"] == "UNAVAILABLE"
    assert "STALE=1" in dq["note"]
    assert "INCOMPLETE=3" in dq["note"]
    assert _all_counts() == counts_before


def test_overview_duplicates_fail_closed_and_preserve_diagnostics():
    duplicate_pair = _make_pair()
    duplicate_admission = FundingAdmissionResult(
        pair_id=duplicate_pair.id,
        evaluation_time=NOW,
        trusted=False,
        derived_state=DERIVED_INCOMPLETE,
        reasons=(REASON_DUPLICATES,),
        reason_counts={REASON_DUPLICATES: 1},
        raw_rows=2,
        trusted_rows=2,
        trusted_events=1,
        unique_events=1,
        duplicates=1,
        expected_events=1,
        missing_events=0,
        coverage_pct=100.0,
    )
    counts_before = _all_counts()
    with patch(
        "apps.core.market_intelligence.load_admitted_funding",
        return_value=duplicate_admission,
    ):
        dup_ov = _overview(NOW)
    assert dup_ov["funding_trusted_pairs"] == 0
    assert dup_ov["funding_pairs"] is None
    assert dup_ov["funding_last"] is None
    assert dup_ov["funding_state_counts"] == {"INCOMPLETE": 1}
    assert dup_ov["funding_reason_counts"] == {REASON_DUPLICATES: 1}
    dup_diag = dup_ov["funding_diagnostics"]["pair_states"][0]["diagnostics"]
    assert dup_diag["duplicates"] == 1
    assert dup_diag["trusted"] is False
    assert _all_counts() == counts_before


def test_market_intelligence_view_context_preserves_funding_diagnostics():
    staff = User.objects.create_user(
        "f43c_staff", password="x", is_staff=True,
    )
    pair = _make_pair()
    _insert_trusted(
        pair, datetime(2026, 1, 9, 12, 0, tzinfo=dt_timezone.utc),
        rate=Decimal("0.0008"), interval=12,
    )
    _insert_trusted(
        pair, datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc),
        rate=Decimal("0"), interval=12,
    )
    counts_before = _all_counts()
    client = Client()
    client.force_login(staff)
    with override_settings(ALLOWED_HOSTS=["testserver"]), patch(
        "apps.core.market_intelligence.timezone.now", return_value=NOW,
    ):
        response = client.get("/market-intelligence/")
    assert response.status_code == 200
    context = response.context
    assert context["funding_diagnostics"]["states"] == {"TRUSTED": 1}
    assert context["funding_diagnostics"]["trusted_pairs"] == 1
    dq = {
        item["name"]: item for item in context["data_quality"]
    }["FundingHistory"]
    assert dq["funding_state_counts"] == {"TRUSTED": 1}
    assert dq["funding_trusted_pairs"] == 1
    card = _funding_card(context["overview_cards"])
    assert card["available"] is True
    assert card["value"] == "1"
    assert _all_counts() == counts_before
