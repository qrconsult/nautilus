"""Disposable tests for Stage 2 MI-1 SystemHealthContract.

Uses disposable SQLite only (full migrations under the approved proof root);
dotenv.load_dotenv is patched to no-op before Django setup. No production/
restored/forensic DB, .env, network, scheduler, collector, PAPER/LIVE or Git
access.
"""
from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
import json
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
RUN_ID = (
    os.environ.get("MI_1_SYSTEM_HEALTH_TEST_RUN_ID")
    or f"20261229-mi-1-system-health-{uuid.uuid4().hex[:8]}"
)
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "system_health_tests.sqlite3"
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
from django.test import Client, override_settings  # noqa: E402
from django.test.utils import CaptureQueriesContext, setup_test_environment  # noqa: E402

setup_test_environment()

configured_db = Path(settings.DATABASES["default"]["NAME"]).resolve()
assert configured_db == DB_PATH.resolve(), (configured_db, DB_PATH)
assert PROOF_ROOT.resolve() in configured_db.parents
assert "db.sqlite3" not in configured_db.name.lower()

from apps.accounts.models import SystemGlobalSettings  # noqa: E402
from apps.core import system_health as sh  # noqa: E402
from apps.core.system_health import (  # noqa: E402
    CORE_DATA_COMPONENTS,
    DEFAULT_COLLECT_PAIR_CAP,
    DEFAULT_MAX_CANDLE_AGE_HOURS,
    DEGRADED_COMPONENT_STATUSES,
    REASON_ALL_DATA_UNAVAILABLE,
    REASON_COMPONENT_DEGRADED,
    REASON_DATABASE_UNAVAILABLE,
    REASON_INVALID_COMPONENT_STATUS,
    REASON_INVALID_EVALUATION_TIME,
    REASON_MANUAL_HALT,
    REASON_NO_OK_DATA_COMPONENTS,
    REASON_RESEARCH_GATE_UNAVAILABLE,
    REASON_SETTINGS_UNAVAILABLE,
    SCHEMA_VERSION,
    STATE_DEGRADED,
    STATE_HALTED,
    STATE_HEALTHY,
    STATE_READ_ONLY,
    VALID_SYSTEM_STATES,
    ComponentHealth,
    SystemHealthResult,
    build_market_intelligence_health,
    collect_system_health,
    evaluate_system_health,
    is_utc_aware,
)
from apps.exchanges.models import ExchangeAccount, TradingPair  # noqa: E402
from apps.market_data.models import (  # noqa: E402
    Candle,
    DerivativesMetric,
    FundingHistory,
    OpenInterestHistory,
)

NOW = datetime(2026, 1, 10, 12, 0, 0, tzinfo=dt_timezone.utc)


@pytest.fixture(scope="session", autouse=True)
def _migrate_disposable_db():
    call_command("migrate", verbosity=0, interactive=False)
    yield


@pytest.fixture(autouse=True)
def _clean_tables():
    DerivativesMetric.objects.all().delete()
    OpenInterestHistory.objects.all().delete()
    FundingHistory.objects.all().delete()
    Candle.objects.all().delete()
    TradingPair.objects.all().delete()
    ExchangeAccount.objects.all().delete()
    SystemGlobalSettings.objects.all().delete()
    User.objects.filter(username__startswith="mi1_").delete()
    yield


def _c(name, status, critical=False):
    return ComponentHealth(name=name, status=status, critical=critical)


def _healthy_components():
    return (
        _c("candles", "OK"),
        _c("funding", "OK"),
        _c("derivatives", "OK"),
    )


def _overview_ok(**overrides):
    data = {
        "candle_count": 10,
        "candle_last": NOW - timedelta(hours=1),
        "funding_state_counts": {"TRUSTED": 1},
        "deriv_state_counts": {"TRUSTED": 1},
        "oi_state_counts": {"TRUSTED": 1},
    }
    data.update(overrides)
    return data


