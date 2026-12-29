"""Disposable fail-closed tests for F5-3C read-only decision OI consumers.

Covers DivergenceService and HistoricalStatsService using central OI admission.
Uses disposable SQLite only; dotenv.load_dotenv is patched to no-op before
Django setup and DATABASE_PATH is asserted under the approved proof root.
Full migrations include market_data 0012. No production/restored/forensic DB,
.env, network, scheduler, collector, PAPER/LIVE or Git access.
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
    os.environ.get("F5_3C_TEST_RUN_ID")
    or f"20261229-f5-3c-oi-decision-{uuid.uuid4().hex[:8]}"
)
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "oi_decision_fail_closed.sqlite3"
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
from apps.market_data.oi_admission import (  # noqa: E402
    DERIVED_INCOMPLETE,
    DERIVED_NOT_APPLICABLE,
    DERIVED_UNAVAILABLE,
    REASON_NOT_APPLICABLE,
    REASON_READ_UNAVAILABLE,
)
from apps.market_data.oi_contract import (  # noqa: E402
    APPROVED_OI_SCHEMA_VERSION,
    DERIVED_ERROR,
    DERIVED_LEGACY_UNTRUSTED,
    DERIVED_MISSING,
    DERIVED_STALE,
    DERIVED_TRUSTED,
    REASON_EMPTY_SERIES,
    REASON_FUTURE_COLLECTION_TIMESTAMP,
    REASON_FUTURE_EVENT_TIMESTAMP,
    REASON_LEGACY_ROW,
    REASON_STALE_OI,
    REASON_STATUS_ERROR,
    REASON_STATUS_MISSING,
    REASON_ZERO_DENOMINATOR,
)

NOW = datetime(2026, 1, 10, 13, 0, 0, tzinfo=dt_timezone.utc)
HIST_NOW = datetime(2026, 1, 9, 8, 0, 0, tzinfo=dt_timezone.utc)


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
        name=f"F5-3C OI Decision Synthetic {_counter}",
        exchange_id=exchange_id,
        is_testnet=True,
        research_only=True,
        is_active=True,
    )
    if symbol is None:
        symbol = f"F53C{_counter}/USDT:USDT"
    if base_asset is None:
        base_asset = f"F53C{_counter}"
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


def _insert_oi_legacy(pair, event, *, oi=Decimal("100"), usd=Decimal("1000")):
    return OpenInterestHistory.objects.create(
        pair=pair,
        timestamp=event,
        open_interest=oi,
        open_interest_usd=usd,
        mark_price=Decimal("100"),
        source="binance_vision",
    )


def _insert_oi_obs(pair, slot, status, reason_code):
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


def _insert_funding_ok(pair, event, rate=Decimal("0.0001")):
    exchange_id = pair.exchange.exchange_id
    return FundingHistory.objects.create(
        pair=pair,
        timestamp=event,
        event_timestamp=event,
        collection_timestamp=event + timedelta(minutes=5),
        rate=rate,
        interval_hours=12,
        source=exchange_id,
        source_exchange=exchange_id,
        status="OK",
        schema_ingestion_version=APPROVED_FUNDING_SCHEMA_VERSION,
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


def _all_counts():
    return {
        "OpenInterestHistory": OpenInterestHistory.objects.count(),
        "DerivativesMetric": DerivativesMetric.objects.count(),
        "FundingHistory": FundingHistory.objects.count(),
        "Candle": Candle.objects.count(),
        "TradingPair": TradingPair.objects.count(),
        "ExchangeAccount": ExchangeAccount.objects.count(),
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


def test_divergence_trusted_oi_window_manual_flags_and_funding_intact():
    pair = _make_pair()
    # Old trusted point outside 36h window must not affect oi_change_24h_pct.
    _insert_oi_ok(
        pair, NOW - timedelta(hours=40),
        oi=Decimal("500"), usd=Decimal("500"),
    )
    _insert_oi_ok(
        pair, NOW - timedelta(hours=24),
        oi=Decimal("1000"), usd=Decimal("1000"),
    )
    _insert_oi_ok(
        pair, NOW - timedelta(hours=2),
        oi=Decimal("1200"), usd=Decimal("1200"),
    )
    # Trusted funding series giving funding_pctile=0.25 and derivatives_score=-0.5.
    funding_events = [
        datetime(2026, 1, 9, 0, 0, tzinfo=dt_timezone.utc),
        datetime(2026, 1, 9, 12, 0, tzinfo=dt_timezone.utc),
        datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc),
        datetime(2026, 1, 10, 12, 0, tzinfo=dt_timezone.utc),
    ]
    for event in funding_events[:3]:
        _insert_funding_ok(pair, event, rate=Decimal("0.0001"))
    _insert_funding_ok(pair, funding_events[3], rate=Decimal("0.00005"))
    counts_before = _all_counts()
    result = _divergence(pair)
    details = result["details"]
    assert details["oi_state"] == DERIVED_TRUSTED
    assert details["oi_reasons"] == []
    assert details["oi_change_24h_pct"] == 20.0
    assert result["derivatives_score"] == -0.65
    assert details["oi_diagnostics"]["trusted"] is True
    assert details["oi_diagnostics"]["manual_research_only"] is True
    assert details["oi_diagnostics"]["continuous_oi_claimed"] is False
    assert details["oi_diagnostics"]["unique_events"] == 3
    assert details["funding_state"] == DERIVED_TRUSTED
    assert details["funding_reasons"] == []
    assert details["funding_diagnostics"]["derived_state"] == DERIVED_TRUSTED
    assert details["funding_diagnostics"]["trusted"] is True
    assert details["funding_pctile"] == 0.25
    assert details["latest_funding_pct"] == 0.005
    assert _all_counts() == counts_before


def test_divergence_legacy_missing_error_stale_future_spot_empty_no_fallback():
    scenarios = [
        ("legacy", DERIVED_LEGACY_UNTRUSTED, REASON_LEGACY_ROW),
        ("missing", DERIVED_MISSING, REASON_STATUS_MISSING),
        ("error", DERIVED_ERROR, REASON_STATUS_ERROR),
        ("stale", DERIVED_STALE, REASON_STALE_OI),
        ("future", DERIVED_INCOMPLETE, REASON_FUTURE_EVENT_TIMESTAMP),
        ("spot", DERIVED_NOT_APPLICABLE, REASON_NOT_APPLICABLE),
        ("empty", DERIVED_INCOMPLETE, REASON_EMPTY_SERIES),
    ]
    for label, expected_state, expected_reason in scenarios:
        if label == "spot":
            pair = _make_pair(symbol="F53CSPOT/USDT", base_asset="F53CSPOT")
        else:
            pair = _make_pair()
        _insert_metric(
            pair, NOW - timedelta(hours=1),
            open_interest=Decimal("999"),
        )
        if label == "legacy":
            legacy = [
                _insert_oi_legacy(
                    pair, NOW - timedelta(hours=24), usd=Decimal("1000"),
                ),
                _insert_oi_legacy(
                    pair, NOW - timedelta(hours=2), usd=Decimal("1200"),
                ),
            ]
            snapshots = [
                (row.pk, row.timestamp, row.open_interest,
                 row.open_interest_usd, row.mark_price, row.source,
                 row.event_timestamp, row.collection_timestamp,
                 row.source_exchange, row.status, row.schema_ingestion_version)
                for row in legacy
            ]
        elif label == "missing":
            observation = _insert_oi_obs(
                pair, NOW - timedelta(hours=2), "MISSING", "NO_DATA",
            )
        elif label == "error":
            observation = _insert_oi_obs(
                pair, NOW - timedelta(hours=2), "ERROR", "READ_TIMEOUT",
            )
        elif label == "stale":
            _insert_oi_ok(
                pair, NOW - timedelta(hours=25),
                oi=Decimal("1000"), usd=Decimal("1000"),
            )
        elif label == "future":
            _insert_oi_ok(
                pair, NOW + timedelta(hours=1),
                oi=Decimal("1000"), usd=Decimal("1000"),
            )
        counts_before = _all_counts()
        result = _divergence(pair)
        details = result["details"]
        assert details["oi_state"] == expected_state, label
        assert expected_reason in details["oi_reasons"], label
        assert details["oi_change_24h_pct"] is None, label
        assert result["derivatives_score"] == 0.0, label
        assert details["oi_diagnostics"]["trusted"] is False, label
        assert details["oi_diagnostics"]["manual_research_only"] is True, label
        assert details["oi_diagnostics"]["continuous_oi_claimed"] is False, label
        assert _all_counts() == counts_before, label
        if label == "legacy":
            after = [
                (row.pk, row.timestamp, row.open_interest,
                 row.open_interest_usd, row.mark_price, row.source,
                 row.event_timestamp, row.collection_timestamp,
                 row.source_exchange, row.status, row.schema_ingestion_version)
                for row in OpenInterestHistory.objects.filter(
                    pk__in=[row.pk for row in legacy],
                ).order_by("id")
            ]
            assert after == snapshots
        if label in ("missing", "error"):
            observation.refresh_from_db()
            assert observation.open_interest is None
            assert observation.open_interest_usd is None
            assert observation.mark_price is None
        if label == "future":
            assert details["oi_diagnostics"]["future_events"] == 1
            assert details["oi_diagnostics"]["future_collections"] == 1
            assert REASON_FUTURE_COLLECTION_TIMESTAMP in details["oi_reasons"]
        if label == "empty":
            assert REASON_ZERO_DENOMINATOR in details["oi_reasons"]


def test_divergence_read_failure_unavailable_readonly():
    pair = _make_pair()
    _insert_oi_ok(
        pair, NOW - timedelta(hours=24),
        oi=Decimal("1000"), usd=Decimal("1000"),
    )
    _insert_oi_ok(
        pair, NOW - timedelta(hours=2),
        oi=Decimal("1200"), usd=Decimal("1200"),
    )
    counts_before = _all_counts()
    with patch(
        "apps.decision.divergence.load_admitted_oi",
        side_effect=RuntimeError("OI admission exception"),
    ):
        failed = _divergence(pair)
    details = failed["details"]
    assert details["oi_state"] == DERIVED_UNAVAILABLE
    assert details["oi_reasons"] == [REASON_READ_UNAVAILABLE]
    assert details["oi_change_24h_pct"] is None
    assert details["oi_diagnostics"]["manual_research_only"] is True
    assert details["oi_diagnostics"]["continuous_oi_claimed"] is False
    assert _all_counts() == counts_before

    with patch.object(
        OpenInterestHistory.objects, "filter",
        side_effect=RuntimeError("synthetic OI DB read failure"),
    ):
        db_failed = _divergence(pair)
    db_details = db_failed["details"]
    assert db_details["oi_state"] == DERIVED_UNAVAILABLE
    assert db_details["oi_reasons"] == [REASON_READ_UNAVAILABLE]
    assert db_details["oi_change_24h_pct"] is None
    assert db_details["oi_diagnostics"]["manual_research_only"] is True
    assert db_details["oi_diagnostics"]["continuous_oi_claimed"] is False
    assert _all_counts() == counts_before


def test_historical_stats_trusted_oi_points_manual_flags_and_oi_filter():
    pair = _make_pair()
    _seed_hourly_candles(pair)
    start = datetime(2026, 1, 1, 4, 0, tzinfo=dt_timezone.utc)
    for idx in range(9):
        event = start + timedelta(days=idx)
        value = Decimal(str(round(1000.0 * (1.2 ** idx), 2)))
        _insert_oi_ok(pair, event, oi=value, usd=value)
    counts_before = _all_counts()
    result = HistoricalStatsService.compute_setup_base_rates(
        pair,
        action="SHORT",
        funding_rate_pct=0.0,
        oi_change_24h_pct=20.0,
        timeframe="1h",
        horizon_hours=24,
        now=HIST_NOW,
    )
    assert result["available"] is True
    assert result["sample_size"] >= 5
    assert result["oi_state"] == DERIVED_TRUSTED
    assert result["oi_reasons"] == []
    assert result["oi_trusted"] is True
    assert result["oi_diagnostics"]["trusted"] is True
    assert result["oi_diagnostics"]["manual_research_only"] is True
    assert result["oi_diagnostics"]["continuous_oi_claimed"] is False
    assert result["oi_diagnostics"]["unique_events"] == 9
    assert result["oi_bucket"].startswith("expanding")
    assert "OI 24ч" in result["summary_line"]
    assert _all_counts() == counts_before


def test_historical_stats_legacy_missing_error_stale_future_spot_empty_no_fallback():
    scenarios = [
        ("legacy", DERIVED_LEGACY_UNTRUSTED, REASON_LEGACY_ROW),
        ("missing", DERIVED_MISSING, REASON_STATUS_MISSING),
        ("error", DERIVED_ERROR, REASON_STATUS_ERROR),
        ("stale", DERIVED_STALE, REASON_STALE_OI),
        ("future", DERIVED_INCOMPLETE, REASON_FUTURE_EVENT_TIMESTAMP),
        ("spot", DERIVED_NOT_APPLICABLE, REASON_NOT_APPLICABLE),
        ("empty", DERIVED_INCOMPLETE, REASON_EMPTY_SERIES),
    ]
    for label, expected_state, expected_reason in scenarios:
        if label == "spot":
            pair = _make_pair(symbol="F53CHSPOT/USDT", base_asset="F53CHSPOT")
        else:
            pair = _make_pair()
        _seed_hourly_candles(pair)
        _insert_metric(
            pair, HIST_NOW - timedelta(hours=1),
            open_interest=Decimal("999"),
        )
        if label == "legacy":
            start = datetime(2026, 1, 1, 4, 0, tzinfo=dt_timezone.utc)
            legacy = [
                _insert_oi_legacy(pair, start, usd=Decimal("1000")),
                _insert_oi_legacy(
                    pair, start + timedelta(days=1), usd=Decimal("1200"),
                ),
            ]
            snapshots = [
                (row.pk, row.open_interest, row.open_interest_usd,
                 row.mark_price, row.source, row.event_timestamp,
                 row.collection_timestamp, row.source_exchange,
                 row.status, row.schema_ingestion_version)
                for row in legacy
            ]
        elif label == "missing":
            observation = _insert_oi_obs(
                pair, HIST_NOW - timedelta(hours=2), "MISSING", "NO_DATA",
            )
        elif label == "error":
            observation = _insert_oi_obs(
                pair, HIST_NOW - timedelta(hours=2), "ERROR", "READ_TIMEOUT",
            )
        elif label == "stale":
            _insert_oi_ok(
                pair, HIST_NOW - timedelta(hours=25),
                oi=Decimal("1000"), usd=Decimal("1000"),
            )
        elif label == "future":
            _insert_oi_ok(
                pair, HIST_NOW + timedelta(hours=1),
                oi=Decimal("1000"), usd=Decimal("1000"),
            )
        counts_before = _all_counts()
        result = HistoricalStatsService.compute_setup_base_rates(
            pair,
            action="SHORT",
            funding_rate_pct=0.0,
            oi_change_24h_pct=20.0,
            timeframe="1h",
            horizon_hours=24,
            now=HIST_NOW,
        )
        assert result["available"] is True, label
        assert result["oi_state"] == expected_state, label
        assert expected_reason in result["oi_reasons"], label
        assert result["oi_trusted"] is False, label
        assert result["oi_bucket"] == "any", label
        assert "OI 24ч" not in result["summary_line"], label
        assert result["oi_diagnostics"]["manual_research_only"] is True, label
        assert result["oi_diagnostics"]["continuous_oi_claimed"] is False, label
        assert _all_counts() == counts_before, label
        if label == "legacy":
            after = [
                (row.pk, row.open_interest, row.open_interest_usd,
                 row.mark_price, row.source, row.event_timestamp,
                 row.collection_timestamp, row.source_exchange,
                 row.status, row.schema_ingestion_version)
                for row in OpenInterestHistory.objects.filter(
                    pk__in=[row.pk for row in legacy],
                ).order_by("id")
            ]
            assert after == snapshots
        if label in ("missing", "error"):
            observation.refresh_from_db()
            assert observation.open_interest is None
            assert observation.open_interest_usd is None
            assert observation.mark_price is None
        if label == "empty":
            assert REASON_ZERO_DENOMINATOR in result["oi_reasons"]


def test_historical_stats_read_failure_unavailable():
    pair = _make_pair()
    _seed_hourly_candles(pair)
    _insert_oi_ok(
        pair, HIST_NOW - timedelta(hours=2),
        oi=Decimal("1000"), usd=Decimal("1000"),
    )
    counts_before = _all_counts()
    with patch(
        "apps.decision.historical_stats.load_admitted_oi",
        side_effect=RuntimeError("OI historical admission exception"),
    ):
        failed = HistoricalStatsService.compute_setup_base_rates(
            pair,
            action="SHORT",
            funding_rate_pct=0.0,
            oi_change_24h_pct=20.0,
            timeframe="1h",
            horizon_hours=24,
            now=HIST_NOW,
        )
    assert failed["available"] is True
    assert failed["oi_state"] == DERIVED_UNAVAILABLE
    assert failed["oi_reasons"] == [REASON_READ_UNAVAILABLE]
    assert failed["oi_trusted"] is False
    assert failed["oi_bucket"] == "any"
    assert "OI 24ч" not in failed["summary_line"]
    assert failed["oi_diagnostics"]["manual_research_only"] is True
    assert failed["oi_diagnostics"]["continuous_oi_claimed"] is False
    assert _all_counts() == counts_before

    with patch.object(
        OpenInterestHistory.objects, "filter",
        side_effect=RuntimeError("synthetic OI DB failure"),
    ):
        db_failed = HistoricalStatsService.compute_setup_base_rates(
            pair,
            action="SHORT",
            funding_rate_pct=0.0,
            oi_change_24h_pct=20.0,
            timeframe="1h",
            horizon_hours=24,
            now=HIST_NOW,
        )
    assert db_failed["oi_state"] == DERIVED_UNAVAILABLE
    assert db_failed["oi_reasons"] == [REASON_READ_UNAVAILABLE]
    assert db_failed["oi_trusted"] is False
    assert db_failed["oi_bucket"] == "any"
    assert db_failed["oi_diagnostics"]["manual_research_only"] is True
    assert db_failed["oi_diagnostics"]["continuous_oi_claimed"] is False
    assert _all_counts() == counts_before
