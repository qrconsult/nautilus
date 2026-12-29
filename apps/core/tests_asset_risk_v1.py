"""Disposable tests for Stage 2 MI-3 Asset Risk v1 contract.

Uses synthetic disposable SQLite only under C:/Users/user/AppData/Local/Temp/
nautilus-p3-05a-proof/<run-id>/ with dotenv.load_dotenv patched to no-op.
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
import json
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
RUN_ID = os.environ.get("MI_3_TEST_RUN_ID") or f"20261229-mi-3-tests-{uuid.uuid4().hex[:8]}"
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "asset_risk_v1_tests.sqlite3"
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
from django.db import connection  # noqa: E402

configured_db = Path(settings.DATABASES["default"]["NAME"]).resolve()
assert configured_db == DB_PATH.resolve(), (configured_db, DB_PATH)
assert PROOF_ROOT.resolve() in configured_db.parents

from apps.core import asset_risk_v1  # noqa: E402
from apps.core.asset_risk_v1 import (  # noqa: E402
    EXTERNAL_CONFIRMATION_CHANNELS,
    REASON_CONFIRMED_RISK_SOURCE,
    REASON_EXTERNAL_CHANNELS_UNAVAILABLE,
    REASON_HEURISTIC_FLAGS_DETECTED,
    REASON_INVALID_EVALUATION_TIME,
    REASON_INVALID_PAIR,
    REASON_STALE_MARKET_DATA,
    RISK_CONFIRMED,
    RISK_LOW_OBSERVED,
    RISK_SUSPICIOUS,
    RISK_UNKNOWN,
    SCHEMA_VERSION,
    SOURCE_NOT_APPLICABLE,
    SOURCE_OK,
    SOURCE_STALE,
    SOURCE_UNAVAILABLE,
    AssetRiskAssessment,
    AssetRiskFlag,
    assess_asset_risk,
    load_asset_risk_assessment,
)
from apps.exchanges.models import ExchangeAccount, TradingPair  # noqa: E402
from apps.market_data import candle_writer, derivatives_writer  # noqa: E402
from apps.market_data.models import Candle, DerivativesMetric, MoveEvent  # noqa: E402

EVAL = datetime(2026, 12, 29, 10, 0, 0, tzinfo=dt_timezone.utc)
_counter = 0


@pytest.fixture(scope="session", autouse=True)
def _migrate_disposable_db():
    call_command("migrate", verbosity=0, interactive=False)
    yield


def _make_pair(symbol: str = "TEST/USDT:USDT", exchange_id: str = "bybit") -> TradingPair:
    global _counter
    _counter += 1
    user = User.objects.create_user(f"mi3_u_{_counter}", password="x")
    acc = ExchangeAccount.objects.create(
        user=user, name=f"Acc {_counter}", exchange_id=exchange_id,
    )
    return TradingPair.objects.create(
        exchange=acc,
        symbol=symbol,
        base_asset=symbol.split("/")[0],
        quote_asset="USDT",
        is_active=True,
    )


def _bars(n: int = 40, spike_last: bool = False) -> list[tuple]:
    start = EVAL - timedelta(hours=n)
    out = []
    for i in range(n):
        ts = start + timedelta(hours=i + 1)
        vol = Decimal("1000") if (spike_last and i == n - 1) else Decimal("100")
        out.append((ts, Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), vol))
    return out


def test_unknown_is_not_safe_and_flags_are_non_overridable():
    res = assess_asset_risk(
        symbol="CALM/USDT:USDT",
        pair_id=1,
        evaluation_time=EVAL,
        candle_bars=_bars(40, spike_last=False),
        candle_state=SOURCE_OK,
    )
    assert res.risk_level == RISK_UNKNOWN
    assert res.safe_claimed is False
    assert res.unknown_is_not_safe is True
    assert res.schema_version == SCHEMA_VERSION
    assert REASON_EXTERNAL_CHANNELS_UNAVAILABLE in res.reasons
    assert res.confidence_multiplier < 1.0
    assert json.dumps(res.to_dict())

    with pytest.raises(TypeError):
        AssetRiskAssessment(
            symbol="X",
            pair_id=1,
            evaluation_time=EVAL,
            risk_level=RISK_UNKNOWN,
            safe_claimed=False,
            trade_plan_allowed=True,
            ranking_penalty=0.0,
            confidence_multiplier=0.5,
            flags=(),
            source_states={},
            external_channels={},
            metrics={},
            reasons=(),
            unknown_is_not_safe=False,
        )

    with pytest.raises(ValueError):
        AssetRiskAssessment(
            symbol="X",
            pair_id=1,
            evaluation_time=EVAL,
            risk_level=RISK_UNKNOWN,
            safe_claimed=True,
            trade_plan_allowed=True,
            ranking_penalty=0.0,
            confidence_multiplier=0.5,
            flags=(),
            source_states={},
            external_channels={},
            metrics={},
            reasons=(),
        )


def test_low_observed_risk_only_when_all_external_channels_ok():
    all_ok = {ch: SOURCE_OK for ch in EXTERNAL_CONFIRMATION_CHANNELS}
    res = assess_asset_risk(
        symbol="BTC/USDT:USDT",
        pair_id=1,
        evaluation_time=EVAL,
        candle_bars=_bars(40, spike_last=False),
        candle_state=SOURCE_OK,
        external_channels=all_ok,
    )
    assert res.risk_level == RISK_LOW_OBSERVED
    assert res.safe_claimed is True
    assert res.trade_plan_allowed is True
    assert res.ranking_penalty == 0.0
    assert res.confidence_multiplier == 1.0


def test_suspicious_and_confirmed_risk_behaviors():
    class FakeDeriv:
        funding_trusted = True
        funding_rate = Decimal("0.01")  # 1.00% >= 0.50%

    events = [{
        "alerted_at": EVAL - timedelta(minutes=30),
        "evidence": {"depth_usd": 1000, "spread": 50.0, "quote": {"turnover": 50000}},
        "observation": {"peak": 8.0, "drawdown": -6.0},
    }]
    res = assess_asset_risk(
        symbol="PUMP/USDT:USDT",
        pair_id=2,
        evaluation_time=EVAL,
        candle_bars=_bars(40, spike_last=True),
        candle_state=SOURCE_OK,
        deriv_point=FakeDeriv(),
        deriv_state=SOURCE_OK,
        move_events=events,
        move_state=SOURCE_OK,
    )
    assert res.risk_level == RISK_SUSPICIOUS
    assert res.safe_claimed is False
    assert REASON_HEURISTIC_FLAGS_DETECTED in res.reasons
    codes = {f.code for f in res.flags}
    assert codes == {
        "thin_depth", "low_turnover", "wide_spread",
        "deep_drawdown", "pump_reversal", "volume_spike",
        "extreme_funding_skew",
    }
    assert res.ranking_penalty > 0.0
    assert res.confidence_multiplier < 1.0

    confirmed = assess_asset_risk(
        symbol="SCAM/USDT:USDT",
        pair_id=3,
        evaluation_time=EVAL,
        confirmed_risk_flags=(
            AssetRiskFlag(
                code="honeypot", severity="CONFIRMED",
                source="contract_sim", value="sell_blocked", threshold="transferable",
            ),
        ),
    )
    assert confirmed.risk_level == RISK_CONFIRMED
    assert confirmed.trade_plan_allowed is False
    assert confirmed.ranking_penalty == 1.0
    assert confirmed.confidence_multiplier == 0.0
    assert REASON_CONFIRMED_RISK_SOURCE in confirmed.reasons


def test_stale_events_and_invalid_evaluation_time():
    naive = datetime(2026, 12, 29, 10, 0, 0)
    bad = assess_asset_risk(symbol="X/USDT:USDT", evaluation_time=naive)
    assert bad.risk_level == RISK_UNKNOWN
    assert REASON_INVALID_EVALUATION_TIME in bad.reasons

    stale_ev = [{
        "alerted_at": EVAL - timedelta(hours=30),
        "evidence": {"depth_usd": 100000},
        "observation": {},
    }]
    res = assess_asset_risk(
        symbol="STALE/USDT:USDT",
        evaluation_time=EVAL,
        move_events=stale_ev,
        move_state=SOURCE_OK,
    )
    assert res.source_states["move_events"] == SOURCE_STALE
    assert REASON_STALE_MARKET_DATA in res.reasons


def test_load_asset_risk_assessment_admitted_and_spot_and_legacy_and_unavailable():
    perp = _make_pair("MI3PERP/USDT:USDT")
    spot = _make_pair("MI3SPOT/USDT")
    legacy_pair = _make_pair("MI3LEG/USDT:USDT")

    # Populate admitted candles + derivatives for perp (strictly closed: E + 1h < EVAL)
    start = EVAL - timedelta(hours=42)
    for i in range(40):
        ts = start + timedelta(hours=i + 1)
        vol = Decimal("1000") if i == 39 else Decimal("100")
        out = candle_writer.write_candle(
            pair=perp, timeframe="1h", event_timestamp=ts, collection_timestamp=EVAL,
            open=Decimal("100"), high=Decimal("101"), low=Decimal("99"),
            close=Decimal("100"), volume=vol,
            source_exchange="bybit", schema_ingestion_version="candle-contract-v1",
            evaluation_time=EVAL,
        )
        assert out.accepted
    d_out = derivatives_writer.write_derivatives_snapshot(
        pair=perp,
        event_timestamp=EVAL - timedelta(minutes=2),
        collection_timestamp=EVAL,
        evaluation_time=EVAL,
        funding_status="OK",
        oi_status="OK",
        mark_status="OK",
        spot_status="NOT_APPLICABLE",
        funding_rate=Decimal("0.0001"),
        open_interest=Decimal("1000"),
        open_interest_usd=Decimal("100000"),
        mark_price=Decimal("100"),
        source_exchange="bybit",
        schema_ingestion_version="deriv-snapshot-contract-v1",
    )
    assert d_out.accepted

    # Legacy candle for legacy_pair must remain untrusted
    Candle.objects.create(
        pair=legacy_pair, timeframe="1h", timestamp=EVAL - timedelta(hours=1),
        open=Decimal("100"), high=Decimal("101"), low=Decimal("99"),
        close=Decimal("100"), volume=Decimal("100"),
    )

    counts_before = (Candle.objects.count(), DerivativesMetric.objects.count(), MoveEvent.objects.count())
    with connection.execute_wrapper(lambda execute, sql, params, many, ctx: (
        (_ for _ in ()).throw(AssertionError(f"Write SQL forbidden: {sql}"))
        if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        else execute(sql, params, many, ctx)
    )):
        perp_res = load_asset_risk_assessment(perp, evaluation_time=EVAL)
        spot_res = load_asset_risk_assessment(spot, evaluation_time=EVAL)
        leg_res = load_asset_risk_assessment(legacy_pair, evaluation_time=EVAL)
        bad_pair_res = load_asset_risk_assessment(None, evaluation_time=EVAL)
    counts_after = (Candle.objects.count(), DerivativesMetric.objects.count(), MoveEvent.objects.count())
    assert counts_before == counts_after

    assert perp_res.risk_level == RISK_SUSPICIOUS
    assert perp_res.source_states["candles"] == SOURCE_OK
    assert perp_res.source_states["derivatives"] == SOURCE_OK
    assert spot_res.source_states["derivatives"] == SOURCE_NOT_APPLICABLE
    assert spot_res.risk_level == RISK_UNKNOWN
    assert leg_res.risk_level == RISK_UNKNOWN
    assert leg_res.source_states["candles"] != SOURCE_OK
    assert REASON_INVALID_PAIR in bad_pair_res.reasons

    with patch("apps.core.asset_risk_v1.load_admitted_candles", side_effect=RuntimeError("db down")):
        err_res = load_asset_risk_assessment(perp, evaluation_time=EVAL)
    assert err_res.source_states["candles"] == SOURCE_UNAVAILABLE


def test_ast_purity():
    src_path = Path(asset_risk_v1.__file__)
    src = src_path.read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden_modules = {"ccxt", "requests", "urllib", "httpx", "aiohttp"}
    forbidden_attrs = {"now", "create", "save", "update", "delete", "bulk_create", "bulk_update", "get_or_create"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden_modules
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".")[0]
            assert mod not in forbidden_modules
        elif isinstance(node, ast.Attribute):
            assert node.attr not in forbidden_attrs, f"Forbidden attr {node.attr}"
            if node.attr == "objects" and isinstance(node.value, ast.Name):
                assert node.value.id not in {"Candle", "DerivativesMetric", "FundingHistory", "OpenInterestHistory"}
