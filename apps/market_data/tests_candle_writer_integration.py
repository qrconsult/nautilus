"""Disposable/mocked integration tests for P3-06B Candle writer wiring.

Uses synthetic disposable SQLite only; dotenv.load_dotenv is patched to no-op
before Django setup and the configured DATABASE_PATH is asserted under the
approved proof root. No production/restored/forensic DB, .env, network,
scheduler process, collector process or import activation is used.
"""
from __future__ import annotations

import ast
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
import io
import os
from pathlib import Path
import sys
import types
import uuid
from unittest.mock import Mock, patch
import zipfile

import pytest
import requests

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

PROOF_ROOT = Path("C:/Users/user/AppData/Local/Temp/nautilus-p3-05a-proof")
RUN_ID = os.environ.get("P3_06B_TEST_RUN_ID") or f"20261228-p3-06b-tests-{uuid.uuid4().hex[:8]}"
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "integration_tests.sqlite3"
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
from django.db.models.query import QuerySet  # noqa: E402
from django.test import override_settings  # noqa: E402

configured_db = Path(settings.DATABASES["default"]["NAME"]).resolve()
assert configured_db == DB_PATH.resolve(), (configured_db, DB_PATH)
assert PROOF_ROOT.resolve() in configured_db.parents
assert "db.sqlite3" not in configured_db.name.lower()

from apps.accounts.models import SystemGlobalSettings  # noqa: E402
from apps.exchanges.models import ExchangeAccount, TradingPair  # noqa: E402
from apps.market_data import candle_writer  # noqa: E402
from apps.market_data import historical_importer  # noqa: E402
from apps.market_data import study_bars  # noqa: E402
from apps.market_data import tasks as tasks_module  # noqa: E402
from apps.market_data.candle_writer import (  # noqa: E402
    OUTCOME_ACCEPTED,
    OUTCOME_OBSERVATION,
    OUTCOME_REJECTED,
    WriteOutcome,
)
from apps.market_data.historical_importer import (  # noqa: E402
    HistoricalDataImporter,
    to_binance_symbol,
    to_perp_symbol,
)
from apps.market_data.management.commands import run_scheduler as run_scheduler_module  # noqa: E402
from apps.market_data.models import Candle, CandleObservation  # noqa: E402
from apps.market_data.services import CandleReadAttempt, CryptoCollector  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _migrate_disposable_db():
    call_command(
        "migrate", "market_data", "0010_candle_contract_package_a",
        verbosity=0, interactive=False,
    )
    yield


_counter = 0


def _make_account(exchange_id: str = "bybit") -> ExchangeAccount:
    global _counter
    _counter += 1
    return ExchangeAccount.objects.create(
        name=f"P3-06B Synthetic {_counter}",
        exchange_id=exchange_id,
        is_testnet=True,
        research_only=True,
        is_active=True,
    )


def _make_pair(exchange_id: str = "bybit"):
    global _counter
    _counter += 1
    account = _make_account(exchange_id)
    return TradingPair.objects.create(
        exchange=account,
        symbol=f"P306B{_counter}/USDT:USDT",
        base_asset=f"P306B{_counter}",
        quote_asset="USDT",
    )


def _row(ts: datetime, *, close: str = "105", zero: bool = False):
    if zero:
        return {
            "timestamp": ts,
            "open": Decimal("0"),
            "high": Decimal("0"),
            "low": Decimal("0"),
            "close": Decimal("0"),
            "volume": Decimal("0"),
        }
    return {
        "timestamp": ts,
        "open": Decimal("100"),
        "high": Decimal("110"),
        "low": Decimal("90"),
        "close": Decimal(close),
        "volume": Decimal("1000"),
    }


def _assert_no_candle_orm_writes(module_path: Path, function_names: set[str]):
    source = module_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    seen = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in function_names:
            seen.add(node.name)
            segment = ast.get_source_segment(source, node) or ""
            assert "Candle.objects" not in segment, (module_path.name, node.name)
            assert "CandleObservation.objects" not in segment, (module_path.name, node.name)
            assert "Candle(" not in segment, (module_path.name, node.name)
    assert seen == function_names


@contextmanager
def _forbid_orm_writes():
    calls = []

    def blocked(name):
        def _raise(*args, **kwargs):
            calls.append(name)
            raise AssertionError(f"direct ORM write blocked: {name}")
        return _raise

    with ExitStack() as stack:
        for name in ("create", "bulk_create", "bulk_update", "update", "delete", "update_or_create"):
            stack.enter_context(patch.object(QuerySet, name, side_effect=blocked(name)))
        yield calls


def _write_outcome_accepted(*args, **kwargs):
    return WriteOutcome(outcome=OUTCOME_ACCEPTED, candle_id=1)


def _write_outcome_observation(*args, **kwargs):
    return WriteOutcome(
        outcome=OUTCOME_OBSERVATION,
        observation_id=1,
        observation_status="MISSING",
    )


def test_enabled_save_candles_routes_writer_and_uses_explicit_times():
    pair = _make_pair()
    event = datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc)
    collection = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
    evaluation = datetime(2026, 1, 2, 12, 5, tzinfo=timezone.utc)
    collector = CryptoCollector("bybit")

    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True):
        accepted = collector.save_candles(
            pair, "1h", [_row(event)],
            evaluation_time=evaluation,
            collection_timestamp=collection,
        )

    assert accepted == 1
    candle = Candle.objects.get(pair=pair, timeframe="1h", event_timestamp=event)
    assert candle.status == "OK"
    assert candle.timestamp == event
    assert candle.collection_timestamp == collection
    assert candle.source_exchange == "bybit"
    assert candle.schema_ingestion_version == "candle-contract-v1"


def test_services_enabled_branch_delegates_and_blocks_direct_orm():
    pair = _make_pair()
    collector = CryptoCollector("bybit")
    event = datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc)
    collection = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
    evaluation = datetime(2026, 1, 2, 12, 5, tzinfo=timezone.utc)

    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         _forbid_orm_writes() as blocked, \
         patch.object(candle_writer, "write_candle", side_effect=_write_outcome_accepted) as writer_spy:
        accepted = collector.save_candles(
            pair, "1h", [_row(event)],
            evaluation_time=evaluation,
            collection_timestamp=collection,
        )

    assert accepted == 1
    assert blocked == []
    assert Candle.objects.filter(pair=pair).count() == 0
    assert writer_spy.call_count == 1
    kwargs = writer_spy.call_args.kwargs
    assert kwargs["evaluation_time"] == evaluation
    assert kwargs["collection_timestamp"] == collection
    assert kwargs["source_exchange"] == "bybit"
    assert kwargs["schema_ingestion_version"] == "candle-contract-v1"
    assert kwargs["event_timestamp"] == event

    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         _forbid_orm_writes() as blocked, \
         patch.object(candle_writer, "record_candle_observation", side_effect=_write_outcome_observation) as obs_spy, \
         patch.object(collector, "fetch_ohlcv_rows_attempt", return_value=CandleReadAttempt([], "NO_DATA", "empty")):
        result = collector.fetch_and_save_candles(
            pair.symbol, "1h", account=pair.exchange,
            evaluation_time=evaluation, collection_timestamp=collection,
        )

    assert result == 0
    assert blocked == []
    assert CandleObservation.objects.filter(pair=pair).count() == 0
    assert obs_spy.call_count == 1
    assert obs_spy.call_args.kwargs["reason_code"] == "NO_DATA"
    assert obs_spy.call_args.kwargs["collection_timestamp"] == collection


