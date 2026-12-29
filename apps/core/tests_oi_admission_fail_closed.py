"""Disposable fail-closed tests for F5-3B Market Intelligence OI consumer.

Uses disposable SQLite only; dotenv.load_dotenv is patched to no-op before
Django setup and configured DATABASE_PATH is asserted under the approved proof
root. Full migrations include market_data 0012. No production/restored/forensic
DB, .env, network, scheduler, collector, runtime or PAPER/LIVE access.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
import os
from pathlib import Path
import re
import sys
from unittest.mock import patch
import uuid

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

PROOF_ROOT = Path("C:/Users/user/AppData/Local/Temp/nautilus-p3-05a-proof")
RUN_ID = (
    os.environ.get("F5_3B_TEST_RUN_ID")
    or f"20261229-f5-3b-oi-mi-{uuid.uuid4().hex[:8]}"
)
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "oi_market_intelligence_fail_closed.sqlite3"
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
    OI_OVERVIEW_LOOKBACK,
    _data_quality,
    _overview,
    _overview_cards,
)
from apps.exchanges.models import ExchangeAccount, TradingPair  # noqa: E402
from apps.market_data.funding_contract import (  # noqa: E402
    APPROVED_FUNDING_SCHEMA_VERSION,
)
from apps.market_data.models import (  # noqa: E402
    Candle,
    DerivativesMetric,
    FundingHistory,
    OpenInterestHistory,
)
from apps.market_data.oi_contract import (  # noqa: E402
    APPROVED_OI_SCHEMA_VERSION,
    DERIVED_INCOMPLETE,
    DERIVED_LEGACY_UNTRUSTED,
    DERIVED_MISSING,
    DERIVED_ERROR,
    DERIVED_STALE,
    DERIVED_TRUSTED,
    NOT_AVAILABLE,
    REASON_EMPTY_SERIES,
    REASON_FUTURE_COLLECTION_TIMESTAMP,
    REASON_FUTURE_EVENT_TIMESTAMP,
    REASON_LEGACY_ROW,
    REASON_STALE_OI,
    REASON_STATUS_ERROR,
    REASON_STATUS_MISSING,
    REASON_ZERO_DENOMINATOR,
)
from apps.market_data.oi_admission import (  # noqa: E402
    DERIVED_NOT_APPLICABLE,
    DERIVED_UNAVAILABLE,
    REASON_NOT_APPLICABLE,
    REASON_READ_UNAVAILABLE,
)

NOW = datetime(2026, 1, 10, 2, 0, 0, tzinfo=dt_timezone.utc)


@pytest.fixture(scope="session", autouse=True)
def _migrate_disposable_db():
    call_command("migrate", verbosity=0, interactive=False)
    yield


@pytest.fixture(autouse=True)
def _clean_tables():
    OpenInterestHistory.objects.all().delete()
    DerivativesMetric.objects.all().delete()
    FundingHistory.objects.all().delete()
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
        name=f"F5-3B OI MI Synthetic {_counter}",
        exchange_id=exchange_id,
        is_testnet=True,
        research_only=True,
        is_active=True,
    )
    if symbol is None:
        symbol = f"F53B{_counter}/USDT:USDT"
    if base_asset is None:
        base_asset = f"F53B{_counter}"
    return TradingPair.objects.create(
        exchange=account,
        symbol=symbol,
        base_asset=base_asset,
        quote_asset="USDT",
        is_active=True,
    )


def _insert_oi_ok(pair, event, *, oi=Decimal("100.5"), usd=Decimal("10000"),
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


def _insert_oi_observation(pair, slot, status, reason_code):
    return OpenInterestHistory.objects.create(
        pair=pair,
        timestamp=slot,
        event_timestamp=None,
        collection_timestamp=slot + timedelta(minutes=5),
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


def _insert_oi_legacy(pair, event, *, oi=Decimal("0")):
    return OpenInterestHistory.objects.create(
        pair=pair,
        timestamp=event,
        open_interest=oi,
        open_interest_usd=Decimal("5000"),
        mark_price=Decimal("50"),
        source="binance_vision",
    )


def _insert_metric(pair, timestamp, *, open_interest=Decimal("999"),
                   funding_rate=Decimal("0.0005")):
    return DerivativesMetric.objects.create(
        pair=pair,
        timestamp=timestamp,
        funding_rate=funding_rate,
        open_interest=open_interest,
        open_interest_usd=Decimal("99999"),
        mark_price=Decimal("100"),
    )


def _insert_funding_ok(pair, event):
    return FundingHistory.objects.create(
        pair=pair,
        timestamp=event,
        event_timestamp=event,
        collection_timestamp=event + timedelta(minutes=5),
        rate=Decimal("0.0001"),
        interval_hours=12,
        source=pair.exchange.exchange_id,
        source_exchange=pair.exchange.exchange_id,
        status="OK",
        schema_ingestion_version=APPROVED_FUNDING_SCHEMA_VERSION,
    )


def _all_counts():
    return {
        "OpenInterestHistory": OpenInterestHistory.objects.count(),
        "DerivativesMetric": DerivativesMetric.objects.count(),
        "FundingHistory": FundingHistory.objects.count(),
        "Candle": Candle.objects.count(),
        "TradingPair": TradingPair.objects.count(),
        "ExchangeAccount": ExchangeAccount.objects.count(),
    }


def _oi_card(cards):
    return next(card for card in cards if card["label"] == "OpenInterestHistory (пары)")


def _funding_card(cards):
    return next(card for card in cards if card["label"] == "FundingHistory (пары)")


def _oi_dq(now, ov):
    items, _missing = _data_quality(now, ov, {})
    return next(item for item in items if item["name"] == "OpenInterestHistory")


def test_overview_trusted_oi_manual_flags_latest_coverage_readonly_funding_intact():
    pair = _make_pair()
    event_a = datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc)
    event_b = datetime(2026, 1, 10, 1, 0, tzinfo=dt_timezone.utc)
    _insert_oi_ok(pair, event_a, oi=Decimal("100.5"))
    _insert_oi_ok(pair, event_b, oi=Decimal("0"), usd=None, mark=None)
    _insert_funding_ok(pair, event_a)
    counts_before = _all_counts()
    with CaptureQueriesContext(connection) as captured:
        ov = _overview(NOW)
    assert ov["oi_trusted_pairs"] == 1
    assert ov["oi_pairs"] == 1
    assert ov["oi_last"] == event_b
    assert ov["oi_applicable_pairs"] == 1
    assert ov["oi_not_applicable_pairs"] == 0
    assert ov["oi_state_counts"] == {"TRUSTED": 1}
    assert ov["oi_reason_counts"] == {}
    diagnostics = ov["oi_diagnostics"]
    assert diagnostics["states"] == {"TRUSTED": 1}
    assert diagnostics["trusted_pairs"] == 1
    assert diagnostics["manual_research_only"] is True
    assert diagnostics["continuous_oi_claimed"] is False
    pair_state = diagnostics["pair_states"][0]
    assert pair_state["derived_state"] == DERIVED_TRUSTED
    assert pair_state["trusted"] is True
    assert pair_state["manual_research_only"] is True
    assert pair_state["continuous_oi_claimed"] is False
    pair_diag = pair_state["diagnostics"]
    assert pair_diag["trusted"] is True
    assert pair_diag["unique_events"] == 2
    assert pair_diag["trusted_rows"] == 2
    assert pair_diag["duplicates"] == 0
    assert pair_diag["legacy_rows"] == 0
    assert pair_diag["manual_research_only"] is True
    assert pair_diag["continuous_oi_claimed"] is False

    card = _oi_card(_overview_cards(ov, NOW))
    assert card["available"] is True
    assert card["value"] == "1"
    assert "100.0%" in card["meta"]
    assert "TRUSTED=1" in card["meta"]
    assert "manual_research_only=True" in card["meta"]
    assert "continuous_oi_claimed=False" in card["meta"]
    dq = _oi_dq(NOW, ov)
    assert dq["status"] == "FRESH"
    assert "1 / 1" in dq["coverage"]
    assert "TRUSTED=1" in dq["note"]
    assert "manual_research_only=True" in dq["note"]
    assert "continuous_oi_claimed=False" in dq["note"]
    assert dq["oi_state_counts"] == {"TRUSTED": 1}
    assert dq["manual_research_only"] is True
    assert dq["continuous_oi_claimed"] is False
    assert dq["oi_diagnostics"]["manual_research_only"] is True
    assert dq["oi_diagnostics"]["continuous_oi_claimed"] is False
    assert _all_counts() == counts_before

    # Existing FundingHistory overview remains intact.
    assert ov["funding_trusted_pairs"] == 1
    assert ov["funding_pairs"] == 1
    assert ov["funding_last"] == event_a
    assert ov["funding_state_counts"] == {"TRUSTED": 1}
    funding_card = _funding_card(_overview_cards(ov, NOW))
    assert funding_card["available"] is True
    assert funding_card["value"] == "1"
    assert "TRUSTED=1" in funding_card["meta"]

    oi_queries = [
        q["sql"].lower() for q in captured
        if "market_data_openinteresthistory" in q["sql"].lower()
    ]
    assert len(oi_queries) == 1
    assert "select" in oi_queries[0]
    assert f"limit {OI_OVERVIEW_LOOKBACK}" in oi_queries[0]
    for query in captured:
        sql = query["sql"].lower()
        assert sql.lstrip().startswith("select")
        assert not re.search(r"\b(insert|update|delete|replace)\b", sql)


def test_legacy_missing_error_stale_future_excluded_with_diagnostics():
    legacy_pair = _make_pair()
    legacy = _insert_oi_legacy(
        legacy_pair, datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc),
    )
    legacy_snapshot = (
        legacy.pk, legacy.timestamp, legacy.open_interest,
        legacy.open_interest_usd, legacy.mark_price, legacy.source,
        legacy.event_timestamp, legacy.collection_timestamp,
        legacy.source_exchange, legacy.status, legacy.schema_ingestion_version,
    )
    _insert_metric(
        legacy_pair, datetime(2026, 1, 10, 1, 0, tzinfo=dt_timezone.utc),
    )

    missing_pair = _make_pair()
    missing_row = _insert_oi_observation(
        missing_pair, datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc),
        "MISSING", "NO_DATA",
    )
    error_pair = _make_pair()
    _insert_oi_observation(
        error_pair, datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc),
        "ERROR", "READ_TIMEOUT",
    )
    stale_pair = _make_pair()
    _insert_oi_ok(
        stale_pair, datetime(2026, 1, 9, 0, 0, tzinfo=dt_timezone.utc),
        oi=Decimal("100"),
    )
    _insert_metric(
        stale_pair, datetime(2026, 1, 10, 1, 0, tzinfo=dt_timezone.utc),
    )
    future_pair = _make_pair()
    future_event = datetime(2026, 1, 11, 0, 0, tzinfo=dt_timezone.utc)
    _insert_oi_ok(future_pair, future_event, oi=Decimal("100"))

    counts_before = _all_counts()
    ov = _overview(NOW)
    assert ov["oi_trusted_pairs"] == 0
    assert ov["oi_pairs"] is None
    assert ov["oi_last"] is None
    assert ov["oi_applicable_pairs"] == 5
    assert ov["oi_not_applicable_pairs"] == 0
    assert ov["oi_state_counts"] == {
        DERIVED_LEGACY_UNTRUSTED: 1,
        DERIVED_MISSING: 1,
        DERIVED_ERROR: 1,
        DERIVED_STALE: 1,
        DERIVED_INCOMPLETE: 1,
    }
    for reason in (
        REASON_LEGACY_ROW, REASON_STATUS_MISSING, REASON_STATUS_ERROR,
        REASON_STALE_OI, REASON_FUTURE_EVENT_TIMESTAMP,
        REASON_FUTURE_COLLECTION_TIMESTAMP, REASON_ZERO_DENOMINATOR,
    ):
        assert reason in ov["oi_reason_counts"], reason
    states_by_symbol = {
        item["symbol"]: item
        for item in ov["oi_diagnostics"]["pair_states"]
    }
    assert states_by_symbol[legacy_pair.symbol]["derived_state"] == DERIVED_LEGACY_UNTRUSTED
    assert states_by_symbol[missing_pair.symbol]["derived_state"] == DERIVED_MISSING
    assert states_by_symbol[error_pair.symbol]["derived_state"] == DERIVED_ERROR
    assert states_by_symbol[stale_pair.symbol]["derived_state"] == DERIVED_STALE
    assert states_by_symbol[future_pair.symbol]["derived_state"] == DERIVED_INCOMPLETE
    card = _oi_card(_overview_cards(ov, NOW))
    assert card["available"] is False
    assert card["value"] is None
    assert "LEGACY_UNTRUSTED=1" in card["meta"]
    assert "MISSING=1" in card["meta"]
    assert "ERROR=1" in card["meta"]
    assert "STALE=1" in card["meta"]
    assert "INCOMPLETE=1" in card["meta"]
    assert "manual_research_only=True" in card["meta"]
    dq = _oi_dq(NOW, ov)
    assert dq["status"] == "UNAVAILABLE"
    assert dq["coverage"] is None
    assert "LEGACY_UNTRUSTED=1" in dq["note"]
    assert "manual_research_only=True" in dq["note"]
    assert dq["oi_state_counts"] == ov["oi_state_counts"]
    assert _all_counts() == counts_before

    legacy.refresh_from_db()
    assert (
        legacy.pk, legacy.timestamp, legacy.open_interest,
        legacy.open_interest_usd, legacy.mark_price, legacy.source,
        legacy.event_timestamp, legacy.collection_timestamp,
        legacy.source_exchange, legacy.status, legacy.schema_ingestion_version,
    ) == legacy_snapshot
    missing_row.refresh_from_db()
    assert missing_row.open_interest is None
    assert missing_row.open_interest_usd is None
    assert missing_row.mark_price is None


def test_spot_not_applicable():
    spot_pair = _make_pair(symbol="F53BSPOT/USDT", base_asset="F53BSPOT")
    _insert_metric(
        spot_pair, datetime(2026, 1, 10, 1, 0, tzinfo=dt_timezone.utc),
        open_interest=Decimal("999"),
    )
    counts_before = _all_counts()
    ov = _overview(NOW)
    assert ov["oi_trusted_pairs"] == 0
    assert ov["oi_pairs"] is None
    assert ov["oi_last"] is None
    assert ov["oi_applicable_pairs"] == 0
    assert ov["oi_not_applicable_pairs"] == 1
    assert ov["oi_state_counts"] == {DERIVED_NOT_APPLICABLE: 1}
    assert ov["oi_reason_counts"] == {REASON_NOT_APPLICABLE: 1}
    card = _oi_card(_overview_cards(ov, NOW))
    assert card["available"] is False
    assert "NOT_APPLICABLE (spot): 1" in card["meta"]
    assert "manual_research_only=True" in card["meta"]
    dq = _oi_dq(NOW, ov)
    assert dq["status"] == "UNAVAILABLE"
    assert dq["coverage"] is None
    assert "NOT_APPLICABLE" in dq["note"]
    assert dq["oi_state_counts"] == {DERIVED_NOT_APPLICABLE: 1}
    assert _all_counts() == counts_before


def test_empty_derivative_no_metric_funding_candle_fallback():
    # Empty derivative OI series with presence of other data sources only:
    # no fallback to DerivativesMetric, FundingHistory or Candle.
    empty_pair = _make_pair()
    stamp = datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc)
    _insert_metric(
        empty_pair, datetime(2026, 1, 10, 1, 0, tzinfo=dt_timezone.utc),
        open_interest=Decimal("777"),
    )
    _insert_funding_ok(empty_pair, stamp)
    Candle.objects.create(
        pair=empty_pair, timeframe="1h", timestamp=stamp,
        open=Decimal("100"), high=Decimal("110"), low=Decimal("90"),
        close=Decimal("105"), volume=Decimal("1000"),
    )
    counts_before = _all_counts()
    empty = _overview(NOW)
    assert empty["oi_trusted_pairs"] == 0
    assert empty["oi_pairs"] is None
    assert empty["oi_last"] is None
    assert empty["oi_state_counts"] == {DERIVED_INCOMPLETE: 1}
    assert REASON_EMPTY_SERIES in empty["oi_reason_counts"]
    assert REASON_ZERO_DENOMINATOR in empty["oi_reason_counts"]
    card = _oi_card(_overview_cards(empty, NOW))
    assert card["available"] is False
    assert "INCOMPLETE=1" in card["meta"]
    dq = _oi_dq(NOW, empty)
    assert dq["status"] == "UNAVAILABLE"
    assert "INCOMPLETE=1" in dq["note"]
    assert _all_counts() == counts_before
    assert OpenInterestHistory.objects.filter(pair=empty_pair).count() == 0


def test_db_read_failure_unavailable_and_consumer_exception():
    pair = _make_pair()
    _insert_oi_ok(
        pair, datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc),
        oi=Decimal("100"),
    )
    counts_before = _all_counts()
    with patch.object(
        OpenInterestHistory.objects, "filter",
        side_effect=RuntimeError("synthetic OI read failure"),
    ):
        failed = _overview(NOW)
    assert failed["oi_trusted_pairs"] == 0
    assert failed["oi_pairs"] is None
    assert failed["oi_last"] is None
    assert failed["oi_state_counts"] == {DERIVED_UNAVAILABLE: 1}
    assert failed["oi_reason_counts"] == {REASON_READ_UNAVAILABLE: 1}
    assert failed["oi_diagnostics"]["states"] == {DERIVED_UNAVAILABLE: 1}
    assert failed["oi_diagnostics"]["manual_research_only"] is True
    assert failed["oi_diagnostics"]["continuous_oi_claimed"] is False
    pair_state = failed["oi_diagnostics"]["pair_states"][0]
    assert pair_state["derived_state"] == DERIVED_UNAVAILABLE
    assert pair_state["reasons"] == [REASON_READ_UNAVAILABLE]
    dq = _oi_dq(NOW, failed)
    assert dq["status"] == "UNAVAILABLE"
    assert dq["coverage"] is None
    assert "UNAVAILABLE=1" in dq["note"]
    assert _all_counts() == counts_before

    with patch(
        "apps.core.market_intelligence.load_admitted_oi",
        side_effect=RuntimeError("consumer OI admission exception"),
    ):
        failed_consumer = _overview(NOW)
    assert failed_consumer["oi_state_counts"] == {DERIVED_UNAVAILABLE: 1}
    assert failed_consumer["oi_reason_counts"] == {REASON_READ_UNAVAILABLE: 1}
    assert failed_consumer["oi_pairs"] is None
    assert failed_consumer["oi_diagnostics"]["pair_states"][0]["reasons"] == [
        REASON_READ_UNAVAILABLE,
    ]
    assert _all_counts() == counts_before


def test_market_intelligence_view_context_preserves_oi_manual_diagnostics():
    staff = User.objects.create_user(
        "f53b_staff", password="x", is_staff=True,
    )
    pair = _make_pair()
    _insert_oi_ok(
        pair, datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc),
        oi=Decimal("100"),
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
    assert context["oi_diagnostics"]["states"] == {"TRUSTED": 1}
    assert context["oi_diagnostics"]["trusted_pairs"] == 1
    assert context["oi_diagnostics"]["manual_research_only"] is True
    assert context["oi_diagnostics"]["continuous_oi_claimed"] is False
    dq = {
        item["name"]: item for item in context["data_quality"]
    }["OpenInterestHistory"]
    assert dq["oi_state_counts"] == {"TRUSTED": 1}
    assert dq["oi_trusted_pairs"] == 1
    assert dq["manual_research_only"] is True
    assert dq["continuous_oi_claimed"] is False
    card = _oi_card(context["overview_cards"])
    assert card["available"] is True
    assert card["value"] == "1"
    assert "manual_research_only=True" in card["meta"]
    assert "continuous_oi_claimed=False" in card["meta"]
    assert _all_counts() == counts_before