def _component_by_name(result, name):
    return next(c for c in result.components if c.name == name)


def _counts():
    return {
        "Candle": Candle.objects.count(),
        "TradingPair": TradingPair.objects.count(),
        "ExchangeAccount": ExchangeAccount.objects.count(),
        "SystemGlobalSettings": SystemGlobalSettings.objects.count(),
        "DerivativesMetric": DerivativesMetric.objects.count(),
        "FundingHistory": FundingHistory.objects.count(),
        "OpenInterestHistory": OpenInterestHistory.objects.count(),
    }


def test_all_four_states_flags_schema_and_non_overridable():
    assert SCHEMA_VERSION == "system-health-contract-v1"
    assert VALID_SYSTEM_STATES == (
        STATE_HEALTHY, STATE_DEGRADED, STATE_READ_ONLY, STATE_HALTED,
    )
    assert CORE_DATA_COMPONENTS == ("candles", "funding", "derivatives")
    assert DEFAULT_MAX_CANDLE_AGE_HOURS == 24.0
    assert DEFAULT_COLLECT_PAIR_CAP == 50

    healthy = evaluate_system_health(
        evaluation_time=NOW, components=_healthy_components(),
    )
    assert healthy.state == STATE_HEALTHY
    assert healthy.ranking_is_current is True
    assert healthy.writes_allowed is True
    assert healthy.trading_allowed is True
    assert healthy.reasons == ()
    assert healthy.degraded_components == ()
    assert healthy.manual_halt is False
    assert healthy.schema_version == SCHEMA_VERSION
    assert len(healthy.components) == 3
    payload = healthy.to_dict()
    assert payload["state"] == STATE_HEALTHY
    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["evaluation_time"] == NOW.isoformat()
    assert json.dumps(payload)

    degraded = evaluate_system_health(
        evaluation_time=NOW,
        components=(
            _c("candles", "OK"),
            _c("funding", "STALE"),
            _c("derivatives", "OK"),
        ),
    )
    assert degraded.state == STATE_DEGRADED
    assert degraded.ranking_is_current is False
    assert degraded.writes_allowed is True
    assert degraded.trading_allowed is False
    assert degraded.degraded_components == ("funding",)
    assert REASON_COMPONENT_DEGRADED in degraded.reasons

    read_only = evaluate_system_health(
        evaluation_time=NOW, components=_healthy_components(),
        settings_available=False,
    )
    assert read_only.state == STATE_READ_ONLY
    assert read_only.ranking_is_current is False
    assert read_only.writes_allowed is False
    assert read_only.trading_allowed is False
    assert REASON_SETTINGS_UNAVAILABLE in read_only.reasons

    halted = evaluate_system_health(
        evaluation_time=NOW, components=_healthy_components(),
        manual_halt=True,
    )
    assert halted.state == STATE_HALTED
    assert halted.ranking_is_current is False
    assert halted.writes_allowed is False
    assert halted.trading_allowed is False
    assert halted.manual_halt is True
    assert REASON_MANUAL_HALT in halted.reasons

    with pytest.raises(FrozenInstanceError):
        healthy.state = STATE_HALTED  # type: ignore[misc]
    with pytest.raises(TypeError):
        SystemHealthResult(
            state=STATE_HEALTHY,
            evaluation_time=NOW,
            ranking_is_current=True,
            writes_allowed=True,
            trading_allowed=True,
            components=(),
            degraded_components=(),
            reasons=(),
            schema_version="overridden",
        )  # type: ignore[call-arg]
    component_dict = _c("candles", "OK").to_dict()
    assert component_dict["status"] == "OK"
    assert json.dumps(component_dict)