def test_enabled_branch_has_no_direct_candle_orm_in_scoped_helpers():
    _assert_no_candle_orm_writes(
        REPO_ROOT / "apps/market_data/services.py",
        {
            "_write_candle_row_contract",
            "_save_candles_contract",
            "_record_candle_attempt_observation",
            "_fetch_and_save_candles_contract",
            "save_candles_attempt",
            "_sync_history_contract",
        },
    )
    _assert_no_candle_orm_writes(
        REPO_ROOT / "apps/market_data/historical_importer.py",
        {"_write_row_contract", "_process_contract_rows", "_record_pair_observation"},
    )
    _assert_no_candle_orm_writes(
        REPO_ROOT / "apps/market_data/study_bars.py",
        {"_reconcile_write_contract", "_record_study_observation"},
    )
    _assert_no_candle_orm_writes(
        REPO_ROOT / "apps/market_data/tasks.py",
        {"_record_contract_candle_attempt"},
    )


def test_explicit_evaluation_time_strict_a1_and_separate_collection():
    pair = _make_pair()
    collector = CryptoCollector("bybit")
    evaluation = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
    collection = datetime(2026, 1, 3, 0, 0, tzinfo=timezone.utc)
    closed = datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc)
    equality = datetime(2026, 1, 2, 11, 0, tzinfo=timezone.utc)
    not_closed = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
    off_grid = datetime(2026, 1, 2, 10, 30, tzinfo=timezone.utc)

    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True):
        accepted = collector.save_candles(
            pair, "1h",
            [_row(closed), _row(equality), _row(not_closed), _row(off_grid)],
            evaluation_time=evaluation, collection_timestamp=collection,
        )
        naive = collector.save_candles(
            pair, "1h", [_row(datetime(2026, 1, 2, 9, 0))],
            evaluation_time=datetime(2026, 1, 2, 12, 0),
            collection_timestamp=datetime(2026, 1, 2, 12, 5),
        )

    assert accepted == 1
    assert naive == 0
    rows = list(Candle.objects.filter(pair=pair, timeframe="1h"))
    assert len(rows) == 1
    assert rows[0].event_timestamp == closed
    assert rows[0].collection_timestamp == collection
    assert rows[0].timestamp == closed


def test_duplicate_reject_including_legacy_and_cross_source_collision():
    pair = _make_pair()
    collector = CryptoCollector("bybit")
    event = datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc)
    evaluation = datetime(2026, 1, 2, 12, 5, tzinfo=timezone.utc)
    collection = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)

    legacy = Candle.objects.create(
        pair=pair, timeframe="1h", timestamp=event,
        open=Decimal("1"), high=Decimal("2"), low=Decimal("1"),
        close=Decimal("1.5"), volume=Decimal("9"),
    )
    legacy_snapshot = (
        legacy.pk, legacy.pair_id, legacy.timeframe, legacy.timestamp,
        legacy.open, legacy.high, legacy.low, legacy.close, legacy.volume,
        legacy.event_timestamp, legacy.collection_timestamp,
        legacy.source_exchange, legacy.status, legacy.schema_ingestion_version,
    )
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True):
        rejected_legacy = collector.save_candles(
            pair, "1h", [_row(event, close="200")],
            evaluation_time=evaluation, collection_timestamp=collection,
        )
    legacy.refresh_from_db()
    assert rejected_legacy == 0
    assert Candle.objects.filter(pair=pair).count() == 1
    assert (
        legacy.pk, legacy.pair_id, legacy.timeframe, legacy.timestamp,
        legacy.open, legacy.high, legacy.low, legacy.close, legacy.volume,
        legacy.event_timestamp, legacy.collection_timestamp,
        legacy.source_exchange, legacy.status, legacy.schema_ingestion_version,
    ) == legacy_snapshot

    pair2 = _make_pair()
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True):
        first = collector.save_candles(
            pair2, "1h", [_row(event)],
            evaluation_time=evaluation, collection_timestamp=collection,
        )
        second = collector.save_candles(
            pair2, "1h", [_row(event, close="999")],
            evaluation_time=evaluation, collection_timestamp=collection,
        )
    assert (first, second) == (1, 0)
    assert Candle.objects.filter(pair=pair2).count() == 1
    assert Candle.objects.get(pair=pair2).close == Decimal("105")

    pair3 = _make_pair()
    Candle.objects.create(
        pair=pair3, timeframe="1h", timestamp=event,
        event_timestamp=event, collection_timestamp=collection,
        open=Decimal("1"), high=Decimal("2"), low=Decimal("1"),
        close=Decimal("1.5"), volume=Decimal("9"),
        source_exchange="binance", status="OK",
        schema_ingestion_version="candle-contract-v0",
    )
    existing = Candle.objects.get(pair=pair3)
    before = (existing.pk, existing.close, existing.source_exchange, existing.schema_ingestion_version)
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True):
        rejected_cross = collector.save_candles(
            pair3, "1h", [_row(event, close="200")],
            evaluation_time=evaluation, collection_timestamp=collection,
        )
    existing.refresh_from_db()
    assert rejected_cross == 0
    assert (existing.pk, existing.close, existing.source_exchange, existing.schema_ingestion_version) == before


def test_provenance_and_pair_resolution_fail_closed():
    collector = CryptoCollector("bybit")
    evaluation = datetime(2026, 1, 2, 12, 5, tzinfo=timezone.utc)
    collection = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
    event = datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc)

    no_exchange = TradingPair.objects.create(
        symbol=f"NOEX{uuid.uuid4().hex[:8]}/USDT:USDT",
        base_asset="NOEX", quote_asset="USDT",
    )
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True):
        assert collector.save_candles(
            no_exchange, "1h", [_row(event)],
            evaluation_time=evaluation, collection_timestamp=collection,
        ) == 0
    assert Candle.objects.filter(pair=no_exchange).count() == 0

    pair = _make_pair("bybit")
    wrong_collector = CryptoCollector("binance")
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True):
        assert wrong_collector.save_candles(
            pair, "1h", [_row(event)],
            evaluation_time=evaluation, collection_timestamp=collection,
        ) == 0
    assert Candle.objects.filter(pair=pair).count() == 0

    pair_count = TradingPair.objects.count()
    symbol = f"NOHEX{uuid.uuid4().hex[:8]}/USDT:USDT"
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         patch.object(collector, "fetch_ohlcv_rows_attempt", side_effect=AssertionError("read must not run")):
        assert collector.fetch_and_save_candles(
            symbol, "1h", account=None,
            evaluation_time=evaluation, collection_timestamp=collection,
        ) == 0
    assert TradingPair.objects.count() == pair_count
    assert not TradingPair.objects.filter(symbol=symbol).exists()

    unsaved = ExchangeAccount(name="Unsaved", exchange_id="bybit")
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         patch.object(collector, "fetch_ohlcv_rows_attempt", side_effect=AssertionError("read must not run")):
        assert collector.fetch_and_save_candles(
            symbol, "1h", account=unsaved,
            evaluation_time=evaluation, collection_timestamp=collection,
        ) == 0
    assert TradingPair.objects.count() == pair_count

    existing_no_exchange = no_exchange
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         patch.object(collector, "fetch_ohlcv_rows_attempt", side_effect=AssertionError("read must not run")):
        assert collector.fetch_and_save_candles(
            existing_no_exchange.symbol, "1h", account=None,
            evaluation_time=evaluation, collection_timestamp=collection,
        ) == 0
    assert TradingPair.objects.filter(pk=existing_no_exchange.pk, exchange__isnull=True).exists()
    assert CandleObservation.objects.filter(pair=existing_no_exchange).count() == 0


