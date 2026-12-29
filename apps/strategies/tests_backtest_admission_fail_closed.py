"""Disposable fail-closed tests for DC-5 (apps/strategies/backtest.py)."""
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
RUN_ID = os.environ.get("DC_5_TEST_RUN_ID") or f"20261229-dc-5-tests-{uuid.uuid4().hex[:8]}"
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "dc5_backtest_tests.sqlite3"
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

from apps.exchanges.models import ExchangeAccount, TradingPair  # noqa: E402
from apps.market_data.models import Candle, DerivativesMetric, FundingHistory, OpenInterestHistory  # noqa: E402
from apps.strategies import backtest  # noqa: E402

_counter = 0


@pytest.fixture(scope="session", autouse=True)
def _migrate_disposable_db():
    call_command("migrate", verbosity=0, interactive=False)
    yield


def _setup_pair():
    global _counter
    _counter += 1
    user = User.objects.create_user(f"dc5_u_{_counter}", password="x")
    acc = ExchangeAccount.objects.create(
        user=user, name=f"Bybit {_counter}", exchange_id="bybit", is_testnet=True,
    )
    return TradingPair.objects.create(
        exchange=acc, symbol="DC5/USDT:USDT", base_asset="DC5",
        quote_asset="USDT", is_active=True,
    )


def test_backtest_load_data_and_oi_reject_legacy_rows_fail_closed():
    pair = _setup_pair()
    now_utc = datetime.now(dt_timezone.utc).replace(minute=0, second=0, microsecond=0)
    Candle.objects.create(
        pair=pair, timeframe="1h", timestamp=now_utc - timedelta(hours=2),
        open=Decimal("100"), high=Decimal("101"), low=Decimal("99"),
        close=Decimal("100"), volume=Decimal("100"),
    )
    FundingHistory.objects.create(
        pair=pair, timestamp=now_utc - timedelta(hours=8),
        rate=Decimal("0.0002"), interval_hours=8, source="legacy",
    )
    OpenInterestHistory.objects.create(
        pair=pair, timestamp=now_utc - timedelta(hours=1),
        open_interest=Decimal("100"), open_interest_usd=Decimal("10000"),
    )
    DerivativesMetric.objects.create(
        pair=pair, timestamp=now_utc, funding_rate=Decimal("0.0002"),
        open_interest=Decimal("100"), open_interest_usd=Decimal("10000"),
        mark_price=Decimal("100"),
    )

    bars, funding = backtest.BacktestEngine.load_data(
        pair, timeframe="1h", require_admitted_candles=True,
    )
    assert bars == []
    assert funding == []
    assert backtest.BacktestEngine.load_oi(pair) == []


def test_ast_no_raw_funding_oi_deriv_in_backtest():
    src = Path(backtest.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "objects":
            if isinstance(node.value, ast.Name):
                assert node.value.id not in {
                    "DerivativesMetric", "FundingHistory", "OpenInterestHistory",
                }
