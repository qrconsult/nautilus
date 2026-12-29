"""Disposable tests for Stage 2 MI-2 probabilistic Regime Router.

Uses disposable SQLite only (market_data 0013 under the approved proof root);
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
import math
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
    os.environ.get("MI_2_REGIME_ROUTER_TEST_RUN_ID")
    or f"20261229-mi-2-regime-router-{uuid.uuid4().hex[:8]}"
)
RUN_DIR = PROOF_ROOT / RUN_ID
DB_PATH = RUN_DIR / "regime_router_tests.sqlite3"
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
from django.db import connection  # noqa: E402
from django.test.utils import CaptureQueriesContext  # noqa: E402

configured_db = Path(settings.DATABASES["default"]["NAME"]).resolve()
assert configured_db == DB_PATH.resolve(), (configured_db, DB_PATH)
assert PROOF_ROOT.resolve() in configured_db.parents
assert "db.sqlite3" not in configured_db.name.lower()

from apps.core import regime_router as rr  # noqa: E402
from apps.core.regime_router import (  # noqa: E402
    ALL_REGIMES,
    BASE_REGIMES,
    DEFAULT_LOOKBACK,
    DEFAULT_MAX_ENTROPY_NORM,
    DEFAULT_MIN_BARS,
    DEFAULT_MIN_TOP_PROB,
    DEFAULT_MIXED_MARGIN,
    DRIFT_DETECTED,
    DRIFT_INSUFFICIENT_HISTORY,
    DRIFT_OK,
    DRIFT_WARNING,
    REASON_CANDLES_UNAVAILABLE,
    REASON_DUPLICATE_BAR_TIMESTAMPS,
    REASON_FUTURE_BAR_TIMESTAMP,
    REASON_INSUFFICIENT_BARS,
    REASON_INVALID_BAR,
    REASON_INVALID_EVALUATION_TIME,
    REASON_INVALID_MAX_AGE_MINUTES,
    REASON_LOW_TOP_PROBABILITY,
    REASON_MISSING_BARS,
    REASON_MISSING_EVALUATION_TIME,
    REASON_MIXED_REGIME,
    REASON_PROBABILITY_TIE,
    REASON_STALE_BARS,
    REASON_UNORDERED_BARS,
    REASON_UNTRUSTED_CANDLES,
    REGIME_HIGH_VOL_EXPANSION,
    REGIME_MIXED,
    REGIME_RANGE,
    REGIME_SQUEEZE_COMPRESSION,
    REGIME_TREND_DOWN,
    REGIME_TREND_UP,
    REGIME_UNKNOWN,
    SCHEMA_VERSION,
    StrategyRegimeProfile,
    assess_regime_from_bars,
    evaluate_regime_drift,
    evaluate_strategy_applicability,
    load_regime_assessment,
)
from apps.exchanges.models import ExchangeAccount, TradingPair  # noqa: E402
from apps.market_data import candle_writer  # noqa: E402
from apps.market_data.derivatives_contract import (  # noqa: E402
    APPROVED_DERIVATIVES_SCHEMA_VERSION,
)
from apps.market_data.funding_contract import (  # noqa: E402
    APPROVED_FUNDING_SCHEMA_VERSION,
)
from apps.market_data.models import (  # noqa: E402
    Candle,
    DerivativesMetric,
    FundingHistory,
    OpenInterestHistory,
)

EVAL = datetime(2026, 1, 10, 12, 0, 0, tzinfo=dt_timezone.utc)


@pytest.fixture(scope="session", autouse=True)
def _migrate_disposable_db():
    call_command(
        "migrate", "market_data",
        "0013_derivativesmetric_snapshot_contract_package_a",
        verbosity=0, interactive=False,
    )
    yield


@pytest.fixture(autouse=True)
def _clean_market_data():
    DerivativesMetric.objects.all().delete()
    OpenInterestHistory.objects.all().delete()
    FundingHistory.objects.all().delete()
    Candle.objects.all().delete()
    yield


def _make_bars(closes, *, highs=None, lows=None, eval_time=EVAL):
    n = len(closes)
    start = eval_time - timedelta(hours=n) - timedelta(minutes=30)
    bars = []
    for index, close in enumerate(closes):
        ts = start + timedelta(hours=index)
        open_p = closes[index - 1] if index > 0 else close
        high = highs[index] if highs is not None else max(open_p, close) * 1.002
        low = lows[index] if lows is not None else min(open_p, close) * 0.998
        bars.append((ts, open_p, high, low, close, 1000.0))
    return bars


def _trend_up_bars():
    base = [100.0 + (0.05 if i % 2 else -0.05) for i in range(80)]
    recent = []
    price = base[-1]
    for _ in range(20):
        price *= 1.01
        recent.append(price)
    return _make_bars(base + recent)


def _trend_down_bars():
    base = [100.0 + (0.05 if i % 2 else -0.05) for i in range(80)]
    recent = []
    price = base[-1]
    for _ in range(20):
        price *= 0.99
        recent.append(price)
    return _make_bars(base + recent)


def _range_bars():
    closes = [100.0 + (0.5 if i % 2 else -0.5) for i in range(100)]
    return _make_bars(
        closes,
        highs=[c + 0.6 for c in closes],
        lows=[c - 0.6 for c in closes],
    )


def _high_vol_bars():
    base = [100.0 + (0.05 if i % 2 else -0.05) for i in range(80)]
    recent = [100.0, 105.0, 100.0, 105.0] * 5
    highs = []
    lows = []
    for index, close in enumerate(base + recent):
        if index < 80:
            highs.append(close + 0.1)
            lows.append(close - 0.1)
        else:
            highs.append(close + 2.0)
            lows.append(close - 2.0)
    return _make_bars(base + recent, highs=highs, lows=lows)


def _squeeze_bars():
    base = [100.0 + (1.0 if i % 2 else -1.0) for i in range(80)]
    recent = [100.0 + (0.02 if i % 2 else -0.02) for i in range(20)]
    highs = [c + 1.0 for c in base] + [c + 0.05 for c in recent]
    lows = [c - 1.0 for c in base] + [c - 0.05 for c in recent]
    return _make_bars(base + recent, highs=highs, lows=lows)


def _mixed_bars():
    base = [100.0 + (0.2 if i % 2 else -0.2) for i in range(80)]
    recent = [100.0] * 20
    highs = [c + 0.3 for c in base] + [c + 0.5 for c in recent]
    lows = [c - 0.3 for c in base] + [c - 0.5 for c in recent]
    return _make_bars(base + recent, highs=highs, lows=lows)


_counter = 0


def _make_pair(exchange_id="bybit", symbol=None, base_asset=None):
    global _counter
    _counter += 1
    account = ExchangeAccount.objects.create(
        name=f"MI-2 Regime Synthetic {_counter}",
        exchange_id=exchange_id,
        is_testnet=True,
        research_only=True,
        is_active=True,
    )
    if symbol is None:
        symbol = f"MI2C{_counter}/USDT:USDT"
    if base_asset is None:
        base_asset = symbol.split("/")[0]
    return TradingPair.objects.create(
        exchange=account,
        symbol=symbol,
        base_asset=base_asset,
        quote_asset="USDT",
        is_active=True,
    )


def _write_trusted_candles(pair, closes, *, eval_time=EVAL):
    n = len(closes)
    last_event = eval_time - timedelta(hours=2)
    start = last_event - timedelta(hours=n - 1)
    outcomes = []
    for index, close in enumerate(closes):
        event = start + timedelta(hours=index)
        open_p = closes[index - 1] if index > 0 else close
        high = max(open_p, close) * 1.002
        low = min(open_p, close) * 0.998
        outcome = candle_writer.write_candle(
            pair=pair,
            timeframe="1h",
            event_timestamp=event,
            collection_timestamp=event + timedelta(minutes=5),
            evaluation_time=eval_time,
            open=Decimal(str(open_p)),
            high=Decimal(str(high)),
            low=Decimal(str(low)),
            close=Decimal(str(close)),
            volume=Decimal("1000"),
            source_exchange=pair.exchange.exchange_id,
            schema_ingestion_version="candle-contract-v1",
        )
        assert outcome.accepted, outcome
        outcomes.append(outcome)
    return start, last_event


def _trend_closes(count=60):
    base = [100.0 + (0.05 if i % 2 else -0.05) for i in range(count - 20)]
    recent = []
    price = base[-1]
    for _ in range(20):
        price *= 1.01
        recent.append(price)
    return base + recent


def test_all_five_base_regimes_mixed_and_unknown():
    assert SCHEMA_VERSION == "regime-router-v1"
    assert BASE_REGIMES == (
        REGIME_TREND_UP, REGIME_TREND_DOWN, REGIME_RANGE,
        REGIME_HIGH_VOL_EXPANSION, REGIME_SQUEEZE_COMPRESSION,
    )
    assert ALL_REGIMES == (*BASE_REGIMES, REGIME_MIXED, REGIME_UNKNOWN)
    assert DEFAULT_MIN_BARS == 30
    assert DEFAULT_LOOKBACK == 120
    assert DEFAULT_MIXED_MARGIN == 0.12
    assert DEFAULT_MIN_TOP_PROB == 0.40
    assert DEFAULT_MAX_ENTROPY_NORM == 0.85

    cases = (
        (_trend_up_bars(), REGIME_TREND_UP),
        (_trend_down_bars(), REGIME_TREND_DOWN),
        (_range_bars(), REGIME_RANGE),
        (_high_vol_bars(), REGIME_HIGH_VOL_EXPANSION),
        (_squeeze_bars(), REGIME_SQUEEZE_COMPRESSION),
    )
    for bars, expected_state in cases:
        result = assess_regime_from_bars(
            bars, timeframe="1h", evaluation_time=EVAL,
            pair_id=7, symbol="TEST/USDT:USDT", scope="pair",
            source_states={"candles": "TRUSTED"},
        )
        assert result.state == expected_state, (expected_state, result.probabilities)
        assert result.schema_version == SCHEMA_VERSION
        assert result.non_single_judge is True
        assert result.reasons == ()
        assert result.probabilities is not None
        assert set(result.probabilities) == set(BASE_REGIMES)
        assert math.isclose(
            sum(result.probabilities.values()), 1.0, rel_tol=0.0, abs_tol=1e-9,
        )
        assert all(0.0 <= value <= 1.0 for value in result.probabilities.values())
        assert result.confidence == pytest.approx(
            max(result.probabilities.values()),
        )
        assert result.confidence >= DEFAULT_MIN_TOP_PROB
        assert result.entropy is not None and result.entropy >= 0.0
        assert result.entropy_norm is not None
        assert 0.0 <= result.entropy_norm <= DEFAULT_MAX_ENTROPY_NORM
        assert result.features is not None
        for feature in (
            "net_return", "efficiency_ratio", "realized_vol_ratio",
            "tr_ratio", "trend_z",
        ):
            assert feature in result.features
            assert math.isfinite(result.features[feature])
        assert result.source_states == {"candles": "TRUSTED"}
        assert result.drift_status == DRIFT_INSUFFICIENT_HISTORY
        assert result.data_cutoff_timestamp == bars[-1][0]
        assert result.max_age_minutes is not None
        assert result.max_age_minutes > 0
        payload = result.to_dict()
        assert payload["state"] == expected_state
        assert payload["schema_version"] == SCHEMA_VERSION
        assert payload["non_single_judge"] is True
        assert json.dumps(payload)

    mixed = assess_regime_from_bars(
        _mixed_bars(), timeframe="1h", evaluation_time=EVAL,
    )
    assert mixed.state == REGIME_MIXED
    assert mixed.probabilities is not None
    assert math.isclose(sum(mixed.probabilities.values()), 1.0, abs_tol=1e-9)
    assert mixed.reasons
    assert REASON_MIXED_REGIME in mixed.reasons
    assert (
        REASON_LOW_TOP_PROBABILITY in mixed.reasons
        or REASON_PROBABILITY_TIE in mixed.reasons
        or "HIGH_ENTROPY" in mixed.reasons
    )
    assert mixed.confidence < DEFAULT_MIN_TOP_PROB or (
        sorted(mixed.probabilities.values(), reverse=True)[0]
        - sorted(mixed.probabilities.values(), reverse=True)[1]
    ) < DEFAULT_MIXED_MARGIN or mixed.entropy_norm > DEFAULT_MAX_ENTROPY_NORM


def test_unknown_fail_closed_cases_and_no_fake_features():
    valid = _trend_up_bars()
    cases = []
    cases.append(("insufficient", valid[:10], EVAL, {}, REASON_INSUFFICIENT_BARS))
    cases.append(("empty", [], EVAL, {}, REASON_MISSING_BARS))
    cases.append(("eval_none", valid, None, {}, REASON_INVALID_EVALUATION_TIME))
    cases.append((
        "eval_naive", valid, datetime(2026, 1, 10, 12, 0), {},
        REASON_INVALID_EVALUATION_TIME,
    ))
    cases.append((
        "eval_non_utc", valid,
        datetime(2026, 1, 10, 15, 0, tzinfo=dt_timezone(timedelta(hours=3))),
        {}, REASON_INVALID_EVALUATION_TIME,
    ))
    for bad_age in (0, -1, True, "bad", float("nan"), float("inf")):
        cases.append((
            f"max_age_{bad_age}", valid, EVAL,
            {"max_age_minutes": bad_age}, REASON_INVALID_MAX_AGE_MINUTES,
        ))

    stale_bars = _make_bars(
        [100.0 + (i % 2) * 0.1 for i in range(100)],
        eval_time=EVAL,
    )
    # Shift timestamps far into the past while keeping ordering/valid values.
    stale_bars = [
        (ts - timedelta(hours=10), o, h, l, c, v)
        for ts, o, h, l, c, v in stale_bars
    ]
    cases.append(("stale", stale_bars, EVAL, {}, REASON_STALE_BARS))

    future_bars = list(valid)
    ts, o, h, l, c, v = future_bars[-1]
    future_bars[-1] = (EVAL + timedelta(hours=1), o, h, l, c, v)
    cases.append(("future", future_bars, EVAL, {}, REASON_FUTURE_BAR_TIMESTAMP))

    unordered = list(valid)
    first = unordered[5]
    second = unordered[6]
    unordered[5] = (second[0], *first[1:])
    unordered[6] = (first[0], *second[1:])
    cases.append(("unordered", unordered, EVAL, {}, REASON_UNORDERED_BARS))

    duplicate = list(valid)
    duplicate[6] = (duplicate[5][0], *duplicate[6][1:])
    cases.append((
        "duplicate", duplicate, EVAL, {}, REASON_DUPLICATE_BAR_TIMESTAMPS,
    ))

    invalid_bars = list(valid)
    ts, o, h, l, c, v = invalid_bars[10]
    invalid_bars[10] = (ts, o, h, l, 0.0, v)
    cases.append(("non_positive", invalid_bars, EVAL, {}, REASON_INVALID_BAR))
    invalid_bars = list(valid)
    ts, o, h, l, c, v = invalid_bars[10]
    invalid_bars[10] = (ts, o, h, l, float("nan"), v)
    cases.append(("nan", invalid_bars, EVAL, {}, REASON_INVALID_BAR))
    invalid_bars = list(valid)
    ts, o, h, l, c, v = invalid_bars[10]
    invalid_bars[10] = (ts, o, 90.0, 95.0, c, v)
    cases.append(("high_below_low", invalid_bars, EVAL, {}, REASON_INVALID_BAR))
    invalid_bars = list(valid)
    ts, o, h, l, c, v = invalid_bars[10]
    invalid_bars[10] = (ts, o, h, l, c, -1.0)
    cases.append(("negative_volume", invalid_bars, EVAL, {}, REASON_INVALID_BAR))
    invalid_bars = list(valid)
    ts, o, h, l, c, v = invalid_bars[10]
    invalid_bars[10] = (ts, True, h, l, c, v)
    cases.append(("bool_value", invalid_bars, EVAL, {}, REASON_INVALID_BAR))

    for label, bars, evaluation, kwargs, expected_reason in cases:
        result = assess_regime_from_bars(
            bars, timeframe="1h", evaluation_time=evaluation, **kwargs,
        )
        assert result.state == REGIME_UNKNOWN, label
        assert result.probabilities is None, label
        assert result.confidence is None, label
        assert result.entropy is None, label
        assert result.entropy_norm is None, label
        assert result.features is None, label
        assert expected_reason in result.reasons, (label, result.reasons)
        payload = result.to_dict()
        assert json.dumps(payload)
        assert payload["probabilities"] is None


def test_lookahead_invariance_and_non_overridable_json():
    bars = _trend_up_bars()
    k = 80
    eval_prefix = bars[k - 1][0] + timedelta(minutes=30)
    prefix = bars[:k]
    baseline = assess_regime_from_bars(
        prefix, timeframe="1h", evaluation_time=eval_prefix,
    )
    assert baseline.state in BASE_REGIMES
    suffix_a = _range_bars()[:20]
    suffix_b = _high_vol_bars()[:20]
    for suffix in (suffix_a, suffix_b):
        extended = prefix + suffix
        repeated = assess_regime_from_bars(
            extended[:k], timeframe="1h", evaluation_time=eval_prefix,
        )
        assert repeated.state == baseline.state
        assert repeated.probabilities == baseline.probabilities
        assert repeated.features == baseline.features
    # Appending future bars to the evaluated series fails closed, never leaks.
    future_series = prefix + [
        (
            eval_prefix + timedelta(hours=index + 1),
            *prefix[-1][1:],
        )
        for index in range(5)
    ]
    future_result = assess_regime_from_bars(
        future_series, timeframe="1h", evaluation_time=eval_prefix,
    )
    assert future_result.state == REGIME_UNKNOWN
    assert REASON_FUTURE_BAR_TIMESTAMP in future_result.reasons

    result = assess_regime_from_bars(
        bars, timeframe="1h", evaluation_time=EVAL,
        pair_id=1, symbol="TEST/USDT:USDT",
    )
    assert result.schema_version == SCHEMA_VERSION
    assert result.non_single_judge is True
    with pytest.raises(FrozenInstanceError):
        result.state = REGIME_UNKNOWN  # type: ignore[misc]
    with pytest.raises(TypeError):
        type(result)(
            scope="pair", pair_id=1, symbol="TEST/USDT:USDT",
            timeframe="1h", evaluation_time=EVAL,
            data_cutoff_timestamp=result.data_cutoff_timestamp,
            max_age_minutes=result.max_age_minutes,
            state=result.state, schema_version="overridden",
        )  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        type(result)(
            scope="pair", pair_id=1, symbol="TEST/USDT:USDT",
            timeframe="1h", evaluation_time=EVAL,
            data_cutoff_timestamp=result.data_cutoff_timestamp,
            max_age_minutes=result.max_age_minutes,
            state=result.state, non_single_judge=False,
        )  # type: ignore[call-arg]
    assert json.dumps(result.to_dict())


def test_strategy_applicability_modes_and_profile_validation():
    profile = StrategyRegimeProfile(
        strategy_name="trend_follow",
        preferred_regimes=(REGIME_TREND_UP,),
        allowed_in_mixed=True,
        allowed_in_unknown=False,
        mixed_size_cap_multiplier=0.4,
        unknown_size_cap_multiplier=0.2,
    )
    assert profile.preferred_regimes == (REGIME_TREND_UP,)

    def _assessment(state):
        return rr.RegimeAssessment(
            scope="pair", pair_id=1, symbol="TEST/USDT:USDT",
            timeframe="1h", evaluation_time=EVAL,
            data_cutoff_timestamp=EVAL, max_age_minutes=135.0,
            state=state,
        )

    preferred = evaluate_strategy_applicability(
        _assessment(REGIME_TREND_UP), profile,
    )
    assert preferred.allowed is True
    assert preferred.mode == "PREFERRED"
    assert preferred.size_cap_multiplier == 1.0
    assert preferred.requires_local_confirmation is False
    assert preferred.regime_state == REGIME_TREND_UP
    assert json.dumps(preferred.to_dict())

    mixed = evaluate_strategy_applicability(_assessment(REGIME_MIXED), profile)
    assert mixed.allowed is True
    assert mixed.mode == "LOCAL_OVERRIDE_MIXED"
    assert mixed.size_cap_multiplier == 0.4
    assert mixed.requires_local_confirmation is True

    mixed_blocked_profile = StrategyRegimeProfile(
        strategy_name="no_mixed",
        preferred_regimes=(REGIME_TREND_UP,),
        allowed_in_mixed=False,
    )
    mixed_blocked = evaluate_strategy_applicability(
        _assessment(REGIME_MIXED), mixed_blocked_profile,
    )
    assert mixed_blocked.allowed is False
    assert mixed_blocked.mode == "BLOCKED"
    assert mixed_blocked.size_cap_multiplier == 0.0
    assert mixed_blocked.requires_local_confirmation is False

    unknown = evaluate_strategy_applicability(_assessment(REGIME_UNKNOWN), profile)
    assert unknown.allowed is False
    assert unknown.mode == "BLOCKED"
    assert unknown.size_cap_multiplier == 0.0

    unknown_allowed_profile = StrategyRegimeProfile(
        strategy_name="allow_unknown",
        preferred_regimes=(REGIME_TREND_UP,),
        allowed_in_unknown=True,
        unknown_size_cap_multiplier=0.25,
    )
    unknown_allowed = evaluate_strategy_applicability(
        _assessment(REGIME_UNKNOWN), unknown_allowed_profile,
    )
    assert unknown_allowed.allowed is True
    assert unknown_allowed.mode == "LOCAL_OVERRIDE_UNKNOWN"
    assert unknown_allowed.size_cap_multiplier == 0.25
    assert unknown_allowed.requires_local_confirmation is True

    out = evaluate_strategy_applicability(_assessment(REGIME_RANGE), profile)
    assert out.allowed is False
    assert out.mode == "OUT_OF_REGIME"
    assert out.size_cap_multiplier == 0.0
    assert out.requires_local_confirmation is False

    for value in (0.0, -0.1, 1.1, True, False, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            StrategyRegimeProfile(
                strategy_name="bad",
                preferred_regimes=(REGIME_TREND_UP,),
                mixed_size_cap_multiplier=value,
            )
        with pytest.raises(ValueError):
            StrategyRegimeProfile(
                strategy_name="bad",
                preferred_regimes=(REGIME_TREND_UP,),
                unknown_size_cap_multiplier=value,
            )
    with pytest.raises(ValueError):
        StrategyRegimeProfile(
            strategy_name="bad", preferred_regimes=("MIXED",),
        )
    with pytest.raises(ValueError):
        StrategyRegimeProfile(
            strategy_name="bad", preferred_regimes="TREND_UP",
        )
    decimal_ok = StrategyRegimeProfile(
        strategy_name="decimal_ok",
        preferred_regimes=(REGIME_TREND_UP,),
        mixed_size_cap_multiplier=Decimal("0.5"),
    )
    assert decimal_ok.mixed_size_cap_multiplier == Decimal("0.5")


def test_drift_statuses_and_multipliers():
    probs_up = {
        REGIME_TREND_UP: 0.9, REGIME_TREND_DOWN: 0.025,
        REGIME_RANGE: 0.025, REGIME_HIGH_VOL_EXPANSION: 0.025,
        REGIME_SQUEEZE_COMPRESSION: 0.025,
    }
    probs_range = {
        REGIME_TREND_UP: 0.025, REGIME_TREND_DOWN: 0.025,
        REGIME_RANGE: 0.9, REGIME_HIGH_VOL_EXPANSION: 0.025,
        REGIME_SQUEEZE_COMPRESSION: 0.025,
    }

    def _a(state, probabilities=None):
        return rr.RegimeAssessment(
            scope="pair", pair_id=1, symbol="TEST/USDT:USDT",
            timeframe="1h", evaluation_time=EVAL,
            data_cutoff_timestamp=EVAL, max_age_minutes=135.0,
            state=state, probabilities=probabilities,
        )

    insufficient = evaluate_regime_drift(
        [_a(REGIME_TREND_UP, probs_up) for _ in range(5)],
    )
    assert insufficient.status == DRIFT_INSUFFICIENT_HISTORY
    assert insufficient.sample_count == 5
    assert insufficient.unknown_rate is None
    assert insufficient.mixed_rate is None
    assert insufficient.flip_rate is None
    assert insufficient.distribution_shift_l1 is None
    assert insufficient.ranking_weight_multiplier == 1.0
    assert json.dumps(insufficient.to_dict())

    ok = evaluate_regime_drift(
        [_a(REGIME_TREND_UP, probs_up) for _ in range(20)],
    )
    assert ok.status == DRIFT_OK
    assert ok.unknown_rate == 0.0
    assert ok.mixed_rate == 0.0
    assert ok.flip_rate == 0.0
    assert ok.distribution_shift_l1 == pytest.approx(0.0)
    assert ok.ranking_weight_multiplier == 1.0
    assert ok.reasons == ()

    warning = evaluate_regime_drift(
        [_a(REGIME_UNKNOWN) for _ in range(5)]
        + [_a(REGIME_TREND_UP, probs_up) for _ in range(15)],
    )
    assert warning.status == DRIFT_WARNING
    assert warning.unknown_rate == pytest.approx(0.25)
    assert warning.ranking_weight_multiplier == 0.75

    detected_unknown = evaluate_regime_drift(
        [_a(REGIME_UNKNOWN) for _ in range(10)]
        + [_a(REGIME_TREND_UP, probs_up) for _ in range(10)],
    )
    assert detected_unknown.status == DRIFT_DETECTED
    assert detected_unknown.unknown_rate == pytest.approx(0.5)
    assert detected_unknown.ranking_weight_multiplier == 0.5

    detected_flip = evaluate_regime_drift(
        [
            _a(REGIME_TREND_UP if index % 2 == 0 else REGIME_RANGE, probs_up)
            for index in range(20)
        ],
    )
    assert detected_flip.status == DRIFT_DETECTED
    assert detected_flip.flip_rate == pytest.approx(1.0)
    assert detected_flip.ranking_weight_multiplier == 0.5

    detected_mixed = evaluate_regime_drift(
        [_a(REGIME_MIXED, probs_up) for _ in range(12)]
        + [_a(REGIME_TREND_UP, probs_up) for _ in range(8)],
    )
    assert detected_mixed.status == DRIFT_DETECTED
    assert detected_mixed.mixed_rate == pytest.approx(0.6)

    detected_shift = evaluate_regime_drift(
        [_a(REGIME_TREND_UP, probs_up) for _ in range(10)]
        + [_a(REGIME_RANGE, probs_range) for _ in range(10)],
    )
    assert detected_shift.status == DRIFT_DETECTED
    assert detected_shift.distribution_shift_l1 is not None
    assert detected_shift.distribution_shift_l1 > 0.60
    assert detected_shift.ranking_weight_multiplier == 0.5
    for result in (
        insufficient, ok, warning, detected_unknown,
        detected_flip, detected_mixed, detected_shift,
    ):
        assert 0.0 <= result.ranking_weight_multiplier <= 1.0
        assert json.dumps(result.to_dict())


def test_load_regime_assessment_select_only_spot_legacy_and_read_failure():
    pair = _make_pair()
    closes = _trend_closes(60)
    start_event, last_event = _write_trusted_candles(pair, closes)
    DerivativesMetric.objects.create(
        pair=pair,
        timestamp=EVAL - timedelta(minutes=5),
        event_timestamp=EVAL - timedelta(minutes=5),
        collection_timestamp=EVAL - timedelta(minutes=4),
        funding_rate=Decimal("0.0001"),
        predicted_funding_rate=Decimal("0.0002"),
        open_interest=Decimal("100.5"),
        open_interest_usd=Decimal("10000"),
        mark_price=Decimal("100"),
        spot_price=Decimal("100"),
        source_exchange="bybit",
        status="OK",
        funding_status="OK",
        oi_status="OK",
        mark_status="OK",
        spot_status="OK",
        schema_ingestion_version=APPROVED_DERIVATIVES_SCHEMA_VERSION,
    )
    funding_event = datetime(2026, 1, 10, 0, 0, tzinfo=dt_timezone.utc)
    FundingHistory.objects.create(
        pair=pair,
        timestamp=funding_event,
        event_timestamp=funding_event,
        collection_timestamp=funding_event + timedelta(minutes=5),
        rate=Decimal("0.0001"),
        interval_hours=12,
        source="bybit",
        source_exchange="bybit",
        status="OK",
        schema_ingestion_version=APPROVED_FUNDING_SCHEMA_VERSION,
    )
    counts_before = {
        "Candle": Candle.objects.count(),
        "DerivativesMetric": DerivativesMetric.objects.count(),
        "FundingHistory": FundingHistory.objects.count(),
        "OpenInterestHistory": OpenInterestHistory.objects.count(),
    }
    with CaptureQueriesContext(connection) as captured:
        assessment = load_regime_assessment(
            pair, timeframe="1h", evaluation_time=EVAL,
            lookback=120, include_derivatives=True,
            include_funding=True, include_oi=False,
        )
    assert assessment.state == REGIME_TREND_UP
    assert assessment.probabilities is not None
    assert assessment.source_states["candles"] == "TRUSTED"
    assert assessment.source_states["derivatives"] == "TRUSTED"
    assert assessment.source_states["funding"] == "TRUSTED"
    assert assessment.data_cutoff_timestamp == last_event
    assert assessment.drift_status == DRIFT_INSUFFICIENT_HISTORY
    assert assessment.features is not None
    assert "context_tilt" in assessment.features
    assert assessment.schema_version == SCHEMA_VERSION
    assert assessment.non_single_judge is True
    for query in captured:
        sql = query["sql"]
        assert not re.search(
            r"\b(insert|update|delete|replace)\b", sql, re.IGNORECASE,
        ), sql
    counts_after = {
        "Candle": Candle.objects.count(),
        "DerivativesMetric": DerivativesMetric.objects.count(),
        "FundingHistory": FundingHistory.objects.count(),
        "OpenInterestHistory": OpenInterestHistory.objects.count(),
    }
    assert counts_after == counts_before

    spot_pair = _make_pair(symbol="MI2SPOT/USDT", base_asset="MI2SPOT")
    _write_trusted_candles(spot_pair, closes)
    spot = load_regime_assessment(
        spot_pair, timeframe="1h", evaluation_time=EVAL,
        include_derivatives=True, include_funding=True, include_oi=True,
    )
    assert spot.state == REGIME_TREND_UP
    assert spot.source_states["candles"] == "TRUSTED"
    assert spot.source_states["funding"] == "NOT_APPLICABLE"
    assert spot.source_states["oi"] == "NOT_APPLICABLE"
    assert spot.probabilities is not None
    assert "context_tilt" not in (spot.features or {})

    legacy_pair = _make_pair()
    legacy_start = EVAL - timedelta(hours=61)
    for index in range(40):
        event = legacy_start + timedelta(hours=index)
        Candle.objects.create(
            pair=legacy_pair, timeframe="1h", timestamp=event,
            open=Decimal("100"), high=Decimal("101"), low=Decimal("99"),
            close=Decimal("100.5"), volume=Decimal("100"),
        )
    legacy_assessment = load_regime_assessment(
        legacy_pair, timeframe="1h", evaluation_time=EVAL,
    )
    assert legacy_assessment.state == REGIME_UNKNOWN
    assert legacy_assessment.probabilities is None
    assert legacy_assessment.features is None
    assert legacy_assessment.source_states["candles"] in (
        "LEGACY_UNTRUSTED", "UNTRUSTED",
    )
    assert REASON_UNTRUSTED_CANDLES in legacy_assessment.reasons

    with patch(
        "apps.core.regime_router.load_admitted_candles",
        side_effect=RuntimeError("synthetic candle DB read failure"),
    ):
        failed = load_regime_assessment(
            pair, timeframe="1h", evaluation_time=EVAL,
        )
    assert failed.state == REGIME_UNKNOWN
    assert failed.probabilities is None
    assert failed.source_states["candles"] == "UNAVAILABLE"
    assert REASON_UNTRUSTED_CANDLES in failed.reasons
    assert REASON_CANDLES_UNAVAILABLE in failed.reasons

    with patch(
        "apps.core.regime_router.load_admitted_derivatives",
        side_effect=RuntimeError("synthetic derivatives read failure"),
    ):
        derivatives_failed = load_regime_assessment(
            pair, timeframe="1h", evaluation_time=EVAL,
        )
    assert derivatives_failed.state == REGIME_TREND_UP
    assert derivatives_failed.source_states["derivatives"] == "UNAVAILABLE"


def test_regime_router_ast_purity_no_direct_models_writes_or_clock():
    source = Path(rr.__file__).read_text(encoding="utf-8")
    for forbidden in (
        "Candle.objects", "DerivativesMetric.objects",
        "FundingHistory.objects", "OpenInterestHistory.objects",
        "timezone.now", "datetime.now", "get_settings",
    ):
        assert forbidden not in source
    tree = ast.parse(source)
    imported_modules = set()
    forbidden_attributes = {
        "create", "save", "update", "delete",
        "bulk_create", "bulk_update", "update_or_create",
        "get_or_create", "raw", "extra",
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
                    f"forbidden call in regime_router: {node.func.attr}"
                )
    forbidden_roots = {
        "ccxt", "requests", "urllib", "httpx", "aiohttp",
        "socket", "apscheduler", "scheduler_safety",
    }
    roots = {module.split(".")[0] for module in imported_modules}
    assert not (roots & forbidden_roots)
    for forbidden_module in (
        "apps.market_data.models",
        "apps.market_data.services",
        "apps.market_data.tasks",
        "apps.market_data.historical_importer",
    ):
        assert forbidden_module not in imported_modules
    for allowed_module in (
        "apps.market_data.quality",
        "apps.market_data.derivatives_admission",
        "apps.market_data.funding_admission",
        "apps.market_data.oi_admission",
    ):
        assert allowed_module in imported_modules