def test_missing_and_failed_read_observations_no_candle_or_zero():
    pair = _make_pair("bybit")
    collector = CryptoCollector("bybit")
    evaluation = datetime(2026, 1, 2, 12, 5, tzinfo=timezone.utc)
    collection = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)

    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         patch.object(collector, "fetch_ohlcv_rows_attempt", return_value=CandleReadAttempt([], "NO_DATA", "empty")):
        assert collector.fetch_and_save_candles(
            pair.symbol, "1h", account=pair.exchange,
            evaluation_time=evaluation, collection_timestamp=collection,
        ) == 0
    assert Candle.objects.filter(pair=pair).count() == 0
    missing = CandleObservation.objects.get(pair=pair, timeframe="1h")
    assert missing.status == "MISSING"
    assert missing.reason_code == "NO_DATA"
    assert missing.collection_timestamp == collection
    assert missing.event_timestamp is None
    assert missing.source_exchange == "bybit"
    assert missing.schema_ingestion_version == "candle-contract-v1"

    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         patch.object(collector, "fetch_ohlcv_rows_attempt", return_value=CandleReadAttempt([], "READ_TIMEOUT", "slow")):
        assert collector.fetch_and_save_candles(
            pair.symbol, "1h", account=pair.exchange,
            evaluation_time=evaluation, collection_timestamp=collection,
        ) == 0
    assert Candle.objects.filter(pair=pair).count() == 0
    error = CandleObservation.objects.get(pair=pair, timeframe="1h", reason_code="READ_TIMEOUT")
    assert error.status == "ERROR"
    assert error.detail == "slow"

    pair_sync = _make_pair("bybit")
    collector_sync = CryptoCollector("bybit")
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         patch.object(collector_sync, "_fetch_ohlcv_range_attempt", return_value=CandleReadAttempt([], "READ_ERROR", "boom")), \
         patch.object(collector_sync, "fetch_funding_history", return_value=[]):
        result = collector_sync.sync_history(
            pair_sync.symbol, "1h", days=2, account=pair_sync.exchange, skip_oi=True,
            evaluation_time=evaluation, collection_timestamp=collection,
        )
    assert result["candles"] == 0
    assert Candle.objects.filter(pair=pair_sync).count() == 0
    obs = CandleObservation.objects.get(pair=pair_sync, timeframe="1h", reason_code="READ_ERROR")
    assert obs.status == "ERROR"


def test_real_zero_accepted_only_as_ok_and_12h_excluded():
    pair = _make_pair("bybit")
    collector = CryptoCollector("bybit")
    event = datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc)
    evaluation = datetime(2026, 1, 2, 12, 5, tzinfo=timezone.utc)
    collection = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)

    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True):
        accepted = collector.save_candles(
            pair, "1h", [_row(event, zero=True)],
            evaluation_time=evaluation, collection_timestamp=collection,
        )
        rejected_12h = collector.save_candles(
            pair, "12h", [_row(event)],
            evaluation_time=evaluation, collection_timestamp=collection,
        )
    assert accepted == 1
    assert rejected_12h == 0
    zero_candle = Candle.objects.get(pair=pair, timeframe="1h")
    assert zero_candle.status == "OK"
    assert zero_candle.open == Decimal("0") and zero_candle.volume == Decimal("0")
    assert Candle.objects.filter(pair=pair, timeframe="12h").count() == 0

    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         patch.object(collector, "fetch_ohlcv_rows_attempt", return_value=CandleReadAttempt([], "NO_DATA", "empty")):
        assert collector.fetch_and_save_candles(
            pair.symbol, "12h", account=pair.exchange,
            evaluation_time=evaluation, collection_timestamp=collection,
        ) == 0
    assert CandleObservation.objects.filter(pair=pair, timeframe="12h").count() == 0


def test_study_enabled_routes_missing_bar_duplicate_and_read_error():
    pair = _make_pair("bybit")
    now = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
    collection = datetime(2026, 1, 2, 12, 1, tzinfo=timezone.utc)
    step = study_bars.timeframe_delta("1h")
    start = study_bars.closed_end("1h", now) - 300 * step
    values = (Decimal("100"), Decimal("110"), Decimal("90"), Decimal("105"), Decimal("1000"))

    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         patch.object(study_bars, "_page", return_value={start: values}), \
         patch("django.utils.timezone.now", return_value=collection):
        checked, missing, changed = study_bars.reconcile(object(), pair, "1h", now, apply=True)
    assert (checked, missing, changed) == (1, 1, 0)
    candle = Candle.objects.get(pair=pair, timeframe="1h", event_timestamp=start)
    assert candle.status == "OK"
    assert candle.collection_timestamp == collection
    assert candle.timestamp == start

    legacy_ts = start
    legacy = Candle.objects.get(pair=pair, timeframe="1h", timestamp=legacy_ts)
    # Convert to a legacy-shaped row through DB update only in the test fixture;
    # verify a changed source bar is rejected by U-03 and legacy row is untouched.
    Candle.objects.filter(pk=legacy.pk).update(
        event_timestamp=None, collection_timestamp=None, source_exchange=None,
        status=None, schema_ingestion_version=None, open=Decimal("1"), high=Decimal("2"),
        low=Decimal("1"), close=Decimal("1.5"), volume=Decimal("9"),
    )
    legacy.refresh_from_db()
    legacy_snapshot = (
        legacy.pk, legacy.timestamp, legacy.open, legacy.high, legacy.low,
        legacy.close, legacy.volume, legacy.event_timestamp, legacy.collection_timestamp,
        legacy.source_exchange, legacy.status, legacy.schema_ingestion_version,
    )
    changed_values = (Decimal("100"), Decimal("110"), Decimal("90"), Decimal("200"), Decimal("1000"))
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         patch.object(study_bars, "_page", return_value={legacy_ts: changed_values}), \
         patch("django.utils.timezone.now", return_value=collection):
        checked, missing, changed = study_bars.reconcile(object(), pair, "1h", now, apply=True)
    legacy.refresh_from_db()
    assert (checked, missing, changed) == (1, 0, 1)
    assert (
        legacy.pk, legacy.timestamp, legacy.open, legacy.high, legacy.low,
        legacy.close, legacy.volume, legacy.event_timestamp, legacy.collection_timestamp,
        legacy.source_exchange, legacy.status, legacy.schema_ingestion_version,
    ) == legacy_snapshot

    pair2 = _make_pair("bybit")
    start2 = study_bars.closed_end("1h", now) - 300 * step
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         patch.object(study_bars, "_page", side_effect=ValueError("Incomplete Bybit page")), \
         patch("django.utils.timezone.now", return_value=collection), \
         pytest.raises(ValueError):
        study_bars.reconcile(object(), pair2, "1h", now, apply=True)
    assert Candle.objects.filter(pair=pair2).count() == 0
    obs = CandleObservation.objects.get(pair=pair2, timeframe="1h")
    assert obs.status == "ERROR"
    assert obs.reason_code == "READ_VALIDATION_ERROR"
    assert obs.detail == "Incomplete Bybit page"
    assert start2 == start

    pair3 = _make_pair("bybit")
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         patch.object(study_bars, "_page", return_value={start: values}), \
         patch("django.utils.timezone.now", return_value=collection):
        checked, missing, changed = study_bars.reconcile(object(), pair3, "1h", now, apply=False)
    assert (checked, missing, changed) == (1, 1, 0)
    assert Candle.objects.filter(pair=pair3).count() == 0
    assert CandleObservation.objects.filter(pair=pair3).count() == 0


