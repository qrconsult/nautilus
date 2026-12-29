"""Disposable tests for P3-07A central Candle trusted admission.

Uses synthetic disposable SQLite only; dotenv.load_dotenv is patched to no-op
before Django setup and configured DATABASE_PATH is asserted under the
approved proof root. No production/restored/forensic DB, .env, network,
scheduler or collector access.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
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
RUN_ID = os.environ.get("P3_07A_TEST_RUN_ID") or f"20261228-p3-07a-tests-{uuid.uuid4().hex[:8]}"
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "admission_tests.sqlite3"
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
from django.db.models.query import QuerySet  # noqa: E402
from django.utils import timezone  # noqa: E402

configured_db = Path(settings.DATABASES["default"]["NAME"]).resolve()
assert configured_db == DB_PATH.resolve(), (configured_db, DB_PATH)
assert PROOF_ROOT.resolve() in configured_db.parents
assert "db.sqlite3" not in configured_db.name.lower()

from apps.exchanges.models import ExchangeAccount, TradingPair  # noqa: E402
from apps.market_data import candle_writer  # noqa: E402
from apps.market_data import quality  # noqa: E402
from apps.market_data.candle_contract import (  # noqa: E402
    REASON_CANDLE_12H_EXCLUDED,
    REASON_EMPTY_SERIES,
    REASON_FUTURE_TIMESTAMP,
    REASON_LEGACY_ROW,
    REASON_MISSED_BARS,
    REASON_NAIVE_COLLECTION_TIME,
    REASON_OFF_GRID,
    REASON_STATUS_ERROR,
    REASON_STATUS_MISSING,
    REASON_UNSUPPORTED_TIMEFRAME,
    is_supported_funding_interval_hours,
)
from apps.market_data.models import (  # noqa: E402
    Candle,
    CandleObservation,
    DerivativesMetric,
    FundingHistory,
)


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
        name=f"P3-07A Synthetic {_counter}",
        exchange_id=exchange_id,
        is_testnet=True,
        research_only=True,
        is_active=True,
    )
    return TradingPair.objects.create(
        exchange=account,
        symbol=f"P307A{_counter}/USDT:USDT",
        base_asset=f"P307A{_counter}",
        quote_asset="USDT",
    )


def _write_trusted(pair, hour, *, evaluation, timeframe="1h",
                   collection=None, close="105", source=None):
    event = datetime(2026, 1, 2, hour, 0, tzinfo=dt_timezone.utc)
    outcome = candle_writer.write_candle(
        pair=pair,
        timeframe=timeframe,
        event_timestamp=event,
        collection_timestamp=collection or datetime(2026, 1, 2, 11, 5, tzinfo=dt_timezone.utc),
        open=Decimal("100"),
        high=Decimal("110"),
        low=Decimal("90"),
        close=Decimal(close),
        volume=Decimal("1000"),
        source_exchange=source or pair.exchange.exchange_id,
        schema_ingestion_version="candle-contract-v1",
        evaluation_time=evaluation,
    )
    assert outcome.accepted, outcome
    return outcome.candle_id


def _raw_candle(pair, event, *, timeframe="1h", collection=None, source=None,
                status="OK", version="candle-contract-v1", close="105"):
    return Candle.objects.create(
        pair=pair,
        timeframe=timeframe,
        timestamp=event,
        event_timestamp=event,
        collection_timestamp=collection or datetime(2026, 1, 2, 11, 5, tzinfo=dt_timezone.utc),
        source_exchange=pair.exchange.exchange_id if source is None else source,
        status=status,
        schema_ingestion_version=version,
        open=Decimal("100"),
        high=Decimal("110"),
        low=Decimal("90"),
        close=Decimal(close),
        volume=Decimal("1000"),
    )


def _synthetic_row(*, event, collection=datetime(2026, 1, 2, 11, 5, tzinfo=dt_timezone.utc),
                   timestamp=None, status="OK", source="bybit",
                   version="candle-contract-v1", open="100", high="110",
                   low="90", close="105", volume="1000"):
    return SimpleNamespace(
        timestamp=event if timestamp is None else timestamp,
        event_timestamp=event,
        collection_timestamp=collection,
        source_exchange=source,
        status=status,
        schema_ingestion_version=version,
        open=None if open is None else Decimal(str(open)) if not isinstance(open, float) else open,
        high=None if high is None else Decimal(str(high)) if not isinstance(high, float) else high,
        low=None if low is None else Decimal(str(low)) if not isinstance(low, float) else low,
        close=None if close is None else Decimal(str(close)) if not isinstance(close, float) else close,
        volume=None if volume is None else Decimal(str(volume)) if not isinstance(volume, float) else volume,
    )


@contextmanager
def _capture_sql():
    statements = []

    def wrapper(execute, sql, params, many, context):
        statements.append(sql)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(wrapper):
        yield statements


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


def test_load_admitted_candles_accepts_trusted_contiguous_series():
    pair = _make_pair()
    evaluation = datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc)
    for hour in (8, 9, 10):
        _write_trusted(pair, hour, evaluation=evaluation)
    result = quality.load_admitted_candles(
        pair, "1h", evaluation_time=evaluation, lookback=300,
    )
    assert result.trusted is True
    assert result.reasons == ()
    assert result.derived_state == "TRUSTED"
    assert len(result.bars) == 3
    assert [b[0].hour for b in result.bars] == [8, 9, 10]
    assert len(result.rows) == 3
    trimmed = quality.load_admitted_candles(
        pair, "1h", evaluation_time=evaluation, lookback=2,
    )
    assert trimmed.trusted is True
    assert [b[0].hour for b in trimmed.bars] == [9, 10]
    assert Candle.objects.filter(pair=pair).count() == 3


def test_check_pair_admitted_uses_only_admitted_bars_and_never_legacy_helpers():
    pair = _make_pair()
    evaluation = datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc)
    for hour in (8, 9, 10):
        _write_trusted(pair, hour, evaluation=evaluation)
    DerivativesMetric.objects.create(
        pair=pair, timestamp=evaluation, mark_price=Decimal("105"),
        funding_rate=Decimal("0.0001"), open_interest=Decimal("1"),
        open_interest_usd=Decimal("1000"),
    )
    with patch.object(quality, "fetch_closed_candles_tuples", side_effect=AssertionError("legacy loader called")), \
         patch.object(quality.DataQualityChecker, "check_pair", side_effect=AssertionError("legacy check_pair called")):
        result = quality.DataQualityChecker.check_pair_admitted(
            pair, "1h", lookback=300, evaluation_time=evaluation,
        )
    assert result["ok"] is True, result["issues"]
    assert result["metrics"]["bars"] == 3
    assert set(result.keys()) == {"ok", "score", "issues", "metrics"}
    assert result["metrics"]["mark_deviation_pct"] == 0.0
    assert result["metrics"]["last_closed"] == datetime(
        2026, 1, 2, 10, 0, tzinfo=dt_timezone.utc,
    ).isoformat()


def test_admitted_checker_rejects_legacy_without_legacy_metric_leakage():
    pair = _make_pair()
    evaluation = datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc)
    _write_trusted(pair, 10, evaluation=evaluation)
    Candle.objects.create(
        pair=pair, timeframe="1h",
        timestamp=datetime(2026, 1, 2, 7, 0, tzinfo=dt_timezone.utc),
        open=Decimal("9999"), high=Decimal("9999"), low=Decimal("9999"),
        close=Decimal("9999"), volume=Decimal("9999"),
    )
    with patch.object(quality, "fetch_closed_candles_tuples", side_effect=AssertionError("legacy loader called")):
        result = quality.DataQualityChecker.check_pair_admitted(
            pair, "1h", lookback=300, evaluation_time=evaluation,
        )
    assert result["ok"] is False
    assert result["metrics"]["bars"] == 0
    assert result["metrics"]["last_closed"] is None
    assert any(issue["code"] == REASON_LEGACY_ROW for issue in result["issues"])


def test_reject_legacy_12h_unsupported_and_no_1h_fallback():
    evaluation = datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc)
    pair_legacy = _make_pair()
    Candle.objects.create(
        pair=pair_legacy, timeframe="1h",
        timestamp=datetime(2026, 1, 2, 10, 0, tzinfo=dt_timezone.utc),
        open=Decimal("1"), high=Decimal("2"), low=Decimal("0.5"),
        close=Decimal("1.5"), volume=Decimal("10"),
    )
    legacy = quality.load_admitted_candles(
        pair_legacy, "1h", evaluation_time=evaluation,
    )
    assert legacy.trusted is False
    assert REASON_LEGACY_ROW in legacy.reasons
    assert legacy.bars == () and legacy.rows == ()
    assert legacy.raw_rows == 1

    pair = _make_pair()
    _write_trusted(pair, 10, evaluation=evaluation)
    twelve = quality.load_admitted_candles(
        pair, "12h", evaluation_time=evaluation,
    )
    assert twelve.trusted is False
    assert REASON_CANDLE_12H_EXCLUDED in twelve.reasons
    assert twelve.bars == ()
    assert quality.DataQualityChecker.check_pair_admitted(
        pair, "12h", evaluation_time=evaluation,
    )["ok"] is False
    unsupported = quality.load_admitted_candles(
        pair, "2h", evaluation_time=evaluation,
    )
    assert unsupported.trusted is False
    assert REASON_UNSUPPORTED_TIMEFRAME in unsupported.reasons
    assert Candle.objects.filter(pair=pair, timeframe="1h").count() == 1


def test_reject_off_grid_future_and_strict_a1_boundary():
    evaluation = datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc)
    cases = [
        (datetime(2026, 1, 2, 10, 30, tzinfo=dt_timezone.utc), REASON_OFF_GRID),
        (datetime(2026, 1, 2, 13, 0, tzinfo=dt_timezone.utc), REASON_FUTURE_TIMESTAMP),
        (datetime(2026, 1, 2, 11, 0, tzinfo=dt_timezone.utc), quality.REASON_CANDLE_NOT_CLOSED_A1),
    ]
    for event, expected_reason in cases:
        pair = _make_pair()
        _raw_candle(pair, event)
        result = quality.load_admitted_candles(
            pair, "1h", evaluation_time=evaluation,
        )
        assert result.trusted is False, event
        assert expected_reason in result.reasons, (event, result.reasons)
        assert result.bars == ()
    # A closed bar strictly before boundary remains trusted.
    pair_closed = _make_pair()
    _raw_candle(pair_closed, datetime(2026, 1, 2, 10, 0, tzinfo=dt_timezone.utc))
    assert quality.load_admitted_candles(
        pair_closed, "1h", evaluation_time=evaluation,
    ).trusted is True


def test_evaluation_time_missing_naive_non_utc_and_no_collection_fallback():
    pair = _make_pair()
    evaluation = datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc)
    _write_trusted(pair, 10, evaluation=evaluation)
    with patch.object(quality.Candle.objects, "filter", side_effect=AssertionError("query must not run")):
        missing = quality.load_admitted_candles(pair, "1h", evaluation_time=None)
        naive = quality.load_admitted_candles(
            pair, "1h", evaluation_time=datetime(2026, 1, 2, 12, 0),
        )
        non_utc = quality.load_admitted_candles(
            pair, "1h",
            evaluation_time=datetime(2026, 1, 2, 15, 0, tzinfo=dt_timezone(timedelta(hours=3))),
        )
    assert missing.trusted is False
    assert quality.REASON_MISSING_EVALUATION_TIME in missing.reasons
    assert naive.trusted is False
    assert quality.REASON_INVALID_EVALUATION_TIME in naive.reasons
    assert non_utc.trusted is False
    assert quality.REASON_INVALID_EVALUATION_TIME in non_utc.reasons
    rejected = quality.DataQualityChecker.check_pair_admitted(
        pair, "1h", evaluation_time=None,
    )
    assert rejected["ok"] is False
    assert any(
        issue["code"] == quality.REASON_MISSING_EVALUATION_TIME
        for issue in rejected["issues"]
    )


def test_synthetic_reject_missing_status_error_unverified_and_invalid_values():
    pair = _make_pair()
    evaluation = datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc)
    event = datetime(2026, 1, 2, 10, 0, tzinfo=dt_timezone.utc)

    missing_fields = _synthetic_row(event=event, source=None, status=None, version=None)
    res_missing = quality.admit_candle_records(
        pair, "1h", [missing_fields], evaluation_time=evaluation,
    )
    assert res_missing.trusted is False
    assert "MISSING_SOURCE_EXCHANGE" in res_missing.reasons
    assert "MISSING_STATUS" in res_missing.reasons
    assert "MISSING_SCHEMA_INGESTION_VERSION" in res_missing.reasons
    assert quality.REASON_INVALID_SOURCE_EXCHANGE in res_missing.reasons
    assert quality.REASON_INVALID_SCHEMA_INGESTION_VERSION in res_missing.reasons

    missing_event = _synthetic_row(
        event=None, timestamp=event,
        collection=None,
    )
    res_missing_event = quality.admit_candle_records(
        pair, "1h", [missing_event], evaluation_time=evaluation,
    )
    assert res_missing_event.trusted is False
    assert "MISSING_EVENT_TIME" in res_missing_event.reasons
    assert "MISSING_COLLECTION_TIME" in res_missing_event.reasons

    for status_value, expected_reason in [
        ("MISSING", REASON_STATUS_MISSING),
        ("ERROR", REASON_STATUS_ERROR),
    ]:
        row = _synthetic_row(event=event, status=status_value)
        res = quality.admit_candle_records(
            pair, "1h", [row], evaluation_time=evaluation,
        )
        assert res.trusted is False
        assert expected_reason in res.reasons

    naive_collection = _synthetic_row(
        event=event, collection=datetime(2026, 1, 2, 11, 0),
    )
    res_naive = quality.admit_candle_records(
        pair, "1h", [naive_collection], evaluation_time=evaluation,
    )
    assert res_naive.trusted is False
    assert REASON_NAIVE_COLLECTION_TIME in res_naive.reasons

    invalid_value = _synthetic_row(event=event, high="NaN")
    res_invalid = quality.admit_candle_records(
        pair, "1h", [invalid_value], evaluation_time=evaluation,
    )
    assert res_invalid.trusted is False
    assert "INVALID_VALUE" in res_invalid.reasons


def test_reject_incomplete_gap_unverified_duplicate_and_ambiguous():
    pair = _make_pair()
    evaluation = datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc)
    for hour in (8, 10):
        _write_trusted(pair, hour, evaluation=evaluation)
    gap = quality.load_admitted_candles(
        pair, "1h", evaluation_time=evaluation,
    )
    assert gap.trusted is False
    assert REASON_MISSED_BARS in gap.reasons
    assert gap.bars == ()

    event = datetime(2026, 1, 2, 9, 0, tzinfo=dt_timezone.utc)
    duplicate_rows = [
        _synthetic_row(event=event),
        _synthetic_row(event=event),
    ]
    duplicate = quality.admit_candle_records(
        pair, "1h", duplicate_rows, evaluation_time=evaluation,
    )
    assert duplicate.trusted is False
    assert "DUPLICATES" in duplicate.reasons
    assert duplicate.duplicates >= 1

    legacy_row = SimpleNamespace(
        timestamp=event,
        event_timestamp=None,
        collection_timestamp=None,
        source_exchange=None,
        status=None,
        schema_ingestion_version=None,
        open=Decimal("100"), high=Decimal("110"), low=Decimal("90"),
        close=Decimal("105"), volume=Decimal("1000"),
    )
    trusted_row = _synthetic_row(event=event)
    ambiguous = quality.admit_candle_records(
        pair, "1h", [legacy_row, trusted_row], evaluation_time=evaluation,
    )
    assert ambiguous.trusted is False
    assert "DUPLICATES" in ambiguous.reasons
    assert REASON_LEGACY_ROW in ambiguous.reasons


def test_reject_invalid_source_version_and_pair_provenance():
    evaluation = datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc)
    event = datetime(2026, 1, 2, 10, 0, tzinfo=dt_timezone.utc)

    pair_src = _make_pair()
    _raw_candle(pair_src, event, source="binance")
    res_src = quality.load_admitted_candles(
        pair_src, "1h", evaluation_time=evaluation,
    )
    assert res_src.trusted is False
    assert quality.REASON_INVALID_SOURCE_EXCHANGE in res_src.reasons

    pair_src2 = _make_pair()
    _raw_candle(pair_src2, event, source="not-a-real-exchange")
    res_src2 = quality.load_admitted_candles(
        pair_src2, "1h", evaluation_time=evaluation,
    )
    assert res_src2.trusted is False
    assert quality.REASON_INVALID_SOURCE_EXCHANGE in res_src2.reasons

    for bad_version in ("bad-version", "candle-contract-v0", "candle-contract-v2"):
        pair_ver = _make_pair()
        _raw_candle(pair_ver, event, version=bad_version)
        res_ver = quality.load_admitted_candles(
            pair_ver, "1h", evaluation_time=evaluation,
        )
        assert res_ver.trusted is False, bad_version
        assert quality.REASON_INVALID_SCHEMA_INGESTION_VERSION in res_ver.reasons

    unsaved_pair = TradingPair(
        exchange=_make_pair().exchange,
        symbol="UNSAVED/USDT:USDT",
        base_asset="UNSAVED", quote_asset="USDT",
    )
    res_pair = quality.load_admitted_candles(
        unsaved_pair, "1h", evaluation_time=evaluation,
    )
    assert res_pair.trusted is False
    assert quality.REASON_INVALID_PAIR in res_pair.reasons

    no_exchange_pair = TradingPair.objects.create(
        symbol=f"NOEX{uuid.uuid4().hex[:8]}/USDT:USDT",
        base_asset="NOEX", quote_asset="USDT",
    )
    res_noex = quality.load_admitted_candles(
        no_exchange_pair, "1h", evaluation_time=evaluation,
    )
    assert res_noex.trusted is False
    assert quality.REASON_INVALID_PAIR in res_noex.reasons


def test_read_only_no_orm_writes_and_no_observation_mutation():
    pair = _make_pair()
    evaluation = datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc)
    for hour in (8, 9, 10):
        _write_trusted(pair, hour, evaluation=evaluation)
    before_candles = Candle.objects.filter(pair=pair).count()
    before_observations = CandleObservation.objects.count()
    with _forbid_orm_writes() as blocked:
        admitted = quality.load_admitted_candles(
            pair, "1h", evaluation_time=evaluation,
        )
        result = quality.DataQualityChecker.check_pair_admitted(
            pair, "1h", evaluation_time=evaluation,
        )
    assert admitted.trusted is True
    assert result["ok"] is True
    assert blocked == []
    assert Candle.objects.filter(pair=pair).count() == before_candles
    assert CandleObservation.objects.count() == before_observations


def test_funding_interval_12_and_oi_metric_independence():
    pair = _make_pair()
    evaluation = datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc)
    for hour in (8, 9, 10):
        _write_trusted(pair, hour, evaluation=evaluation)
    metric = DerivativesMetric.objects.create(
        pair=pair, timestamp=evaluation, mark_price=Decimal("105"),
        funding_rate=Decimal("0.0001"), open_interest=Decimal("42"),
        open_interest_usd=Decimal("4200"),
    )
    for i in range(15):
        FundingHistory.objects.create(
            pair=pair,
            timestamp=evaluation - timedelta(hours=1 + i * 10),
            rate=Decimal("0.0001"),
            interval_hours=12,
            source="bybit",
        )
    result = quality.DataQualityChecker.check_pair_admitted(
        pair, "1h", lookback=300, evaluation_time=evaluation,
    )
    assert result["ok"] is True, result["issues"]
    assert result["metrics"]["bars"] == 3
    assert result["metrics"]["funding_7d"] == 15
    assert result["metrics"]["funding_age_hours"] == 1.0
    assert result["metrics"]["mark_deviation_pct"] == 0.0
    assert is_supported_funding_interval_hours(12) is True
    assert FundingHistory.objects.filter(pair=pair, interval_hours=12).count() == 15
    metric.refresh_from_db()
    assert metric.open_interest == Decimal("42")
    assert metric.open_interest_usd == Decimal("4200")


def test_legacy_quality_loader_behavior_cache_keys_and_query_counts_preserved():
    pair = _make_pair()
    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    start = now - timedelta(hours=4 * 245)
    rows = [
        Candle(
            pair=pair, timeframe="4h",
            timestamp=start + timedelta(hours=4 * i),
            open=Decimal("50000"), high=Decimal("50200"),
            low=Decimal("49800"), close=Decimal("50100"),
            volume=Decimal("100"),
        )
        for i in range(245)
    ]
    Candle.objects.bulk_create(rows)
    DerivativesMetric.objects.create(
        pair=pair, timestamp=now, mark_price=Decimal("50100"),
        funding_rate=Decimal("0.0001"), open_interest=Decimal("100000"),
    )
    with quality.evaluation_cache() as cache:
        q1 = quality.DataQualityChecker.check_pair(pair, "4h", lookback=260)
        assert q1["ok"] is True, q1["issues"]
        assert set(q1.keys()) == {"ok", "score", "issues", "metrics"}
        assert (pair.pk, "4h", 260) in cache["quality"]
        assert (pair.pk, "4h", True) in cache["candles"]
        with _capture_sql() as statements:
            q2 = quality.DataQualityChecker.check_pair(pair, "4h", lookback=260)
            bars_260 = quality.fetch_closed_candles_tuples(
                pair, "4h", lookback=260,
                cutoff=quality.closed_candle_cutoff("4h", now=now),
            )
            bars_60 = quality.fetch_closed_candles_tuples(
                pair, "4h", lookback=60,
                cutoff=quality.closed_candle_cutoff("4h", now=now),
            )
        assert statements == []
        assert q2 == q1
        assert len(bars_260) == 245
        assert len(bars_60) == 60
        assert all(len(bar) == 6 for bar in bars_60)
    assert Candle.objects.filter(pair=pair).count() == 245


def test_admission_scope_is_sql_bounded_and_excludes_old_out_of_scope_legacy_row():
    pair = _make_pair()
    evaluation = datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc)
    for hour in (8, 9, 10):
        _write_trusted(pair, hour, evaluation=evaluation)
    Candle.objects.create(
        pair=pair, timeframe="1h",
        timestamp=datetime(2026, 1, 2, 5, 0, tzinfo=dt_timezone.utc),
        open=Decimal("9999"), high=Decimal("9999"), low=Decimal("9999"),
        close=Decimal("9999"), volume=Decimal("9999"),
    )
    with _capture_sql() as statements:
        result = quality.load_admitted_candles(
            pair, "1h", lookback=2, evaluation_time=evaluation,
        )
    assert result.trusted is True
    assert [bar[0].hour for bar in result.bars] == [9, 10]
    assert result.raw_rows <= 2
    assert result.legacy_rows == 0
    candle_queries = [
        sql for sql in statements
        if "MARKET_DATA_CANDLE" in sql.upper()
        and sql.strip().upper().startswith("SELECT")
    ]
    assert len(candle_queries) == 1, statements
    assert "LIMIT" in candle_queries[0].upper()
    assert len(statements) <= 3
    # The old legacy row is still present in DB; only out-of-scope rows are excluded.
    assert Candle.objects.filter(pair=pair).count() == 4


def test_legacy_and_admitted_checkers_share_canonical_quality_helper():
    evaluation = datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc)
    pair_legacy = _make_pair()
    for hour in (8, 9, 10):
        Candle.objects.create(
            pair=pair_legacy, timeframe="1h",
            timestamp=datetime(2026, 1, 2, hour, 0, tzinfo=dt_timezone.utc),
            open=Decimal("100"), high=Decimal("110"), low=Decimal("90"),
            close=Decimal("105"), volume=Decimal("1000"),
        )
    pair_admitted = _make_pair()
    for hour in (8, 9, 10):
        _write_trusted(pair_admitted, hour, evaluation=evaluation)

    original = quality._evaluate_quality_bars
    with patch.object(quality, "_evaluate_quality_bars", wraps=original) as helper_spy:
        legacy_result = quality.DataQualityChecker.check_pair(
            pair_legacy, "1h", lookback=300, now=evaluation,
        )
        admitted_result = quality.DataQualityChecker.check_pair_admitted(
            pair_admitted, "1h", lookback=300, evaluation_time=evaluation,
        )
    assert helper_spy.call_count == 2
    assert legacy_result == admitted_result
    assert set(legacy_result.keys()) == {"ok", "score", "issues", "metrics"}
    assert legacy_result["metrics"]["bars"] == admitted_result["metrics"]["bars"] == 3
    assert legacy_result["issues"] == admitted_result["issues"]


def test_empty_series_and_missing_error_observations_are_rejected():
    pair = _make_pair()
    evaluation = datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc)
    CandleObservation.objects.create(
        pair=pair, timeframe="1h", status="MISSING",
        reason_code="NO_DATA", collection_timestamp=evaluation,
        source_exchange="bybit", schema_ingestion_version="candle-contract-v1",
    )
    result = quality.load_admitted_candles(
        pair, "1h", evaluation_time=evaluation,
    )
    assert result.trusted is False
    assert REASON_EMPTY_SERIES in result.reasons
    checked = quality.DataQualityChecker.check_pair_admitted(
        pair, "1h", evaluation_time=evaluation,
    )
    assert checked["ok"] is False
    assert checked["metrics"]["bars"] == 0
    assert any(issue["code"] == REASON_EMPTY_SERIES for issue in checked["issues"])
    assert Candle.objects.filter(pair=pair).count() == 0
    assert CandleObservation.objects.filter(pair=pair).count() == 1


def test_quality_module_has_no_network_scheduler_or_collector_imports():
    source = Path(quality.__file__).read_text(encoding="utf-8")
    for forbidden in ("import ccxt", "import requests", "apscheduler", "scheduler_safety"):
        assert forbidden not in source
    assert not hasattr(quality, "requests")
    assert not hasattr(quality, "ccxt")
