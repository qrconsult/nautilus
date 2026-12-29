"""Disposable fail-closed tests for F4-4A read-only decision funding consumers.

Covers DivergenceService, HistoricalStatsService and MacroAnalogService using
the accepted central FundingHistory admission API. Uses synthetic disposable
SQLite only (migration 0011); dotenv.load_dotenv is patched to no-op before
Django setup and DATABASE_PATH is asserted under the approved proof root. No
production/restored/forensic DB, .env, network, scheduler, collector,
DerivativesMetric/OI fallback, PAPER/LIVE or Git access.
"""
from __future__ import annotations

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
    os.environ.get("F4_4A_FAIL_CLOSED_TEST_RUN_ID")
    or f"20261228-f4-4a-fail-closed-{uuid.uuid4().hex[:8]}"
)
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "decision_funding_fail_closed.sqlite3"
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

configured_db = Path(settings.DATABASES["default"]["NAME"]).resolve()
assert configured_db == DB_PATH.resolve(), (configured_db, DB_PATH)
assert PROOF_ROOT.resolve() in configured_db.parents
assert "db.sqlite3" not in configured_db.name.lower()

from apps.decision.divergence import DivergenceService  # noqa: E402
from apps.decision.historical_stats import HistoricalStatsService  # noqa: E402
from apps.decision.macro_analogs import MacroAnalogService  # noqa: E402
from apps.decision.models import DivergenceSnapshot, TimelineEvent  # noqa: E402
from apps.exchanges.models import ExchangeAccount, TradingPair  # noqa: E402
from apps.market_data.funding_admission import (  # noqa: E402
    DERIVED_NOT_APPLICABLE,
    DERIVED_UNAVAILABLE,
    REASON_NOT_APPLICABLE,
    FundingAdmissionResult,
)
from apps.market_data.funding_contract import (  # noqa: E402
    APPROVED_FUNDING_SCHEMA_VERSION,
    DERIVED_ERROR,
    DERIVED_INCOMPLETE,
    DERIVED_LEGACY_UNTRUSTED,
    DERIVED_MISSING,
    DERIVED_STALE,
    DERIVED_TRUSTED,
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
    MacroSeriesPoint,
    OpenInterestHistory,
)

NOW = datetime(2026, 1, 10, 13, 0, 0, tzinfo=dt_timezone.utc)
CONE_BASE_DT = datetime(2026, 10, 1, 0, 0, tzinfo=dt_timezone.utc)


@pytest.fixture(scope="session", autouse=True)
def _migrate_disposable_db():
    call_command("migrate", verbosity=0, interactive=False)
    yield


_counter = 0


def _make_pair(exchange_id: str = "bybit", symbol: str | None = None,
               base_asset: str | None = None):
    global _counter
    _counter += 1
    account = ExchangeAccount.objects.create(
        name=f"F4-4A Fail-Closed Synthetic {_counter}",
        exchange_id=exchange_id,
        is_testnet=True,
        research_only=True,
        is_active=True,
    )
    if symbol is None:
        symbol = f"F44{_counter}/USDT:USDT"
    if base_asset is None:
        base_asset = f"F44{_counter}"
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


def _insert_legacy(pair, event, rate=Decimal("0.0001")):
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
        "Candle": Candle.objects.count(),
        "DerivativesMetric": DerivativesMetric.objects.count(),
        "OpenInterestHistory": OpenInterestHistory.objects.count(),
        "MacroSeriesPoint": MacroSeriesPoint.objects.count(),
        "DivergenceSnapshot": DivergenceSnapshot.objects.count(),
        "TimelineEvent": TimelineEvent.objects.count(),
    }


def _divergence(pair):
    return DivergenceService.compute_for_asset(
        pair.base_asset,
        as_of=NOW,
        fundamental_snapshot={
            "available": False, "macro_regime": "UNKNOWN", "stress_score": 50,
        },
        save=False,
    )