def test_tasks_helper_explicit_times_12h_exclusion_and_failure_isolation():
    pair = _make_pair("bybit")
    attempt = CandleReadAttempt(rows=[_row(datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc))])
    evaluation = datetime(2026, 1, 2, 12, 5, tzinfo=timezone.utc)
    collection = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
    collector = Mock()
    collector.save_candles_attempt.return_value = 2

    result = tasks_module._record_contract_candle_attempt(
        collector, pair, "1h", attempt,
        evaluation_time=evaluation, collection_timestamp=collection,
    )
    assert result == 2
    collector.save_candles_attempt.assert_called_once_with(
        pair, "1h", attempt,
        evaluation_time=evaluation, collection_timestamp=collection,
    )

    collector.reset_mock()
    assert tasks_module._record_contract_candle_attempt(
        collector, pair, "12h", attempt,
        evaluation_time=evaluation, collection_timestamp=collection,
    ) == 0
    collector.save_candles_attempt.assert_not_called()

    collector.save_candles_attempt.side_effect = RuntimeError("one pair failed")
    assert tasks_module._record_contract_candle_attempt(
        collector, pair, "1h", attempt,
        evaluation_time=evaluation, collection_timestamp=collection,
    ) == 0


def test_run_scheduler_study_path_mocked_no_candle_write():
    account, _ = ExchangeAccount.objects.update_or_create(
        pk=1,
        defaults={
            "name": "P3-06B Study Scheduler",
            "exchange_id": "bybit",
            "balance_usdt": Decimal("0"),
            "is_active": True,
        },
    )
    TradingPair.objects.get_or_create(
        exchange=account,
        symbol="BTC/USDT:USDT",
        defaults={"base_asset": "BTC", "quote_asset": "USDT", "is_active": True},
    )
    fake_settings = types.SimpleNamespace(execution_mode="SIGNALS")
    fake_manager = Mock()
    fake_manager.order_by.return_value.first.return_value = fake_settings
    before_candles = Candle.objects.count()
    with patch.object(SystemGlobalSettings, "objects", fake_manager), \
         patch("apps.market_data.study.collect_study") as collect_mock:
        run_scheduler_module.run_study()
    assert collect_mock.call_count == 1
    assert collect_mock.call_args.args[0].pk == 1
    assert Candle.objects.count() == before_candles


def test_gate_off_preserves_legacy_branch():
    pair = _make_pair("bybit")
    collector = CryptoCollector("bybit")
    event = datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc)
    with patch.object(candle_writer, "write_candle", side_effect=AssertionError("writer must not run")):
        accepted = collector.save_candles(pair, "1h", [_row(event)])
    assert accepted == 1
    candle = Candle.objects.get(pair=pair, timeframe="1h")
    assert candle.status is None
    assert candle.event_timestamp is None
    assert candle.source_exchange is None


def test_legacy_rows_preserved_through_enabled_error_and_duplicate_paths():
    pair = _make_pair("bybit")
    collector = CryptoCollector("bybit")
    evaluation = datetime(2026, 1, 2, 12, 5, tzinfo=timezone.utc)
    collection = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
    stamps = [
        datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc),
        datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
        datetime(2026, 1, 2, 0, 0, tzinfo=timezone.utc),
    ]
    legacy_rows = []
    for idx, ts in enumerate(stamps):
        legacy_rows.append(Candle.objects.create(
            pair=pair, timeframe="12h" if idx == 1 else "1h", timestamp=ts,
            open=Decimal("0") if idx == 2 else Decimal("100"),
            high=Decimal("0") if idx == 2 else Decimal("110"),
            low=Decimal("0") if idx == 2 else Decimal("90"),
            close=Decimal("0") if idx == 2 else Decimal("105"),
            volume=Decimal("0") if idx == 2 else Decimal("1000"),
        ))
    snapshots = [
        (
            c.pk, c.pair_id, c.timeframe, c.timestamp, c.open, c.high, c.low,
            c.close, c.volume, c.event_timestamp, c.collection_timestamp,
            c.source_exchange, c.status, c.schema_ingestion_version,
        )
        for c in legacy_rows
    ]
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         patch.object(collector, "fetch_ohlcv_rows_attempt", return_value=CandleReadAttempt([], "NO_DATA", "empty")):
        assert collector.save_candles(
            pair, "1h", [_row(stamps[0], close="200")],
            evaluation_time=evaluation, collection_timestamp=collection,
        ) == 0
        assert collector.fetch_and_save_candles(
            pair.symbol, "1h", account=pair.exchange,
            evaluation_time=evaluation, collection_timestamp=collection,
        ) == 0
    for row, snapshot in zip(legacy_rows, snapshots):
        row.refresh_from_db()
        assert (
            row.pk, row.pair_id, row.timeframe, row.timestamp, row.open, row.high,
            row.low, row.close, row.volume, row.event_timestamp, row.collection_timestamp,
            row.source_exchange, row.status, row.schema_ingestion_version,
        ) == snapshot
    assert Candle.objects.filter(pair=pair).count() == 3


def test_enabled_study_and_local_csv_no_direct_orm_writes(tmp_path):
    pair = _make_pair("bybit")
    now = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
    collection = datetime(2026, 1, 2, 12, 1, tzinfo=timezone.utc)
    step = study_bars.timeframe_delta("1h")
    start = study_bars.closed_end("1h", now) - 300 * step
    values = (Decimal("100"), Decimal("110"), Decimal("90"), Decimal("105"), Decimal("1000"))
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         _forbid_orm_writes() as blocked, \
         patch.object(candle_writer, "write_candle", side_effect=_write_outcome_accepted), \
         patch.object(study_bars, "_page", return_value={start: values}), \
         patch("django.utils.timezone.now", return_value=collection):
        study_bars.reconcile(object(), pair, "1h", now, apply=True)
    assert blocked == []
    assert Candle.objects.filter(pair=pair).count() == 0

    account = _make_account("bybit")
    base = f"P306Q{uuid.uuid4().hex[:6].upper()}"
    pair_csv = TradingPair.objects.create(
        symbol=to_perp_symbol(base), exchange=account,
        base_asset=base, quote_asset="USDT", is_active=True,
    )
    csv_path = tmp_path / "guard.csv"
    csv_path.write_text(_csv_text([
        ("2024-01-01T00:00:00Z", 100, 110, 90, 105, 1000),
    ]), encoding="utf-8")
    importer = HistoricalDataImporter()
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         _forbid_orm_writes() as blocked, \
         patch.object(candle_writer, "write_candle", side_effect=_write_outcome_accepted):
        res = importer.import_local_csv(
            account, base, csv_path, timeframe="1h",
            evaluation_time=datetime(2024, 1, 1, 3, 0, tzinfo=timezone.utc),
            collection_timestamp=datetime(2024, 1, 1, 3, 5, tzinfo=timezone.utc),
        )
    assert res["candles"] == 1
    assert blocked == []
    assert Candle.objects.filter(pair=pair_csv).count() == 0


