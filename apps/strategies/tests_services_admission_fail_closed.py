"""Disposable fail-closed tests for DC-4 (apps/strategies/services.py)."""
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
RUN_ID = os.environ.get("DC_4_TEST_RUN_ID") or f"20261229-dc-4-tests-{uuid.uuid4().hex[:8]}"
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "dc4_services_tests.sqlite3"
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
from apps.market_data.models import DerivativesMetric, OpenInterestHistory  # noqa: E402
from apps.strategies import services  # noqa: E402

_counter = 0


@pytest.fixture(scope="session", autouse=True)
def _migrate_disposable_db():
    call_command("migrate", verbosity=0, interactive=False)
    yield


def _setup_pair():
    global _counter
    _counter += 1
    user = User.objects.create_user(f"dc4_u_{_counter}", password="x")
    acc = ExchangeAccount.objects.create(
        user=user, name=f"Bybit {_counter}", exchange_id="bybit", is_testnet=True,
    )
    return TradingPair.objects.create(
        exchange=acc, symbol="DC4/USDT:USDT", base_asset="DC4",
        quote_asset="USDT", is_active=True,
    )


def test_oi_change_and_funding_squeeze_reject_legacy():
    pair = _setup_pair()
    now_utc = datetime.now(dt_timezone.utc)
    OpenInterestHistory.objects.create(
        pair=pair, timestamp=now_utc - timedelta(hours=24),
        open_interest=Decimal("100"), open_interest_usd=Decimal("10000"),
    )
    DerivativesMetric.objects.create(
        pair=pair, timestamp=now_utc - timedelta(minutes=1),
        funding_rate=Decimal("0.001"), open_interest=Decimal("200"),
        open_interest_usd=Decimal("20000"), mark_price=Decimal("100"),
    )
    assert services.FundingOISqueezeStrategy._compute_oi_change_24h_pct(
        pair, now_utc, Decimal("20000"),
    ) is None


def test_ast_no_raw_stage1_queries_in_strategy_services():
    src = Path(services.__file__).read_text(encoding="utf-8")
    assert "fetch_latest_metric" not in src
    assert "fetch_closed_candles_tuples" not in src
    assert "closed_candle_cutoff" not in src
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "objects":
            if isinstance(node.value, ast.Name):
                assert node.value.id not in {
                    "Candle", "DerivativesMetric", "FundingHistory", "OpenInterestHistory",
                }