def _seed_hourly_candles(pair, count=200):
    start = datetime(2026, 1, 1, 0, 0, tzinfo=dt_timezone.utc)
    price = 3000.0
    objs = []
    for i in range(count):
        ts = start + timedelta(hours=i)
        next_price = price * 0.999
        objs.append(Candle(
            pair=pair,
            timeframe="1h",
            timestamp=ts,
            open=Decimal(f"{price:.2f}"),
            high=Decimal(f"{price * 1.002:.2f}"),
            low=Decimal(f"{next_price * 0.998:.2f}"),
            close=Decimal(f"{next_price:.2f}"),
            volume=Decimal("500"),
        ))
        price = next_price
    Candle.objects.bulk_create(objs)


def _seed_daily_cone_inputs(pair):
    if not MacroSeriesPoint.objects.exists():
        for i in range(45):
            dt = CONE_BASE_DT + timedelta(days=i)
            for code, source, value in (
                ("VIXCLS", "FRED", "18.0"),
                ("DCOILWTICO", "FRED", "70.0"),
                ("DTWEXBGS", "FRED", "104.0"),
                ("GPR_INDEX", "GPR", "120.0"),
            ):
                MacroSeriesPoint.objects.create(
                    series_code=code,
                    source=source,
                    observation_date=dt.date(),
                    published_at=dt,
                    value=Decimal(value),
                )
    for i in range(45):
        dt = CONE_BASE_DT + timedelta(days=i)
        px = 80000.0 + i * 200.0
        Candle.objects.create(
            pair=pair,
            timeframe="1d",
            timestamp=dt,
            open=Decimal(f"{px:.2f}"),
            high=Decimal(f"{px + 250:.2f}"),
            low=Decimal(f"{px - 150:.2f}"),
            close=Decimal(f"{px:.2f}"),
            volume=Decimal("100"),
        )


def _cone(pair, *, as_of=None, min_sample_size=2):
    return MacroAnalogService.build_scenario_cone(
        pair,
        as_of=as_of or (CONE_BASE_DT + timedelta(days=44)),
        min_sample_size=min_sample_size,
        multi_factor=True,
    )


# ----------------------------- Divergence -----------------------------

def test_divergence_trusted_interval12_zero_and_negative_rates_read_only():
    pair = _make_pair()
    _insert_trusted(
        pair, datetime(2026, 1, 9, 0, 0, tzinfo=dt_timezone.utc),
        rate=Decimal("0"),
    )
    _insert_trusted(
        pair, datetime(2026, 1, 9, 12, 0, tzinfo=dt_timezone.utc),
        rate=Decimal("0.0008"),
    )
    _insert_trusted(
        pair, datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc),
        rate=Decimal("-0.0002"),
    )
    counts_before = _all_counts()
    result = _divergence(pair)
    details = result["details"]
    assert details["funding_state"] == DERIVED_TRUSTED
    assert details["funding_reasons"] == []
    assert details["funding_pctile"] == 0.333
    assert details["latest_funding_pct"] == -0.02
    assert details["funding_diagnostics"]["trusted"] is True
    assert details["funding_diagnostics"]["unique_events"] == 3
    assert details["funding_diagnostics"]["interval_hours"] == 12
    assert details["funding_diagnostics"]["coverage_pct"] == 100.0
    assert _all_counts() == counts_before