def test_historical_local_csv_parse_and_parquet_validation_observations(tmp_path):
    account = _make_account("bybit")
    importer = HistoricalDataImporter()
    evaluation = datetime(2024, 1, 1, 3, 0, tzinfo=timezone.utc)
    collection = datetime(2024, 1, 1, 3, 5, tzinfo=timezone.utc)
    bad_zip = tmp_path / "bad.zip"
    bad_zip.write_bytes(b"not a zip")
    base_bad = f"P306Z{uuid.uuid4().hex[:6].upper()}"
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True):
        res_bad = importer.import_local_csv(
            account, base_bad, bad_zip, timeframe="1h",
            evaluation_time=evaluation, collection_timestamp=collection,
        )
    pair_bad = TradingPair.objects.get(symbol=to_perp_symbol(base_bad), exchange=account)
    assert res_bad["candles"] == 0 and res_bad["candles_errors"] == 1
    obs_bad = CandleObservation.objects.get(pair=pair_bad, timeframe="1h")
    assert obs_bad.status == "ERROR" and obs_bad.reason_code == "READ_PARSE_ERROR"

    base_pq = f"P306Y{uuid.uuid4().hex[:6].upper()}"
    path = tmp_path / "missing_cols.parquet"
    path.write_bytes(b"placeholder")

    class EmptyTable:
        column_names = ["timestamp", "open"]

    fake_parquet = types.ModuleType("pyarrow.parquet")
    fake_parquet.read_table = lambda path_arg: EmptyTable()
    fake_pyarrow = types.ModuleType("pyarrow")
    fake_pyarrow.parquet = fake_parquet
    with patch.dict(sys.modules, {"pyarrow": fake_pyarrow, "pyarrow.parquet": fake_parquet}), \
         override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True):
        res_pq = importer.import_local_parquet(
            account, base_pq, path, timeframe="1h",
            evaluation_time=evaluation, collection_timestamp=collection,
        )
    pair_pq = TradingPair.objects.get(symbol=to_perp_symbol(base_pq), exchange=account)
    assert res_pq["candles"] == 0 and res_pq["candles_errors"] == 1
    obs_pq = CandleObservation.objects.get(pair=pair_pq, timeframe="1h")
    assert obs_pq.status == "ERROR" and obs_pq.reason_code == "READ_VALIDATION_ERROR"


def _csv_text(rows):
    lines = ["timestamp,open,high,low,close,volume"]
    lines.extend(",".join(str(v) for v in row) for row in rows)
    return "\n".join(lines) + "\n"


def _fake_response(*, status_code=200, content=b"", text="", payload=None):
    resp = Mock()
    resp.status_code = status_code
    resp.content = content
    resp.text = text
    resp.raise_for_status = Mock()
    resp.json = Mock(return_value=payload)
    return resp


def test_historical_local_csv_contract_accepted_duplicate_empty_and_12h(tmp_path):
    account = _make_account("bybit")
    base = f"P306C{uuid.uuid4().hex[:6].upper()}"
    csv_path = tmp_path / "p306b.csv"
    csv_path.write_text(_csv_text([
        ("2024-01-01T00:00:00Z", 100, 110, 90, 105, 1000),
        ("2024-01-01T01:00:00Z", 105, 115, 95, 110, 2000),
    ]), encoding="utf-8")
    evaluation = datetime(2024, 1, 1, 3, 0, tzinfo=timezone.utc)
    collection = datetime(2024, 1, 1, 3, 5, tzinfo=timezone.utc)
    importer = HistoricalDataImporter()

    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True):
        first = importer.import_local_csv(
            account, base, csv_path, timeframe="1h",
            evaluation_time=evaluation, collection_timestamp=collection,
        )
        second = importer.import_local_csv(
            account, base, csv_path, timeframe="1h",
            evaluation_time=evaluation, collection_timestamp=collection,
        )
    pair = TradingPair.objects.get(symbol=to_perp_symbol(base), exchange=account)
    assert first["candles"] == 2
    assert first["candles_rejected"] == 0
    assert second["candles"] == 0
    assert second["candles_rejected"] == 2
    candles = list(Candle.objects.filter(pair=pair).order_by("event_timestamp"))
    assert len(candles) == 2
    assert {c.status for c in candles} == {"OK"}
    assert {c.schema_ingestion_version for c in candles} == {"candle-contract-v1"}
    assert {c.source_exchange for c in candles} == {"bybit"}

    empty = tmp_path / "empty.csv"
    empty.write_text("timestamp,open,high,low,close,volume\n", encoding="utf-8")
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True):
        res_empty = importer.import_local_csv(
            account, base + "E", empty, timeframe="1h",
            evaluation_time=evaluation, collection_timestamp=collection,
        )
    assert res_empty["candles"] == 0
    empty_pair = TradingPair.objects.get(symbol=to_perp_symbol(base + "E"), exchange=account)
    obs = CandleObservation.objects.get(pair=empty_pair, timeframe="1h")
    assert obs.status == "MISSING" and obs.reason_code == "NO_DATA"

    fifteen = tmp_path / "twelve.csv"
    fifteen.write_text(_csv_text([
        ("2024-01-01T00:00:00Z", 100, 110, 90, 105, 1000),
        ("2024-01-01T12:00:00Z", 105, 115, 95, 110, 2000),
    ]), encoding="utf-8")
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True):
        res_12h = importer.import_local_csv(
            account, base + "T", fifteen, timeframe="12h",
            evaluation_time=evaluation, collection_timestamp=collection,
        )
    twelve_pair = TradingPair.objects.get(symbol=to_perp_symbol(base + "T"), exchange=account)
    assert res_12h["candles"] == 0
    assert Candle.objects.filter(pair=twelve_pair, timeframe="12h").count() == 0
    assert CandleObservation.objects.filter(pair=twelve_pair, timeframe="12h").count() == 0


def test_sync_history_contract_parses_raw_range_rows():
    pair = _make_pair("bybit")
    collector = CryptoCollector("bybit")
    event = datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc)
    event_ms = int(event.timestamp() * 1000)
    evaluation = datetime(2026, 1, 2, 12, 5, tzinfo=timezone.utc)
    collection = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)

    class RawRangeExchange:
        def fetch_ohlcv(self, symbol, timeframe='1h', since=None, limit=1000, params=None):
            return [[event_ms, 100.0, 110.0, 90.0, 105.0, 1000.0]]

    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         patch.object(collector, "_public_exchange_for", return_value=(RawRangeExchange(), "bybit")), \
         patch.object(collector, "fetch_funding_history", return_value=[]):
        result = collector.sync_history(
            pair.symbol, "1h", days=2, account=pair.exchange, skip_oi=True,
            evaluation_time=evaluation, collection_timestamp=collection,
        )
    assert result["candles"] == 1
    assert Candle.objects.filter(pair=pair).count() == 1
    candle = Candle.objects.get(pair=pair, timeframe="1h")
    assert candle.event_timestamp == event
    assert candle.status == "OK"
    assert candle.source_exchange == "bybit"
    assert candle.schema_ingestion_version == "candle-contract-v1"


