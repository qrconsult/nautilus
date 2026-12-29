"""Disposable tests for F4-2 FundingHistory backfill/importer integration.

Uses synthetic disposable SQLite only; dotenv.load_dotenv is patched to no-op
before Django setup and configured DATABASE_PATH is asserted under the
approved proof root. All fetch/download boundaries are mocked/fake; no
production/restored/forensic DB, .env, network, scheduler, collector/scheduler
activation, runtime or PAPER/LIVE access.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
import io
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch
import uuid
import zipfile

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

PROOF_ROOT = Path("C:/Users/user/AppData/Local/Temp/nautilus-p3-05a-proof")
RUN_ID = (
    os.environ.get("F4_2_INTEGRATION_TEST_RUN_ID")
    or f"20261228-f4-2-integration-{uuid.uuid4().hex[:8]}"
)
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "funding_backfill_tests.sqlite3"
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
from apps.market_data import funding_contract, funding_writer  # noqa: E402
from apps.market_data import historical_importer  # noqa: E402
from apps.market_data.funding_contract import (  # noqa: E402
    APPROVED_FUNDING_SCHEMA_VERSION,
    REASON_INVALID_INTERVAL,
    REASON_MISSING_RATE,
)
from apps.market_data.funding_writer import REASON_DUPLICATE_FUNDING  # noqa: E402
from apps.market_data.historical_importer import (  # noqa: E402
    HistoricalDataImporter,
    parse_binance_funding_rows,
    to_perp_symbol,
)
from apps.market_data.models import (  # noqa: E402
    Candle,
    CandleObservation,
    DerivativesMetric,
    FundingHistory,
    OpenInterestHistory,
)
from apps.market_data.services import CryptoCollector  # noqa: E402

EVAL = datetime(2026, 1, 10, 0, 0, 0, tzinfo=dt_timezone.utc)
COLL = datetime(2026, 1, 10, 0, 5, 0, tzinfo=dt_timezone.utc)


@pytest.fixture(scope="session", autouse=True)
def _migrate_disposable_db():
    call_command(
        "migrate", "market_data", "0013_derivativesmetric_snapshot_contract_package_a",
        verbosity=0, interactive=False,
    )
    yield


_counter = 0


def _make_pair(exchange_id: str = "bybit"):
    global _counter
    _counter += 1
    account = ExchangeAccount.objects.create(
        name=f"F4-2 Integration Synthetic {_counter}",
        exchange_id=exchange_id,
        is_testnet=True,
        research_only=True,
        is_active=True,
    )
    pair = TradingPair.objects.create(
        exchange=account,
        symbol=f"F42I{_counter}/USDT:USDT",
        base_asset=f"F42I{_counter}",
        quote_asset="USDT",
    )
    return account, pair


def _row(ts: datetime, rate=0.0001, *, interval=12, key="interval_hours", **extra):
    row = {
        "timestamp": int(ts.timestamp() * 1000),
        "fundingRate": rate,
        key: interval,
    }
    row.update(extra)
    return row


def _zip_csv(lines: list[str], name: str = "fundingRate.csv") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, "\n".join(lines) + "\n")
    return buf.getvalue()


def _counts():
    return {
        "Candle": Candle.objects.count(),
        "CandleObservation": CandleObservation.objects.count(),
        "OpenInterestHistory": OpenInterestHistory.objects.count(),
        "DerivativesMetric": DerivativesMetric.objects.count(),
    }


def test_flag_off_legacy_save_backfill_and_importer_unchanged():
    account, pair = _make_pair("bybit")
    rows = [
        _row(datetime(2026, 1, 1, 0, 0, tzinfo=dt_timezone.utc), 0.0001, interval=None),
        _row(datetime(2026, 1, 1, 8, 0, tzinfo=dt_timezone.utc), 0.0002, interval=None),
    ]
    # Legacy helper sees no interval and defaults to 8.
    for row in rows:
        row.pop("interval_hours", None)
    collector = CryptoCollector("bybit", account)
    with override_settings(
        MDF_FUNDING_WRITER_INTEGRATION_ENABLED=False,
        MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
    ), patch.object(
        funding_writer, "write_funding_rate", side_effect=AssertionError("must not run"),
    ):
        count = collector.save_funding_history(pair, rows)
    assert count == 2
    legacy_rows = list(FundingHistory.objects.filter(pair=pair).order_by("timestamp"))
    assert len(legacy_rows) == 2
    for legacy in legacy_rows:
        assert legacy.interval_hours == 8
        assert legacy.source == "bybit"
        assert legacy.event_timestamp is None
        assert legacy.collection_timestamp is None
        assert legacy.source_exchange is None
        assert legacy.status is None
        assert legacy.schema_ingestion_version is None
        assert legacy.reason_code is None
        assert legacy.detail is None

    legacy_ts = datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc)
    with override_settings(
        MDF_FUNDING_WRITER_INTEGRATION_ENABLED=False,
        MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
    ), patch.object(
        collector, "fetch_funding_history",
        return_value=[_row(legacy_ts, 0.0003, key="missing_interval")],
    ) as fetch:
        backfilled = collector.backfill_funding_for_pair(pair, days=30)
    assert backfilled == 1
    assert fetch.call_count == 1
    row = FundingHistory.objects.get(pair=pair, timestamp=legacy_ts)
    assert row.interval_hours == 8
    assert row.source == "bybit"
    assert row.event_timestamp is None
    assert row.status is None

    importer_account = ExchangeAccount.objects.create(
        name="F4-2 Legacy Importer Binance",
        exchange_id="binance", is_testnet=True, research_only=True, is_active=True,
    )
    base = f"F42LEG{uuid.uuid4().hex[:6].upper()}"
    legacy_event = int(datetime(2025, 1, 2, 0, 0, tzinfo=dt_timezone.utc).timestamp() * 1000)
    funding_zip = _zip_csv([
        "calc_time,funding_interval_hours,last_funding_rate",
        f"{legacy_event},,0.0005",
    ])
    importer = HistoricalDataImporter(max_workers=1)

    def legacy_download(url):
        if "fundingRate" in url:
            return funding_zip
        return None

    with override_settings(
        MDF_FUNDING_WRITER_INTEGRATION_ENABLED=False,
        MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
    ), patch.object(importer, "_download_zip", side_effect=legacy_download):
        stats = importer.import_binance_vision(
            importer_account, base, "2025-01", "2025-01",
            include_funding=True, include_oi=False,
        )
    pair = TradingPair.objects.get(symbol=to_perp_symbol(base), exchange=importer_account)
    assert stats["funding"] == 1
    legacy = FundingHistory.objects.get(pair=pair)
    assert legacy.interval_hours == 8
    assert legacy.source == "binance_vision"
    assert legacy.event_timestamp is None
    assert legacy.status is None
    assert legacy.source_exchange is None


def test_flag_on_save_funding_history_contract_strict_interval_and_no_defaults():
    account, pair = _make_pair("bybit")
    collector = CryptoCollector("bybit", account)
    before_other = _counts()
    valid_a = datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc)
    valid_b = datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc)
    valid_c = datetime(2026, 1, 3, 0, 0, tzinfo=dt_timezone.utc)
    invalid_missing = datetime(2026, 1, 4, 0, 0, tzinfo=dt_timezone.utc)
    invalid_25 = datetime(2026, 1, 5, 0, 0, tzinfo=dt_timezone.utc)
    invalid_rate = datetime(2026, 1, 6, 0, 0, tzinfo=dt_timezone.utc)
    rows = [
        _row(valid_a, 0.0001, interval=12),
        _row(valid_b, 0, interval=12),
        _row(valid_c, -0.0002, interval=1, key="interval"),
        _row(invalid_missing, 0.0001, interval=None),
        _row(invalid_25, 0.0001, interval=25),
        {"timestamp": int(invalid_rate.timestamp() * 1000), "interval_hours": 12},
        _row(valid_a, 0.0009, interval=12),
    ]
    # Missing interval key must not default to 8.
    rows[3].pop("interval_hours", None)
    for row in rows:
        if row.get("interval") is None:
            row.pop("interval", None)
    with override_settings(
        MDF_FUNDING_WRITER_INTEGRATION_ENABLED=True,
        MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
    ):
        result = collector.save_funding_history_contract(
            pair, rows,
            evaluation_time=datetime(2026, 1, 7, 0, 0, tzinfo=dt_timezone.utc),
            collection_timestamp=datetime(2026, 1, 7, 0, 5, tzinfo=dt_timezone.utc),
        )
    assert result["accepted"] == 3, result
    assert result["rejected"] == 4, result
    assert result["duplicates"] == 1, result
    assert result["funding_ids"] and len(result["funding_ids"]) == 3
    assert result["reason_counts"].get(funding_contract.REASON_INVALID_INTERVAL) == 2
    assert result["reason_counts"].get(REASON_MISSING_RATE) == 1
    assert result["reason_counts"].get(REASON_DUPLICATE_FUNDING) == 1
    stored = list(FundingHistory.objects.filter(pair=pair).order_by("timestamp"))
    assert len(stored) == 3
    assert [row.interval_hours for row in stored] == [12, 12, 1]
    assert stored[0].rate == Decimal("0.0001")
    assert stored[1].rate == Decimal("0")
    assert stored[1].rate is not None
    assert stored[2].rate == Decimal("-0.0002")
    for row in stored:
        assert row.timestamp == row.event_timestamp
        assert row.collection_timestamp == datetime(2026, 1,7, 0, 5, tzinfo=dt_timezone.utc)
        assert row.source == "bybit"
        assert row.source_exchange == "bybit"
        assert row.status == "OK"
        assert row.schema_ingestion_version == APPROVED_FUNDING_SCHEMA_VERSION
    assert not FundingHistory.objects.filter(pair=pair, interval_hours=8).exists()
    assert _counts() == before_other

    second_ts = datetime(2026, 1, 8, 0, 0, tzinfo=dt_timezone.utc)
    with override_settings(
        MDF_FUNDING_WRITER_INTEGRATION_ENABLED=True,
        MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
    ):
        accepted = collector.save_funding_history(
            pair,
            [_row(second_ts, 0.0001, interval=12)],
            evaluation_time=datetime(2026, 1, 9, 0, 0, tzinfo=dt_timezone.utc),
            collection_timestamp=datetime(2026, 1, 9, 0, 5, tzinfo=dt_timezone.utc),
        )
        missing_times_pair_account, missing_times_pair = _make_pair("bybit")
        with pytest.raises(ValueError):
            collector.save_funding_history(
                missing_times_pair,
                [_row(datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc), interval=12)],
            )
    assert accepted == 1
    assert FundingHistory.objects.filter(pair=pair).count() == 4
    assert not FundingHistory.objects.filter(pair=missing_times_pair).exists()


def test_flag_on_backfill_explicit_utc_bounded_days_fake_rows_and_fail_closed():
    account, pair = _make_pair("bybit")
    collector = CryptoCollector("bybit", account)
    valid_event = datetime(2026, 1, 9, 12, 0, tzinfo=dt_timezone.utc)
    invalid_event = datetime(2026, 1, 9, 0, 0, tzinfo=dt_timezone.utc)
    fake_rows = [
        _row(valid_event, 0.0001, interval=12),
        _row(invalid_event, 0.0002, interval=None),
    ]
    fake_rows[1].pop("interval_hours", None)
    eval_fixed = datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc)
    coll_fixed = datetime(2026, 1, 10, 0, 5, tzinfo=dt_timezone.utc)
    with override_settings(
        MDF_FUNDING_WRITER_INTEGRATION_ENABLED=True,
        MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
    ), patch.object(collector, "fetch_funding_history", return_value=fake_rows) as fetch:
        accepted = collector.backfill_funding_for_pair(
            pair, days=5,
            evaluation_time=eval_fixed, collection_timestamp=coll_fixed,
        )
    assert accepted == 1
    assert fetch.call_count == 1
    assert fetch.call_args.kwargs["since"] == eval_fixed - timedelta(days=5)
    rows = list(FundingHistory.objects.filter(pair=pair))
    assert len(rows) == 1
    assert rows[0].timestamp == valid_event
    assert rows[0].interval_hours == 12
    assert rows[0].status == "OK"
    assert rows[0].event_timestamp == valid_event
    assert rows[0].collection_timestamp == coll_fixed
    assert rows[0].source_exchange == "bybit"

    # Missing/naive/non-UTC explicit times fail closed before fetch/write.
    fresh_account, fresh_pair = _make_pair("bybit")
    fresh_collector = CryptoCollector("bybit", fresh_account)
    with override_settings(
        MDF_FUNDING_WRITER_INTEGRATION_ENABLED=True,
        MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
    ):
        for bad_times in [
            {},
            {"evaluation_time": eval_fixed},
            {"collection_timestamp": coll_fixed},
            {
                "evaluation_time": datetime(2026, 1, 10, 0, 0),
                "collection_timestamp": coll_fixed,
            },
            {
                "evaluation_time": datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone(timedelta(hours=3))),
                "collection_timestamp": coll_fixed,
            },
        ]:
            with patch.object(fresh_collector, "fetch_funding_history") as blocked:
                with pytest.raises(ValueError):
                    fresh_collector.backfill_funding_for_pair(
                        fresh_pair, days=5, **bad_times,
                    )
                blocked.assert_not_called()
        for bad_days in [0, 3651, True, False, "5", 5.0, None]:
            with patch.object(fresh_collector, "fetch_funding_history") as blocked:
                with pytest.raises(ValueError):
                    fresh_collector.backfill_funding_for_pair(
                        fresh_pair, days=bad_days,
                        evaluation_time=eval_fixed,
                        collection_timestamp=coll_fixed,
                    )
                blocked.assert_not_called()
        with patch.object(fresh_collector, "fetch_funding_history", return_value=[]) as fetch_empty:
            assert fresh_collector.backfill_funding_for_pair(
                fresh_pair, days=5,
                evaluation_time=eval_fixed,
                collection_timestamp=coll_fixed,
            ) == 0
            assert fetch_empty.call_count == 1
        assert not FundingHistory.objects.filter(pair=fresh_pair).exists()
        with patch.object(
            fresh_collector, "fetch_funding_history", side_effect=RuntimeError("synthetic read failure"),
        ):
            with pytest.raises(RuntimeError):
                fresh_collector.backfill_funding_for_pair(
                    fresh_pair, days=5,
                    evaluation_time=eval_fixed,
                    collection_timestamp=coll_fixed,
                )
        assert not FundingHistory.objects.filter(pair=fresh_pair).exists()


def test_flag_on_sync_history_fails_closed_without_explicit_times():
    account, pair = _make_pair("bybit")
    collector = CryptoCollector("bybit", account)
    with override_settings(
        MDF_FUNDING_WRITER_INTEGRATION_ENABLED=True,
        MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
    ), patch.object(collector, "fetch_ohlcv_range") as fetch_candles, \
         patch.object(collector, "fetch_funding_history") as fetch_funding, \
         patch.object(collector, "fetch_open_interest_history") as fetch_oi:
        with pytest.raises(ValueError):
            collector.sync_history(pair.symbol, days=5, skip_oi=False)
        fetch_candles.assert_not_called()
        fetch_funding.assert_not_called()
        fetch_oi.assert_not_called()
    assert not FundingHistory.objects.filter(pair=pair).exists()


def test_strict_binance_funding_parser_and_unchanged_legacy_parser():
    raw_rows = [
        ["calc_time", "funding_interval_hours", "last_funding_rate"],
        ["1700000000000", "", "0.0001"],
        ["1700000000000", "8.0", "0.0001"],
        ["1700000000000", "25", "0.0001"],
        ["1700000000000", "12", "0.0001"],
        ["1700000000000", "8", "0"],
        ["1700000000000", "abc", "0.0001"],
        ["2025-01-01T00:00:00", "12", "0.0001"],
    ]
    legacy = parse_binance_funding_rows(raw_rows)
    assert len(legacy) == 7
    assert legacy[0][2] == 8  # legacy missing interval default remains 8
    assert legacy[2][2] == 25  # legacy upper bound is not modified
    assert legacy[3][2] == 12

    parsed, errors = historical_importer._parse_binance_funding_rows_contract(raw_rows)
    # Valid rows: interval 12, interval 8 explicit zero; duplicates allowed by parser.
    assert len(parsed) == 2
    assert parsed[0][2] == 12
    assert parsed[1][1] == Decimal("0")
    assert parsed[1][2] == 8
    assert len(errors) == 5
    assert any("interval" in err for err in errors)
    assert any("naive" in err for err in errors)


def test_historical_importer_contract_accepts_valid_rejects_invalid_and_no_fabrication():
    account = ExchangeAccount.objects.create(
        name="F4-2 Contract Importer Binance",
        exchange_id="binance", is_testnet=True, research_only=True, is_active=True,
    )
    base = f"F42IMP{uuid.uuid4().hex[:6].upper()}"
    event_a = datetime(2026, 1, 2, 0, 0, tzinfo=dt_timezone.utc)
    event_b = datetime(2026, 1, 2, 8, 0, tzinfo=dt_timezone.utc)
    ms_a = str(int(event_a.timestamp() * 1000))
    ms_b = str(int(event_b.timestamp() * 1000))
    funding_zip = _zip_csv([
        "calc_time,funding_interval_hours,last_funding_rate",
        f"{ms_a},12,0.0001",
        f"{ms_b},8,0",
        f"{ms_a},12,0.0002",
        f"{ms_a},,0.0001",
        f"{ms_a},8.0,0.0001",
        f"{ms_a},25,0.0001",
        f"{ms_a},12,",
        "2025-01-01T00:00:00,12,0.0001",
    ])
    importer = HistoricalDataImporter(max_workers=1)
    eval_fixed = datetime(2026, 2, 1, 0, 0, tzinfo=dt_timezone.utc)
    coll_fixed = datetime(2026, 2, 1, 0, 5, tzinfo=dt_timezone.utc)
    with override_settings(
        MDF_FUNDING_WRITER_INTEGRATION_ENABLED=True,
        MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
    ), patch.object(
        importer, "_download_zip", return_value=None,
    ), patch.object(
        importer, "_download_zip_attempt",
        return_value=SimpleNamespace(value=funding_zip, reason_code=None, detail=None),
    ):
        stats = importer.import_binance_vision(
            account, base, "2026-01", "2026-01", timeframe="1h",
            include_funding=True, include_oi=False,
            evaluation_time=eval_fixed, collection_timestamp=coll_fixed,
        )
    pair = TradingPair.objects.get(symbol=to_perp_symbol(base), exchange=account)
    assert stats["funding"] == 2, stats
    assert stats["funding_rejected"] == 6, stats
    assert stats["funding_duplicates"] == 1, stats
    assert stats["funding_errors"] == 0, stats
    assert stats["funding_missing"] == 0, stats
    assert stats["funding_files"] == 1
    rows = list(FundingHistory.objects.filter(pair=pair).order_by("timestamp"))
    assert len(rows) == 2
    assert rows[0].timestamp == event_a
    assert rows[0].event_timestamp == event_a
    assert rows[0].interval_hours == 12
    assert rows[0].rate == Decimal("0.0001")
    assert rows[0].source == "binance"
    assert rows[0].source_exchange == "binance"
    assert rows[0].source != "binance_vision"
    assert rows[0].status == "OK"
    assert rows[0].schema_ingestion_version == APPROVED_FUNDING_SCHEMA_VERSION
    assert rows[1].timestamp == event_b
    assert rows[1].interval_hours == 8
    assert rows[1].rate == Decimal("0")
    assert rows[1].rate is not None
    assert rows[1].source == "binance"
    assert not FundingHistory.objects.filter(pair=pair, interval_hours=8, rate__isnull=True).exists()
    assert FundingHistory.objects.filter(pair=pair, source="binance_vision").count() == 0


def test_historical_importer_contract_file_errors_do_not_fabricate_observations():
    account = ExchangeAccount.objects.create(
        name="F4-2 Importer File Errors",
        exchange_id="binance", is_testnet=True, research_only=True, is_active=True,
    )
    eval_fixed = datetime(2026, 2, 1, 0, 0, tzinfo=dt_timezone.utc)
    coll_fixed = datetime(2026, 2, 1, 0, 5, tzinfo=dt_timezone.utc)
    scenarios = [
        ("missing", SimpleNamespace(value=None, reason_code="NO_DATA", detail="404"), "funding_missing"),
        ("error", SimpleNamespace(value=None, reason_code="SOURCE_UNAVAILABLE", detail="down"), "funding_errors"),
        ("parse", SimpleNamespace(value=b"not a zip", reason_code=None, detail=None), "funding_errors"),
    ]
    for label, attempt, key in scenarios:
        base = f"F42ERR{label[:3].upper()}{uuid.uuid4().hex[:5].upper()}"
        importer = HistoricalDataImporter(max_workers=1)
        with override_settings(
            MDF_FUNDING_WRITER_INTEGRATION_ENABLED=True,
            MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
        ), patch.object(
            importer, "_download_zip", return_value=None,
        ), patch.object(
            importer, "_download_zip_attempt", return_value=attempt,
        ):
            stats = importer.import_binance_vision(
                account, base, "2026-01", "2026-01", timeframe="1h",
                include_funding=True, include_oi=False,
                evaluation_time=eval_fixed, collection_timestamp=coll_fixed,
            )
        pair = TradingPair.objects.get(symbol=to_perp_symbol(base), exchange=account)
        assert stats["funding"] == 0, (label, stats)
        assert stats[key] == 1, (label, stats)
        assert FundingHistory.objects.filter(pair=pair).count() == 0, label
        assert not FundingHistory.objects.filter(
            pair=pair, status__in=["MISSING", "ERROR"],
        ).exists(), label


def test_historical_importer_contract_rejects_non_binance_pair_exchange_mismatch():
    account = ExchangeAccount.objects.create(
        name="F4-2 Non-Binance Importer",
        exchange_id="bybit", is_testnet=True, research_only=True, is_active=True,
    )
    base = f"F42MIS{uuid.uuid4().hex[:6].upper()}"
    importer = HistoricalDataImporter(max_workers=1)
    eval_fixed = datetime(2026, 2, 1, 0, 0, tzinfo=dt_timezone.utc)
    coll_fixed = datetime(2026, 2, 1, 0, 5, tzinfo=dt_timezone.utc)
    with override_settings(
        MDF_FUNDING_WRITER_INTEGRATION_ENABLED=True,
        MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
    ), patch.object(
        importer, "_download_zip", return_value=None,
    ), patch.object(
        importer, "_download_zip_attempt",
        side_effect=AssertionError("funding download must not start on mismatch"),
    ):
        stats = importer.import_binance_vision(
            account, base, "2026-01", "2026-01", timeframe="1h",
            include_funding=True, include_oi=False,
            evaluation_time=eval_fixed, collection_timestamp=coll_fixed,
        )
    pair = TradingPair.objects.get(symbol=to_perp_symbol(base), exchange=account)
    assert pair.exchange.exchange_id == "bybit"
    assert stats["funding"] == 0, stats
    assert stats["funding_errors"] >= 1, stats
    assert stats["funding_files"] == 0
    assert FundingHistory.objects.filter(pair=pair).count() == 0
    assert FundingHistory.objects.filter(pair=pair, source="binance_vision").count() == 0


def test_auto_backfill_hook_flag_on_fails_closed_without_funding_fetch_or_write():
    account = ExchangeAccount.objects.create(
        name="F4-2 Auto Hook Bybit",
        exchange_id="bybit", is_testnet=True, research_only=True, is_active=True,
    )
    symbol = f"F42AUTO{uuid.uuid4().hex[:6].upper()}/USDT:USDT"
    base = symbol.split("/")[0]
    pair = TradingPair.objects.create(
        exchange=account, symbol=symbol,
        base_asset=base, quote_asset="USDT", is_active=True,
    )

    class FakeExchange:
        def fetch_funding_rate(self, symbol):
            return {"fundingRate": 0.0001, "markPrice": 60000.0}

        def fetch_open_interest(self, symbol):
            return {"openInterestAmount": 10.0, "openInterestValue": 600000.0}

        def fetch_ticker(self, symbol):
            return {"last": 60000.0}

    markets = {
        symbol: {"swap": True, "spot": False, "active": True},
    }
    collector = CryptoCollector("bybit", account)
    with override_settings(
        MDF_FUNDING_WRITER_INTEGRATION_ENABLED=True,
        MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
    ), patch.object(CryptoCollector, "_load_markets", return_value=markets), \
         patch.object(
             CryptoCollector, "_public_exchange_for",
             return_value=(FakeExchange(), "bybit"),
         ), \
         patch.object(collector, "fetch_funding_history") as funding_history:
        metric = collector.fetch_and_save_derivatives(symbol, account)
        funding_history.assert_not_called()
    assert metric is not None
    assert FundingHistory.objects.filter(pair=pair).count() == 0
    assert not FundingHistory.objects.filter(
        pair=pair, status__in=["MISSING", "ERROR"],
    ).exists()