def test_divergence_legacy_missing_error_no_metric_or_oi_fallback():
    for label, expected_state, expected_reason in [
        ("legacy", DERIVED_LEGACY_UNTRUSTED, REASON_LEGACY_ROW),
        ("missing", DERIVED_MISSING, REASON_STATUS_MISSING),
        ("error", DERIVED_ERROR, REASON_STATUS_ERROR),
    ]:
        pair = _make_pair()
        slot = datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc)
        if label == "legacy":
            _insert_legacy(pair, slot, Decimal("0.0005"))
        elif label == "missing":
            _insert_observation(pair, slot, "MISSING", "NO_DATA")
        else:
            _insert_observation(pair, slot, "ERROR", "READ_ERROR")
        _insert_metric_and_oi(pair, datetime(2026, 1, 10, 12, 0, tzinfo=dt_timezone.utc))
        counts_before = _all_counts()
        result = _divergence(pair)
        details = result["details"]
        assert details["funding_state"] == expected_state, label
        assert expected_reason in details["funding_reasons"], label
        assert details["latest_funding_pct"] is None, label
        assert details["funding_pctile"] is None, label
        assert result["derivatives_score"] == 0.0, label
        assert _all_counts() == counts_before, label
        if label == "legacy":
            assert details["funding_diagnostics"]["legacy_rows"] == 1

    # Empty derivative series with only DerivativesMetric/OI must not substitute.
    empty_pair = _make_pair()
    _insert_metric_and_oi(
        empty_pair, datetime(2026, 1, 10, 12, 0, tzinfo=dt_timezone.utc),
    )
    counts_before = _all_counts()
    empty = _divergence(empty_pair)
    assert empty["details"]["funding_state"] == DERIVED_INCOMPLETE
    assert REASON_EMPTY_SERIES in empty["details"]["funding_reasons"]
    assert REASON_ZERO_DENOMINATOR in empty["details"]["funding_reasons"]
    assert empty["details"]["latest_funding_pct"] is None
    assert empty["details"]["funding_pctile"] is None
    assert empty["derivatives_score"] == 0.0
    assert _all_counts() == counts_before


def test_divergence_stale_future_offgrid_gap_duplicates_fail_closed():
    # Stale
    stale_pair = _make_pair()
    _insert_trusted(
        stale_pair, datetime(2026, 1, 7, 0, 0, tzinfo=dt_timezone.utc),
        rate=Decimal("0.0008"),
    )
    stale = _divergence(stale_pair)["details"]
    assert stale["funding_state"] == DERIVED_STALE
    assert REASON_STALE_FUNDING in stale["funding_reasons"]
    assert stale["latest_funding_pct"] is None
    assert stale["funding_pctile"] is None

    # Future
    future_pair = _make_pair()
    _insert_trusted(
        future_pair, datetime(2026, 1, 11, 0, 0, tzinfo=dt_timezone.utc),
        rate=Decimal("0.0008"),
    )
    future = _divergence(future_pair)["details"]
    assert future["funding_state"] == DERIVED_INCOMPLETE
    assert REASON_FUTURE_TIMESTAMP in future["funding_reasons"]
    assert future["funding_diagnostics"]["future_rows"] == 1
    assert future["latest_funding_pct"] is None
    assert future["funding_pctile"] is None

    # Off-grid
    off_pair = _make_pair()
    _insert_trusted(
        off_pair, datetime(2026, 1, 10, 6, 30, tzinfo=dt_timezone.utc),
        rate=Decimal("0.0008"),
    )
    off = _divergence(off_pair)["details"]
    assert off["funding_state"] == DERIVED_INCOMPLETE
    assert REASON_OFF_GRID in off["funding_reasons"]
    assert off["funding_diagnostics"]["off_grid"] is True
    assert off["funding_diagnostics"]["off_grid_rows"] == 1
    assert off["latest_funding_pct"] is None
    assert off["funding_pctile"] is None

    # Gap
    gap_pair = _make_pair()
    _insert_trusted(
        gap_pair, datetime(2026, 1, 9, 0, 0, tzinfo=dt_timezone.utc),
        rate=Decimal("0.0001"),
    )
    _insert_trusted(
        gap_pair, datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc),
        rate=Decimal("0.0008"),
    )
    gap = _divergence(gap_pair)["details"]
    assert gap["funding_state"] == DERIVED_INCOMPLETE
    assert REASON_GAPS in gap["funding_reasons"]
    assert gap["funding_diagnostics"]["expected_events"] == 3
    assert gap["funding_diagnostics"]["missing_events"] == 1
    assert gap["funding_diagnostics"]["coverage_pct"] < 100.0
    assert gap["latest_funding_pct"] is None
    assert gap["funding_pctile"] is None

    # Duplicates: simulate admission diagnostic fail-closed result.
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
    with patch(
        "apps.decision.divergence.load_admitted_funding",
        return_value=duplicate_admission,
    ):
        dup = _divergence(duplicate_pair)["details"]
    assert dup["funding_state"] == DERIVED_INCOMPLETE
    assert REASON_DUPLICATES in dup["funding_reasons"]
    assert dup["funding_diagnostics"]["duplicates"] == 1
    assert dup["latest_funding_pct"] is None
    assert dup["funding_pctile"] is None


