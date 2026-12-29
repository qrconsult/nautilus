"""Pure probabilistic Regime Router for Stage 2 Market Intelligence (MI-2).

Read-only, look-ahead-free probabilistic classifier over admitted candle bars
with explicit MIXED/UNKNOWN fail-closed states, non-single-judge strategy
applicability and regime drift monitoring. Database access uses only central
admitted-data loaders; no direct model queries or writes occur here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
import math
from typing import Any

from apps.market_data.derivatives_admission import load_admitted_derivatives
from apps.market_data.funding_admission import load_admitted_funding
from apps.market_data.oi_admission import load_admitted_oi
from apps.market_data.quality import load_admitted_candles

SCHEMA_VERSION = "regime-router-v1"
REGIME_TREND_UP = "TREND_UP"
REGIME_TREND_DOWN = "TREND_DOWN"
REGIME_RANGE = "RANGE"
REGIME_HIGH_VOL_EXPANSION = "HIGH_VOL_EXPANSION"
REGIME_SQUEEZE_COMPRESSION = "SQUEEZE_COMPRESSION"
REGIME_MIXED = "MIXED"
REGIME_UNKNOWN = "UNKNOWN"
BASE_REGIMES = (
    REGIME_TREND_UP,
    REGIME_TREND_DOWN,
    REGIME_RANGE,
    REGIME_HIGH_VOL_EXPANSION,
    REGIME_SQUEEZE_COMPRESSION,
)
ALL_REGIMES = (*BASE_REGIMES, REGIME_MIXED, REGIME_UNKNOWN)

DRIFT_OK = "OK"
DRIFT_WARNING = "WARNING"
DRIFT_DETECTED = "DRIFT_DETECTED"
DRIFT_INSUFFICIENT_HISTORY = "INSUFFICIENT_HISTORY"

DEFAULT_MIN_BARS = 30
DEFAULT_LOOKBACK = 120
DEFAULT_MIXED_MARGIN = 0.12
DEFAULT_MIN_TOP_PROB = 0.40
DEFAULT_MAX_ENTROPY_NORM = 0.85

REASON_INVALID_EVALUATION_TIME = "INVALID_EVALUATION_TIME"
REASON_MISSING_EVALUATION_TIME = "MISSING_EVALUATION_TIME"
REASON_INVALID_MAX_AGE_MINUTES = "INVALID_MAX_AGE_MINUTES"
REASON_INVALID_MIN_BARS = "INVALID_MIN_BARS"
REASON_INVALID_CLASSIFIER_PARAMS = "INVALID_CLASSIFIER_PARAMS"
REASON_MISSING_BARS = "MISSING_BARS"
REASON_INSUFFICIENT_BARS = "INSUFFICIENT_BARS"
REASON_INVALID_BAR = "INVALID_BAR"
REASON_INVALID_BAR_TIMESTAMP = "INVALID_BAR_TIMESTAMP"
REASON_FUTURE_BAR_TIMESTAMP = "FUTURE_BAR_TIMESTAMP"
REASON_UNORDERED_BARS = "UNORDERED_BARS"
REASON_DUPLICATE_BAR_TIMESTAMPS = "DUPLICATE_BAR_TIMESTAMPS"
REASON_STALE_BARS = "STALE_BARS"
REASON_UNTRUSTED_CANDLES = "UNTRUSTED_CANDLES"
REASON_CANDLES_UNAVAILABLE = "CANDLES_UNAVAILABLE"
REASON_PROBABILITY_TIE = "PROBABILITY_TIE"
REASON_LOW_TOP_PROBABILITY = "LOW_TOP_PROBABILITY"
REASON_HIGH_ENTROPY = "HIGH_ENTROPY"
REASON_MIXED_REGIME = "MIXED_REGIME"
REASON_UNKNOWN_REGIME = "UNKNOWN_REGIME"

REASON_STRATEGY_PREFERRED = "STRATEGY_PREFERRED"
REASON_MIXED_LOCAL_OVERRIDE = "MIXED_LOCAL_OVERRIDE"
REASON_UNKNOWN_LOCAL_OVERRIDE = "UNKNOWN_LOCAL_OVERRIDE"
REASON_LOCAL_CONFIRMATION_REQUIRED = "LOCAL_CONFIRMATION_REQUIRED"
REASON_MIXED_BLOCKED = "MIXED_BLOCKED"
REASON_UNKNOWN_BLOCKED = "UNKNOWN_BLOCKED"
REASON_OUT_OF_REGIME = "OUT_OF_REGIME"
REASON_UNKNOWN_APPLICABILITY = "UNKNOWN_APPLICABILITY"

REASON_DRIFT_INSUFFICIENT_HISTORY = "DRIFT_INSUFFICIENT_HISTORY"
REASON_DRIFT_UNKNOWN_RATE = "DRIFT_UNKNOWN_RATE"
REASON_DRIFT_MIXED_RATE = "DRIFT_MIXED_RATE"
REASON_DRIFT_FLIP_RATE = "DRIFT_FLIP_RATE"
REASON_DRIFT_DISTRIBUTION_SHIFT = "DRIFT_DISTRIBUTION_SHIFT"
REASON_DRIFT_WARNING = "DRIFT_WARNING"
REASON_DRIFT_DETECTED = "DRIFT_DETECTED"

_TIMEFRAME_MINUTES = {
    "5m": 5.0,
    "15m": 15.0,
    "1h": 60.0,
    "4h": 240.0,
    "1d": 1440.0,
    "12h": 720.0,
}


def is_utc_aware(value: Any) -> bool:
    if not isinstance(value, datetime):
        return False
    if value.tzinfo is None or value.utcoffset() is None:
        return False
    return value.utcoffset() == timedelta(0)


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return str(value)


@dataclass(frozen=True)
class RegimeAssessment:
    scope: str
    pair_id: int | None
    symbol: str | None
    timeframe: str
    evaluation_time: datetime | None
    data_cutoff_timestamp: datetime | None
    max_age_minutes: float | None
    state: str
    probabilities: dict[str, float] | None = None
    confidence: float | None = None
    entropy: float | None = None
    entropy_norm: float | None = None
    features: dict[str, float] | None = None
    source_states: dict[str, str] = field(default_factory=dict)
    drift_status: str = DRIFT_INSUFFICIENT_HISTORY
    reasons: tuple[str, ...] = ()
    schema_version: str = field(default=SCHEMA_VERSION, init=False)
    non_single_judge: bool = field(default=True, init=False)

    def to_dict(self) -> dict:
        return _json_safe({
            "scope": self.scope,
            "pair_id": self.pair_id,
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "evaluation_time": self.evaluation_time,
            "data_cutoff_timestamp": self.data_cutoff_timestamp,
            "max_age_minutes": self.max_age_minutes,
            "state": self.state,
            "probabilities": (
                dict(self.probabilities)
                if self.probabilities is not None else None
            ),
            "confidence": self.confidence,
            "entropy": self.entropy,
            "entropy_norm": self.entropy_norm,
            "features": dict(self.features) if self.features is not None else None,
            "source_states": dict(self.source_states),
            "drift_status": self.drift_status,
            "reasons": list(self.reasons),
            "schema_version": self.schema_version,
            "non_single_judge": self.non_single_judge,
        })


@dataclass(frozen=True)
class StrategyRegimeProfile:
    strategy_name: str
    preferred_regimes: tuple[str, ...]
    allowed_in_mixed: bool = True
    allowed_in_unknown: bool = False
    mixed_size_cap_multiplier: float = 0.5
    unknown_size_cap_multiplier: float = 0.25

    def __post_init__(self):
        if isinstance(self.preferred_regimes, (str, bytes, bytearray)):
            raise ValueError("preferred_regimes must be a sequence of regime names")
        try:
            preferred = tuple(self.preferred_regimes)
        except TypeError as exc:
            raise ValueError("preferred_regimes must be iterable") from exc
        if any(regime not in BASE_REGIMES for regime in preferred):
            raise ValueError("preferred_regimes must be subset of BASE_REGIMES")
        object.__setattr__(self, "preferred_regimes", preferred)
        for value in (
            self.mixed_size_cap_multiplier,
            self.unknown_size_cap_multiplier,
        ):
            if isinstance(value, bool) or not isinstance(
                value, (int, float, Decimal),
            ):
                raise ValueError("size cap multiplier must be a finite number")
            amount = float(value)
            if not math.isfinite(amount) or amount <= 0.0 or amount > 1.0:
                raise ValueError("size cap multiplier must be in (0.0, 1.0]")


@dataclass(frozen=True)
class StrategyApplicability:
    strategy_name: str
    allowed: bool
    mode: str
    size_cap_multiplier: float
    requires_local_confirmation: bool
    regime_state: str
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return _json_safe({
            "strategy_name": self.strategy_name,
            "allowed": bool(self.allowed),
            "mode": self.mode,
            "size_cap_multiplier": float(self.size_cap_multiplier),
            "requires_local_confirmation": bool(self.requires_local_confirmation),
            "regime_state": self.regime_state,
            "reasons": list(self.reasons),
        })


@dataclass(frozen=True)
class RegimeDriftResult:
    status: str
    sample_count: int
    unknown_rate: float | None
    mixed_rate: float | None
    flip_rate: float | None
    distribution_shift_l1: float | None
    ranking_weight_multiplier: float
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return _json_safe({
            "status": self.status,
            "sample_count": self.sample_count,
            "unknown_rate": self.unknown_rate,
            "mixed_rate": self.mixed_rate,
            "flip_rate": self.flip_rate,
            "distribution_shift_l1": self.distribution_shift_l1,
            "ranking_weight_multiplier": self.ranking_weight_multiplier,
            "reasons": list(self.reasons),
        })


def _default_max_age_minutes(timeframe: Any) -> float:
    minutes = _TIMEFRAME_MINUTES.get(str(timeframe), 60.0)
    return max(2.0 * minutes + 15.0, 30.0)


def _normalize_max_age(value: Any, timeframe: Any):
    if value is None:
        return _default_max_age_minutes(timeframe), None
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None, REASON_INVALID_MAX_AGE_MINUTES
    try:
        amount = float(value)
    except (TypeError, ValueError, OverflowError):
        return None, REASON_INVALID_MAX_AGE_MINUTES
    if not math.isfinite(amount) or amount <= 0:
        return None, REASON_INVALID_MAX_AGE_MINUTES
    return amount, None


def _valid_number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError("invalid numeric value")
    amount = float(value)
    if not math.isfinite(amount):
        raise ValueError("non-finite numeric value")
    return amount


def _validate_bar(bar: Any):
    if not isinstance(bar, (tuple, list)) or len(bar) < 6:
        raise ValueError("invalid bar structure")
    timestamp = bar[0]
    if not is_utc_aware(timestamp):
        raise ValueError("invalid bar timestamp")
    open_p = _valid_number(bar[1])
    high_p = _valid_number(bar[2])
    low_p = _valid_number(bar[3])
    close_p = _valid_number(bar[4])
    volume = _valid_number(bar[5])
    if min(open_p, high_p, low_p, close_p) <= 0:
        raise ValueError("non-positive OHLC value")
    if volume < 0:
        raise ValueError("negative volume")
    if high_p < low_p:
        raise ValueError("high below low")
    return timestamp, open_p, high_p, low_p, close_p, volume


def _mean(values):
    if not values:
        return 0.0
    return sum(values) / len(values)


def _std(values):
    if not values:
        return 0.0
    mean = _mean(values)
    variance = sum((value - mean) ** 2 for value in values) / len(values)
    return math.sqrt(max(variance, 0.0))


def _context_numeric(context: Any, keys: tuple[str, ...]):
    if not isinstance(context, dict):
        return None
    if context.get("trusted") is False:
        return None
    for key in keys:
        if key in context and context[key] is not None:
            try:
                return _valid_number(context[key])
            except Exception:
                continue
    return None


def _context_tilt(funding_context, derivatives_context):
    tilts = []
    funding_rate = _context_numeric(
        funding_context,
        ("funding_rate", "rate", "latest_funding_rate"),
    )
    if funding_rate is not None:
        tilts.append(math.tanh(funding_rate * 1000.0) * 0.25)
    deriv_rate = _context_numeric(
        derivatives_context,
        ("funding_rate", "rate", "latest_funding_rate"),
    )
    if deriv_rate is not None:
        tilts.append(math.tanh(deriv_rate * 1000.0) * 0.25)
    oi_change = _context_numeric(
        derivatives_context,
        (
            "oi_change_24h_pct", "open_interest_change_pct",
            "open_interest_change_24h_pct",
        ),
    )
    if oi_change is not None:
        tilts.append(math.tanh(oi_change / 50.0) * 0.25)
    context_trend = _context_numeric(
        derivatives_context, ("trend_z", "net_return"),
    )
    if context_trend is not None:
        tilts.append(math.tanh(context_trend / 2.0) * 0.2)
    if not tilts:
        return None
    return max(-0.75, min(0.75, sum(tilts)))


def _unknown_assessment(
    *,
    scope,
    pair_id,
    symbol,
    timeframe,
    evaluation_time,
    data_cutoff_timestamp,
    max_age_minutes,
    source_states,
    reasons,
):
    ordered = tuple(dict.fromkeys(
        [reason for reason in reasons if reason] + [REASON_UNKNOWN_REGIME]
    ))
    return RegimeAssessment(
        scope=scope,
        pair_id=pair_id,
        symbol=symbol,
        timeframe=timeframe,
        evaluation_time=(
            evaluation_time
            if isinstance(evaluation_time, datetime) else None
        ),
        data_cutoff_timestamp=data_cutoff_timestamp,
        max_age_minutes=max_age_minutes,
        state=REGIME_UNKNOWN,
        probabilities=None,
        confidence=None,
        entropy=None,
        entropy_norm=None,
        features=None,
        source_states=dict(source_states or {}),
        reasons=ordered,
    )


def _softmax(logits: dict[str, float]) -> dict[str, float]:
    max_logit = max(logits.values())
    exps = {
        regime: math.exp(logits[regime] - max_logit)
        for regime in BASE_REGIMES
    }
    total = sum(exps.values())
    if total <= 0 or not math.isfinite(total):
        return {regime: 1.0 / len(BASE_REGIMES) for regime in BASE_REGIMES}
    return {regime: exps[regime] / total for regime in BASE_REGIMES}


def assess_regime_from_bars(
    bars,
    *,
    timeframe="1h",
    evaluation_time,
    scope="pair",
    pair_id=None,
    symbol=None,
    min_bars=DEFAULT_MIN_BARS,
    max_age_minutes=None,
    mixed_margin=DEFAULT_MIXED_MARGIN,
    min_top_prob=DEFAULT_MIN_TOP_PROB,
    max_entropy_norm=DEFAULT_MAX_ENTROPY_NORM,
    derivatives_context=None,
    funding_context=None,
    source_states=None,
) -> RegimeAssessment:
    """Classify an admitted bar series into a probabilistic regime state."""
    reasons: list[str] = []
    eval_ok = is_utc_aware(evaluation_time)
    if evaluation_time is None:
        reasons.append(REASON_MISSING_EVALUATION_TIME)
        reasons.append(REASON_INVALID_EVALUATION_TIME)
    elif not eval_ok:
        reasons.append(REASON_INVALID_EVALUATION_TIME)

    max_age_effective, max_age_reason = _normalize_max_age(
        max_age_minutes, timeframe,
    )
    if max_age_reason:
        reasons.append(max_age_reason)

    min_bars_effective = min_bars
    if isinstance(min_bars, bool) or not isinstance(min_bars, int) or min_bars <= 0:
        reasons.append(REASON_INVALID_MIN_BARS)
        min_bars_effective = None

    if (
        isinstance(mixed_margin, bool)
        or not isinstance(mixed_margin, (int, float))
        or not math.isfinite(float(mixed_margin))
        or float(mixed_margin) < 0
        or isinstance(min_top_prob, bool)
        or not isinstance(min_top_prob, (int, float))
        or not math.isfinite(float(min_top_prob))
        or not (0.0 < float(min_top_prob) <= 1.0)
        or isinstance(max_entropy_norm, bool)
        or not isinstance(max_entropy_norm, (int, float))
        or not math.isfinite(float(max_entropy_norm))
        or not (0.0 < float(max_entropy_norm) <= 1.0)
    ):
        reasons.append(REASON_INVALID_CLASSIFIER_PARAMS)

    try:
        raw_bars = list(bars or ())
    except TypeError:
        raw_bars = []
        reasons.append(REASON_INVALID_BAR)
    if not raw_bars:
        reasons.append(REASON_MISSING_BARS)

    parsed: list[tuple] = []
    for bar in raw_bars:
        try:
            parsed.append(_validate_bar(bar))
        except ValueError as exc:
            if str(exc) == "invalid bar timestamp":
                reasons.append(REASON_INVALID_BAR_TIMESTAMP)
            else:
                reasons.append(REASON_INVALID_BAR)

    for previous, current in zip(parsed, parsed[1:]):
        if current[0] == previous[0]:
            reasons.append(REASON_DUPLICATE_BAR_TIMESTAMPS)
        elif current[0] < previous[0]:
            reasons.append(REASON_UNORDERED_BARS)

    if eval_ok:
        if any(item[0] > evaluation_time for item in parsed):
            reasons.append(REASON_FUTURE_BAR_TIMESTAMP)
    if min_bars_effective is not None and len(parsed) < min_bars_effective:
        reasons.append(REASON_INSUFFICIENT_BARS)
    if (
        eval_ok
        and max_age_effective is not None
        and parsed
    ):
        latest_ts = parsed[-1][0]
        age_minutes = (evaluation_time - latest_ts).total_seconds() / 60.0
        if age_minutes > max_age_effective:
            reasons.append(REASON_STALE_BARS)

    cutoff = parsed[-1][0] if parsed else None
    if reasons:
        return _unknown_assessment(
            scope=scope,
            pair_id=pair_id,
            symbol=symbol,
            timeframe=timeframe,
            evaluation_time=evaluation_time,
            data_cutoff_timestamp=cutoff,
            max_age_minutes=max_age_effective,
            source_states=source_states,
            reasons=reasons,
        )

    n = len(parsed)
    recent_n = min(max(3, n // 3), max(2, n - 2))
    start = n - recent_n
    closes = [item[4] for item in parsed]
    recent_closes = closes[start:]
    baseline_closes = closes[:start] if start >= 2 else closes[:max(2, start)]

    def _returns(series):
        return [
            (series[index] / series[index - 1] - 1.0)
            for index in range(1, len(series))
            if series[index - 1] > 0
        ]

    baseline_returns = _returns(baseline_closes)
    recent_returns = _returns(recent_closes)
    net_return = (
        (recent_closes[-1] / recent_closes[0] - 1.0)
        if len(recent_closes) >= 2 and recent_closes[0] > 0 else 0.0
    )
    total_abs_move = sum(
        abs(recent_closes[index] - recent_closes[index - 1])
        for index in range(1, len(recent_closes))
    )
    efficiency_ratio = (
        abs(recent_closes[-1] - recent_closes[0]) / total_abs_move
        if total_abs_move > 1e-15 else 0.0
    )
    efficiency_ratio = max(0.0, min(1.0, efficiency_ratio))

    baseline_vol = _std(baseline_returns)
    recent_vol = _std(recent_returns)
    if baseline_vol <= 1e-12:
        realized_vol_ratio = 1.0 if recent_vol <= 1e-12 else 5.0
    else:
        realized_vol_ratio = recent_vol / baseline_vol
    realized_vol_ratio = max(0.0, min(5.0, realized_vol_ratio))

    def _mean_tr(window):
        values = []
        for index, item in enumerate(window):
            _, _open_p, high_p, low_p, close_p, _volume = item
            previous_close = (
                window[index - 1][4] if index > 0 else close_p
            )
            tr = max(
                high_p - low_p,
                abs(high_p - previous_close),
                abs(low_p - previous_close),
            )
            values.append(tr / close_p if close_p > 0 else 0.0)
        return _mean(values)

    baseline_tr = _mean_tr(parsed[:start] if start >= 2 else parsed[:max(2, start)])
    recent_tr = _mean_tr(parsed[start:])
    if baseline_tr <= 1e-12:
        tr_ratio = 1.0 if recent_tr <= 1e-12 else 5.0
    else:
        tr_ratio = recent_tr / baseline_tr
    tr_ratio = max(0.0, min(5.0, tr_ratio))

    denominator = max(baseline_vol * math.sqrt(max(recent_n, 1)), 1e-9)
    trend_z = max(-10.0, min(10.0, net_return / denominator))

    context_tilt = _context_tilt(funding_context, derivatives_context)
    features = {
        "net_return": float(net_return),
        "efficiency_ratio": float(efficiency_ratio),
        "realized_vol_ratio": float(realized_vol_ratio),
        "tr_ratio": float(tr_ratio),
        "trend_z": float(trend_z),
    }
    if context_tilt is not None:
        features["context_tilt"] = float(context_tilt)
    tilt = context_tilt or 0.0

    vol_expansion = max(0.0, realized_vol_ratio - 1.0)
    tr_expansion = max(0.0, tr_ratio - 1.0)
    vol_compression = max(0.0, 1.0 - realized_vol_ratio)
    tr_compression = max(0.0, 1.0 - tr_ratio)
    logits = {
        REGIME_TREND_UP: (
            1.15 * trend_z + 2.2 * efficiency_ratio
            + 0.4 * math.tanh(net_return * 10.0) + 0.35 * tilt
        ),
        REGIME_TREND_DOWN: (
            -1.15 * trend_z + 2.2 * efficiency_ratio
            - 0.4 * math.tanh(net_return * 10.0) - 0.35 * tilt
        ),
        REGIME_RANGE: (
            1.6 * (1.0 - efficiency_ratio) + 0.8
            - 1.1 * abs(trend_z)
            - 1.4 * abs(realized_vol_ratio - 1.0)
            - 1.1 * abs(tr_ratio - 1.0)
        ),
        REGIME_HIGH_VOL_EXPANSION: (
            2.0 * vol_expansion + 1.8 * tr_expansion
        ),
        REGIME_SQUEEZE_COMPRESSION: (
            2.0 * vol_compression + 1.8 * tr_compression
            + 0.4 * (1.0 - efficiency_ratio)
        ),
    }
    probabilities = _softmax(logits)
    entropy = -sum(
        probability * math.log(probability)
        for probability in probabilities.values()
        if probability > 0
    )
    entropy_norm = entropy / math.log(len(BASE_REGIMES))
    ordered_probabilities = sorted(
        probabilities.items(),
        key=lambda item: (-item[1], BASE_REGIMES.index(item[0])),
    )
    top1_name, top1_prob = ordered_probabilities[0]
    top2_prob = ordered_probabilities[1][1]
    mixed_reasons = []
    if top1_prob < float(min_top_prob):
        mixed_reasons.append(REASON_LOW_TOP_PROBABILITY)
    if (top1_prob - top2_prob) < float(mixed_margin):
        mixed_reasons.append(REASON_PROBABILITY_TIE)
    if entropy_norm > float(max_entropy_norm):
        mixed_reasons.append(REASON_HIGH_ENTROPY)
    if mixed_reasons:
        state = REGIME_MIXED
        final_reasons = tuple(dict.fromkeys(
            [*mixed_reasons, REASON_MIXED_REGIME]
        ))
    else:
        state = top1_name
        final_reasons = ()

    return RegimeAssessment(
        scope=scope,
        pair_id=pair_id,
        symbol=symbol,
        timeframe=timeframe,
        evaluation_time=evaluation_time,
        data_cutoff_timestamp=cutoff,
        max_age_minutes=max_age_effective,
        state=state,
        probabilities=probabilities,
        confidence=float(top1_prob),
        entropy=float(entropy),
        entropy_norm=float(entropy_norm),
        features=features,
        source_states=dict(source_states or {}),
        reasons=final_reasons,
    )


def evaluate_strategy_applicability(
    assessment: RegimeAssessment,
    profile: StrategyRegimeProfile,
) -> StrategyApplicability:
    state = assessment.state
    if state in profile.preferred_regimes:
        return StrategyApplicability(
            strategy_name=profile.strategy_name,
            allowed=True,
            mode="PREFERRED",
            size_cap_multiplier=1.0,
            requires_local_confirmation=False,
            regime_state=state,
            reasons=(REASON_STRATEGY_PREFERRED,),
        )
    if state == REGIME_MIXED:
        if profile.allowed_in_mixed:
            return StrategyApplicability(
                strategy_name=profile.strategy_name,
                allowed=True,
                mode="LOCAL_OVERRIDE_MIXED",
                size_cap_multiplier=profile.mixed_size_cap_multiplier,
                requires_local_confirmation=True,
                regime_state=state,
                reasons=(
                    REASON_MIXED_LOCAL_OVERRIDE,
                    REASON_LOCAL_CONFIRMATION_REQUIRED,
                ),
            )
        return StrategyApplicability(
            strategy_name=profile.strategy_name,
            allowed=False,
            mode="BLOCKED",
            size_cap_multiplier=0.0,
            requires_local_confirmation=False,
            regime_state=state,
            reasons=(REASON_MIXED_BLOCKED,),
        )
    if state == REGIME_UNKNOWN:
        if profile.allowed_in_unknown:
            return StrategyApplicability(
                strategy_name=profile.strategy_name,
                allowed=True,
                mode="LOCAL_OVERRIDE_UNKNOWN",
                size_cap_multiplier=profile.unknown_size_cap_multiplier,
                requires_local_confirmation=True,
                regime_state=state,
                reasons=(
                    REASON_UNKNOWN_LOCAL_OVERRIDE,
                    REASON_LOCAL_CONFIRMATION_REQUIRED,
                ),
            )
        return StrategyApplicability(
            strategy_name=profile.strategy_name,
            allowed=False,
            mode="BLOCKED",
            size_cap_multiplier=0.0,
            requires_local_confirmation=False,
            regime_state=state,
            reasons=(REASON_UNKNOWN_BLOCKED,),
        )
    if state in BASE_REGIMES:
        return StrategyApplicability(
            strategy_name=profile.strategy_name,
            allowed=False,
            mode="OUT_OF_REGIME",
            size_cap_multiplier=0.0,
            requires_local_confirmation=False,
            regime_state=state,
            reasons=(REASON_OUT_OF_REGIME,),
        )
    return StrategyApplicability(
        strategy_name=profile.strategy_name,
        allowed=False,
        mode="BLOCKED",
        size_cap_multiplier=0.0,
        requires_local_confirmation=False,
        regime_state=state,
        reasons=(REASON_UNKNOWN_APPLICABILITY,),
    )


def _assessment_field(assessment, name, default=None):
    if isinstance(assessment, dict):
        return assessment.get(name, default)
    return getattr(assessment, name, default)


def evaluate_regime_drift(
    assessments,
    *,
    min_samples=20,
    max_unknown_rate=0.30,
    max_mixed_rate=0.55,
    max_flip_rate=0.45,
    max_shift_l1=0.60,
) -> RegimeDriftResult:
    items = list(assessments or ())
    sample_count = len(items)
    if sample_count < int(min_samples):
        return RegimeDriftResult(
            status=DRIFT_INSUFFICIENT_HISTORY,
            sample_count=sample_count,
            unknown_rate=None,
            mixed_rate=None,
            flip_rate=None,
            distribution_shift_l1=None,
            ranking_weight_multiplier=1.0,
            reasons=(REASON_DRIFT_INSUFFICIENT_HISTORY,),
        )
    states = [_assessment_field(item, "state", REGIME_UNKNOWN) for item in items]
    unknown_rate = sum(
        1 for state in states if state == REGIME_UNKNOWN
    ) / sample_count
    mixed_rate = sum(
        1 for state in states if state == REGIME_MIXED
    ) / sample_count
    flips = sum(
        1 for first, second in zip(states, states[1:]) if first != second
    )
    flip_rate = flips / max(sample_count - 1, 1)

    def _mean_probabilities(half):
        vectors = []
        for item in half:
            probabilities = _assessment_field(item, "probabilities")
            if isinstance(probabilities, dict):
                try:
                    vector = [float(probabilities.get(regime, 0.0)) for regime in BASE_REGIMES]
                except (TypeError, ValueError):
                    continue
                if all(math.isfinite(value) for value in vector):
                    vectors.append(vector)
        if not vectors:
            return None
        return [
            sum(vector[index] for vector in vectors) / len(vectors)
            for index in range(len(BASE_REGIMES))
        ]

    midpoint = sample_count // 2
    first_mean = _mean_probabilities(items[:midpoint])
    second_mean = _mean_probabilities(items[midpoint:])
    if first_mean is None or second_mean is None:
        distribution_shift_l1 = None
    else:
        distribution_shift_l1 = sum(
            abs(first_mean[index] - second_mean[index])
            for index in range(len(BASE_REGIMES))
        )

    checks = (
        ("unknown_rate", unknown_rate, max_unknown_rate, REASON_DRIFT_UNKNOWN_RATE),
        ("mixed_rate", mixed_rate, max_mixed_rate, REASON_DRIFT_MIXED_RATE),
        ("flip_rate", flip_rate, max_flip_rate, REASON_DRIFT_FLIP_RATE),
        (
            "distribution_shift_l1", distribution_shift_l1,
            max_shift_l1, REASON_DRIFT_DISTRIBUTION_SHIFT,
        ),
    )
    detected_reasons = []
    warning_reasons = []
    for _name, value, threshold, reason in checks:
        if value is None:
            continue
        if value > float(threshold):
            detected_reasons.append(reason)
        elif value >= 0.75 * float(threshold):
            warning_reasons.append(reason)

    if detected_reasons:
        status = DRIFT_DETECTED
        multiplier = 0.5
        reasons = tuple(dict.fromkeys(
            [*detected_reasons, REASON_DRIFT_DETECTED]
        ))
    elif warning_reasons:
        status = DRIFT_WARNING
        multiplier = 0.75
        reasons = tuple(dict.fromkeys(
            [*warning_reasons, REASON_DRIFT_WARNING]
        ))
    else:
        status = DRIFT_OK
        multiplier = 1.0
        reasons = ()

    return RegimeDriftResult(
        status=status,
        sample_count=sample_count,
        unknown_rate=float(unknown_rate),
        mixed_rate=float(mixed_rate),
        flip_rate=float(flip_rate),
        distribution_shift_l1=(
            float(distribution_shift_l1)
            if distribution_shift_l1 is not None else None
        ),
        ranking_weight_multiplier=float(multiplier),
        reasons=reasons,
    )


def load_regime_assessment(
    pair,
    *,
    timeframe="1h",
    evaluation_time,
    lookback=DEFAULT_LOOKBACK,
    min_bars=DEFAULT_MIN_BARS,
    max_age_minutes=None,
    include_derivatives=True,
    include_funding=True,
    include_oi=False,
) -> RegimeAssessment:
    """Read-only admission-backed regime assessment for one TradingPair."""
    pair_id = getattr(pair, "pk", None)
    symbol = getattr(pair, "symbol", None)
    is_spot_pair = isinstance(symbol, str) and ":" not in symbol
    source_states: dict[str, str] = {}
    reasons: list[str] = []

    try:
        candles_result = load_admitted_candles(
            pair, timeframe, lookback=lookback,
            evaluation_time=evaluation_time,
        )
    except Exception:
        source_states["candles"] = "UNAVAILABLE"
        candles_result = None
        reasons.append(REASON_CANDLES_UNAVAILABLE)
        reasons.append(REASON_UNTRUSTED_CANDLES)
    else:
        if getattr(candles_result, "trusted", False):
            source_states["candles"] = (
                getattr(candles_result, "derived_state", None) or "TRUSTED"
            )
        else:
            derived = getattr(candles_result, "derived_state", None)
            if derived:
                source_states["candles"] = derived
            elif "READ_UNAVAILABLE" in tuple(getattr(candles_result, "reasons", ())):
                source_states["candles"] = "UNAVAILABLE"
            else:
                source_states["candles"] = "UNTRUSTED"
            reasons.append(REASON_UNTRUSTED_CANDLES)

    derivatives_context = None
    if include_derivatives:
        try:
            derivatives_result = load_admitted_derivatives(
                pair, evaluation_time=evaluation_time,
            )
        except Exception:
            source_states["derivatives"] = "UNAVAILABLE"
        else:
            source_states["derivatives"] = (
                getattr(derivatives_result, "derived_state", None)
                or ("TRUSTED" if getattr(derivatives_result, "trusted", False)
                    else "UNTRUSTED")
            )
            if getattr(derivatives_result, "trusted", False):
                latest = getattr(derivatives_result, "latest_point", None)
                if latest is not None:
                    context = {"trusted": True}
                    if (
                        getattr(latest, "funding_trusted", False)
                        and getattr(latest, "funding_rate", None) is not None
                    ):
                        context["funding_rate"] = latest.funding_rate
                    if (
                        getattr(latest, "oi_trusted", False)
                        and getattr(latest, "open_interest", None) is not None
                    ):
                        context["open_interest"] = latest.open_interest
                        if getattr(latest, "open_interest_usd", None) is not None:
                            context["open_interest_usd"] = latest.open_interest_usd
                    if (
                        getattr(latest, "mark_trusted", False)
                        and getattr(latest, "mark_price", None) is not None
                    ):
                        context["mark_price"] = latest.mark_price
                    if (
                        getattr(latest, "spot_trusted", False)
                        and getattr(latest, "spot_price", None) is not None
                    ):
                        context["spot_price"] = latest.spot_price
                    if len(context) > 1:
                        derivatives_context = context

    funding_context = None
    if is_spot_pair:
        source_states["funding"] = "NOT_APPLICABLE"
        source_states["oi"] = "NOT_APPLICABLE"
    else:
        if include_funding:
            try:
                funding_result = load_admitted_funding(
                    pair, evaluation_time=evaluation_time,
                )
            except Exception:
                source_states["funding"] = "UNAVAILABLE"
            else:
                source_states["funding"] = (
                    getattr(funding_result, "derived_state", None)
                    or ("TRUSTED" if getattr(funding_result, "trusted", False)
                        else "UNTRUSTED")
                )
                if getattr(funding_result, "trusted", False):
                    points = getattr(funding_result, "points", ()) or ()
                    if points:
                        latest = points[-1]
                        rate = getattr(latest, "rate", None)
                        if rate is not None:
                            funding_context = {
                                "trusted": True,
                                "rate": rate,
                            }
        if include_oi:
            try:
                oi_result = load_admitted_oi(
                    pair, evaluation_time=evaluation_time,
                )
            except Exception:
                source_states["oi"] = "UNAVAILABLE"
            else:
                source_states["oi"] = (
                    getattr(oi_result, "derived_state", None)
                    or ("TRUSTED" if getattr(oi_result, "trusted", False)
                        else "UNTRUSTED")
                )

    if (
        candles_result is None
        or not getattr(candles_result, "trusted", False)
    ):
        max_age_effective, _ = _normalize_max_age(max_age_minutes, timeframe)
        return _unknown_assessment(
            scope="pair",
            pair_id=pair_id,
            symbol=symbol,
            timeframe=timeframe,
            evaluation_time=evaluation_time,
            data_cutoff_timestamp=None,
            max_age_minutes=max_age_effective,
            source_states=source_states,
            reasons=reasons,
        )

    return assess_regime_from_bars(
        getattr(candles_result, "bars", ()),
        timeframe=timeframe,
        evaluation_time=evaluation_time,
        scope="pair",
        pair_id=pair_id,
        symbol=symbol,
        min_bars=min_bars,
        max_age_minutes=max_age_minutes,
        derivatives_context=derivatives_context,
        funding_context=funding_context,
        source_states=source_states,
    )
