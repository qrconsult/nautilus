"""Disposable tests for DC-2 (advisor.py & exchanges/health.py) Stage 1 admission."""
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
RUN_ID = os.environ.get("DC_2_TEST_RUN_ID") or f"20261229-dc-2-tests-{uuid.uuid4().hex[:8]}"
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "dc2_advisor_health_tests.sqlite3"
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

from apps.decision import advisor  # noqa: E402
from apps.exchanges import health  # noqa: E402
from apps.exchanges.models import ExchangeAccount, TradingPair  # noqa: E402
from apps.market_data import derivatives_writer  # noqa: E402
from apps.market_data.models import DerivativesMetric  # noqa: E402

_counter = 0


@pytest.fixture(scope="session", autouse=True)
def _migrate_disposable_db():
    call_command("migrate", verbosity=0, interactive=False)
    yield


def _setup(symbol: str = "DC2/USDT:USDT"):
    global _counter
    _counter += 1
    user = User.objects.create_user(f"dc2_u_{_counter}", password="x")
    acc = ExchangeAccount.objects.create(
        user=user, name=f"Bybit {_counter}", exchange_id="bybit", is_testnet=True,
    )
    pair = TradingPair.objects.create(
        exchange=acc, symbol=symbol, base_asset="DC2",
        quote_asset="USDT", is_active=True,
    )
    return user, acc, pair


def test_exchange_health_rejects_legacy_and_accepts_admitted():
    _u, acc, pair = _setup()
    now_utc = datetime.now(dt_timezone.utc)

    # Legacy metric only -> ERROR (not treated as fresh)
    DerivativesMetric.objects.create(
        pair=pair, timestamp=now_utc - timedelta(minutes=1),
        funding_rate=Decimal("0.0001"), open_interest=Decimal("10"),
        mark_price=Decimal("100"),
    )
    res_legacy = health.ExchangeHealth.summary(acc)
    data_chk = next(c for c in res_legacy["checks"] if c["label"] == "Данные")
    assert data_chk["status"] == "ERROR"

    # Clean account with admitted metric -> OK
    _u2, acc2, pair2 = _setup("DC2CLEAN/USDT:USDT")
    out = derivatives_writer.write_derivatives_snapshot(
        pair=pair2,
        event_timestamp=now_utc - timedelta(minutes=1),
        collection_timestamp=now_utc,
        evaluation_time=now_utc,
        funding_status="OK",
        oi_status="OK",
        mark_status="OK",
        spot_status="NOT_APPLICABLE",
        funding_rate=Decimal("0.0001"),
        open_interest=Decimal("100"),
        open_interest_usd=Decimal("10000"),
        mark_price=Decimal("100"),
        source_exchange="bybit",
        schema_ingestion_version="deriv-snapshot-contract-v1",
    )
    assert out.accepted
    res_ok = health.ExchangeHealth.summary(acc2)
    data_chk_ok = next(c for c in res_ok["checks"] if c["label"] == "Данные")
    assert data_chk_ok["status"] == "OK"


def test_ast_no_raw_derivatives_metric_in_advisor_and_health():
    for mod in (advisor, health):
        src = Path(mod.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "objects":
                if isinstance(node.value, ast.Name):
                    assert node.value.id != "DerivativesMetric"
