"""Disposable tests for Stage 2 MI-4 Opportunity Ranking v1 integration."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
import os
from pathlib import Path
import sys
import uuid

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

PROOF_ROOT = Path("C:/Users/user/AppData/Local/Temp/nautilus-p3-05a-proof")
RUN_ID = os.environ.get("MI_4_TEST_RUN_ID") or f"20261229-mi-4-tests-{uuid.uuid4().hex[:8]}"
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "opportunity_ranking_v1_tests.sqlite3"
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

configured_db = Path(settings.DATABASES["default"]["NAME"]).resolve()
assert configured_db == DB_PATH.resolve(), (configured_db, DB_PATH)
assert PROOF_ROOT.resolve() in configured_db.parents

from apps.core.opportunity_ranking import (  # noqa: E402
    RANKING_V1_CONTRACT,
    SIGNAL_STATE_FILTERED_OUT,
    SIGNAL_STATE_INCOMPLETE_DATA,
    SIGNAL_STATE_NO_SIGNAL,
    SIGNAL_STATE_PRESENT,
    SIGNAL_STATE_STALE,
    SIGNAL_STATE_UNAVAILABLE,
    build_ranking,
    classify_signal_data_state,
)
from apps.exchanges.models import ExchangeAccount, TradingPair  # noqa: E402
from apps.market_data import candle_writer  # noqa: E402
from apps.market_data.models import CarrySnapshot  # noqa: E402

EVAL = datetime(2026, 12, 29, 10, 0, 0, tzinfo=dt_timezone.utc)
_counter = 0


@pytest.fixture(scope="session", autouse=True)
def _migrate_disposable_db():
    call_command("migrate", verbosity=0, interactive=False)
    yield


def _make_pair(symbol: str = "RANKV1/USDT:USDT") -> TradingPair:
    global _counter
    _counter += 1
    user = User.objects.create_user(f"mi4_u_{_counter}", password="x")
    acc = ExchangeAccount.objects.create(user=user, name=f"Acc {_counter}", exchange_id="bybit")
    return TradingPair.objects.create(
        exchange=acc, symbol=symbol, base_asset=symbol.split("/")[0],
        quote_asset="USDT", is_active=True,
    )


def test_classify_five_signal_data_states():
    assert classify_signal_data_state(has_signal=False, data_state="FRESH") == SIGNAL_STATE_NO_SIGNAL
    assert classify_signal_data_state(has_signal=True, data_state="PARTIAL") == SIGNAL_STATE_INCOMPLETE_DATA
    assert classify_signal_data_state(has_signal=True, data_state="UNAVAILABLE") == SIGNAL_STATE_UNAVAILABLE
    assert classify_signal_data_state(has_signal=True, data_state="STALE") == SIGNAL_STATE_STALE
    assert classify_signal_data_state(has_signal=True, data_state="FRESH", filtered_out=True) == SIGNAL_STATE_FILTERED_OUT
    assert classify_signal_data_state(has_signal=True, data_state="FRESH") == SIGNAL_STATE_PRESENT


def test_build_ranking_v1_wires_regime_asset_risk_and_system_health():
    pair = _make_pair("MI4BTC/USDT:USDT")
    start = EVAL - timedelta(hours=42)
    for i in range(40):
        ts = start + timedelta(hours=i + 1)
        px = Decimal("100") + Decimal(i) * Decimal("0.8")
        out = candle_writer.write_candle(
            pair=pair, timeframe="1h", event_timestamp=ts, collection_timestamp=EVAL,
            open=px, high=px + Decimal("0.3"), low=px - Decimal("0.2"),
            close=px + Decimal("0.2"), volume=Decimal("500"),
            source_exchange="bybit", schema_ingestion_version="candle-contract-v1",
            evaluation_time=EVAL,
        )
        assert out.accepted

    CarrySnapshot.objects.create(
        pair=pair, timestamp=EVAL - timedelta(minutes=10),
        funding_rate=Decimal("0.0002"), interval_hours=8,
        gross_apr_pct=Decimal("20.0"), net_apr_pct=Decimal("18.0"),
        is_actionable=True,
    )

    data = build_ranking(now=EVAL)
    assert data["v1_contract"] == RANKING_V1_CONTRACT
    assert isinstance(data["system_health"], dict)
    assert isinstance(data["ranking_is_current"], bool)
    assert len(data["rows"]) == 1
    row = data["rows"][0]
    assert row["execution_readiness"] == "NOT_EVALUATED_BY_RANKING"
    assert row["opportunity_score"] == row["rank_score"]
    assert row["signal_data_state"] == SIGNAL_STATE_PRESENT
    assert row["regime_assessment"] is not None
    assert row["factors"]["market_regime"]["r"] is not None
    assert row["asset_risk_v1"] is not None
    assert row["asset_risk_v1"]["safe_claimed"] is False
    assert row["asset_risk_v1"]["unknown_is_not_safe"] is True