def test_halted_triggers_manual_halt_db_and_critical_component():
    for manual in (True, "yes", 1):
        halted = evaluate_system_health(
            evaluation_time=NOW, components=_healthy_components(),
            manual_halt=manual,
        )
        assert halted.state == STATE_HALTED
        assert halted.manual_halt is True
        assert REASON_MANUAL_HALT in halted.reasons
        assert halted.writes_allowed is False
        assert halted.trading_allowed is False
    for falsy in (False, 0, "", None):
        result = evaluate_system_health(
            evaluation_time=NOW, components=_healthy_components(),
            manual_halt=falsy,
        )
        assert result.state == STATE_HEALTHY
        assert result.manual_halt is False

    db_down = evaluate_system_health(
        evaluation_time=NOW, components=_healthy_components(), db_ok=False,
    )
    assert db_down.state == STATE_HALTED
    assert REASON_DATABASE_UNAVAILABLE in db_down.reasons
    assert db_down.ranking_is_current is False
    assert db_down.writes_allowed is False
    assert db_down.trading_allowed is False

    for status in ("UNAVAILABLE", "ERROR"):
        critical = evaluate_system_health(
            evaluation_time=NOW,
            components=(
                *_healthy_components(),
                _c("database", status, critical=True),
            ),
        )
        assert critical.state == STATE_HALTED, status
        assert critical.ranking_is_current is False
        assert critical.writes_allowed is False
        assert critical.trading_allowed is False
        assert "database" in critical.degraded_components
        assert REASON_COMPONENT_DEGRADED in critical.reasons

    critical_missing = evaluate_system_health(
        evaluation_time=NOW,
        components=(
            *_healthy_components(),
            _c("database", "MISSING", critical=True),
        ),
    )
    assert critical_missing.state == STATE_DEGRADED
    assert critical_missing.writes_allowed is True
    assert critical_missing.trading_allowed is False


def test_read_only_triggers_time_settings_gate_all_data_and_empty_core():
    naive = datetime(2026, 1, 10, 12, 0, 0)
    non_utc = datetime(
        2026, 1, 10, 15, 0, 0,
        tzinfo=dt_timezone(timedelta(hours=3)),
    )
    for evaluation in (None, naive, non_utc, "not-a-datetime"):
        result = evaluate_system_health(
            evaluation_time=evaluation, components=_healthy_components(),
        )
        assert result.state == STATE_READ_ONLY, evaluation
        assert REASON_INVALID_EVALUATION_TIME in result.reasons
        assert result.ranking_is_current is False
        assert result.writes_allowed is False
        assert result.trading_allowed is False

    for kwargs, reason in (
        (dict(settings_available=False), REASON_SETTINGS_UNAVAILABLE),
        (dict(research_gate_ok=False), REASON_RESEARCH_GATE_UNAVAILABLE),
    ):
        result = evaluate_system_health(
            evaluation_time=NOW, components=_healthy_components(), **kwargs,
        )
        assert result.state == STATE_READ_ONLY
        assert reason in result.reasons
        assert result.writes_allowed is False

    all_unavailable = evaluate_system_health(
        evaluation_time=NOW,
        components=(
            _c("candles", "UNAVAILABLE"),
            _c("funding", "ERROR"),
            _c("derivatives", "LEGACY_UNTRUSTED"),
        ),
    )
    assert all_unavailable.state == STATE_READ_ONLY
    assert REASON_ALL_DATA_UNAVAILABLE in all_unavailable.reasons
    assert all_unavailable.ranking_is_current is False
    assert all_unavailable.writes_allowed is False
    assert all_unavailable.trading_allowed is False

    all_missing = evaluate_system_health(
        evaluation_time=NOW,
        components=(
            _c("candles", "MISSING"),
            _c("funding", "MISSING"),
            _c("derivatives", "MISSING"),
        ),
    )
    assert all_missing.state == STATE_READ_ONLY
    assert REASON_ALL_DATA_UNAVAILABLE in all_missing.reasons

    no_core = evaluate_system_health(
        evaluation_time=NOW, components=(_c("oi", "OK"),),
    )
    assert no_core.state == STATE_READ_ONLY
    assert REASON_NO_OK_DATA_COMPONENTS in no_core.reasons
    assert no_core.writes_allowed is False

    empty = evaluate_system_health(evaluation_time=NOW, components=())
    assert empty.state == STATE_READ_ONLY
    assert REASON_NO_OK_DATA_COMPONENTS in empty.reasons


