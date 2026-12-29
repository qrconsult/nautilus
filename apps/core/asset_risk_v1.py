"""Asset Risk / Scam Detection v1 contract (Stage 2 MI-3, read-only).

Pure + read-only admitted-data assessment layer implementing Obsidian 07a s5
and 08 s4:
- ``UNKNOWN != SAFE`` invariant: absence of heuristic flags when external
  confirmation channels are UNAVAILABLE never yields ``LOW_OBSERVED_RISK`` or
  a "safe" claim.
- Reads Candle and DerivativesMetric strictly via Stage 1 admission APIs
  (``load_admitted_candles`` and ``load_admitted_derivatives``), plus bounded
  ``MoveEvent`` evidence with explicit freshness validation.
- Strictly read-only, explicit UTC ``evaluation_time`` (no ``timezone.now()``
  fallback), no writes, no network/scheduler/external API calls.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
import json
import math
from statistics import median
from typing import Any, Sequence

from apps.exchanges.models import TradingPair
from apps.market_data.derivatives_admission import load_admitted_derivatives
from apps.market_data.models import MoveEvent
from apps.market_data.quality import load_admitted_candles

SCHEMA_VERSION = "asset-risk-contract-v1"

RISK_CONFIRMED = "CONFIRMED_RISK"
RISK_SUSPICIOUS = "SUSPICIOUS"
RISK_UNKNOWN = "UNKNOWN"
RISK_LOW_OBSERVED = "LOW_OBSERVED_RISK"
VALID_RISK_LEVELS = (
    RISK_CONFIRMED,
    RISK_SUSPICIOUS,
    RISK_UNKNOWN,
    RISK_LOW_OBSERVED,
)

SOURCE_OK = "OK"
SOURCE_PARTIAL = "PARTIAL"
SOURCE_STALE = "STALE"
SOURCE_MISSING = "MISSING"
SOURCE_ERROR = "ERROR"
SOURCE_UNAVAILABLE = "UNAVAILABLE"
SOURCE_NOT_APPLICABLE = "NOT_APPLICABLE"

THIN_DEPTH_USD = 5000.0
LOW_TURNOVER_USD = 250000.0
WIDE_SPREAD_BPS = 30.0
DEEP_DRAWDOWN_PCT = -5.0
PUMP_PEAK_PCT = 5.0
PUMP_DRAWDOWN_PCT = -3.0
VOLUME_SPIKE_RATIO = 5.0
EXTREME_FUNDING_ABS = 0.005  # 0.50% per interval

DEFAULT_CANDLE_TIMEFRAME = "1h"
DEFAULT_CANDLE_LOOKBACK = 200
DEFAULT_EVENT_CAP = 500
DEFAULT_MAX_EVENT_AGE_HOURS = 24.0
DEFAULT_MAX_CANDLE_AGE_MINUTES = 120.0
DEFAULT_MAX_DERIV_AGE_MINUTES = 15.0

EXTERNAL_CONFIRMATION_CHANNELS = (
    "honeypot_contract_simulation",
    "holder_concentration",
    "dex_lp_lock",
    "trading_withdrawal_restrictions",
    "listing_delisting_history",
)

REASON_INVALID_EVALUATION_TIME = "INVALID_EVALUATION_TIME"
REASON_INVALID_PAIR = "INVALID_PAIR"
REASON_EXTERNAL_CHANNELS_UNAVAILABLE = "EXTERNAL_CHANNELS_UNAVAILABLE"
REASON_NO_MARKET_DATA = "NO_MARKET_DATA"
REASON_STALE_MARKET_DATA = "STALE_MARKET_DATA"
REASON_HEURISTIC_FLAGS_DETECTED = "HEURISTIC_FLAGS_DETECTED"
REASON_CONFIRMED_RISK_SOURCE = "CONFIRMED_RISK_SOURCE"
REASON_READ_UNAVAILABLE = "READ_UNAVAILABLE"


def is_utc_aware(value: Any) -> bool:
    if not isinstance(value, datetime):
        return False
    if value.tzinfo is None or value.utcoffset() is None:
        return False
    return value.utcoffset() == timedelta(0)


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def _as_dict(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


@dataclass(frozen=True)
class AssetRiskFlag:
    """One deterministic heuristic or confirmed risk flag."""

    code: str
    severity: str  # "SUSPICIOUS" | "CONFIRMED"
    source: str
    value: str
    threshold: str
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "source": self.source,
            "value": self.value,
            "threshold": self.threshold,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class AssetRiskAssessment:
    """Read-only Asset Risk v1 assessment enforcing UNKNOWN != SAFE."""

    symbol: str | None
    pair_id: int | None
    evaluation_time: datetime | None
    risk_level: str
    safe_claimed: bool
    trade_plan_allowed: bool
    ranking_penalty: float
    confidence_multiplier: float
    flags: tuple[AssetRiskFlag, ...]
    source_states: dict[str, str]
    external_channels: dict[str, str]
    metrics: dict[str, Any]
    reasons: tuple[str, ...]
    schema_version: str = field(default=SCHEMA_VERSION, init=False)
    unknown_is_not_safe: bool = field(default=True, init=False)

    def __post_init__(self):
        if self.risk_level not in VALID_RISK_LEVELS:
            raise ValueError(f"Invalid risk_level: {self.risk_level!r}")
        if self.risk_level != RISK_LOW_OBSERVED and self.safe_claimed:
            raise ValueError("safe_claimed=True is only valid for LOW_OBSERVED_RISK")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "unknown_is_not_safe": self.unknown_is_not_safe,
            "symbol": self.symbol,
            "pair_id": self.pair_id,
            "evaluation_time": (
                self.evaluation_time.isoformat()
                if isinstance(self.evaluation_time, datetime)
                else None
            ),
            "risk_level": self.risk_level,
            "safe_claimed": self.safe_claimed,
            "trade_plan_allowed": self.trade_plan_allowed,
            "ranking_penalty": self.ranking_penalty,
            "confidence_multiplier": self.confidence_multiplier,
            "flags": [f.to_dict() for f in self.flags],
            "flag_count": len(self.flags),
            "source_states": dict(self.source_states),
            "external_channels": dict(self.external_channels),
            "metrics": dict(self.metrics),
            "reasons": list(self.reasons),
        }


def default_external_channels() -> dict[str, str]:
    """All unconfigured external confirmation channels default to UNAVAILABLE."""
    return {name: SOURCE_UNAVAILABLE for name in EXTERNAL_CONFIRMATION_CHANNELS}


def assess_asset_risk(
    *,
    symbol: str | None,
    pair_id: int | None = None,
    evaluation_time: datetime | None,
    candle_bars: Sequence[tuple] = (),
    candle_state: str = SOURCE_MISSING,
    deriv_point: Any = None,
    deriv_state: str = SOURCE_MISSING,
    is_spot_pair: bool = False,
    move_events: Sequence[dict[str, Any]] = (),
    move_state: str = SOURCE_MISSING,
    max_event_age_hours: float = DEFAULT_MAX_EVENT_AGE_HOURS,
    external_channels: dict[str, str] | None = None,
    confirmed_risk_flags: Sequence[AssetRiskFlag] = (),
) -> AssetRiskAssessment:
    """Pure Asset Risk v1 evaluator (no DB, no network, no clock fallback)."""
    ext = default_external_channels()
    if external_channels:
        for k, v in external_channels.items():
            if k in ext and v in (
                SOURCE_OK, SOURCE_PARTIAL, SOURCE_STALE,
                SOURCE_MISSING, SOURCE_ERROR, SOURCE_UNAVAILABLE,
            ):
                ext[k] = v

    source_states = {
        "candles": candle_state,
        "derivatives": (
            SOURCE_NOT_APPLICABLE
            if is_spot_pair and deriv_state == SOURCE_NOT_APPLICABLE
            else deriv_state
        ),
        "move_events": move_state,
    }

    if not is_utc_aware(evaluation_time):
        return AssetRiskAssessment(
            symbol=symbol,
            pair_id=pair_id,
            evaluation_time=None,
            risk_level=RISK_UNKNOWN,
            safe_claimed=False,
            trade_plan_allowed=True,
            ranking_penalty=0.0,
            confidence_multiplier=0.5,
            flags=(),
            source_states=source_states,
            external_channels=ext,
            metrics={},
            reasons=(REASON_INVALID_EVALUATION_TIME,),
        )

    flags: list[AssetRiskFlag] = list(confirmed_risk_flags)
    reasons: list[str] = []
    metrics: dict[str, Any] = {}
    has_usable_market_data = False

    # 1. MoveEvent heuristics (freshness-checked)
    if move_state == SOURCE_OK and move_events:
        min_depth = None
        max_spread = None
        min_turnover = None
        max_peak = None
        min_drawdown = None
        fresh_count = 0
        stale_count = 0
        for ev in move_events:
            alerted_at = ev.get("alerted_at")
            if is_utc_aware(alerted_at):
                age_h = (evaluation_time - alerted_at).total_seconds() / 3600.0
                if age_h < 0:
                    continue
                if age_h <= max_event_age_hours:
                    fresh_count += 1
                else:
                    stale_count += 1
            evidence = _as_dict(ev.get("evidence"))
            obs = _as_dict(ev.get("observation"))
            quote = _as_dict(evidence.get("quote"))

            depth = _finite_float(evidence.get("depth_usd"))
            if depth is not None:
                min_depth = depth if min_depth is None else min(min_depth, depth)
            spread = _finite_float(evidence.get("spread"))
            if spread is not None:
                max_spread = spread if max_spread is None else max(max_spread, spread)
            turnover = _finite_float(quote.get("turnover"))
            if turnover is not None:
                min_turnover = turnover if min_turnover is None else min(min_turnover, turnover)
            peak = _finite_float(obs.get("peak"))
            if peak is not None:
                max_peak = peak if max_peak is None else max(max_peak, peak)
            drawdown = _finite_float(obs.get("drawdown"))
            if drawdown is not None:
                min_drawdown = drawdown if min_drawdown is None else min(min_drawdown, drawdown)

        if fresh_count == 0 and stale_count > 0:
            source_states["move_events"] = SOURCE_STALE
            reasons.append(REASON_STALE_MARKET_DATA)

        if any(v is not None for v in (min_depth, max_spread, min_turnover, max_peak, min_drawdown)):
            has_usable_market_data = True
        metrics["move_events_fresh"] = fresh_count
        metrics["move_events_stale"] = stale_count
        metrics["min_depth_usd"] = min_depth
        metrics["max_spread_bps"] = max_spread
        metrics["min_turnover_usd"] = min_turnover
        metrics["max_peak_pct"] = max_peak
        metrics["min_drawdown_pct"] = min_drawdown

        if min_depth is not None and min_depth < THIN_DEPTH_USD:
            flags.append(AssetRiskFlag(
                code="thin_depth", severity="SUSPICIOUS",
                source="MoveEvent.evidence.depth_usd",
                value=f"${min_depth:,.0f}", threshold=f"< ${THIN_DEPTH_USD:,.0f}",
            ))
        if min_turnover is not None and min_turnover < LOW_TURNOVER_USD:
            flags.append(AssetRiskFlag(
                code="low_turnover", severity="SUSPICIOUS",
                source="MoveEvent.evidence.quote.turnover",
                value=f"${min_turnover:,.0f}", threshold=f"< ${LOW_TURNOVER_USD:,.0f}",
            ))
        if max_spread is not None and max_spread > WIDE_SPREAD_BPS:
            flags.append(AssetRiskFlag(
                code="wide_spread", severity="SUSPICIOUS",
                source="MoveEvent.evidence.spread",
                value=f"{max_spread:g} bps", threshold=f"> {WIDE_SPREAD_BPS:g} bps",
            ))
        if min_drawdown is not None and min_drawdown <= DEEP_DRAWDOWN_PCT:
            flags.append(AssetRiskFlag(
                code="deep_drawdown", severity="SUSPICIOUS",
                source="MoveEvent.observation.drawdown",
                value=f"{min_drawdown:g}%", threshold=f"<= {DEEP_DRAWDOWN_PCT:g}%",
            ))
        if (
            max_peak is not None and min_drawdown is not None
            and max_peak >= PUMP_PEAK_PCT and min_drawdown <= PUMP_DRAWDOWN_PCT
        ):
            flags.append(AssetRiskFlag(
                code="pump_reversal", severity="SUSPICIOUS",
                source="MoveEvent.observation.peak/drawdown",
                value=f"peak {max_peak:g}% / dd {min_drawdown:g}%",
                threshold=f"peak >= {PUMP_PEAK_PCT:g}% & dd <= {PUMP_DRAWDOWN_PCT:g}%",
            ))

    # 2. Admitted Candle OHLCV heuristics (volume spike)
    if candle_state == SOURCE_OK and candle_bars:
        closes = [_finite_float(b[4]) for b in candle_bars if len(b) >= 6]
        volumes = [_finite_float(b[5]) for b in candle_bars if len(b) >= 6]
        valid_closes = [c for c in closes if c is not None and c > 0]
        if valid_closes:
            has_usable_market_data = True
        spike_ratio = None
        if len(volumes) >= 30:
            prev = [v for v in volumes[:-24] if v is not None and v >= 0]
            last24 = [v for v in volumes[-24:] if v is not None and v >= 0]
            if prev and last24:
                med = median(prev)
                if med > 0:
                    spike_ratio = round(max(last24) / med, 2)
        metrics["candle_bars"] = len(candle_bars)
        metrics["volume_spike_ratio"] = spike_ratio
        if spike_ratio is not None and spike_ratio >= VOLUME_SPIKE_RATIO:
            flags.append(AssetRiskFlag(
                code="volume_spike", severity="SUSPICIOUS",
                source="admitted_candles.volume",
                value=f"{spike_ratio:g}x", threshold=f">= {VOLUME_SPIKE_RATIO:g}x",
            ))

    # 3. Admitted DerivativesMetric snapshot heuristics (only when trusted)
    if not is_spot_pair and deriv_point is not None and deriv_state in (SOURCE_OK, SOURCE_PARTIAL):
        if getattr(deriv_point, "funding_trusted", False):
            fr = _finite_float(getattr(deriv_point, "funding_rate", None))
            metrics["funding_rate"] = fr
            if fr is not None:
                has_usable_market_data = True
                if abs(fr) >= EXTREME_FUNDING_ABS:
                    flags.append(AssetRiskFlag(
                        code="extreme_funding_skew", severity="SUSPICIOUS",
                        source="admitted_derivatives.funding_rate",
                        value=f"{fr * 100:.4f}%",
                        threshold=f"|FR| >= {EXTREME_FUNDING_ABS * 100:.2f}%",
                    ))

    all_external_ok = all(v == SOURCE_OK for v in ext.values())
    if not all_external_ok:
        reasons.append(REASON_EXTERNAL_CHANNELS_UNAVAILABLE)
    if not has_usable_market_data:
        reasons.append(REASON_NO_MARKET_DATA)

    has_confirmed = any(f.severity == "CONFIRMED" for f in flags)
    has_suspicious = any(f.severity == "SUSPICIOUS" for f in flags)

    if has_confirmed:
        risk_level = RISK_CONFIRMED
        safe_claimed = False
        trade_plan_allowed = False
        ranking_penalty = 1.0
        confidence_multiplier = 0.0
        reasons.append(REASON_CONFIRMED_RISK_SOURCE)
    elif has_suspicious:
        risk_level = RISK_SUSPICIOUS
        safe_claimed = False
        trade_plan_allowed = True
        ranking_penalty = min(0.60, 0.20 * len(flags))
        confidence_multiplier = max(0.25, round(1.0 - 0.15 * len(flags), 2))
        reasons.append(REASON_HEURISTIC_FLAGS_DETECTED)
    elif all_external_ok and has_usable_market_data:
        risk_level = RISK_LOW_OBSERVED
        safe_claimed = True
        trade_plan_allowed = True
        ranking_penalty = 0.0
        confidence_multiplier = 1.0
    else:
        # UNKNOWN != SAFE invariant
        risk_level = RISK_UNKNOWN
        safe_claimed = False
        trade_plan_allowed = True
        ranking_penalty = 0.0
        confidence_multiplier = 0.70 if has_usable_market_data else 0.50

    return AssetRiskAssessment(
        symbol=symbol,
        pair_id=pair_id,
        evaluation_time=evaluation_time,
        risk_level=risk_level,
        safe_claimed=safe_claimed,
        trade_plan_allowed=trade_plan_allowed,
        ranking_penalty=ranking_penalty,
        confidence_multiplier=confidence_multiplier,
        flags=tuple(flags),
        source_states=source_states,
        external_channels=ext,
        metrics=metrics,
        reasons=tuple(dict.fromkeys(reasons)),
    )


def load_asset_risk_assessment(
    pair: TradingPair,
    *,
    evaluation_time: datetime | None,
    timeframe: str = DEFAULT_CANDLE_TIMEFRAME,
    candle_lookback: int = DEFAULT_CANDLE_LOOKBACK,
    max_candle_age_minutes: float = DEFAULT_MAX_CANDLE_AGE_MINUTES,
    max_deriv_age_minutes: float = DEFAULT_MAX_DERIV_AGE_MINUTES,
    max_event_age_hours: float = DEFAULT_MAX_EVENT_AGE_HOURS,
    event_cap: int = DEFAULT_EVENT_CAP,
) -> AssetRiskAssessment:
    """Read-only Asset Risk v1 loader using Stage 1 admitted Candle/Derivatives APIs."""
    if not is_utc_aware(evaluation_time):
        return assess_asset_risk(
            symbol=getattr(pair, "symbol", None),
            pair_id=getattr(pair, "pk", None),
            evaluation_time=None,
        )

    if not isinstance(pair, TradingPair) or getattr(pair, "pk", None) is None:
        return AssetRiskAssessment(
            symbol=getattr(pair, "symbol", None) if pair is not None else None,
            pair_id=None,
            evaluation_time=evaluation_time,
            risk_level=RISK_UNKNOWN,
            safe_claimed=False,
            trade_plan_allowed=True,
            ranking_penalty=0.0,
            confidence_multiplier=0.5,
            flags=(),
            source_states={
                "candles": SOURCE_UNAVAILABLE,
                "derivatives": SOURCE_UNAVAILABLE,
                "move_events": SOURCE_UNAVAILABLE,
            },
            external_channels=default_external_channels(),
            metrics={},
            reasons=(REASON_INVALID_PAIR, REASON_EXTERNAL_CHANNELS_UNAVAILABLE),
        )

    symbol = str(getattr(pair, "symbol", "") or "")
    is_spot = ":" not in symbol

    # 1. Admitted Candles
    candle_bars: tuple = ()
    candle_state = SOURCE_UNAVAILABLE
    try:
        c_res = load_admitted_candles(
            pair,
            timeframe=timeframe,
            lookback=candle_lookback,
            evaluation_time=evaluation_time,
        )
        if c_res.trusted:
            candle_bars = c_res.bars
            if candle_bars:
                last_bar_ts = candle_bars[-1][0]
                age_min = (evaluation_time - last_bar_ts).total_seconds() / 60.0
                if age_min > max_candle_age_minutes:
                    candle_state = SOURCE_STALE
                    candle_bars = ()
                else:
                    candle_state = SOURCE_OK
            else:
                candle_state = SOURCE_MISSING
        else:
            ds = getattr(c_res, "derived_state", None)
            if ds in (SOURCE_MISSING, SOURCE_ERROR, SOURCE_STALE, SOURCE_UNAVAILABLE):
                candle_state = ds
            elif c_res.raw_rows == 0:
                candle_state = SOURCE_MISSING
            else:
                candle_state = SOURCE_ERROR
    except Exception:
        candle_state = SOURCE_UNAVAILABLE

    # 2. Admitted DerivativesMetric (funding_rate skew check; spot -> NOT_APPLICABLE)
    deriv_point = None
    deriv_state = SOURCE_NOT_APPLICABLE if is_spot else SOURCE_UNAVAILABLE
    try:
        d_res = load_admitted_derivatives(
            pair,
            evaluation_time=evaluation_time,
            lookback=5,
            max_age_minutes=max_deriv_age_minutes,
            required_fields=("funding",),
        )
        if d_res.trusted:
            deriv_point = d_res.latest_point
            deriv_state = SOURCE_PARTIAL if d_res.partial else SOURCE_OK
        else:
            ds = getattr(d_res, "derived_state", None)
            if ds in (SOURCE_NOT_APPLICABLE, SOURCE_STALE, SOURCE_MISSING, SOURCE_ERROR, SOURCE_UNAVAILABLE):
                deriv_state = ds
            elif d_res.raw_rows == 0:
                deriv_state = SOURCE_MISSING
            else:
                deriv_state = SOURCE_ERROR
    except Exception:
        deriv_state = SOURCE_UNAVAILABLE

    # 3. Bounded MoveEvent read (SELECT only)
    move_events: list[dict[str, Any]] = []
    move_state = SOURCE_UNAVAILABLE
    try:
        rows = list(
            MoveEvent.objects.filter(symbol__iexact=symbol)
            .order_by("-alerted_at")
            .values("alerted_at", "evidence", "observation")[:event_cap]
        )
        if rows:
            move_events = rows
            move_state = SOURCE_OK
        else:
            move_state = SOURCE_MISSING
    except Exception:
        move_state = SOURCE_UNAVAILABLE

    return assess_asset_risk(
        symbol=symbol,
        pair_id=pair.pk,
        evaluation_time=evaluation_time,
        candle_bars=candle_bars,
        candle_state=candle_state,
        deriv_point=deriv_point,
        deriv_state=deriv_state,
        is_spot_pair=is_spot,
        move_events=move_events,
        move_state=move_state,
        max_event_age_hours=max_event_age_hours,
    )
