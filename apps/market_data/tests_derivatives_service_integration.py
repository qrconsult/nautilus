"""Disposable/mocked tests for F6-2 DerivativesMetric writer service integration.

Uses synthetic disposable SQLite only (migrated to 0013); dotenv.load_dotenv is
patched to no-op before Django setup and configured DATABASE_PATH is asserted
under the approved proof root. All network/exchange inputs are mocked; zero
real network calls, no production/restored/forensic DB, .env, scheduler,
collector, PAPER/LIVE or Git access.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
import os
from pathlib import Path
import sys
from unittest.mock import MagicMock, patch
import uuid

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

PROOF_ROOT = Path("C:/Users/user/AppData/Local/Temp/nautilus-p3-05a-proof")
RUN_ID = (
    os.environ.get("F6_2_DERIV_INTEGRATION_TEST_RUN_ID")
    or f"20261229-f6-2-deriv-integration-{uuid.uuid4().hex[:8]}"
)
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "derivatives_service_integration_tests.sqlite3"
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
from django.test import override_settings  # noqa: E402

configured_db = Path(settings.DATABASES["default"]["NAME"]).resolve()
assert configured_db == DB_PATH.resolve(), (configured_db, DB_PATH)
assert PROOF_ROOT.resolve() in configured_db.parents
assert "db.sqlite3" not in configured_db.name.lower()

from apps.exchanges.models import ExchangeAccount, TradingPair  # noqa: E402
from apps.market_data import derivatives_writer  # noqa: E402
from apps.market_data.derivatives_contract import (  # noqa: E402
    APPROVED_DERIVATIVES_SCHEMA_VERSION,
    REASON_INVALID_SOURCE_EXCHANGE,
    REASON_MISSING_EVENT_TIME,
)
from apps.market_data.derivatives_writer import (  # noqa: E402
    OUTCOME_ACCEPTED,
    OUTCOME_OBSERVATION,
    OUTCOME_PARTIAL,
    OUTCOME_REJECTED,
    DerivativesWriteOutcome,
)
from apps.market_data.models import (  # noqa: E402
    Candle,
    DerivativesMetric,
    FundingHistory,
    OpenInterestHistory,
)
from apps.market_data.services import CryptoCollector  # noqa: E402

EVENT = datetime(2026, 1, 2, 12, 0, 0, tzinfo=dt_timezone.utc)
COLLECTION = datetime(2026, 1, 2, 12, 30, 0, tzinfo=dt_timezone.utc)
EVAL = datetime(2026, 1, 2, 13, 0, 0, tzinfo=dt_timezone.utc)


@pytest.fixture(scope="session", autouse=True)
def _migrate_disposable_db():
    call_command(
        "migrate", "market_data",
        "0013_derivativesmetric_snapshot_contract_package_a",
        verbosity=0, interactive=False,
    )
    yield


@pytest.fixture(autouse=True)
def _clean_tables():
    DerivativesMetric.objects.all().delete()
    FundingHistory.objects.all().delete()
    OpenInterestHistory.objects.all().delete()
    Candle.objects.all().delete()
    yield


_counter = 0


def _make_account(exchange_id: str = "bybit"):
    global _counter
    _counter += 1
    return ExchangeAccount.objects.create(
        name=f"F6-2 Integration Synthetic {_counter}",
        exchange_id=exchange_id,
        is_testnet=True,
        research_only=True,
        is_active=True,
    )


def _collector(exchange_id: str, account):
    return CryptoCollector(exchange_id, account)


def test_flag_off_default_preserves_legacy_derivatives_behavior():
    account = _make_account("bybit")
    collector = _collector("bybit", account)
    symbol = "F62LEGACY/USDT"
    snapshot_row = {
        "price": None,
        "funding_rate": None,
        "open_interest": None,
        "open_interest_usd": None,
        "next_funding_time": None,
    }
    with patch.object(
        collector, "is_derivative", return_value=False,
    ), patch.object(
        derivatives_writer,
        "write_derivatives_snapshot",
        side_effect=AssertionError("contract writer must not run when flag is off"),
    ):
        metric = collector.fetch_and_save_derivatives(
            symbol, account=account, snapshot_row=snapshot_row,
            evaluation_time=EVAL, collection_timestamp=COLLECTION,
            event_timestamp=EVENT,
        )
    assert isinstance(metric, DerivativesMetric)
    assert not isinstance(metric, DerivativesWriteOutcome)
    row = DerivativesMetric.objects.get(pk=metric.pk)
    assert row.timestamp is not None
    # Legacy flag-off path keeps its silent Decimal('0.0') coercions and
    # legacy NULL contract columns.
    assert row.funding_rate == Decimal("0.0")
    assert row.mark_price == Decimal("0.0")
    assert row.open_interest == Decimal("0.0")
    assert row.open_interest_usd == Decimal("0.0")
    assert row.spot_price is None
    assert row.status is None
    assert row.funding_status is None
    assert row.oi_status is None
    assert row.mark_status is None
    assert row.spot_status is None
    assert row.event_timestamp is None
    assert row.collection_timestamp is None
    assert row.source_exchange is None
    assert row.schema_ingestion_version is None
    assert DerivativesMetric.objects.count() == 1


def test_flag_on_missing_or_invalid_explicit_times_fail_closed_no_row():
    account = _make_account("bybit")
    collector = _collector("bybit", account)
    symbol = "F62FAIL/USDT:USDT"
    bad_cases = [
        {},
        {"evaluation_time": EVAL},
        {"collection_timestamp": COLLECTION},
        {"evaluation_time": EVAL.replace(tzinfo=None),
         "collection_timestamp": COLLECTION},
        {"evaluation_time": EVAL,
         "collection_timestamp": COLLECTION.replace(tzinfo=None)},
        {"evaluation_time": EVAL.astimezone(dt_timezone(timedelta(hours=3))),
         "collection_timestamp": COLLECTION},
        {"evaluation_time": EVAL,
         "collection_timestamp": COLLECTION.astimezone(
             dt_timezone(timedelta(hours=3)),
         )},
    ]
    with override_settings(MDF_DERIV_WRITER_INTEGRATION_ENABLED=True), patch.object(
        collector, "is_derivative",
        side_effect=AssertionError("must fail before fetch/pair resolution"),
    ):
        for kwargs in bad_cases:
            with pytest.raises(ValueError):
                collector.fetch_and_save_derivatives(
                    symbol, account=account, event_timestamp=EVENT, **kwargs,
                )
    assert DerivativesMetric.objects.count() == 0
    assert TradingPair.objects.filter(symbol=symbol).count() == 0


def test_flag_on_derivative_full_ok_network_no_backfill_no_timezone_now():
    account = _make_account("bybit")
    collector = _collector("bybit", account)
    symbol = "BTC/USDT:USDT"
    client = MagicMock()
    next_funding = EVAL + timedelta(hours=8)
    client.fetch_funding_rate.return_value = {
        "fundingRate": "0.0001",
        "markPrice": "100",
        "nextFundingRate": "0.0002",
        "nextFundingTimestamp": int(next_funding.timestamp() * 1000),
    }
    client.fetch_open_interest.return_value = {
        "openInterestAmount": "100.5",
        "openInterestValue": "10000",
    }
    with override_settings(MDF_DERIV_WRITER_INTEGRATION_ENABLED=True), patch.object(
        collector, "is_derivative", return_value=True,
    ), patch.object(
        collector, "_public_exchange_for", return_value=(client, "bybit"),
    ), patch.object(
        collector, "fetch_spot_price", return_value=Decimal("99.5"),
    ), patch.object(
        collector, "backfill_funding_for_pair",
    ) as backfill_mock:
        outcome = collector.fetch_and_save_derivatives(
            symbol,
            account=account,
            evaluation_time=EVAL,
            collection_timestamp=COLLECTION,
            event_timestamp=EVENT,
        )
    assert isinstance(outcome, DerivativesWriteOutcome)
    assert outcome.outcome == OUTCOME_ACCEPTED, outcome.reasons
    assert outcome.status == "OK"
    assert outcome.funding_status == outcome.oi_status == "OK"
    assert outcome.mark_status == outcome.spot_status == "OK"
    assert backfill_mock.call_count == 0
    assert FundingHistory.objects.count() == 0
    row = DerivativesMetric.objects.get(pk=outcome.metric_id)
    assert row.pair.symbol == symbol
    assert row.pair.exchange.exchange_id == "bybit"
    assert row.timestamp == EVENT
    assert row.event_timestamp == EVENT
    assert row.collection_timestamp == COLLECTION
    assert row.funding_rate == Decimal("0.0001")
    assert row.predicted_funding_rate == Decimal("0.0002")
    assert row.open_interest == Decimal("100.5")
    assert row.open_interest_usd == Decimal("10000")
    assert row.mark_price == Decimal("100")
    assert row.spot_price == Decimal("99.5")
    assert row.next_funding_time == next_funding
    assert row.source_exchange == "bybit"
    assert row.status == "OK"
    assert row.schema_ingestion_version == APPROVED_DERIVATIVES_SCHEMA_VERSION
    assert row.reason_code is None
    assert row.timestamp == row.event_timestamp


def test_flag_on_explicit_zero_preserved_without_ticker_fallback():
    account = _make_account("bybit")
    collector = _collector("bybit", account)
    symbol = "BTC/USDT:USDT"
    client = MagicMock()
    client.fetch_funding_rate.return_value = {
        "fundingRate": 0,
        "markPrice": 0,
        "nextFundingRate": 0,
    }
    client.fetch_open_interest.return_value = {
        "openInterestAmount": 0,
        "openInterestValue": 0,
    }
    with override_settings(MDF_DERIV_WRITER_INTEGRATION_ENABLED=True), patch.object(
        collector, "is_derivative", return_value=True,
    ), patch.object(
        collector, "_public_exchange_for", return_value=(client, "bybit"),
    ), patch.object(
        collector, "fetch_spot_price", return_value=Decimal("0"),
    ):
        outcome = collector.fetch_and_save_derivatives(
            symbol,
            account=account,
            evaluation_time=EVAL,
            collection_timestamp=COLLECTION,
            event_timestamp=EVENT,
        )
    assert outcome.outcome == OUTCOME_ACCEPTED, outcome.reasons
    client.fetch_ticker.assert_not_called()
    row = DerivativesMetric.objects.get(pk=outcome.metric_id)
    assert row.funding_rate == Decimal("0")
    assert row.funding_rate is not None
    assert row.predicted_funding_rate == Decimal("0")
    assert row.open_interest == Decimal("0")
    assert row.open_interest is not None
    assert row.open_interest_usd == Decimal("0")
    assert row.open_interest_usd is not None
    assert row.mark_price == Decimal("0")
    assert row.mark_price is not None
    assert row.spot_price == Decimal("0")
    assert row.spot_price is not None
    assert row.status == "OK"
    assert row.funding_status == "OK"
    assert row.oi_status == "OK"
    assert row.mark_status == "OK"
    assert row.spot_status == "OK"


def test_flag_on_subfeed_failures_and_missing_fields_isolated_no_silent_zero():
    account = _make_account("bybit")
    collector = _collector("bybit", account)
    symbol = "BTC/USDT:USDT"
    client = MagicMock()
    client.fetch_funding_rate.side_effect = RuntimeError("funding down")
    client.fetch_open_interest.side_effect = RuntimeError("oi down")
    client.fetch_ticker.return_value = {"last": "100"}
    with override_settings(MDF_DERIV_WRITER_INTEGRATION_ENABLED=True), patch.object(
        collector, "is_derivative", return_value=True,
    ), patch.object(
        collector, "_public_exchange_for", return_value=(client, "bybit"),
    ), patch.object(
        collector, "fetch_spot_price", side_effect=RuntimeError("spot down"),
    ):
        failed = collector.fetch_and_save_derivatives(
            symbol,
            account=account,
            evaluation_time=EVAL,
            collection_timestamp=COLLECTION,
            event_timestamp=EVENT,
        )
    assert failed.outcome == OUTCOME_PARTIAL
    assert failed.status == "PARTIAL"
    assert failed.funding_status == "ERROR"
    assert failed.oi_status == "ERROR"
    assert failed.mark_status == "OK"
    assert failed.spot_status == "ERROR"
    assert failed.reason == "READ_ERROR"
    row = DerivativesMetric.objects.get(pk=failed.metric_id)
    assert row.funding_rate is None
    assert row.funding_rate is not Decimal("0.0")
    assert row.predicted_funding_rate is None
    assert row.open_interest is None
    assert row.open_interest is not Decimal("0.0")
    assert row.open_interest_usd is None
    assert row.mark_price == Decimal("100")
    assert row.spot_price is None
    assert row.spot_price is not Decimal("0.0")
    assert row.status == "PARTIAL"

    event2 = EVENT + timedelta(hours=1)
    collection2 = event2 + timedelta(minutes=5)
    eval2 = event2 + timedelta(minutes=10)
    client2 = MagicMock()
    client2.fetch_funding_rate.return_value = {
        "fundingRate": None, "markPrice": "100",
    }
    client2.fetch_open_interest.return_value = {"openInterestAmount": None}
    with override_settings(MDF_DERIV_WRITER_INTEGRATION_ENABLED=True), patch.object(
        collector, "is_derivative", return_value=True,
    ), patch.object(
        collector, "_public_exchange_for", return_value=(client2, "bybit"),
    ), patch.object(
        collector, "fetch_spot_price", return_value=None,
    ):
        missing = collector.fetch_and_save_derivatives(
            symbol,
            account=account,
            evaluation_time=eval2,
            collection_timestamp=collection2,
            event_timestamp=event2,
        )
    assert missing.outcome == OUTCOME_PARTIAL
    assert missing.funding_status == "MISSING"
    assert missing.oi_status == "MISSING"
    assert missing.mark_status == "OK"
    assert missing.spot_status == "MISSING"
    assert missing.reason == "NO_DATA"
    row2 = DerivativesMetric.objects.get(pk=missing.metric_id)
    assert row2.funding_rate is None
    assert row2.open_interest is None
    assert row2.open_interest_usd is None
    assert row2.mark_price == Decimal("100")
    assert row2.spot_price is None
    assert row2.status == "PARTIAL"


def test_flag_on_open_interest_usd_not_fabricated_when_mark_missing_or_error():
    account = _make_account("bybit")
    collector = _collector("bybit", account)
    symbol = "F62NOUSD/USDT:USDT"
    client = MagicMock()
    client.fetch_funding_rate.return_value = {"fundingRate": "0.0001"}
    client.fetch_ticker.return_value = {}
    client.fetch_open_interest.return_value = {"openInterestAmount": "100"}
    with override_settings(MDF_DERIV_WRITER_INTEGRATION_ENABLED=True), patch.object(
        collector, "is_derivative", return_value=True,
    ), patch.object(
        collector, "_public_exchange_for", return_value=(client, "bybit"),
    ):
        missing_mark = collector.fetch_and_save_derivatives(
            symbol,
            account=account,
            evaluation_time=EVAL,
            collection_timestamp=COLLECTION,
            event_timestamp=EVENT,
        )
    assert missing_mark.outcome == OUTCOME_PARTIAL
    assert missing_mark.mark_status == "MISSING"
    row = DerivativesMetric.objects.get(pk=missing_mark.metric_id)
    assert row.mark_price is None
    assert row.open_interest == Decimal("100")
    assert row.open_interest_usd is None
    assert row.spot_status == "NOT_APPLICABLE"
    assert row.spot_price is None

    event2 = EVENT + timedelta(hours=1)
    collection2 = event2 + timedelta(minutes=5)
    eval2 = event2 + timedelta(minutes=10)
    client2 = MagicMock()
    client2.fetch_funding_rate.return_value = {"fundingRate": "0.0001"}
    client2.fetch_ticker.side_effect = RuntimeError("ticker down")
    client2.fetch_open_interest.return_value = {"openInterestAmount": "50"}
    with override_settings(MDF_DERIV_WRITER_INTEGRATION_ENABLED=True), patch.object(
        collector, "is_derivative", return_value=True,
    ), patch.object(
        collector, "_public_exchange_for", return_value=(client2, "bybit"),
    ):
        error_mark = collector.fetch_and_save_derivatives(
            symbol,
            account=account,
            evaluation_time=eval2,
            collection_timestamp=collection2,
            event_timestamp=event2,
        )
    assert error_mark.outcome == OUTCOME_PARTIAL
    assert error_mark.mark_status == "ERROR"
    row2 = DerivativesMetric.objects.get(pk=error_mark.metric_id)
    assert row2.mark_price is None
    assert row2.open_interest == Decimal("50")
    assert row2.open_interest_usd is None
    assert row2.spot_status == "NOT_APPLICABLE"
    assert row2.spot_price is None


def test_flag_on_snapshot_row_preserves_none_without_zero_coercion():
    account = _make_account("bybit")
    collector = _collector("bybit", account)
    symbol = "F62SNAP/USDT:USDT"
    snapshot_row = {
        "price": None,
        "funding_rate": None,
        "open_interest": None,
        "open_interest_usd": None,
        "next_funding_time": None,
    }
    with override_settings(MDF_DERIV_WRITER_INTEGRATION_ENABLED=True), patch.object(
        collector, "is_derivative", return_value=True,
    ):
        outcome = collector.fetch_and_save_derivatives(
            symbol,
            account=account,
            snapshot_row=snapshot_row,
            evaluation_time=EVAL,
            collection_timestamp=COLLECTION,
            event_timestamp=None,
        )
    assert outcome.outcome == OUTCOME_OBSERVATION, outcome.reasons
    assert outcome.status == "MISSING"
    row = DerivativesMetric.objects.get(pk=outcome.metric_id)
    assert row.timestamp == COLLECTION
    assert row.event_timestamp is None
    assert row.funding_rate is None
    assert row.funding_rate is not Decimal("0.0")
    assert row.predicted_funding_rate is None
    assert row.open_interest is None
    assert row.open_interest is not Decimal("0.0")
    assert row.open_interest_usd is None
    assert row.open_interest_usd is not Decimal("0.0")
    assert row.mark_price is None
    assert row.mark_price is not Decimal("0.0")
    assert row.spot_status == "NOT_APPLICABLE"
    assert row.spot_price is None
    assert row.status == "MISSING"
    assert row.reason_code == "NO_DATA"

    event2 = EVENT + timedelta(hours=2)
    collection2 = event2 + timedelta(minutes=5)
    eval2 = event2 + timedelta(minutes=10)
    zero_row = {
        "price": 0,
        "funding_rate": 0,
        "open_interest": 0,
        "open_interest_usd": 0,
        "next_funding_time": None,
    }
    with override_settings(MDF_DERIV_WRITER_INTEGRATION_ENABLED=True), patch.object(
        collector, "is_derivative", return_value=True,
    ):
        zero_outcome = collector.fetch_and_save_derivatives(
            symbol,
            account=account,
            snapshot_row=zero_row,
            evaluation_time=eval2,
            collection_timestamp=collection2,
            event_timestamp=event2,
        )
    assert zero_outcome.outcome == OUTCOME_ACCEPTED, zero_outcome.reasons
    zero_saved = DerivativesMetric.objects.get(pk=zero_outcome.metric_id)
    assert zero_saved.funding_rate == Decimal("0")
    assert zero_saved.funding_rate is not None
    assert zero_saved.open_interest == Decimal("0")
    assert zero_saved.open_interest is not None
    assert zero_saved.open_interest_usd == Decimal("0")
    assert zero_saved.open_interest_usd is not None
    assert zero_saved.mark_price == Decimal("0")
    assert zero_saved.mark_price is not None
    assert zero_saved.spot_status == "NOT_APPLICABLE"
    assert zero_saved.spot_price is None
    assert zero_saved.status == "OK"


def test_flag_on_spot_pair_not_applicable_without_zeros_and_no_spot_fetch_non_btc():
    account = _make_account("bybit")
    collector = _collector("bybit", account)
    spot_pair = "BTC/USDT"
    snapshot_row = {
        "price": "50000",
        "funding_rate": "0.0001",
        "open_interest": "10",
        "open_interest_usd": "1000",
    }
    with override_settings(MDF_DERIV_WRITER_INTEGRATION_ENABLED=True), patch.object(
        collector, "is_derivative", return_value=False,
    ), patch.object(
        collector, "fetch_spot_price", return_value=Decimal("50000"),
    ):
        outcome = collector.fetch_and_save_derivatives(
            spot_pair,
            account=account,
            snapshot_row=snapshot_row,
            evaluation_time=EVAL,
            collection_timestamp=COLLECTION,
            event_timestamp=EVENT,
        )
    assert outcome.outcome == OUTCOME_ACCEPTED, outcome.reasons
    row = DerivativesMetric.objects.get(pk=outcome.metric_id)
    assert row.pair.symbol == spot_pair
    assert row.status == "OK"
    assert row.funding_status == "NOT_APPLICABLE"
    assert row.oi_status == "NOT_APPLICABLE"
    assert row.mark_status == "OK"
    assert row.spot_status == "OK"
    assert row.funding_rate is None
    assert row.predicted_funding_rate is None
    assert row.open_interest is None
    assert row.open_interest_usd is None
    assert row.mark_price == Decimal("50000")
    assert row.spot_price == Decimal("50000")

    non_btc_spot = "F62SPOT/USDT"
    non_btc_row = {
        "price": "10",
        "funding_rate": None,
        "open_interest": None,
        "open_interest_usd": None,
    }
    with override_settings(MDF_DERIV_WRITER_INTEGRATION_ENABLED=True), patch.object(
        collector, "is_derivative", return_value=False,
    ), patch.object(
        collector, "fetch_spot_price",
    ) as spot_mock:
        second = collector.fetch_and_save_derivatives(
            non_btc_spot,
            account=account,
            snapshot_row=non_btc_row,
            evaluation_time=EVAL,
            collection_timestamp=COLLECTION,
            event_timestamp=EVENT + timedelta(hours=1),
        )
    assert second.outcome == OUTCOME_ACCEPTED, second.reasons
    spot_mock.assert_not_called()
    row2 = DerivativesMetric.objects.get(pk=second.metric_id)
    assert row2.funding_status == "NOT_APPLICABLE"
    assert row2.oi_status == "NOT_APPLICABLE"
    assert row2.mark_status == "OK"
    assert row2.spot_status == "NOT_APPLICABLE"
    assert row2.funding_rate is None
    assert row2.open_interest is None
    assert row2.mark_price == Decimal("10")
    assert row2.spot_price is None


def test_flag_on_cross_exchange_source_mismatch_rejected_fail_closed():
    account = _make_account("binance")
    collector = _collector("bybit", account)
    symbol = "F62XCH/USDT:USDT"
    snapshot_row = {
        "price": "100",
        "funding_rate": "0.0001",
        "open_interest": "10",
        "open_interest_usd": "1000",
    }
    with override_settings(MDF_DERIV_WRITER_INTEGRATION_ENABLED=True), patch.object(
        collector, "is_derivative", return_value=True,
    ):
        outcome = collector.fetch_and_save_derivatives(
            symbol,
            account=account,
            snapshot_row=snapshot_row,
            evaluation_time=EVAL,
            collection_timestamp=COLLECTION,
            event_timestamp=EVENT,
        )
    assert outcome.outcome == OUTCOME_REJECTED
    assert outcome.reason == REASON_INVALID_SOURCE_EXCHANGE
    assert DerivativesMetric.objects.count() == 0
    pair = TradingPair.objects.get(symbol=symbol)
    assert pair.exchange.exchange_id == "binance"


def test_flag_on_snapshot_event_timestamp_is_propagated_and_missing_time_fails_closed():
    account = _make_account("bybit")
    collector = _collector("bybit", account)
    symbol = "F62EVENT/USDT:USDT"
    snapshot_row = {
        "price": "100",
        "funding_rate": "0.0001",
        "open_interest": "10",
        "open_interest_usd": "1000",
        "next_funding_time": None,
        "timestamp": EVENT,
    }
    with override_settings(MDF_DERIV_WRITER_INTEGRATION_ENABLED=True), patch.object(
        collector, "is_derivative", return_value=True,
    ):
        outcome = collector.fetch_and_save_derivatives(
            symbol,
            account=account,
            snapshot_row=snapshot_row,
            evaluation_time=EVAL,
            collection_timestamp=COLLECTION,
        )
    assert outcome.outcome == OUTCOME_ACCEPTED, outcome.reasons
    row = DerivativesMetric.objects.get(pk=outcome.metric_id)
    assert row.event_timestamp == EVENT
    assert row.timestamp == EVENT

    missing_row = dict(snapshot_row)
    missing_row.pop("timestamp")
    event2 = EVENT + timedelta(hours=2)
    collection2 = event2 + timedelta(minutes=5)
    eval2 = event2 + timedelta(minutes=10)
    with override_settings(MDF_DERIV_WRITER_INTEGRATION_ENABLED=True), patch.object(
        collector, "is_derivative", return_value=True,
    ):
        rejected = collector.fetch_and_save_derivatives(
            symbol,
            account=account,
            snapshot_row=missing_row,
            evaluation_time=eval2,
            collection_timestamp=collection2,
        )
    assert rejected.outcome == OUTCOME_REJECTED
    assert REASON_MISSING_EVENT_TIME in rejected.reasons
    assert rejected.metric_id is None
    assert DerivativesMetric.objects.count() == 1


def test_market_snapshot_carries_row_and_response_exchange_event_timestamps():
    account = _make_account("bybit")
    with patch("apps.market_data.services.ccxt") as ccxt_mock:
        client = MagicMock()
        client.markets = {
            "BTC/USDT:USDT": {"id": "BTCUSDT", "swap": True},
            "ETH/USDT:USDT": {"id": "ETHUSDT", "swap": True},
            "XRP/USDT:USDT": {"id": "XRPUSDT", "swap": True},
        }
        client.load_markets.return_value = client.markets
        ccxt_mock.bybit.return_value = client
        collector = CryptoCollector("bybit", account)

    response_event = EVENT + timedelta(minutes=1)
    client.publicGetV5MarketTickers.return_value = {
        "time": int(response_event.timestamp() * 1000),
        "result": {
            "list": [
                {
                    "symbol": "BTCUSDT",
                    "lastPrice": "100",
                    "timestamp": int(EVENT.timestamp() * 1000),
                },
                {"symbol": "ETHUSDT", "lastPrice": "200"},
                {"symbol": "XRPUSDT", "lastPrice": "300", "timestamp": "not-a-time"},
            ]
        },
    }

    snapshot = collector.fetch_market_snapshot()
    assert snapshot["BTC/USDT:USDT"]["event_timestamp"] == EVENT
    assert snapshot["ETH/USDT:USDT"]["event_timestamp"] == response_event
    assert snapshot["XRP/USDT:USDT"]["event_timestamp"] is None


def test_flag_on_network_event_timestamp_uses_post_fetch_evaluation_provider():
    account = _make_account("bybit")
    collector = _collector("bybit", account)
    symbol = "BTC/USDT:USDT"
    client = MagicMock()
    client.fetch_funding_rate.return_value = {
        "fundingRate": "0.0001",
        "markPrice": "100",
        "timestamp": int(EVENT.timestamp() * 1000),
    }
    client.fetch_open_interest.return_value = {
        "openInterestAmount": "100.5",
        "openInterestValue": "10000",
    }
    with override_settings(MDF_DERIV_WRITER_INTEGRATION_ENABLED=True), patch.object(
        collector, "is_derivative", return_value=True,
    ), patch.object(
        collector, "_public_exchange_for", return_value=(client, "bybit"),
    ), patch.object(
        collector, "fetch_spot_price", return_value=Decimal("99.5"),
    ):
        outcome = collector.fetch_and_save_derivatives(
            symbol,
            account=account,
            collection_timestamp=COLLECTION,
            evaluation_time_provider=lambda: EVAL,
        )
    assert outcome.outcome == OUTCOME_ACCEPTED, outcome.reasons
    row = DerivativesMetric.objects.get(pk=outcome.metric_id)
    assert row.event_timestamp == EVENT
    assert row.timestamp == EVENT