def test_historical_local_parquet_contract_with_fake_pyarrow_and_orm_guard(tmp_path):
    account = _make_account("bybit")
    base = f"P306P{uuid.uuid4().hex[:6].upper()}"
    path = tmp_path / "p306b.parquet"
    path.write_bytes(b"placeholder")
    columns = {
        "timestamp": [datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc)],
        "open": ["100"], "high": ["110"], "low": ["90"],
        "close": ["105"], "volume": ["1000"],
    }

    class FakeColumn:
        def __init__(self, values):
            self._values = values

        def to_pylist(self):
            return self._values

    class FakeTable:
        column_names = list(columns)

        def __getitem__(self, name):
            return FakeColumn(columns[name])

    fake_parquet = types.ModuleType("pyarrow.parquet")
    fake_parquet.read_table = lambda path_arg: FakeTable()
    fake_pyarrow = types.ModuleType("pyarrow")
    fake_pyarrow.parquet = fake_parquet
    evaluation = datetime(2024, 1, 1, 3, 0, tzinfo=timezone.utc)
    collection = datetime(2024, 1, 1, 3, 5, tzinfo=timezone.utc)
    pair = TradingPair.objects.create(
        symbol=to_perp_symbol(base), exchange=account,
        base_asset=base, quote_asset="USDT", is_active=True,
    )
    importer = HistoricalDataImporter()

    with patch.dict(sys.modules, {"pyarrow": fake_pyarrow, "pyarrow.parquet": fake_parquet}), \
         override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         _forbid_orm_writes() as blocked, \
         patch.object(candle_writer, "write_candle", side_effect=_write_outcome_accepted) as spy:
        res = importer.import_local_parquet(
            account, base, path, timeframe="1h",
            evaluation_time=evaluation, collection_timestamp=collection,
        )
    assert res["candles"] == 1
    assert blocked == []
    assert spy.call_count == 1
    assert Candle.objects.filter(pair=pair).count() == 0
    with patch.dict(sys.modules, {"pyarrow": fake_pyarrow, "pyarrow.parquet": fake_parquet}), \
         override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True):
        res_real = importer.import_local_parquet(
            account, base, path, timeframe="1h",
            evaluation_time=evaluation, collection_timestamp=collection,
        )
    assert res_real["candles"] == 1
    candle = Candle.objects.get(pair=pair, timeframe="1h")
    assert candle.status == "OK"
    assert candle.event_timestamp == datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc)


def _kline_zip(ts_ms: int) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "P306VUSDT-1h-2024-01.csv",
            f"{ts_ms},100,110,90,105,1000\n",
        )
    return buf.getvalue()


def test_historical_binance_contract_accepted_404_timeout_and_parse_error():
    account = _make_account("binance")
    base = f"P306V{uuid.uuid4().hex[:6].upper()}"
    event_ms = int(datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    evaluation = datetime(2024, 2, 1, 0, 0, tzinfo=timezone.utc)
    collection = datetime(2024, 2, 1, 0, 5, tzinfo=timezone.utc)

    importer = HistoricalDataImporter()
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         patch.object(importer.session, "get", return_value=_fake_response(content=_kline_zip(event_ms))):
        res = importer.import_binance_vision(
            account, base, "2024-01", "2024-01", timeframe="1h",
            include_funding=False, include_oi=False,
            evaluation_time=evaluation, collection_timestamp=collection,
        )
    pair = TradingPair.objects.get(symbol=to_perp_symbol(base), exchange=account)
    assert res["candles"] == 1
    assert res["candles_rejected"] == 0
    candle = Candle.objects.get(pair=pair, timeframe="1h")
    assert candle.status == "OK"
    assert candle.source_exchange == "binance"
    assert candle.event_timestamp == datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc)

    for suffix, side_effect, expected_status, expected_reason in [
        ("A", None, "MISSING", "NO_DATA"),
        ("T", requests.Timeout("slow"), "ERROR", "READ_TIMEOUT"),
        ("P", None, "ERROR", "READ_PARSE_ERROR"),
    ]:
        base_case = f"{base}{suffix}"
        importer_case = HistoricalDataImporter()
        if suffix == "A":
            get_kwargs = {"return_value": _fake_response(status_code=404)}
        elif suffix == "T":
            get_kwargs = {"side_effect": side_effect}
        else:
            get_kwargs = {"return_value": _fake_response(content=b"not a zip")}
        with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
             patch.object(importer_case.session, "get", **get_kwargs):
            res_case = importer_case.import_binance_vision(
                account, base_case, "2024-01", "2024-01", timeframe="1h",
                include_funding=False, include_oi=False,
                evaluation_time=evaluation, collection_timestamp=collection,
            )
        pair_case = TradingPair.objects.get(symbol=to_perp_symbol(base_case), exchange=account)
        assert res_case["candles"] == 0
        if suffix == "A":
            assert res_case["candles_missing"] == 1
            assert res_case["candles_errors"] == 0
        else:
            assert res_case["candles_errors"] >= 1
            assert res_case["candles_missing"] == 0
        assert Candle.objects.filter(pair=pair_case).count() == 0
        obs_case = CandleObservation.objects.filter(pair=pair_case, timeframe="1h").latest("id")
        assert obs_case.status == expected_status
        assert obs_case.reason_code == expected_reason


