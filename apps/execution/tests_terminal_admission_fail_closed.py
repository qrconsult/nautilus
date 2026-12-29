"""Disposable tests for DC-1 terminal_api.py Stage 1 admission migration."""
from __future__ import annotations

import ast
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
RUN_ID = os.environ.get("DC_1_TEST_RUN_ID") or f"20261229-dc-1-tests-{uuid.uuid4().hex[:8]}"
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "dc1_terminal_tests.sqlite3"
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
from django.test import Client  # noqa: E402

configured_db = Path(settings.DATABASES["default"]["NAME"]).resolve()
assert configured_db == DB_PATH.resolve(), (configured_db, DB_PATH)
assert PROOF_ROOT.resolve() in configured_db.parents

from apps.accounts.models import SystemGlobalSettings  # noqa: E402
from apps.execution import terminal_api  # noqa: E402
from apps.execution.models import Position  # noqa: E402
from apps.exchanges.models import ExchangeAccount, TradingPair  # noqa: E402
from apps.market_data import derivatives_writer  # noqa: E402
from apps.market_data.models import DerivativesMetric  # noqa: E402

_counter = 0


@pytest.fixture(scope="session", autouse=True)
def _migrate_disposable_db():
    call_command("migrate", verbosity=0, interactive=False)
    yield


def _setup_pair():
    global _counter
    _counter += 1
    user = User.objects.create_user(f"dc1_u_{_counter}", password="x", is_staff=True)
    acc = ExchangeAccount.objects.create(
        user=user, name=f"Bybit {_counter}", exchange_id="bybit",
    )
    pair = TradingPair.objects.create(
        exchange=acc, symbol="DC1/USDT:USDT", base_asset="DC1",
        quote_asset="USDT", is_active=True,
    )
    return user, acc, pair


def test_admitted_metrics_rejects_legacy_and_accepts_contract():
    _user, acc, legacy_pair = _setup_pair()
    clean_pair = TradingPair.objects.create(
        exchange=acc, symbol="DC1CLEAN/USDT:USDT", base_asset="DC1CLEAN",
        quote_asset="USDT", is_active=True,
    )
    now_utc = datetime.now(dt_timezone.utc)

    # Legacy row must NOT be admitted
    DerivativesMetric.objects.create(
        pair=legacy_pair, timestamp=now_utc - timedelta(minutes=1),
        funding_rate=Decimal("0.0005"), open_interest=Decimal("100"),
        mark_price=Decimal("123.45"),
    )
    metrics, states = terminal_api._admitted_metrics_by_pair([legacy_pair], now_utc)
    assert legacy_pair.id not in metrics
    assert states[legacy_pair.id] == "LEGACY_UNTRUSTED"

    # Admitted contract row IS admitted on clean pair
    out = derivatives_writer.write_derivatives_snapshot(
        pair=clean_pair,
        event_timestamp=now_utc - timedelta(seconds=20),
        collection_timestamp=now_utc,
        evaluation_time=now_utc,
        funding_status="OK",
        oi_status="OK",
        mark_status="OK",
        spot_status="NOT_APPLICABLE",
        funding_rate=Decimal("0.0002"),
        open_interest=Decimal("500"),
        open_interest_usd=Decimal("50000"),
        mark_price=Decimal("105.00"),
        source_exchange="bybit",
        schema_ingestion_version="deriv-snapshot-contract-v1",
    )
    assert out.accepted
    metrics, states = terminal_api._admitted_metrics_by_pair([legacy_pair, clean_pair], now_utc)
    assert legacy_pair.id not in metrics
    assert clean_pair.id in metrics
    assert states[clean_pair.id] == "TRUSTED"
    assert metrics[clean_pair.id].mark_price == Decimal("105.00")


def test_bootstrap_exposes_system_health_and_deriv_data_state():
    user, acc, pair = _setup_pair()
    SystemGlobalSettings.get_settings()
    client = Client(HTTP_HOST="127.0.0.1")
    client.force_login(user)
    resp = client.get(f"/api/terminal/bootstrap/?account_id={acc.id}&symbol={pair.symbol}")
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data["system_health"], dict)
    assert "state" in data["system_health"]
    assert isinstance(data["ranking_is_current"], bool)
    row = next(r for r in data["watchlist"] if r["symbol"] == pair.symbol)
    assert "deriv_data_state" in row


def test_ast_no_raw_stage1_queries_in_terminal_api():
    src = Path(terminal_api.__file__).read_text(encoding="utf-8")
    assert "fetch_latest_metrics_for_pairs" not in src
    assert "fetch_latest_metric" not in src
    assert "fetch_closed_candles_tuples" not in src
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "objects":
            if isinstance(node.value, ast.Name):
                assert node.value.id not in {
                    "Candle", "DerivativesMetric", "FundingHistory", "OpenInterestHistory",
                }