def test_degraded_triggers_statuses_invalid_normalization_and_zero_ok_core():
    assert DEGRADED_COMPONENT_STATUSES == (
        "PARTIAL", "STALE", "MISSING", "ERROR",
        "LEGACY_UNTRUSTED", "UNAVAILABLE", "UNKNOWN",
    )
    for status in DEGRADED_COMPONENT_STATUSES:
        result = evaluate_system_health(
            evaluation_time=NOW,
            components=(*_healthy_components(), _c("oi", status)),
        )
        assert result.state == STATE_DEGRADED, status
        assert result.ranking_is_current is False
        assert result.writes_allowed is True
        assert result.trading_allowed is False
        assert result.degraded_components == ("oi",)
        assert REASON_COMPONENT_DEGRADED in result.reasons

    invalid = evaluate_system_health(
        evaluation_time=NOW,
        components=(*_healthy_components(), _c("oi", "BROKEN")),
    )
    assert invalid.state == STATE_DEGRADED
    assert REASON_INVALID_COMPONENT_STATUS in invalid.reasons
    bad_component = _component_by_name(invalid, "oi")
    assert bad_component.status == "UNKNOWN"
    assert REASON_INVALID_COMPONENT_STATUS in bad_component.reasons
    assert "oi" in invalid.degraded_components

    zero_ok = evaluate_system_health(
        evaluation_time=NOW, components=(_c("candles", "PARTIAL"),),
    )
    assert zero_ok.state == STATE_DEGRADED
    assert zero_ok.writes_allowed is True
    assert REASON_NO_OK_DATA_COMPONENTS in zero_ok.reasons


def test_not_applicable_spot_semantics_do_not_degrade_with_ok_core():
    result = evaluate_system_health(
        evaluation_time=NOW,
        components=(
            _c("candles", "OK"),
            _c("funding", "NOT_APPLICABLE"),
            _c("derivatives", "OK"),
            _c("oi", "NOT_APPLICABLE"),
        ),
    )
    assert result.state == STATE_HEALTHY
    assert result.ranking_is_current is True
    assert result.writes_allowed is True
    assert result.trading_allowed is True
    assert result.degraded_components == ()
    assert result.reasons == ()

    all_na_core = evaluate_system_health(
        evaluation_time=NOW,
        components=(
            _c("candles", "NOT_APPLICABLE"),
            _c("funding", "NOT_APPLICABLE"),
            _c("derivatives", "NOT_APPLICABLE"),
        ),
    )
    assert all_na_core.state == STATE_READ_ONLY
    assert REASON_NO_OK_DATA_COMPONENTS in all_na_core.reasons