def test_historical_deep_daily_contract_preserves_legacy_and_rejects_duplicate():
    account = _make_account("binance")
    base = f"P306D{uuid.uuid4().hex[:6].upper()}"
    pair = TradingPair.objects.create(
        symbol=to_perp_symbol(base),
        exchange=account,
        base_asset=base,
        quote_asset="USDT",
        is_active=True,
    )
    existing_dt = datetime(2022, 1, 1, 0, 0, tzinfo=timezone.utc)
    legacy = Candle.objects.create(
        pair=pair, timeframe="1d", timestamp=existing_dt,
        open=Decimal("46200"), high=Decimal("47900"), low=Decimal("46100"),
        close=Decimal("47700"), volume=Decimal("12345"),
    )
    legacy_snapshot = (
        legacy.pk, legacy.open, legacy.high, legacy.low, legacy.close, legacy.volume,
        legacy.event_timestamp, legacy.collection_timestamp, legacy.source_exchange,
        legacy.status, legacy.schema_ingestion_version,
    )
    ts_2014 = int(datetime(2014, 9, 17, 0, 0, tzinfo=timezone.utc).timestamp())
    ts_2022 = int(datetime(2022, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp())
    yahoo_payload = {
        "chart": {
            "result": [{
                "timestamp": [ts_2014, ts_2022],
                "indicators": {"quote": [{
                    "open": [465.8, 99999.0],
                    "high": [468.1, 99999.0],
                    "low": [452.4, 99999.0],
                    "close": [457.3, 99999.0],
                    "volume": [21056800, 1.0],
                }]},
            }]
        }
    }
    cm_csv = (
        "time,PriceUSD\n"
        "2009-01-03,\n"
        "2012-01-02,5.20\n"
        "2014-09-17,450.00\n"
        "2022-01-01,47000.00\n"
    )

    def fake_get(url, **kwargs):
        if "finance.yahoo.com" in url:
            return _fake_response(payload=yahoo_payload)
        if "coinmetrics" in url:
            return _fake_response(text=cm_csv)
        return _fake_response(status_code=404)

    importer = HistoricalDataImporter()
    evaluation = datetime(2022, 1, 3, 12, 0, tzinfo=timezone.utc)
    collection = datetime(2022, 1, 3, 12, 5, tzinfo=timezone.utc)
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         patch.object(importer.session, "get", side_effect=fake_get):
        res = importer.import_deep_daily_history(
            account=account, base_asset=base,
            start_date=date(2012, 1, 1), end_date=date(2022, 1, 2),
            evaluation_time=evaluation, collection_timestamp=collection,
        )
    legacy.refresh_from_db()
    assert res["inserted"] == 1
    assert res["skipped_existing"] == 1
    assert res["candles_rejected"] == 2
    assert res["candles_errors"] == 0
    assert res["candles_missing"] == 0
    assert (
        legacy.pk, legacy.open, legacy.high, legacy.low, legacy.close, legacy.volume,
        legacy.event_timestamp, legacy.collection_timestamp, legacy.source_exchange,
        legacy.status, legacy.schema_ingestion_version,
    ) == legacy_snapshot
    assert Candle.objects.filter(pair=pair, timeframe="1d").count() == 2

    base_empty = f"{base}E"
    importer_empty = HistoricalDataImporter()
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         patch.object(importer_empty.session, "get", return_value=_fake_response(status_code=404)):
        res_empty = importer_empty.import_deep_daily_history(
            account=account, base_asset=base_empty,
            start_date=date(2012, 1, 1), end_date=date(2022, 1, 2),
            evaluation_time=evaluation, collection_timestamp=collection,
        )
    empty_pair = TradingPair.objects.get(symbol=to_perp_symbol(base_empty), exchange=account)
    assert res_empty["inserted"] == 0
    assert res_empty["candles_missing"] >= 1
    assert res_empty["candles_errors"] == 0
    assert Candle.objects.filter(pair=empty_pair).count() == 0
    assert CandleObservation.objects.filter(pair=empty_pair, timeframe="1d").exists()


def test_historical_csv_missing_volume_and_naive_timestamp_rejected(tmp_path):
    account = _make_account("bybit")
    evaluation = datetime(2024, 1, 1, 3, 0, tzinfo=timezone.utc)
    collection = datetime(2024, 1, 1, 3, 5, tzinfo=timezone.utc)
    importer = HistoricalDataImporter()

    no_volume = tmp_path / "no_volume.csv"
    no_volume.write_text(
        "timestamp,open,high,low,close\n"
        "2024-01-01T00:00:00Z,100,110,90,105\n",
        encoding="utf-8",
    )
    base_nv = f"P306NV{uuid.uuid4().hex[:6].upper()}"
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True):
        res_nv = importer.import_local_csv(
            account, base_nv, no_volume, timeframe="1h",
            evaluation_time=evaluation, collection_timestamp=collection,
        )
    pair_nv = TradingPair.objects.get(symbol=to_perp_symbol(base_nv), exchange=account)
    assert res_nv["candles"] == 0
    assert Candle.objects.filter(pair=pair_nv).count() == 0
    obs_nv = CandleObservation.objects.get(pair=pair_nv, timeframe="1h")
    assert obs_nv.status == "ERROR"
    assert obs_nv.reason_code == "READ_VALIDATION_ERROR"

    naive_csv = tmp_path / "naive.csv"
    naive_csv.write_text(
        "timestamp,open,high,low,close,volume\n"
        "2024-01-01 00:00:00,100,110,90,105,1000\n",
        encoding="utf-8",
    )
    base_naive = f"P306NN{uuid.uuid4().hex[:6].upper()}"
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True):
        res_naive = importer.import_local_csv(
            account, base_naive, naive_csv, timeframe="1h",
            evaluation_time=evaluation, collection_timestamp=collection,
        )
    pair_naive = TradingPair.objects.get(symbol=to_perp_symbol(base_naive), exchange=account)
    assert res_naive["candles"] == 0
    assert Candle.objects.filter(pair=pair_naive).count() == 0
    obs_naive = CandleObservation.objects.get(pair=pair_naive, timeframe="1h")
    assert obs_naive.status == "ERROR"
    assert obs_naive.reason_code == "READ_VALIDATION_ERROR"


def test_historical_parquet_missing_volume_and_naive_timestamp_rejected(tmp_path):
    account = _make_account("bybit")
    evaluation = datetime(2024, 1, 1, 3, 0, tzinfo=timezone.utc)
    collection = datetime(2024, 1, 1, 3, 5, tzinfo=timezone.utc)
    importer = HistoricalDataImporter()

    class FakeColumn:
        def __init__(self, values):
            self._values = values

        def to_pylist(self):
            return self._values

    class FakeTable:
        def __init__(self, columns):
            self.column_names = list(columns)
            self._columns = columns

        def __getitem__(self, name):
            return FakeColumn(self._columns[name])

    cases = [
        ("NV", {
            "timestamp": [datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc)],
            "open": ["100"], "high": ["110"], "low": ["90"], "close": ["105"],
        }),
        ("NN", {
            "timestamp": [datetime(2024, 1, 1, 0, 0)],
            "open": ["100"], "high": ["110"], "low": ["90"],
            "close": ["105"], "volume": ["1000"],
        }),
        ("MV", {
            "timestamp": [datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc)],
            "open": ["100"], "high": ["110"], "low": ["90"],
            "close": ["105"], "volume": [None],
        }),
    ]
    for suffix, columns in cases:
        path = tmp_path / f"case_{suffix}.parquet"
        path.write_bytes(b"placeholder")
        base = f"P306PQ{suffix}{uuid.uuid4().hex[:5].upper()}"
        fake_parquet = types.ModuleType("pyarrow.parquet")
        fake_parquet.read_table = lambda path_arg, cols=columns: FakeTable(cols)
        fake_pyarrow = types.ModuleType("pyarrow")
        fake_pyarrow.parquet = fake_parquet
        with patch.dict(sys.modules, {"pyarrow": fake_pyarrow, "pyarrow.parquet": fake_parquet}), \
             override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True):
            res = importer.import_local_parquet(
                account, base, path, timeframe="1h",
                evaluation_time=evaluation, collection_timestamp=collection,
            )
        pair = TradingPair.objects.get(symbol=to_perp_symbol(base), exchange=account)
        assert res["candles"] == 0, suffix
        assert Candle.objects.filter(pair=pair).count() == 0, suffix
        obs = CandleObservation.objects.get(pair=pair, timeframe="1h")
        assert obs.status == "ERROR", suffix
        assert obs.reason_code == "READ_VALIDATION_ERROR", suffix