def test_divergence_spot_not_applicable_and_read_failure_unavailable():
    spot_pair = _make_pair(symbol="F44SPOT/USDT", base_asset="F44SPOT")
    _insert_metric_and_oi(
        spot_pair, datetime(2026, 1, 10, 12, 0, tzinfo=dt_timezone.utc),
    )
    counts_before = _all_counts()
    spot = _divergence(spot_pair)
    assert spot["details"]["funding_state"] == DERIVED_NOT_APPLICABLE
    assert spot["details"]["funding_reasons"] == [REASON_NOT_APPLICABLE]
    assert spot["details"]["latest_funding_pct"] is None
    assert spot["details"]["funding_pctile"] is None
    assert spot["derivatives_score"] == 0.0
    assert _all_counts() == counts_before

    failed_pair = _make_pair()
    counts_before = _all_counts()
    with patch(
        "apps.decision.divergence.load_admitted_funding",
        side_effect=RuntimeError("admission read failure"),
    ):
        failed = _divergence(failed_pair)
    assert failed["details"]["funding_state"] == DERIVED_UNAVAILABLE
    assert failed["details"]["funding_reasons"] == ["READ_UNAVAILABLE"]
    assert failed["details"]["latest_funding_pct"] is None
    assert failed["details"]["funding_pctile"] is None
    assert failed["derivatives_score"] == 0.0
    assert _all_counts() == counts_before


# --------------------------- Historical stats ---------------------------

def test_historical_stats_trusted_interval12_explicit_zero_and_no_writes():
    pair = _make_pair()
    _seed_hourly_candles(pair)
    start = datetime(2026, 1, 1, 0, 0, tzinfo=dt_timezone.utc)
    for i in range(17):
        _insert_trusted(
            pair, start + timedelta(hours=12 * i), rate=Decimal("0"),
            interval=12,
        )
    counts_before = _all_counts()
    now = datetime(2026, 1, 9, 8, 0, tzinfo=dt_timezone.utc)
    result = HistoricalStatsService.compute_setup_base_rates(
        pair,
        action="SHORT",
        funding_rate_pct=0.0,
        timeframe="1h",
        horizon_hours=24,
        now=now,
    )
    assert result["available"] is True
    assert result["sample_size"] >= 5
    assert result["funding_state"] == DERIVED_TRUSTED
    assert result["funding_trusted"] is True
    assert result["funding_reasons"] == []
    assert result["funding_bucket"] != "any"
    assert result["funding_diagnostics"]["interval_hours"] == 12
    assert result["funding_diagnostics"]["coverage_pct"] == 100.0
    assert "funding" in result["summary_line"]
    assert _all_counts() == counts_before