def test_build_market_intelligence_health_pure_adapters_and_state_mappings():
    with CaptureQueriesContext(connection) as captured:
        healthy = build_market_intelligence_health(
            _overview_ok(), evaluation_time=NOW,
            settings_available=True, research_gate_ok=True,
        )
    assert len(captured) == 0
    assert healthy.state == STATE_HEALTHY
    assert healthy.ranking_is_current is True
    assert healthy.writes_allowed is True
    assert healthy.trading_allowed is True
    assert _component_by_name(healthy, "candles").status == "OK"
    assert _component_by_name(healthy, "funding").status == "OK"
    assert _component_by_name(healthy, "derivatives").status == "OK"
    assert _component_by_name(healthy, "oi").status == "OK"
    assert _component_by_name(healthy, "candles").age_minutes == pytest.approx(60.0)

    stale = build_market_intelligence_health(
        _overview_ok(candle_last=NOW - timedelta(hours=25)),
        evaluation_time=NOW,
        max_candle_age_hours=24.0,
    )
    assert stale.state == STATE_DEGRADED
    assert _component_by_name(stale, "candles").status == "STALE"
    assert "candles" in stale.degraded_components

    fresh_custom = build_market_intelligence_health(
        _overview_ok(candle_last=NOW - timedelta(hours=2)),
        evaluation_time=NOW,
        max_candle_age_hours=3.0,
    )
    assert fresh_custom.state == STATE_HEALTHY
    assert _component_by_name(fresh_custom, "candles").status == "OK"
    tight = build_market_intelligence_health(
        _overview_ok(candle_last=NOW - timedelta(hours=2)),
        evaluation_time=NOW,
        max_candle_age_hours=1.0,
    )
    assert tight.state == STATE_DEGRADED
    assert _component_by_name(tight, "candles").status == "STALE"

    future = build_market_intelligence_health(
        _overview_ok(candle_last=NOW + timedelta(hours=1)),
        evaluation_time=NOW,
    )
    assert future.state == STATE_DEGRADED
    assert _component_by_name(future, "candles").status == "ERROR"
    assert "candles" in future.degraded_components

    missing_candles = build_market_intelligence_health(
        _overview_ok(candle_count=0, candle_last=None),
        evaluation_time=NOW,
    )
    assert _component_by_name(missing_candles, "candles").status == "MISSING"
    assert missing_candles.state == STATE_DEGRADED

    unavailable_candles = build_market_intelligence_health(
        _overview_ok(candle_count=None, candle_last=None),
        evaluation_time=NOW,
    )
    assert _component_by_name(unavailable_candles, "candles").status == "UNAVAILABLE"
    assert unavailable_candles.state == STATE_DEGRADED

    mapping_cases = [
        ("funding_state_counts", {"PARTIAL": 1}, "funding", "PARTIAL"),
        ("funding_state_counts", {"LEGACY_UNTRUSTED": 1}, "funding", "LEGACY_UNTRUSTED"),
        ("funding_state_counts", {"UNAVAILABLE": 1}, "funding", "UNAVAILABLE"),
        ("funding_state_counts", {"ERROR": 1}, "funding", "ERROR"),
        ("funding_state_counts", {"STALE": 1}, "funding", "STALE"),
        ("funding_state_counts", {"MISSING": 1}, "funding", "MISSING"),
        ("funding_state_counts", {"INCOMPLETE": 1}, "funding", "MISSING"),
        ("funding_state_counts", {}, "funding", "MISSING"),
        ("deriv_state_counts", {"PARTIAL": 1}, "derivatives", "PARTIAL"),
        ("deriv_state_counts", {"UNAVAILABLE": 1}, "derivatives", "UNAVAILABLE"),
        ("deriv_state_counts", {"LEGACY_UNTRUSTED": 1}, "derivatives", "LEGACY_UNTRUSTED"),
        ("deriv_state_counts", {"TRUSTED": 1, "NOT_APPLICABLE": 2}, "derivatives", "OK"),
        ("oi_state_counts", {"NOT_APPLICABLE": 1}, "oi", "NOT_APPLICABLE"),
        ("oi_state_counts", {"UNAVAILABLE": 1}, "oi", "UNAVAILABLE"),
        ("oi_state_counts", {"LEGACY_UNTRUSTED": 1}, "oi", "LEGACY_UNTRUSTED"),
        ("oi_state_counts", {"STALE": 1}, "oi", "STALE"),
        ("oi_state_counts", {"MISSING": 1}, "oi", "MISSING"),
        ("oi_state_counts", {}, "oi", "MISSING"),
    ]
    for key, counts, component_name, expected_status in mapping_cases:
        result = build_market_intelligence_health(
            _overview_ok(**{key: counts}), evaluation_time=NOW,
        )
        component = _component_by_name(result, component_name)
        assert component.status == expected_status, (key, counts, component)
        if expected_status in DEGRADED_COMPONENT_STATUSES:
            assert result.state == STATE_DEGRADED, (key, counts)
            assert result.writes_allowed is True
            assert result.ranking_is_current is False
        else:
            assert result.state == STATE_HEALTHY, (key, counts)

    oi_na = build_market_intelligence_health(
        _overview_ok(oi_state_counts={"NOT_APPLICABLE": 1}),
        evaluation_time=NOW,
    )
    assert oi_na.state == STATE_HEALTHY
    assert _component_by_name(oi_na, "oi").status == "NOT_APPLICABLE"

    oi_missing_core_ok = build_market_intelligence_health(
        _overview_ok(oi_state_counts={}), evaluation_time=NOW,
    )
    assert oi_missing_core_ok.state == STATE_DEGRADED
    assert REASON_ALL_DATA_UNAVAILABLE not in oi_missing_core_ok.reasons
    assert _component_by_name(oi_missing_core_ok, "oi").status == "MISSING"

    all_core_unavailable = build_market_intelligence_health(
        _overview_ok(
            candle_count=0,
            candle_last=None,
            funding_state_counts={"UNAVAILABLE": 1},
            deriv_state_counts={"UNAVAILABLE": 1},
        ),
        evaluation_time=NOW,
    )
    assert all_core_unavailable.state == STATE_READ_ONLY
    assert REASON_ALL_DATA_UNAVAILABLE in all_core_unavailable.reasons


