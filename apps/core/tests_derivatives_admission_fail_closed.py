"""Disposable fail-closed tests for F6-3B Market Intelligence derivatives consumer.

Uses disposable SQLite only; dotenv.load_dotenv is patched to no-op before
Django setup and configured DATABASE_PATH is asserted under the approved proof
root. Full migrations include market_data 0013. No production/restored/forensic
DB, .env, network, scheduler, collector, runtime or PAPER/LIVE access.
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
import inspect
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
    os.environ.get("F6_3B_TEST_RUN_ID")
    or f"20261229-f6-3b-deriv-mi-{uuid.uuid4().hex[:8]}"
)
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "derivatives_market_intelligence_fail_closed.sqlite3"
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

from apps.core import market_intelligence as mi  # noqa: E402
from apps.core.market_intelligence import (  # noqa: E402
    DERIV_OVERVIEW_LOOKBACK,
    _data_quality,
    _derivatives_overview,
    _overview,
    _overview_cards,
)
from apps.exchanges.models import ExchangeAccount, TradingPair  # noqa: E402
from apps.market_data.derivatives_admission import (  # noqa: E402
    load_admitted_derivatives,
)
from apps.market_data.derivatives_contract import (  # noqa: E402
    APPROVED_DERIVATIVES_SCHEMA_VERSION,
)
from apps.market_data.models import (  # noqa: E402
    Candle,
    DerivativesMetric,
    FundingHistory,
    OpenInterestHistory,
)

NOW = datetime(2026, 1, 10, 2, 0, 0, tzinfo=dt_timezone.utc)
EVENT_A = NOW - timedelta(minutes=10)
EVENT_B = NOW - timedelta(minutes=5)
COLLECTION_A = EVENT_A + timedelta(minutes=3)
COLLECTION_B = EVENT_B + timedelta(minutes=2)


@pytest.fixture(scope="session", autouse=True)
def _migrate_disposable_db():
    call_command("migrate", verbosity=0, interactive=False)
    yield


@pytest.fixture(autouse=True)
def _clean_tables():
    DerivativesMetric.objects.all().delete()
    OpenInterestHistory.objects.all().delete()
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
        name=f"F6-3B Derivatives MI Synthetic {_counter}",
        exchange_id=exchange_id,
        is_testnet=True,
        research_only=True,
        is_active=True,
    )
    if symbol is None:
        symbol = f"F63B{_counter}/USDT:USDT"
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
        collection_timestamp=collection or event + timedelta(minutes=2),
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


def _all_counts():
    return {
        "DerivativesMetric": DerivativesMetric.objects.count(),
        "FundingHistory": FundingHistory.objects.count(),
        "OpenInterestHistory": OpenInterestHistory.objects.count(),
        "Candle": Candle.objects.count(),
        "TradingPair": TradingPair.objects.count(),
        "ExchangeAccount": ExchangeAccount.objects.count(),
    }


def _deriv_card(cards):
    return next(
        card for card in cards if card["label"] == "DerivativesMetric (пары)"
    )


def _deriv_dq(now, ov):
    items, _missing = _data_quality(now, ov, {})
    return next(item for item in items if item["name"] == "DerivativesMetric")


def test_legacy_only_rows_untrusted_never_counted_as_covered():
    pair = _make_pair()
    legacy = _insert_legacy(pair, EVENT_A)
    legacy_snapshot = (
        legacy.pk, legacy.timestamp, legacy.funding_rate,
        legacy.open_interest, legacy.status, legacy.event_timestamp,
        legacy.collection_timestamp, legacy.source_exchange,
        legacy.schema_ingestion_version,
    )
    counts_before = _all_counts()
    ov = _overview(NOW)
    assert ov["deriv_pairs"] is None
    assert ov["deriv_trusted_pairs"] == 0
    assert ov["deriv_partial_pairs"] == 0
    assert ov["deriv_full_trusted_pairs"] == 0
    assert ov["deriv_last"] is None
    assert ov["deriv_total_pairs"] == 1
    assert ov["deriv_spot_pairs"] == 0
    assert ov["deriv_perp_pairs"] == 1
    assert ov["deriv_field_trusted_counts"] == {
        "funding": 0, "oi": 0, "mark": 0, "spot": 0,
    }
    assert ov["deriv_state_counts"] == {"LEGACY_UNTRUSTED": 1}
    assert ov["deriv_reason_counts"].get("LEGACY_ROW") == 1
    diagnostics = ov["derivatives_diagnostics"]
    assert diagnostics["trusted_pairs"] == 0
    assert diagnostics["states"] == {"LEGACY_UNTRUSTED": 1}
    assert diagnostics["current_snapshot_only"] is True
    assert diagnostics["settled_funding_claimed"] is False
    assert diagnostics["continuous_oi_history_claimed"] is False
    pair_state = diagnostics["pair_states"][0]
    assert pair_state["derived_state"] == "LEGACY_UNTRUSTED"
    assert pair_state["trusted"] is False
    assert pair_state["current_snapshot_only"] is True
    assert pair_state["settled_funding_claimed"] is False
    assert pair_state["continuous_oi_history_claimed"] is False
    assert pair_state["diagnostics"]["current_snapshot_only"] is True
    assert pair_state["diagnostics"]["settled_funding_claimed"] is False
    assert pair_state["diagnostics"]["continuous_oi_history_claimed"] is False
    card = _deriv_card(_overview_cards(ov, NOW))
    assert card["available"] is False
    assert card["value"] is None
    assert "current_snapshot_only=True" in card["meta"]
    assert "settled_funding_claimed=False" in card["meta"]
    assert "continuous_oi_history_claimed=False" in card["meta"]
    dq = _deriv_dq(NOW, ov)
    assert dq["status"] == "UNAVAILABLE"
    assert dq["coverage"] is None
    assert "current_snapshot_only=True" in dq["note"]
    assert dq["current_snapshot_only"] is True
    assert dq["settled_funding_claimed"] is False
    assert dq["continuous_oi_history_claimed"] is False
    legacy.refresh_from_db()
    assert (
        legacy.pk, legacy.timestamp, legacy.funding_rate,
        legacy.open_interest, legacy.status, legacy.event_timestamp,
        legacy.collection_timestamp, legacy.source_exchange,
        legacy.schema_ingestion_version,
    ) == legacy_snapshot
    assert _all_counts() == counts_before


def test_trusted_full_ok_and_partial_counts_flags_cards_dq_view_readonly():
    full_pair = _make_pair()
    _insert_snapshot(
        full_pair,
        EVENT_A,
        collection=COLLECTION_A,
        funding_rate=Decimal("0.0001"),
        open_interest=Decimal("100.5"),
        mark_price=Decimal("100"),
        spot_price=Decimal("100"),
    )
    partial_pair = _make_pair()
    _insert_snapshot(
        partial_pair,
        EVENT_B,
        collection=COLLECTION_B,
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
    counts_before = _all_counts()
    with CaptureQueriesContext(connection) as captured:
        ov = _overview(NOW)
    assert ov["deriv_pairs"] == 2
    assert ov["deriv_trusted_pairs"] == 2
    assert ov["deriv_partial_pairs"] == 1
    assert ov["deriv_full_trusted_pairs"] == 1
    assert ov["deriv_last"] == EVENT_B
    assert ov["deriv_total_pairs"] == 2
    assert ov["deriv_spot_pairs"] == 0
    assert ov["deriv_perp_pairs"] == 2
    assert ov["deriv_field_trusted_counts"] == {
        "funding": 2, "oi": 1, "mark": 2, "spot": 1,
    }
    assert ov["deriv_state_counts"] == {"TRUSTED": 1, "PARTIAL": 1}
    diagnostics = ov["derivatives_diagnostics"]
    assert diagnostics["trusted_pairs"] == 2
    assert diagnostics["partial_pairs"] == 1
    assert diagnostics["full_trusted_pairs"] == 1
    assert diagnostics["total_pairs"] == 2
    assert diagnostics["spot_pairs"] == 0
    assert diagnostics["perp_pairs"] == 2
    assert diagnostics["field_trusted_counts"] == {
        "funding": 2, "oi": 1, "mark": 2, "spot": 1,
    }
    assert diagnostics["states"] == {"TRUSTED": 1, "PARTIAL": 1}
    assert diagnostics["lookback"] == DERIV_OVERVIEW_LOOKBACK == 20
    assert diagnostics["evaluation_time"] == NOW.isoformat()
    assert diagnostics["current_snapshot_only"] is True
    assert diagnostics["settled_funding_claimed"] is False
    assert diagnostics["continuous_oi_history_claimed"] is False
    states_by_symbol = {
        item["symbol"]: item for item in diagnostics["pair_states"]
    }
    full_state = states_by_symbol[full_pair.symbol]
    assert full_state["derived_state"] == "TRUSTED"
    assert full_state["trusted"] is True
    assert full_state["partial"] is False
    assert full_state["current_snapshot_only"] is True
    assert full_state["settled_funding_claimed"] is False
    assert full_state["continuous_oi_history_claimed"] is False
    assert full_state["last_event_timestamp"] == EVENT_A.isoformat()
    full_diag = full_state["diagnostics"]
    assert full_diag["trusted"] is True
    assert full_diag["partial"] is False
    assert full_diag["funding_trusted"] is True
    assert full_diag["oi_trusted"] is True
    assert full_diag["mark_trusted"] is True
    assert full_diag["spot_trusted"] is True
    assert full_diag["raw_rows"] == 1
    assert full_diag["trusted_rows"] == 1
    assert full_diag["current_snapshot_only"] is True
    assert full_diag["settled_funding_claimed"] is False
    assert full_diag["continuous_oi_history_claimed"] is False
    partial_state = states_by_symbol[partial_pair.symbol]
    assert partial_state["derived_state"] == "PARTIAL"
    assert partial_state["trusted"] is True
    assert partial_state["partial"] is True
    assert partial_state["last_event_timestamp"] == EVENT_B.isoformat()
    partial_diag = partial_state["diagnostics"]
    assert partial_diag["partial"] is True
    assert partial_diag["funding_trusted"] is True
    assert partial_diag["oi_trusted"] is False
    assert partial_diag["mark_trusted"] is True
    assert partial_diag["spot_trusted"] is False
    assert partial_diag["oi_status"] == "ERROR"
    assert partial_diag["spot_status"] == "NOT_APPLICABLE"
    assert partial_diag["partial_rows"] == 1
    assert partial_diag["current_snapshot_only"] is True
    assert partial_diag["settled_funding_claimed"] is False
    assert partial_diag["continuous_oi_history_claimed"] is False
    assert _all_counts() == counts_before

    for query in captured:
        sql = query["sql"].lower()
        assert sql.lstrip().startswith("select")
        assert not re.search(r"\b(insert|update|delete|replace)\b", sql)

    card = _deriv_card(_overview_cards(ov, NOW))
    assert card["available"] is True
    assert card["value"] == "2"
    assert "100.0%" in card["meta"]
    assert str(EVENT_B) in card["meta"]
    assert "FRESH" in card["meta"]
    assert "current_snapshot_only=True" in card["meta"]
    assert "settled_funding_claimed=False" in card["meta"]
    assert "continuous_oi_history_claimed=False" in card["meta"]
    assert "PARTIAL=1" in card["meta"]
    assert "TRUSTED=1" in card["meta"]
    assert "partial: 1" in card["meta"]

    dq = _deriv_dq(NOW, ov)
    assert dq["status"] == "FRESH"
    assert dq["coverage"] == "2 / 2 пар (100.0%)"
    assert "current_snapshot_only=True; settled_funding_claimed=False; " \
           "continuous_oi_history_claimed=False" in dq["note"]
    assert "PARTIAL=1" in dq["note"]
    assert "TRUSTED=1" in dq["note"]
    assert "partial: 1" in dq["note"]
    assert dq["deriv_trusted_pairs"] == 2
    assert dq["deriv_partial_pairs"] == 1
    assert dq["deriv_pairs"] == 2
    assert dq["deriv_total_pairs"] == 2
    assert dq["deriv_spot_pairs"] == 0
    assert dq["deriv_perp_pairs"] == 2
    assert dq["deriv_field_trusted_counts"] == {
        "funding": 2, "oi": 1, "mark": 2, "spot": 1,
    }
    assert dq["deriv_state_counts"] == {"TRUSTED": 1, "PARTIAL": 1}
    assert dq["derivatives_diagnostics"] is diagnostics
    assert dq["current_snapshot_only"] is True
    assert dq["settled_funding_claimed"] is False
    assert dq["continuous_oi_history_claimed"] is False

    staff = User.objects.create_user(
        "f63b_staff", password="x", is_staff=True,
    )
    client = Client()
    client.force_login(staff)
    with override_settings(ALLOWED_HOSTS=["testserver"]), patch(
        "apps.core.market_intelligence.timezone.now", return_value=NOW,
    ):
        response = client.get("/market-intelligence/")
    assert response.status_code == 200
    context = response.context
    view_diag = context["derivatives_diagnostics"]
    assert view_diag["trusted_pairs"] == 2
    assert view_diag["partial_pairs"] == 1
    assert view_diag["full_trusted_pairs"] == 1
    assert view_diag["states"] == {"TRUSTED": 1, "PARTIAL": 1}
    assert view_diag["field_trusted_counts"] == {
        "funding": 2, "oi": 1, "mark": 2, "spot": 1,
    }
    assert view_diag["current_snapshot_only"] is True
    assert view_diag["settled_funding_claimed"] is False
    assert view_diag["continuous_oi_history_claimed"] is False
    view_dq = {
        item["name"]: item for item in context["data_quality"]
    }["DerivativesMetric"]
    assert view_dq["deriv_trusted_pairs"] == 2
    assert view_dq["deriv_partial_pairs"] == 1
    assert view_dq["current_snapshot_only"] is True
    assert view_dq["settled_funding_claimed"] is False
    assert view_dq["continuous_oi_history_claimed"] is False
    view_card = _deriv_card(context["overview_cards"])
    assert "current_snapshot_only=True" in view_card["meta"]
    assert "settled_funding_claimed=False" in view_card["meta"]
    assert "continuous_oi_history_claimed=False" in view_card["meta"]
    assert _all_counts() == counts_before


def test_spot_mark_snapshot_alongside_derivative_no_zero_fabrication():
    deriv_pair = _make_pair()
    _insert_snapshot(
        deriv_pair,
        EVENT_A,
        collection=COLLECTION_A,
        funding_rate=Decimal("0.0001"),
        open_interest=Decimal("100.5"),
        mark_price=Decimal("100"),
        spot_price=Decimal("100"),
    )
    spot_pair = _make_pair(symbol="BTC/USDT", base_asset="BTC")
    _insert_snapshot(
        spot_pair,
        EVENT_B,
        collection=COLLECTION_B,
        funding_status="NOT_APPLICABLE",
        oi_status="NOT_APPLICABLE",
        funding_rate=None,
        predicted_funding_rate=None,
        open_interest=None,
        open_interest_usd=None,
        mark_status="OK",
        mark_price=Decimal("50000"),
        spot_status="OK",
        spot_price=Decimal("50000"),
    )
    admission = load_admitted_derivatives(spot_pair, evaluation_time=NOW)
    assert admission.trusted is True
    assert admission.is_spot_pair is True
    assert admission.funding_trusted is False
    assert admission.oi_trusted is False
    assert admission.mark_trusted is True
    assert admission.spot_trusted is True
    spot_point = admission.latest_point
    assert spot_point.funding_rate is None
    assert spot_point.predicted_funding_rate is None
    assert spot_point.open_interest is None
    assert spot_point.open_interest_usd is None
    assert spot_point.mark_price == Decimal("50000")
    assert spot_point.spot_price == Decimal("50000")

    ov = _overview(NOW)
    assert ov["deriv_trusted_pairs"] == 2
    assert ov["deriv_partial_pairs"] == 0
    assert ov["deriv_full_trusted_pairs"] == 2
    assert ov["deriv_total_pairs"] == 2
    assert ov["deriv_spot_pairs"] == 1
    assert ov["deriv_perp_pairs"] == 1
    assert ov["deriv_field_trusted_counts"] == {
        "funding": 1, "oi": 1, "mark": 2, "spot": 2,
    }
    diagnostics = ov["derivatives_diagnostics"]
    assert diagnostics["spot_pairs"] == 1
    assert diagnostics["perp_pairs"] == 1
    pair_states = {
        item["symbol"]: item for item in diagnostics["pair_states"]
    }
    spot_state = pair_states["BTC/USDT"]
    assert spot_state["is_spot_pair"] is True
    assert spot_state["derived_state"] == "TRUSTED"
    assert spot_state["trusted"] is True
    spot_diag = spot_state["diagnostics"]
    assert spot_diag["is_spot_pair"] is True
    assert spot_diag["funding_trusted"] is False
    assert spot_diag["oi_trusted"] is False
    assert spot_diag["mark_trusted"] is True
    assert spot_diag["spot_trusted"] is True
    assert spot_diag["funding_status"] == "NOT_APPLICABLE"
    assert spot_diag["oi_status"] == "NOT_APPLICABLE"
    card = _deriv_card(_overview_cards(ov, NOW))
    assert card["available"] is True
    assert card["value"] == "2"
    assert "spot: 1" in card["meta"]
    dq = _deriv_dq(NOW, ov)
    assert "spot: 1" in dq["note"]
    assert dq["deriv_spot_pairs"] == 1
    assert dq["deriv_perp_pairs"] == 1


def test_missing_error_stale_empty_and_unavailable_states_distinct():
    missing_pair = _make_pair()
    _insert_observation(missing_pair, EVENT_B, "MISSING", "NO_DATA")
    error_pair = _make_pair()
    _insert_observation(error_pair, EVENT_B, "ERROR", "READ_ERROR")
    stale_pair = _make_pair()
    stale_event = NOW - timedelta(minutes=30)
    _insert_snapshot(
        stale_pair,
        stale_event,
        collection=stale_event + timedelta(minutes=5),
    )
    empty_pair = _make_pair()
    ov = _overview(NOW)
    assert ov["deriv_trusted_pairs"] == 0
    assert ov["deriv_pairs"] is None
    assert ov["deriv_partial_pairs"] == 0
    assert ov["deriv_full_trusted_pairs"] == 0
    assert ov["deriv_last"] is None
    assert ov["deriv_total_pairs"] == 4
    assert ov["deriv_field_trusted_counts"] == {
        "funding": 0, "oi": 0, "mark": 0, "spot": 0,
    }
    assert ov["deriv_state_counts"] == {
        "MISSING": 1, "ERROR": 1, "STALE": 1, "INCOMPLETE": 1,
    }
    diagnostics = ov["derivatives_diagnostics"]
    assert diagnostics["trusted_pairs"] == 0
    assert diagnostics["states"] == {
        "MISSING": 1, "ERROR": 1, "STALE": 1, "INCOMPLETE": 1,
    }
    pair_states = {
        item["symbol"]: item for item in diagnostics["pair_states"]
    }
    assert pair_states[missing_pair.symbol]["derived_state"] == "MISSING"
    assert pair_states[error_pair.symbol]["derived_state"] == "ERROR"
    assert pair_states[stale_pair.symbol]["derived_state"] == "STALE"
    assert pair_states[empty_pair.symbol]["derived_state"] == "INCOMPLETE"
    for state in pair_states.values():
        assert state["trusted"] is False
        assert state["diagnostics"]["trusted"] is False
        assert state["diagnostics"]["current_snapshot_only"] is True
        assert state["diagnostics"]["settled_funding_claimed"] is False
        assert state["diagnostics"]["continuous_oi_history_claimed"] is False
    assert diagnostics["reasons"].get("STATUS_MISSING") == 1
    assert diagnostics["reasons"].get("STATUS_ERROR") == 1
    assert diagnostics["reasons"].get("STALE_SNAPSHOT") == 1
    assert diagnostics["reasons"].get("EMPTY_SERIES") == 1
    card = _deriv_card(_overview_cards(ov, NOW))
    assert card["available"] is False
    assert card["value"] is None
    assert "MISSING=1" in card["meta"]
    assert "ERROR=1" in card["meta"]
    assert "STALE=1" in card["meta"]
    assert "INCOMPLETE=1" in card["meta"]

    # Pair-list failure: explicit overview-level UNAVAILABLE.
    with patch.object(
        TradingPair.objects, "select_related",
        side_effect=RuntimeError("synthetic pair list failure"),
    ):
        failed_list = _derivatives_overview(NOW)
    assert failed_list["deriv_pairs"] is None
    assert failed_list["deriv_trusted_pairs"] == 0
    assert failed_list["deriv_partial_pairs"] == 0
    assert failed_list["deriv_full_trusted_pairs"] == 0
    assert failed_list["deriv_last"] is None
    assert failed_list["deriv_total_pairs"] is None
    assert failed_list["deriv_spot_pairs"] is None
    assert failed_list["deriv_perp_pairs"] is None
    assert failed_list["deriv_field_trusted_counts"] == {}
    assert failed_list["deriv_state_counts"] == {"UNAVAILABLE": 1}
    assert failed_list["deriv_reason_counts"] == {"READ_UNAVAILABLE": 1}
    failed_diag = failed_list["derivatives_diagnostics"]
    assert failed_diag["derived_state"] == "UNAVAILABLE"
    assert failed_diag["trusted"] is False
    assert failed_diag["reasons"] == ["READ_UNAVAILABLE"]
    assert failed_diag["states"] == {"UNAVAILABLE": 1}
    assert failed_diag["pair_states"] == []
    assert failed_diag["lookback"] == DERIV_OVERVIEW_LOOKBACK
    assert failed_diag["evaluation_time"] == NOW.isoformat()
    assert failed_diag["current_snapshot_only"] is True
    assert failed_diag["settled_funding_claimed"] is False
    assert failed_diag["continuous_oi_history_claimed"] is False

def test_per_pair_admission_exception_unavailable_distinct():
    only_pair = _make_pair()
    _insert_snapshot(only_pair, EVENT_B, collection=COLLECTION_B)
    with patch.object(
        mi, "load_admitted_derivatives",
        side_effect=RuntimeError("synthetic per-pair admission failure"),
    ):
        failed_pair = _derivatives_overview(NOW)
    assert failed_pair["deriv_pairs"] is None
    assert failed_pair["deriv_trusted_pairs"] == 0
    assert failed_pair["deriv_partial_pairs"] == 0
    assert failed_pair["deriv_full_trusted_pairs"] == 0
    assert failed_pair["deriv_last"] is None
    assert failed_pair["deriv_total_pairs"] == 1
    assert failed_pair["deriv_state_counts"] == {"UNAVAILABLE": 1}
    assert failed_pair["deriv_reason_counts"] == {"READ_UNAVAILABLE": 1}
    pair_state = failed_pair["derivatives_diagnostics"]["pair_states"][0]
    assert pair_state["derived_state"] == "UNAVAILABLE"
    assert pair_state["trusted"] is False
    assert pair_state["partial"] is False
    assert pair_state["reasons"] == ["READ_UNAVAILABLE"]
    assert pair_state["current_snapshot_only"] is True
    assert pair_state["settled_funding_claimed"] is False
    assert pair_state["continuous_oi_history_claimed"] is False
    pair_diag = pair_state["diagnostics"]
    assert pair_diag["derived_state"] == "UNAVAILABLE"
    assert pair_diag["trusted"] is False
    assert pair_diag["reasons"] == ["READ_UNAVAILABLE"]
    assert pair_diag["current_snapshot_only"] is True
    assert pair_diag["settled_funding_claimed"] is False
    assert pair_diag["continuous_oi_history_claimed"] is False
    assert pair_diag["lookback"] == DERIV_OVERVIEW_LOOKBACK
    failed_card = _deriv_card(_overview_cards(failed_pair, NOW))
    assert failed_card["available"] is False
    assert "UNAVAILABLE" in failed_card["meta"]
    assert "current_snapshot_only=True" in failed_card["meta"]
    failed_dq = _deriv_dq(NOW, failed_pair)
    assert failed_dq["status"] == "UNAVAILABLE"
    assert "UNAVAILABLE=1" in failed_dq["note"]
    assert failed_dq["current_snapshot_only"] is True
    assert failed_dq["settled_funding_claimed"] is False
    assert failed_dq["continuous_oi_history_claimed"] is False


def test_source_ast_guard_no_direct_derivatives_metric_or_fallbacks():
    source = Path(mi.__file__).read_text(encoding="utf-8")
    assert "DerivativesMetric.objects" not in source
    assert "load_admitted_derivatives" in source
    tree = ast.parse(source)
    model_imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "apps.market_data.models":
            for alias in node.names:
                model_imports.add(alias.name)
    assert "DerivativesMetric" not in model_imports
    overview_source = inspect.getsource(mi._derivatives_overview)
    for forbidden in (
        "DerivativesMetric.objects", "FundingHistory", "OpenInterestHistory",
        "Candle",
    ):
        assert forbidden not in overview_source
    assert "DERIV_OVERVIEW_LOOKBACK = 20" in source
