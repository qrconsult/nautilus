"""Disposable tests for P3-07B bounded check_data Candle admission adoption.

Uses synthetic disposable SQLite only; dotenv.load_dotenv is patched to no-op
before Django setup and configured DATABASE_PATH is asserted under the
approved proof root. No production/restored/forensic DB, .env, network,
scheduler or collector access.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from io import StringIO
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
RUN_ID = os.environ.get("P3_07B_TEST_RUN_ID") or f"20261228-p3-07b-tests-{uuid.uuid4().hex[:8]}"
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "check_data_consumer_tests.sqlite3"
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
from django.core.management.base import CommandError  # noqa: E402
from django.db import connection  # noqa: E402
from django.db.models.query import QuerySet  # noqa: E402

configured_db = Path(settings.DATABASES["default"]["NAME"]).resolve()
assert configured_db == DB_PATH.resolve(), (configured_db, DB_PATH)
assert PROOF_ROOT.resolve() in configured_db.parents
assert "db.sqlite3" not in configured_db.name.lower()

from apps.exchanges.models import ExchangeAccount, TradingPair  # noqa: E402
from apps.market_data import quality  # noqa: E402
from apps.market_data.candle_contract import (  # noqa: E402
    REASON_CANDLE_12H_EXCLUDED,
    REASON_EMPTY_SERIES,
    REASON_FUTURE_TIMESTAMP,
    REASON_LEGACY_ROW,
    REASON_OFF_GRID,
)
from apps.market_data.management.commands import check_data as check_data_module  # noqa: E402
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


EVALUATION = datetime(2026, 1, 2, 12, 0, tzinfo=dt_timezone.utc)
COLLECTION = datetime(2026, 1, 2, 11, 5, tzinfo=dt_timezone.utc)
_COUNTER = 0
_OMIT = object()


def _make_pair(exchange_id: str = "bybit"):
    global _COUNTER
    _COUNTER += 1
    account = ExchangeAccount.objects.create(
        name=f"P3-07B Synthetic {_COUNTER}",
        exchange_id=exchange_id,
        is_testnet=True,
        research_only=True,
        is_active=True,
    )
    return TradingPair.objects.create(
        exchange=account,
        symbol=f"P307B{_COUNTER}/USDT:USDT",
        base_asset=f"P307B{_COUNTER}",
        quote_asset="USDT",
        is_active=True,
    )


def _trusted_candle(pair, event, *, timeframe="1h", collection=COLLECTION,
                    close="105", source=None, version="candle-contract-v1",
                    status="OK"):
    return Candle.objects.create(
        pair=pair,
        timeframe=timeframe,
        timestamp=event,
        event_timestamp=event,
        collection_timestamp=collection,
        source_exchange=pair.exchange.exchange_id if source is None else source,
        status=status,
        schema_ingestion_version=version,
        open=Decimal("100"),
        high=Decimal("110"),
        low=Decimal("90"),
        close=Decimal(close),
        volume=Decimal("1000"),
    )


def _legacy_candle(pair, event, *, timeframe="1h"):
    return Candle.objects.create(
        pair=pair,
        timeframe=timeframe,
        timestamp=event,
        open=Decimal("9999"),
        high=Decimal("9999"),
        low=Decimal("9999"),
        close=Decimal("9999"),
        volume=Decimal("9999"),
    )


def _write_trusted_series(pair, hours=(8, 9, 10)):
    for hour in hours:
        _trusted_candle(
            pair, datetime(2026, 1, 2, hour, 0, tzinfo=dt_timezone.utc),
        )


def _run_check(pair, *, timeframe="1h", evaluation_time=_OMIT):
    out = StringIO()
    err = StringIO()
    options = {
        "account_id": pair.exchange_id,
        "symbols": [pair.symbol],
        "timeframe": timeframe,
    }
    if evaluation_time is not _OMIT:
        options["evaluation_time"] = evaluation_time
    exit_code = None
    try:
        call_command("check_data", stdout=out, stderr=err, **options)
    except SystemExit as exc:
        exit_code = exc.code
    return exit_code, out.getvalue(), err.getvalue()


@contextmanager
def _capture_sql():
    statements = []

    def wrapper(execute, sql, params, many, context):
        statements.append((sql, params))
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
        for name in (
            "create", "bulk_create", "bulk_update", "update", "delete",
            "update_or_create",
        ):
            stack.enter_context(patch.object(QuerySet, name, side_effect=blocked(name)))
        yield calls


def test_parser_keeps_existing_timeframes_and_allows_12h_central_rejection():
    parser = check_data_module.Command().create_parser("manage.py", "check_data")
    for timeframe in ("5m", "15m", "1h", "4h", "1d"):
        assert parser.parse_args(["--timeframe", timeframe]).timeframe == timeframe
    assert parser.parse_args(["--timeframe", "12h"]).timeframe == "12h"


def test_trusted_contiguous_bars_return_ok_through_admitted_api_only():
    pair = _make_pair()
    _write_trusted_series(pair)
    DerivativesMetric.objects.create(
        pair=pair, timestamp=EVALUATION, mark_price=Decimal("105"),
        funding_rate=Decimal("0.0001"), open_interest=Decimal("1"),
        open_interest_usd=Decimal("1000"),
    )
    original = quality.DataQualityChecker.check_pair_admitted
    seen = []

    def spy(*args, **kwargs):
        result = original(*args, **kwargs)
        seen.append((args, kwargs, result))
        return result

    with patch.object(
        quality, "fetch_closed_candles_tuples",
        side_effect=AssertionError("legacy loader called"),
    ), patch.object(
        quality.DataQualityChecker, "check_pair",
        side_effect=AssertionError("legacy check_pair called"),
    ), patch.object(
        check_data_module.DataQualityChecker, "check_pair_admitted",
        side_effect=spy,
    ):
        code, out, err = _run_check(pair, evaluation_time=EVALUATION)

    assert code is None, (out, err)
    assert ": OK " in out
    assert "bars=3" in out
    assert seen, "central admitted API was not called"
    _args, kwargs, result = seen[0]
    assert kwargs["timeframe"] == "1h"
    assert kwargs["lookback"] == 300
    assert kwargs["evaluation_time"] == EVALUATION
    assert kwargs["evaluation_time"].utcoffset() == timedelta(0)
    assert result["ok"] is True, result["issues"]
    assert result["metrics"]["bars"] == 3


def test_default_evaluation_time_is_explicit_utc_now_not_collection_timestamp():
    pair = _make_pair()
    _write_trusted_series(pair)
    original = quality.DataQualityChecker.check_pair_admitted
    seen = []

    def spy(*args, **kwargs):
        result = original(*args, **kwargs)
        seen.append(kwargs)
        return result

    with patch.object(
        check_data_module.timezone, "now", return_value=EVALUATION,
    ), patch.object(
        quality, "fetch_closed_candles_tuples",
        side_effect=AssertionError("legacy loader called"),
    ), patch.object(
        check_data_module.DataQualityChecker, "check_pair_admitted",
        side_effect=spy,
    ):
        code, out, err = _run_check(pair)

    assert code is None, (out, err)
    assert seen and seen[0]["evaluation_time"] == EVALUATION
    assert seen[0]["evaluation_time"] != COLLECTION
    assert seen[0]["evaluation_time"].utcoffset() == timedelta(0)


def test_explicit_cli_evaluation_time_override_is_validated_and_passed():
    pair = _make_pair()
    _write_trusted_series(pair)
    original = quality.DataQualityChecker.check_pair_admitted
    seen = []

    def spy(*args, **kwargs):
        result = original(*args, **kwargs)
        seen.append(kwargs)
        return result

    with patch.object(
        check_data_module.DataQualityChecker, "check_pair_admitted",
        side_effect=spy,
    ):
        code, out, err = _run_check(
            pair, evaluation_time="2026-01-02T12:00:00Z",
        )

    assert code is None, (out, err)
    assert seen and seen[0]["evaluation_time"] == EVALUATION
    assert seen[0]["evaluation_time"].utcoffset() == timedelta(0)


@pytest.mark.parametrize(
    "bad_value",
    [
        "",
        "   ",
        None,
        "2026-01-02T12:00:00",
        "2026-01-02T15:00:00+03:00",
        "2026-01-02",
        "not-a-date",
        12345,
    ],
)
def test_missing_naive_non_utc_and_malformed_evaluation_time_fail_closed(bad_value):
    pair = _make_pair()
    _write_trusted_series(pair)
    with patch.object(
        check_data_module.DataQualityChecker, "check_pair_admitted",
        side_effect=AssertionError("central API must not be called"),
    ), patch.object(
        quality.DataQualityChecker, "check_pair",
        side_effect=AssertionError("legacy check_pair called"),
    ):
        with pytest.raises(CommandError) as exc:
            _run_check(pair, evaluation_time=bad_value)
    assert "evaluation_time" in str(exc.value).lower()


def test_legacy_candle_is_rejected_no_ok_and_no_legacy_fallback():
    pair = _make_pair()
    _legacy_candle(
        pair, datetime(2026, 1, 2, 10, 0, tzinfo=dt_timezone.utc),
    )
    before = Candle.objects.filter(pair=pair).count()
    with patch.object(
        quality, "fetch_closed_candles_tuples",
        side_effect=AssertionError("legacy loader called"),
    ), patch.object(
        quality.DataQualityChecker, "check_pair",
        side_effect=AssertionError("legacy check_pair called"),
    ):
        code, out, err = _run_check(pair, evaluation_time=EVALUATION)
    assert code == 1
    assert ": BLOCK " in out
    assert ": OK " not in out
    assert REASON_LEGACY_ROW in err
    assert "bars=0" in out
    assert Candle.objects.filter(pair=pair).count() == before


def test_no_1h_fallback_when_requested_timeframe_has_no_trusted_bars():
    pair = _make_pair()
    _write_trusted_series(pair, hours=(8, 9, 10))
    original = quality.DataQualityChecker.check_pair_admitted
    seen = []

    def spy(*args, **kwargs):
        result = original(*args, **kwargs)
        seen.append(kwargs)
        return result

    with patch.object(
        quality.DataQualityChecker, "check_pair",
        side_effect=AssertionError("legacy check_pair called"),
    ), patch.object(
        check_data_module.DataQualityChecker, "check_pair_admitted",
        side_effect=spy,
    ):
        code, out, err = _run_check(pair, timeframe="5m",
                                    evaluation_time=EVALUATION)
    assert code == 1
    assert ": BLOCK " in out
    assert ": OK " not in out
    assert REASON_EMPTY_SERIES in err
    assert seen and seen[0]["timeframe"] == "5m"
    assert seen[0]["evaluation_time"] == EVALUATION
    assert Candle.objects.filter(pair=pair, timeframe="1h").count() == 3


def test_candle_12h_rejected_through_central_admission_without_fallback():
    pair = _make_pair()
    _write_trusted_series(pair, hours=(8, 9, 10))
    original = quality.DataQualityChecker.check_pair_admitted
    seen = []

    def spy(*args, **kwargs):
        result = original(*args, **kwargs)
        seen.append((kwargs, result))
        return result

    with patch.object(
        check_data_module.DataQualityChecker, "check_pair_admitted",
        side_effect=spy,
    ):
        code, out, err = _run_check(pair, timeframe="12h",
                                    evaluation_time=EVALUATION)
    assert code == 1
    assert ": BLOCK " in out
    assert ": OK " not in out
    assert REASON_CANDLE_12H_EXCLUDED in err
    assert "bars=0" in out
    assert seen and seen[0][0]["timeframe"] == "12h"
    assert seen[0][1]["ok"] is False


def test_off_grid_and_future_candles_are_rejected():
    cases = [
        (
            datetime(2026, 1, 2, 10, 30, tzinfo=dt_timezone.utc),
            REASON_OFF_GRID,
        ),
        (
            datetime(2026, 1, 2, 13, 0, tzinfo=dt_timezone.utc),
            REASON_FUTURE_TIMESTAMP,
        ),
    ]
    for event, reason in cases:
        pair = _make_pair()
        _trusted_candle(pair, event)
        code, out, err = _run_check(pair, evaluation_time=EVALUATION)
        assert code == 1, (event, out, err)
        assert ": BLOCK " in out
        assert ": OK " not in out
        assert reason in err
        assert "bars=0" in out


def test_missing_error_observation_and_unverified_inputs_are_rejected():
    pair_missing = _make_pair()
    code, out, err = _run_check(pair_missing, evaluation_time=EVALUATION)
    assert code == 1
    assert ": BLOCK " in out and ": OK " not in out
    assert REASON_EMPTY_SERIES in err

    pair_error = _make_pair()
    CandleObservation.objects.create(
        pair=pair_error, timeframe="1h", status="ERROR",
        reason_code="FETCH_FAILED", collection_timestamp=EVALUATION,
        source_exchange="bybit",
        schema_ingestion_version="candle-contract-v1",
    )
    code, out, err = _run_check(pair_error, evaluation_time=EVALUATION)
    assert code == 1
    assert ": BLOCK " in out and ": OK " not in out
    assert "bars=0" in out
    assert CandleObservation.objects.filter(pair=pair_error).count() == 1

    pair_unverified = _make_pair()
    _trusted_candle(
        pair_unverified,
        datetime(2026, 1, 2, 10, 0, tzinfo=dt_timezone.utc),
        version="candle-contract-v0",
    )
    code, out, err = _run_check(pair_unverified, evaluation_time=EVALUATION)
    assert code == 1
    assert ": BLOCK " in out and ": OK " not in out
    assert quality.REASON_INVALID_SCHEMA_INGESTION_VERSION in err
    assert "bars=0" in out


def test_funding_interval_12_and_oi_snapshot_semantics_stay_independent():
    pair = _make_pair()
    _write_trusted_series(pair)
    metric = DerivativesMetric.objects.create(
        pair=pair, timestamp=EVALUATION, mark_price=Decimal("105"),
        funding_rate=Decimal("0.0001"), open_interest=Decimal("42"),
        open_interest_usd=Decimal("4200"),
    )
    for i in range(15):
        FundingHistory.objects.create(
            pair=pair,
            timestamp=EVALUATION - timedelta(hours=1 + i * 10),
            rate=Decimal("0.0001"),
            interval_hours=12,
            source="bybit",
        )
    original = quality.DataQualityChecker.check_pair_admitted
    results = []

    def spy(*args, **kwargs):
        result = original(*args, **kwargs)
        results.append(result)
        return result

    with patch.object(
        check_data_module.DataQualityChecker, "check_pair_admitted",
        side_effect=spy,
    ):
        code, out, err = _run_check(pair, evaluation_time=EVALUATION)
    assert code is None, (out, err)
    assert ": OK " in out and "bars=3" in out
    assert results and results[0]["ok"] is True
    assert results[0]["metrics"]["funding_7d"] == 15
    assert results[0]["metrics"]["funding_age_hours"] == 1.0
    assert results[0]["metrics"]["mark_deviation_pct"] == 0.0
    metric.refresh_from_db()
    assert metric.open_interest == Decimal("42")
    assert metric.open_interest_usd == Decimal("4200")
    assert FundingHistory.objects.filter(
        pair=pair, interval_hours=12,
    ).count() == 15


def test_check_data_is_read_only_for_ok_and_block_paths():
    pair_ok = _make_pair()
    _write_trusted_series(pair_ok)
    pair_blocked = _make_pair()
    _legacy_candle(
        pair_blocked, datetime(2026, 1, 2, 10, 0, tzinfo=dt_timezone.utc),
    )
    before = (
        Candle.objects.count(),
        CandleObservation.objects.count(),
        FundingHistory.objects.count(),
        DerivativesMetric.objects.count(),
    )
    write_re = re.compile(
        r"^\s*(INSERT|UPDATE|DELETE|REPLACE|CREATE|DROP|ALTER)\b", re.I,
    )
    with _forbid_orm_writes() as blocked_calls:
        with _capture_sql() as ok_statements:
            ok_code, ok_out, ok_err = _run_check(
                pair_ok, evaluation_time=EVALUATION,
            )
        with _capture_sql() as block_statements:
            block_code, block_out, block_err = _run_check(
                pair_blocked, evaluation_time=EVALUATION,
            )
    assert ok_code is None, (ok_out, ok_err)
    assert block_code == 1, (block_out, block_err)
    assert ": OK " in ok_out
    assert ": BLOCK " in block_out
    assert blocked_calls == []
    assert not [
        sql for sql, _params in ok_statements + block_statements
        if write_re.search(sql)
    ]
    after = (
        Candle.objects.count(),
        CandleObservation.objects.count(),
        FundingHistory.objects.count(),
        DerivativesMetric.objects.count(),
    )
    assert after == before