def test_collect_system_health_select_only_db_failure_and_invalid_eval():
    account = ExchangeAccount.objects.create(
        name="MI-1 Synthetic", exchange_id="bybit",
        is_testnet=True, research_only=True, is_active=True,
    )
    pair = TradingPair.objects.create(
        exchange=account, symbol="MI1SYN/USDT:USDT",
        base_asset="MI1SYN", quote_asset="USDT", is_active=True,
    )
    Candle.objects.create(
        pair=pair, timeframe="1h", timestamp=NOW - timedelta(hours=1),
        open=Decimal("100"), high=Decimal("110"), low=Decimal("90"),
        close=Decimal("105"), volume=Decimal("1000"),
    )
    SystemGlobalSettings.objects.create()
    counts_before = _counts()
    with CaptureQueriesContext(connection) as captured:
        result = collect_system_health(evaluation_time=NOW)
    assert result.state == STATE_DEGRADED
    assert result.ranking_is_current is False
    assert result.writes_allowed is True
    assert result.trading_allowed is False
    assert _component_by_name(result, "candles").status == "OK"
    assert _component_by_name(result, "funding").status == "MISSING"
    assert _component_by_name(result, "derivatives").status == "MISSING"
    assert _component_by_name(result, "oi").status == "MISSING"
    assert REASON_COMPONENT_DEGRADED in result.reasons
    for query in captured:
        sql = query["sql"]
        assert not re.search(
            r"\b(insert|update|delete|replace)\b", sql, re.IGNORECASE,
        ), sql
    assert _counts() == counts_before

    SystemGlobalSettings.objects.all().delete()
    counts_before = _counts()
    with CaptureQueriesContext(connection):
        no_settings = collect_system_health(evaluation_time=NOW)
    assert no_settings.state == STATE_READ_ONLY
    assert REASON_SETTINGS_UNAVAILABLE in no_settings.reasons
    assert SystemGlobalSettings.objects.count() == 0
    assert _counts() == counts_before

    # Overview-supplied path is pure (zero DB queries with settings_checked).
    with CaptureQueriesContext(connection) as captured_overview:
        over = collect_system_health(
            evaluation_time=NOW,
            overview=_overview_ok(),
            settings_row=object(),
            settings_checked=True,
        )
    assert len(captured_overview) == 0
    assert over.state == STATE_HEALTHY
    assert over.ranking_is_current is True
    assert over.writes_allowed is True
    assert over.trading_allowed is True

    naive = datetime(2026, 1, 10, 12, 0, 0)
    non_utc = datetime(
        2026, 1, 10, 15, 0, 0,
        tzinfo=dt_timezone(timedelta(hours=3)),
    )
    for evaluation in (None, naive, non_utc):
        with CaptureQueriesContext(connection) as captured_invalid:
            invalid = collect_system_health(evaluation_time=evaluation)
        assert invalid.state == STATE_READ_ONLY
        assert REASON_INVALID_EVALUATION_TIME in invalid.reasons
        assert invalid.writes_allowed is False
        assert len(captured_invalid) == 0

    with patch.object(
        TradingPair.objects, "select_related",
        side_effect=RuntimeError("synthetic DB failure"),
    ):
        db_failed = collect_system_health(
            evaluation_time=NOW, settings_row=object(), settings_checked=True,
        )
    assert db_failed.state == STATE_HALTED
    assert REASON_DATABASE_UNAVAILABLE in db_failed.reasons
    assert db_failed.ranking_is_current is False
    assert db_failed.writes_allowed is False
    assert db_failed.trading_allowed is False

    with patch.object(
        Candle.objects, "count",
        side_effect=RuntimeError("synthetic candle read failure"),
    ):
        candle_failed = collect_system_health(
            evaluation_time=NOW, settings_row=object(), settings_checked=True,
        )
    assert candle_failed.state == STATE_HALTED
    assert REASON_DATABASE_UNAVAILABLE in candle_failed.reasons
    assert _counts() == counts_before


