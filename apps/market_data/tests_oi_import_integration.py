"""Disposable tests for F5-2 manual OI-history import/writer integration.

Uses synthetic disposable SQLite only; dotenv.load_dotenv is patched to no-op
before Django setup and configured DATABASE_PATH is asserted under the approved
proof root. All fetch/zip inputs are mocked/fake; zero network calls. No
production/restored/forensic DB, .env, scheduler, collector, PAPER/LIVE or Git
access.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone as dt_timezone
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
from django.test import override_settings  # noqa: E402

configured_db = Path(settings.DATABASES["default"]["NAME"]).resolve()
assert configured_db == DB_PATH.resolve(), (configured_db, DB_PATH)
assert PROOF_ROOT.resolve() in configured_db.parents
assert "db.sqlite3" not in configured_db.name.lower()

from apps.exchanges.models import ExchangeAccount, TradingPair  # noqa: E402
from apps.market_data import historical_importer, oi_writer  # noqa: E402
from apps.market_data.historical_importer import (  # noqa: E402
    HistoricalDataImporter,
    to_perp_symbol,
)
from apps.market_data.models import (  # noqa: E402
    Candle,
    DerivativesMetric,
    FundingHistory,
    OpenInterestHistory,
)
from apps.market_data.oi_contract import (  # noqa: E402
    APPROVED_OI_SCHEMA_VERSION,
)
from apps.market_data.services import CryptoCollector  # noqa: E402

EVAL = datetime(2026, 12, 10, 1, 0, 0, tzinfo=dt_timezone.utc)
COLL = datetime(2026, 12, 10, 0, 5, 0, tzinfo=dt_timezone.utc)
SVC_EVAL = datetime(2026, 1, 2, 13, 0, 0, tzinfo=dt_timezone.utc)
SVC_COLL = datetime(2026, 1, 2, 12, 30, 0, tzinfo=dt_timezone.utc)

_MISSING = object()


@pytest.fixture(scope="session", autouse=True)
def _migrate_disposable_db():
    call_command(
        "migrate", "market_data", "0012_openinteresthistory_contract_package_a",
        verbosity=0, interactive=False,
    )
    yield


_counter = 0


def _make_pair(account: ExchangeAccount | None = None, exchange_id: str = "bybit"):
    global _counter
    _counter += 1
    if account is None:
        account = ExchangeAccount.objects.create(
            name=f"F5-2 Integration Synthetic {_counter}",
            exchange_id=exchange_id,
            is_testnet=True,
            research_only=True,
            is_active=True,
        )
    pair = TradingPair.objects.create(
        exchange=account,
        symbol=f"F52INT{_counter}/USDT:USDT",
        base_asset=f"F52INT{_counter}",
        quote_asset="USDT",
        is_active=True,
    )
    return account, pair


def _oi_row(ts, *, oi=_MISSING, usd=_MISSING, mark=_MISSING, info=None):
    row = {"timestamp": int(ts.timestamp() * 1000)}
    if oi is not _MISSING:
        row["openInterestAmount"] = oi
    if usd is not _MISSING:
        row["openInterestValue"] = usd
    if mark is not _MISSING:
        row["markPrice"] = mark
    if info is not None:
        row["info"] = info
    return row


def _zip_csv(lines: list[str], name: str = "data.csv") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, "\n".join(lines) + "\n")
    return buf.getvalue()


def _kline_zip() -> bytes:
    return _zip_csv([
        "2026-12-09T00:00:00Z,100,110,90,105,1000",
    ], name="kline.csv")


def _metrics_zip_valid() -> bytes:
    return _zip_csv([
        "create_time,timestamp,sumOpenInterest,sumOpenInterestValue",
        "2026-12-09T00:05:00Z,2026-12-09T00:05:00Z,123.45,6789.0",
        "2026-12-09T01:05:00Z,2026-12-09T01:05:00Z,0,0",
    ], name="metrics.csv")


def _metrics_zip_mixed() -> bytes:
    return _zip_csv([
        "create_time,timestamp,sumOpenInterest,sumOpenInterestValue",
        "2026-12-09T00:05:00Z,2026-12-09T00:05:00Z,123.45,6789.0",
        "2026-12-09T01:05:00Z,2026-12-09T01:05:00Z,0,0",
        "2026-12-09T02:05:00Z,2026-12-09T02:05:00Z,,100",
        "2026-12-09T03:05:00Z,2026-12-09T03:05:00Z,-5,100",
        "2026-12-09 04:05:00,2026-12-09 04:05:00,10,100",
    ], name="metrics.csv")


def _attempt(value=None, reason_code=None, detail=None):
    return SimpleNamespace(value=value, reason_code=reason_code, detail=detail)


def test_services_flag_off_preserves_legacy_oi_save_and_sync_history():
    account, pair = _make_pair()
    collector = CryptoCollector("bybit", account)
    t1 = datetime(2026, 1, 2, 11, 0, tzinfo=dt_timezone.utc)
    t2 = datetime(2026, 1, 2, 11, 1, tzinfo=dt_timezone.utc)
    rows = [
        _oi_row(t1, oi=Decimal("50"), usd=Decimal("5000"), mark=Decimal("100")),
        _oi_row(t2),
    ]
    with override_settings(
        MDF_OI_WRITER_INTEGRATION_ENABLED=False,
        MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
        MDF_FUNDING_WRITER_INTEGRATION_ENABLED=False,
    ), patch.object(
        oi_writer, "write_oi_history", side_effect=AssertionError("must not run"),
    ):
        count = collector.save_open_interest_history(pair, rows)
    assert count == 2
    stored = list(OpenInterestHistory.objects.filter(pair=pair).order_by("timestamp"))
    assert len(stored) == 2
    assert stored[0].open_interest == Decimal("50")
    assert stored[0].open_interest_usd == Decimal("5000")
    assert stored[0].mark_price == Decimal("100")
    assert stored[1].open_interest == Decimal("0")  # legacy flag-off coercion only
    for row in stored:
        assert row.source == "bybit"
        assert row.status is None
        assert row.event_timestamp is None
        assert row.collection_timestamp is None
        assert row.source_exchange is None
        assert row.schema_ingestion_version is None
        assert row.reason_code is None
        assert row.detail is None

    sync_ts = datetime(2026, 1, 2, 10, 0, tzinfo=dt_timezone.utc)
    with override_settings(
        MDF_OI_WRITER_INTEGRATION_ENABLED=False,
        MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
        MDF_FUNDING_WRITER_INTEGRATION_ENABLED=False,
    ), patch.object(collector, "fetch_ohlcv_range", return_value=[]), \
         patch.object(collector, "fetch_funding_history", return_value=[]), \
         patch.object(
             collector, "fetch_open_interest_history",
             return_value=[_oi_row(sync_ts, oi=Decimal("75"), usd=Decimal("7500"))],
         ), \
         patch.object(
             oi_writer, "write_oi_history", side_effect=AssertionError("must not run"),
         ):
        result = collector.sync_history(
            pair.symbol, days=2, account=account, skip_oi=False,
        )
    assert result["oi"] == 1
    row = OpenInterestHistory.objects.get(pair=pair, timestamp=sync_ts)
    assert row.open_interest == Decimal("75")
    assert row.status is None
    assert row.source_exchange is None


def test_services_flag_on_contract_save_explicit_zero_no_implicit_zero_and_times():
    account, pair = _make_pair()
    collector = CryptoCollector("bybit", account)
    before = {
        "FundingHistory": FundingHistory.objects.count(),
        "DerivativesMetric": DerivativesMetric.objects.count(),
        "Candle": Candle.objects.count(),
    }
    base = datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc)
    rows = [
        _oi_row(base, oi=Decimal("50"), usd=Decimal("5000"), mark=Decimal("100")),
        _oi_row(base + timedelta(minutes=1), oi=Decimal("0")),
        _oi_row(base + timedelta(minutes=2)),  # missing OI -> reject, no zero
        _oi_row(base + timedelta(minutes=3), oi=Decimal("-5")),
        _oi_row(base, oi=Decimal("999")),  # duplicate identity
        "not-a-dict",
    ]
    with override_settings(
        MDF_OI_WRITER_INTEGRATION_ENABLED=True,
        MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
        MDF_FUNDING_WRITER_INTEGRATION_ENABLED=False,
    ):
        result = collector.save_open_interest_history_contract(
            pair, rows,
            evaluation_time=SVC_EVAL,
            collection_timestamp=SVC_COLL,
        )
    assert result["accepted"] == 2, result
    assert result["rejected"] == 4, result
    assert result["duplicates"] == 1, result
    stored = list(OpenInterestHistory.objects.filter(pair=pair).order_by("timestamp"))
    assert len(stored) == 2
    assert [row.open_interest for row in stored] == [Decimal("50"), Decimal("0")]
    assert stored[1].open_interest is not None
    for row in stored:
        assert row.status == "OK"
        assert row.schema_ingestion_version == APPROVED_OI_SCHEMA_VERSION
        assert row.source_exchange == "bybit"
        assert row.source == "bybit"
        assert row.timestamp == row.event_timestamp
        assert row.collection_timestamp == SVC_COLL
    assert not OpenInterestHistory.objects.filter(
        pair=pair, status__isnull=False, open_interest__isnull=True,
    ).exists()
    assert FundingHistory.objects.count() == before["FundingHistory"]
    assert DerivativesMetric.objects.count() == before["DerivativesMetric"]
    assert Candle.objects.count() == before["Candle"]

    missing_times_event = base + timedelta(minutes=10)
    with override_settings(
        MDF_OI_WRITER_INTEGRATION_ENABLED=True,
        MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
        MDF_FUNDING_WRITER_INTEGRATION_ENABLED=False,
    ):
        with pytest.raises(ValueError):
            collector.save_open_interest_history(
                pair, [_oi_row(missing_times_event, oi=Decimal("10"))],
            )
    assert not OpenInterestHistory.objects.filter(
        pair=pair, timestamp=missing_times_event,
    ).exists()


def test_services_flag_on_sync_history_explicit_utc_and_fail_closed_before_fetch():
    account, pair = _make_pair()
    collector = CryptoCollector("bybit", account)
    oi_ts = datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc)
    with override_settings(
        MDF_OI_WRITER_INTEGRATION_ENABLED=True,
        MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
        MDF_FUNDING_WRITER_INTEGRATION_ENABLED=False,
    ), patch.object(collector, "fetch_ohlcv_range", return_value=[]) as fetch_candles, \
         patch.object(collector, "fetch_funding_history", return_value=[]) as fetch_funding, \
         patch.object(
             collector, "fetch_open_interest_history",
             return_value=[_oi_row(oi_ts, oi=Decimal("42"), usd=Decimal("4200"))],
         ) as fetch_oi:
        result = collector.sync_history(
            pair.symbol,
            days=2,
            account=account,
            skip_oi=False,
            evaluation_time=SVC_EVAL,
            collection_timestamp=SVC_COLL,
        )
        fetch_candles.assert_called_once()
        fetch_funding.assert_called_once()
        fetch_oi.assert_called_once()
        assert fetch_oi.call_args.kwargs["since"] == SVC_EVAL - timedelta(days=2)
    assert result["oi"] == 1
    row = OpenInterestHistory.objects.get(pair=pair, timestamp=oi_ts)
    assert row.open_interest == Decimal("42")
    assert row.status == "OK"
    assert row.event_timestamp == oi_ts
    assert row.collection_timestamp == SVC_COLL
    assert row.source_exchange == "bybit"

    saved = OpenInterestHistory.objects.filter(pair=pair).count()
    with override_settings(
        MDF_OI_WRITER_INTEGRATION_ENABLED=True,
        MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
        MDF_FUNDING_WRITER_INTEGRATION_ENABLED=False,
    ), patch.object(collector, "fetch_ohlcv_range") as fc, \
         patch.object(collector, "fetch_funding_history") as ff, \
         patch.object(collector, "fetch_open_interest_history") as fo:
        with pytest.raises(ValueError):
            collector.sync_history(pair.symbol, days=2, account=account)
        fc.assert_not_called()
        ff.assert_not_called()
        fo.assert_not_called()
    assert OpenInterestHistory.objects.filter(pair=pair).count() == saved


def test_historical_importer_flag_on_contract_oi_valid_zero_and_errors():
    account = ExchangeAccount.objects.create(
        name="F5-2 Contract Importer Binance", exchange_id="binance",
        is_testnet=True, research_only=True, is_active=True,
    )
    base = f"F52IM{uuid.uuid4().hex[:6].upper()}"
    importer = HistoricalDataImporter(max_workers=1)
    kline_zip = _kline_zip()
    mixed_zip = _metrics_zip_mixed()
    with override_settings(
        MDF_OI_WRITER_INTEGRATION_ENABLED=True,
        MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
        MDF_FUNDING_WRITER_INTEGRATION_ENABLED=False,
    ), patch.object(
        historical_importer, "iter_days", return_value=[date(2026, 12, 9)],
    ), patch.object(
        importer, "_download_zip",
        side_effect=lambda url: kline_zip if "klines" in url else None,
    ), patch.object(
        importer, "_download_zip_attempt",
        side_effect=lambda url: (
            _attempt(value=mixed_zip) if "metrics" in url
            else _attempt(reason_code="NO_DATA")
        ),
    ):
        stats = importer.import_binance_vision(
            account, base, "2026-12", "2026-12", timeframe="1h",
            include_funding=False, include_oi=True, oi_days=1,
            evaluation_time=EVAL, collection_timestamp=COLL,
        )
    pair = TradingPair.objects.get(
        symbol=to_perp_symbol(base), exchange=account,
    )
    assert stats["kline_files"] == 1
    assert stats["oi"] == 2, stats
    assert stats["oi_rejected"] == 3, stats
    assert stats["oi_files"] == 1
    assert stats["oi_errors"] == 0
    assert stats["oi_missing"] == 0
    assert stats["oi_duplicates"] == 0
    rows = list(OpenInterestHistory.objects.filter(pair=pair).order_by("timestamp"))
    assert len(rows) == 2
    assert rows[0].timestamp == datetime(2026, 12, 9, 0, 0, tzinfo=dt_timezone.utc)
    assert rows[0].event_timestamp == rows[0].timestamp
    assert rows[0].collection_timestamp == COLL
    assert rows[0].open_interest == Decimal("123.45")
    assert rows[0].open_interest_usd == Decimal("6789.0")
    assert rows[0].mark_price is None
    assert rows[0].source == "binance"
    assert rows[0].source_exchange == "binance"
    assert rows[0].source != "binance_vision"
    assert rows[0].status == "OK"
    assert rows[0].schema_ingestion_version == APPROVED_OI_SCHEMA_VERSION
    assert rows[1].timestamp == datetime(2026, 12, 9, 1, 0, tzinfo=dt_timezone.utc)
    assert rows[1].open_interest == Decimal("0")
    assert rows[1].open_interest is not None
    assert OpenInterestHistory.objects.filter(
        pair=pair, source="binance_vision",
    ).count() == 0
    assert not OpenInterestHistory.objects.filter(
        pair=pair, status__in=["MISSING", "ERROR"],
    ).exists()


def test_historical_importer_flag_on_source_error_isolation_and_cross_exchange():
    account = ExchangeAccount.objects.create(
        name="F5-2 Isolation Binance", exchange_id="binance",
        is_testnet=True, research_only=True, is_active=True,
    )
    base = f"F52ISO{uuid.uuid4().hex[:6].upper()}"
    importer = HistoricalDataImporter(max_workers=1)
    kline_zip = _kline_zip()
    mixed_zip = _metrics_zip_mixed()

    def attempt_for_url(url):
        if "2026-12-08" in url:
            return _attempt(reason_code="NO_DATA", detail="404")
        return _attempt(value=mixed_zip)

    with override_settings(
        MDF_OI_WRITER_INTEGRATION_ENABLED=True,
        MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
        MDF_FUNDING_WRITER_INTEGRATION_ENABLED=False,
    ), patch.object(
        historical_importer, "iter_days",
        return_value=[date(2026, 12, 8), date(2026, 12, 9)],
    ), patch.object(
        importer, "_download_zip",
        side_effect=lambda url: kline_zip if "klines" in url else None,
    ), patch.object(
        importer, "_download_zip_attempt", side_effect=attempt_for_url,
    ):
        stats = importer.import_binance_vision(
            account, base, "2026-12", "2026-12", timeframe="1h",
            include_funding=False, include_oi=True, oi_days=2,
            evaluation_time=EVAL, collection_timestamp=COLL,
        )
    pair = TradingPair.objects.get(
        symbol=to_perp_symbol(base), exchange=account,
    )
    assert stats["oi"] == 2, stats
    assert stats["oi_missing"] == 1, stats
    assert stats["oi_errors"] == 0, stats
    assert stats["oi_files"] == 1
    assert OpenInterestHistory.objects.filter(pair=pair).count() == 2
    assert not OpenInterestHistory.objects.filter(
        pair=pair, status__in=["MISSING", "ERROR"],
    ).exists()
    assert not OpenInterestHistory.objects.filter(
        pair=pair,
        timestamp__lt=datetime(2026, 12, 9, 0, 0, tzinfo=dt_timezone.utc),
    ).exists()

    bybit_account = ExchangeAccount.objects.create(
        name="F5-2 Cross Exchange Bybit", exchange_id="bybit",
        is_testnet=True, research_only=True, is_active=True,
    )
    bybit_base = f"F52CROSS{uuid.uuid4().hex[:6].upper()}"
    importer_bybit = HistoricalDataImporter(max_workers=1)
    with override_settings(
        MDF_OI_WRITER_INTEGRATION_ENABLED=True,
        MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
        MDF_FUNDING_WRITER_INTEGRATION_ENABLED=False,
    ), patch.object(
        historical_importer, "iter_days", return_value=[date(2026, 12, 9)],
    ), patch.object(
        importer_bybit, "_download_zip",
        side_effect=lambda url: kline_zip if "klines" in url else None,
    ), patch.object(
        importer_bybit, "_download_zip_attempt",
        side_effect=AssertionError("OI download must not start on mismatch"),
    ):
        cross_stats = importer_bybit.import_binance_vision(
            bybit_account, bybit_base, "2026-12", "2026-12", timeframe="1h",
            include_funding=False, include_oi=True, oi_days=1,
            evaluation_time=EVAL, collection_timestamp=COLL,
        )
    bybit_pair = TradingPair.objects.get(
        symbol=to_perp_symbol(bybit_base), exchange=bybit_account,
    )
    assert bybit_pair.exchange.exchange_id == "bybit"
    assert cross_stats["oi"] == 0, cross_stats
    assert cross_stats["oi_errors"] >= 1, cross_stats
    assert cross_stats["oi_files"] == 0
    assert OpenInterestHistory.objects.filter(pair=bybit_pair).count() == 0
    assert OpenInterestHistory.objects.filter(
        pair=bybit_pair, source="binance_vision",
    ).count() == 0


def test_historical_importer_flag_on_requires_explicit_utc_before_fetch():
    account = ExchangeAccount.objects.create(
        name="F5-2 Times Binance", exchange_id="binance",
        is_testnet=True, research_only=True, is_active=True,
    )
    base = f"F52TIME{uuid.uuid4().hex[:6].upper()}"
    importer = HistoricalDataImporter(max_workers=1)
    wrong_tz = dt_timezone(timedelta(hours=3))
    cases = [
        ("missing", None, None),
        ("missing_collection", EVAL, None),
        ("naive", datetime(2026, 12, 10, 1, 0), COLL),
        ("naive_collection", EVAL, datetime(2026, 12, 10, 0, 5)),
        ("non_utc", datetime(2026, 12, 10, 4, 0, tzinfo=wrong_tz), COLL),
        ("non_utc_collection", EVAL, datetime(2026, 12, 10, 3, 5, tzinfo=wrong_tz)),
    ]
    for label, eval_time, coll_time in cases:
        with override_settings(
            MDF_OI_WRITER_INTEGRATION_ENABLED=True,
            MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
            MDF_FUNDING_WRITER_INTEGRATION_ENABLED=False,
        ), patch.object(importer, "_download_zip") as dl, \
             patch.object(importer, "_download_zip_attempt") as dla:
            with pytest.raises(ValueError):
                importer.import_binance_vision(
                    account, base, "2026-12", "2026-12", timeframe="1h",
                    include_funding=False, include_oi=True, oi_days=1,
                    evaluation_time=eval_time, collection_timestamp=coll_time,
                )
            dl.assert_not_called()
            dla.assert_not_called()


def test_historical_importer_flag_off_preserves_legacy_oi_import():
    account = ExchangeAccount.objects.create(
        name="F5-2 Legacy Binance", exchange_id="binance",
        is_testnet=True, research_only=True, is_active=True,
    )
    base = f"F52LEG{uuid.uuid4().hex[:6].upper()}"
    importer = HistoricalDataImporter(max_workers=1)
    kline_zip = _kline_zip()
    valid_zip = _metrics_zip_valid()

    def legacy_download(url):
        if "klines" in url:
            return kline_zip
        if "metrics" in url:
            return valid_zip
        return None

    with override_settings(
        MDF_OI_WRITER_INTEGRATION_ENABLED=False,
        MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False,
        MDF_FUNDING_WRITER_INTEGRATION_ENABLED=False,
    ), patch.object(
        historical_importer, "iter_days", return_value=[date(2026, 12, 9)],
    ), patch.object(
        importer, "_download_zip", side_effect=legacy_download,
    ), patch.object(
        oi_writer, "write_oi_history", side_effect=AssertionError("must not run"),
    ):
        stats = importer.import_binance_vision(
            account, base, "2026-12", "2026-12", timeframe="1h",
            include_funding=False, include_oi=True, oi_days=1,
        )
    pair = TradingPair.objects.get(
        symbol=to_perp_symbol(base), exchange=account,
    )
    assert stats["oi"] == 2
    rows = list(OpenInterestHistory.objects.filter(pair=pair).order_by("timestamp"))
    assert len(rows) == 2
    assert [row.open_interest for row in rows] == [Decimal("123.45"), Decimal("0")]
    for row in rows:
        assert row.source == "binance_vision"
        assert row.status is None
        assert row.event_timestamp is None
        assert row.collection_timestamp is None
        assert row.source_exchange is None
        assert row.schema_ingestion_version is None
        assert row.reason_code is None
        assert row.detail is None