def test_historical_deep_daily_missing_volume_rejected():
    account = _make_account("binance")
    base = f"P306DV{uuid.uuid4().hex[:6].upper()}"
    ts_2014 = int(datetime(2014, 9, 17, 0, 0, tzinfo=timezone.utc).timestamp())
    yahoo_payload = {
        "chart": {
            "result": [{
                "timestamp": [ts_2014],
                "indicators": {"quote": [{
                    "open": [465.8], "high": [468.1], "low": [452.4],
                    "close": [457.3], "volume": [None],
                }]},
            }]
        }
    }
    cm_csv = "time,PriceUSD\n2012-01-02,5.20\n"

    def fake_get(url, **kwargs):
        if "finance.yahoo.com" in url:
            return _fake_response(payload=yahoo_payload)
        if "coinmetrics" in url:
            return _fake_response(text=cm_csv)
        return _fake_response(status_code=404)

    importer = HistoricalDataImporter()
    evaluation = datetime(2022, 1, 3, 12, 0, tzinfo=timezone.utc)
    collection = datetime(2022, 1, 3, 12, 5, tzinfo=timezone.utc)
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         patch.object(importer.session, "get", side_effect=fake_get):
        res = importer.import_deep_daily_history(
            account=account, base_asset=base,
            start_date=date(2012, 1, 1), end_date=date(2022, 1, 2),
            evaluation_time=evaluation, collection_timestamp=collection,
        )
    pair = TradingPair.objects.get(symbol=to_perp_symbol(base), exchange=account)
    assert res["inserted"] == 0
    assert Candle.objects.filter(pair=pair).count() == 0
    assert res["candles_rejected"] >= 2
    assert res["candles_errors"] == 0
    obs = CandleObservation.objects.filter(pair=pair, timeframe="1d", reason_code="READ_VALIDATION_ERROR")
    assert obs.exists()


def test_gate_off_legacy_malformed_csv_and_coinmetrics_parse_behavior(tmp_path):
    account = _make_account("bybit")
    importer = HistoricalDataImporter()
    malformed = tmp_path / "legacy_bad.csv"
    malformed.write_text(
        "timestamp,open,high,low,volume\n"
        "2024-01-01 00:00:00,100,110,90,1000\n",
        encoding="utf-8",
    )
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False), \
         pytest.raises(ValueError):
        importer.import_local_csv(
            account, f"P306L{uuid.uuid4().hex[:6].upper()}", malformed, timeframe="1h",
        )

    importer2 = HistoricalDataImporter()
    importer2.session.get = Mock(return_value=_fake_response(text="time,PriceUSD\n2024-01-01,1.0\n"))
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=False), \
         patch.object(historical_importer.csv, "DictReader", side_effect=RuntimeError("legacy parse propagates")):
        with pytest.raises(RuntimeError, match="legacy parse propagates"):
            importer2._fetch_coinmetrics_daily("BTC", date(2024, 1, 1), date(2024, 1, 2))


def test_fetch_ohlcv_rows_attempt_mixed_valid_and_malformed_batch():
    pair = _make_pair("bybit")
    collector = CryptoCollector("bybit")
    event = datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc)
    event_ms = int(event.timestamp() * 1000)
    evaluation = datetime(2026, 1, 2, 12, 5, tzinfo=timezone.utc)
    collection = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)

    class MixedExchange:
        markets = {pair.symbol: {"id": "X"}}

        def fetch_ohlcv(self, symbol, timeframe='1h', limit=30):
            return [
                [event_ms, 100.0, 110.0, 90.0, 105.0, 1000.0],
                [event_ms + 3_600_000, "bad"],
            ]

    with patch.object(collector, "_public_exchange_for", return_value=(MixedExchange(), "bybit")):
        attempt = collector.fetch_ohlcv_rows_attempt(pair.symbol, "1h", 30)
    assert len(attempt.rows) == 1
    assert attempt.reason_code == "READ_PARSE_ERROR"

    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         patch.object(collector, "fetch_ohlcv_rows_attempt", return_value=attempt):
        accepted = collector.fetch_and_save_candles(
            pair.symbol, "1h", account=pair.exchange,
            evaluation_time=evaluation, collection_timestamp=collection,
        )
    assert accepted == 1
    assert Candle.objects.filter(pair=pair).count() == 1
    assert Candle.objects.get(pair=pair).event_timestamp == event
    obs = CandleObservation.objects.get(pair=pair, timeframe="1h")
    assert obs.status == "ERROR"
    assert obs.reason_code == "READ_PARSE_ERROR"


def test_study_local_misalignment_does_not_record_source_observation():
    pair = _make_pair("bybit")
    now = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
    collection = datetime(2026, 1, 2, 12, 1, tzinfo=timezone.utc)
    step = study_bars.timeframe_delta("1h")
    end = study_bars.closed_end("1h", now)
    start = end - 300 * step
    Candle.objects.create(
        pair=pair, timeframe="1h", timestamp=start + step,
        open=Decimal("100"), high=Decimal("110"), low=Decimal("90"),
        close=Decimal("105"), volume=Decimal("1000"),
    )
    values = (Decimal("100"), Decimal("110"), Decimal("90"), Decimal("105"), Decimal("1000"))
    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         patch.object(study_bars, "_page", return_value={start: values}), \
         patch("django.utils.timezone.now", return_value=collection), \
         pytest.raises(ValueError, match="Misaligned local bars"):
        study_bars.reconcile(object(), pair, "1h", now, apply=True)
    assert CandleObservation.objects.filter(pair=pair).count() == 0


def test_scheduler_fetch_exception_routes_observation_in_contract_mode():
    pair = _make_pair("bybit")
    account = pair.exchange
    now = datetime(2026, 1, 2, 12, 5, tzinfo=timezone.utc)
    settings_obj = types.SimpleNamespace(
        execution_mode="SIGNALS",
        strategy_mode="CARRY_ONLY",
        max_pairs_by_liquidity=1,
    )
    collector = CryptoCollector("bybit")
    fetch_boom = Mock(side_effect=RuntimeError("worker fetch boom"))

    with override_settings(MDF_CANDLE_WRITER_INTEGRATION_ENABLED=True), \
         patch("scheduler_safety.integration.context.require_lease_checkpoint", return_value=None), \
         patch("apps.market_data.tasks.SystemGlobalSettings") as gs_mock, \
         patch("apps.market_data.tasks.UserTradingProfile") as profile_mock, \
         patch("apps.market_data.tasks.InfluencerContextService") as infl_mock, \
         patch("apps.market_data.tasks.SystemHeartbeat") as hb_mock, \
         patch("apps.market_data.tasks.ExchangeAccount") as acc_model, \
         patch("apps.market_data.tasks.TradingPair") as pair_model, \
         patch("apps.market_data.tasks.CryptoCollector", return_value=collector), \
         patch.object(collector, "fetch_market_snapshot", return_value={}), \
         patch.object(collector, "fetch_and_save_derivatives", return_value=None), \
         patch.object(collector, "fetch_ohlcv_rows_attempt", fetch_boom), \
         patch("apps.market_data.tasks.rotate_stale_proposals", return_value=[]), \
         patch("apps.market_data.tasks.SignalOutcomeEvaluator") as outcome_mock, \
         patch("apps.market_data.tasks._throttle_candle_request"), \
         patch("apps.market_data.tasks.timezone") as tz_mock:
        gs_mock.get_settings.return_value = settings_obj
        profile_mock.objects.all.return_value = []
        infl_mock.get_recent_context.return_value = []
        hb_mock.objects.filter.return_value.first.return_value = None
        acc_model.objects.filter.return_value = [account]
        pair_model.objects.filter.return_value = [pair]
        tz_mock.now.return_value = now
        tasks_module.run_market_data_scheduler(include_study=False)

    obs = CandleObservation.objects.get(pair=pair, timeframe="1h")
    assert obs.status == "ERROR"
    assert obs.reason_code == "READ_ERROR"
    assert obs.detail and "worker fetch boom" in obs.detail