def test_views_expose_json_safe_system_health_and_ranking_flag():
    staff = User.objects.create_user("mi1_staff", password="x", is_staff=True)
    SystemGlobalSettings.objects.create()
    client = Client()
    client.force_login(staff)
    with override_settings(ALLOWED_HOSTS=["testserver"]):
        mi_resp = client.get("/market-intelligence/")
        cc_resp = client.get("/control/")
    assert mi_resp.status_code == 200
    assert cc_resp.status_code == 200
    for response in (mi_resp, cc_resp):
        health = response.context["system_health"]
        assert isinstance(health, dict)
        json.dumps(health)
        assert health["schema_version"] == SCHEMA_VERSION
        assert health["state"] in VALID_SYSTEM_STATES
        assert isinstance(health["ranking_is_current"], bool)
        assert isinstance(response.context["ranking_is_current"], bool)
        assert response.context["ranking_is_current"] == health["ranking_is_current"]
    mi_health = mi_resp.context["system_health"]
    assert "components" in mi_health and isinstance(mi_health["components"], list)
    assert mi_health["state"] in VALID_SYSTEM_STATES
    cc_health = cc_resp.context["system_health"]
    assert cc_health["schema_version"] == SCHEMA_VERSION
    assert cc_resp.context["settings_available"] is True


def test_system_health_module_ast_purity_no_writes_or_clock_fallback():
    source = Path(sh.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported_modules = set()
    forbidden_attributes = {
        "create", "save", "update", "delete",
        "bulk_create", "bulk_update", "get_or_create", "get_settings",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module)
        if isinstance(node, ast.Call):
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in forbidden_attributes
            ):
                raise AssertionError(
                    f"forbidden call in system_health: {node.func.attr}"
                )
    forbidden_roots = {
        "ccxt", "requests", "urllib", "httpx", "aiohttp",
        "socket", "apscheduler", "scheduler_safety",
    }
    roots = {module.split(".")[0] for module in imported_modules}
    assert not (roots & forbidden_roots)
    for forbidden in (
        "apps.market_data.services",
        "apps.market_data.tasks",
        "apps.market_data.historical_importer",
    ):
        assert forbidden not in imported_modules
    assert "timezone.now" not in source
    assert "datetime.now" not in source
    assert "get_settings" not in source
    assert "get_or_create" not in source
    assert "SystemGlobalSettings.get_settings" not in source
    assert "current_snapshot_only" not in source