def test_historical_stats_legacy_missing_error_and_no_fallback():
    now = datetime(2026, 1, 9, 8, 0, tzinfo=dt_timezone.utc)
    for label, expected_state, expected_reason in [
        ("legacy", DERIVED_LEGACY_UNTRUSTED, REASON_LEGACY_ROW),
        ("missing", DERIVED_MISSING, REASON_STATUS_MISSING),
        ("error", DERIVED_ERROR, REASON_STATUS_ERROR),
        ("empty", DERIVED_INCOMPLETE, REASON_EMPTY_SERIES),
    ]:
        pair = _make_pair()
        _seed_hourly_candles(pair)
        _insert_metric_and_oi(
            pair, datetime(2026, 1, 5, 12, 0, tzinfo=dt_timezone.utc),
        )
        if label == "legacy":
            start = datetime(2026, 1, 1, 0, 0, tzinfo=dt_timezone.utc)
            for i in range(10):
                _insert_legacy(
                    pair, start + timedelta(hours=8 * i), Decimal("0.0005"),
                )
        elif label == "missing":
            _insert_observation(
                pair, datetime(2026, 1, 5, 12, 0, tzinfo=dt_timezone.utc),
                "MISSING", "NO_DATA",
            )
        elif label == "error":
            _insert_observation(
                pair, datetime(2026, 1, 5, 12, 0, tzinfo=dt_timezone.utc),
                "ERROR", "READ_ERROR",
            )
        counts_before = _all_counts()
        result = HistoricalStatsService.compute_setup_base_rates(
            pair,
            action="SHORT",
            funding_rate_pct=0.0,
            timeframe="1h",
            horizon_hours=24,
            now=now,
        )
        # Existing all-bars baseline behavior remains available, but the
        # untrusted funding never enters the funding bucket/filter.
        assert result["available"] is True, label
        assert result["sample_size"] >= 5, label
        assert result["funding_state"] == expected_state, label
        assert expected_reason in result["funding_reasons"], label
        assert result["funding_trusted"] is False, label
        assert result["funding_bucket"] == "any", label
        assert "funding" not in result["summary_line"], label
        assert result["funding_diagnostics"]["trusted"] is False, label
        assert _all_counts() == counts_before, label


def test_historical_stats_spot_not_applicable_and_read_failure_unavailable():
    spot_pair = _make_pair(symbol="F44HISTSPOT/USDT", base_asset="F44HISTSPOT")
    _seed_hourly_candles(spot_pair)
    _insert_metric_and_oi(
        spot_pair, datetime(2026, 1, 5, 12, 0, tzinfo=dt_timezone.utc),
    )
    now = datetime(2026, 1, 9, 8, 0, tzinfo=dt_timezone.utc)
    counts_before = _all_counts()
    spot = HistoricalStatsService.compute_setup_base_rates(
        spot_pair,
        action="SHORT",
        funding_rate_pct=0.0,
        timeframe="1h",
        horizon_hours=24,
        now=now,
    )
    assert spot["available"] is True
    assert spot["funding_state"] == DERIVED_NOT_APPLICABLE
    assert spot["funding_reasons"] == [REASON_NOT_APPLICABLE]
    assert spot["funding_trusted"] is False
    assert spot["funding_bucket"] == "any"
    assert spot["funding_diagnostics"]["raw_rows"] == 0
    assert _all_counts() == counts_before

    failed_pair = _make_pair()
    _seed_hourly_candles(failed_pair)
    counts_before = _all_counts()
    with patch(
        "apps.decision.historical_stats.load_admitted_funding",
        side_effect=RuntimeError("admission read failure"),
    ):
        failed = HistoricalStatsService.compute_setup_base_rates(
            failed_pair,
            action="SHORT",
            funding_rate_pct=0.0,
            timeframe="1h",
            horizon_hours=24,
            now=now,
        )
    assert failed["available"] is True
    assert failed["funding_state"] == DERIVED_UNAVAILABLE
    assert failed["funding_reasons"] == ["READ_UNAVAILABLE"]
    assert failed["funding_trusted"] is False
    assert failed["funding_bucket"] == "any"
    assert failed["funding_diagnostics"]["derived_state"] == DERIVED_UNAVAILABLE
    assert _all_counts() == counts_before


# ----------------------------- Macro analogs ----------------------------

def test_macro_analogs_trusted_interval12_bucket_and_diagnostics():
    pair = _make_pair()
    _seed_daily_cone_inputs(pair)
    as_of = CONE_BASE_DT + timedelta(days=44)
    for event, rate in [
        (datetime(2026, 11, 12, 0, 0, tzinfo=dt_timezone.utc), Decimal("0.0001")),
        (datetime(2026, 11, 12, 12, 0, tzinfo=dt_timezone.utc), Decimal("0.0001")),
        (datetime(2026, 11, 13, 0, 0, tzinfo=dt_timezone.utc), Decimal("0.0001")),
        (datetime(2026, 11, 13, 12, 0, tzinfo=dt_timezone.utc), Decimal("0.0008")),
    ]:
        _insert_trusted(pair, event, rate=rate, interval=12)
    counts_before = _all_counts()
    cone = _cone(pair, as_of=as_of)
    assert cone["available"] is True
    factors = cone["factors"]
    assert factors["funding_state"] == DERIVED_TRUSTED
    assert factors["funding_reasons"] == []
    assert factors["funding_bucket"] == "HIGH_POS"
    assert factors["funding_diagnostics"]["interval_hours"] == 12
    assert factors["funding_diagnostics"]["coverage_pct"] == 100.0
    assert factors["narrative_topic_state"] == "OK"
    assert _all_counts() == counts_before


def test_macro_analogs_legacy_missing_error_spot_and_read_failure_diagnostics():
    as_of = CONE_BASE_DT + timedelta(days=44)
    for label, expected_state, expected_reason in [
        ("legacy", DERIVED_LEGACY_UNTRUSTED, REASON_LEGACY_ROW),
        ("missing", DERIVED_MISSING, REASON_STATUS_MISSING),
        ("error", DERIVED_ERROR, REASON_STATUS_ERROR),
        ("empty", DERIVED_INCOMPLETE, REASON_EMPTY_SERIES),
    ]:
        pair = _make_pair()
        _seed_daily_cone_inputs(pair)
        if label == "legacy":
            _insert_legacy(
                pair, datetime(2026, 11, 13, 12, 0, tzinfo=dt_timezone.utc),
                Decimal("0.0008"),
            )
        elif label == "missing":
            _insert_observation(
                pair, datetime(2026, 11, 13, 12, 0, tzinfo=dt_timezone.utc),
                "MISSING", "NO_DATA",
            )
        elif label == "error":
            _insert_observation(
                pair, datetime(2026, 11, 13, 12, 0, tzinfo=dt_timezone.utc),
                "ERROR", "READ_ERROR",
            )
        counts_before = _all_counts()
        cone = _cone(pair, as_of=as_of)
        assert cone["available"] is True, label
        factors = cone["factors"]
        assert factors["funding_state"] == expected_state, label
        assert expected_reason in factors["funding_reasons"], label
        assert factors["funding_bucket"] == expected_state, label
        assert factors["funding_diagnostics"]["trusted"] is False, label
        assert _all_counts() == counts_before, label

    spot_pair = _make_pair(symbol="F44CONESPOT/USDT", base_asset="F44CONESPOT")
    _seed_daily_cone_inputs(spot_pair)
    counts_before = _all_counts()
    spot = _cone(spot_pair, as_of=as_of)
    assert spot["available"] is True
    assert spot["factors"]["funding_state"] == DERIVED_NOT_APPLICABLE
    assert spot["factors"]["funding_bucket"] == DERIVED_NOT_APPLICABLE
    assert spot["factors"]["funding_reasons"] == [REASON_NOT_APPLICABLE]
    assert _all_counts() == counts_before

    failed_pair = _make_pair()
    _seed_daily_cone_inputs(failed_pair)
    counts_before = _all_counts()
    with patch(
        "apps.decision.macro_analogs.load_admitted_funding",
        side_effect=RuntimeError("admission read failure"),
    ):
        failed = _cone(failed_pair, as_of=as_of)
    assert failed["available"] is True
    assert failed["factors"]["funding_state"] == DERIVED_UNAVAILABLE
    assert failed["factors"]["funding_bucket"] == DERIVED_UNAVAILABLE
    assert failed["factors"]["funding_reasons"] == ["READ_UNAVAILABLE"]
    assert failed["factors"]["funding_diagnostics"]["derived_state"] == DERIVED_UNAVAILABLE
    assert _all_counts() == counts_before
