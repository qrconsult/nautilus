"""Unified Opportunity Ranking preview - read-only staff page (GET only).

Implements formula version RANK_V0_DRAFT from UNIFIED_RANKING_SPEC_DRAFT.md:
  * normalization only inside comparable cohorts (class_id), N_min = 5;
  * missing factor -> UNAVAILABLE (no fake zero, no renormalization);
  * S = sum(w_i * r_i) over available factors, C = sum(w_i) over available;
  * RankScore = 100 * S * gate; gate=0 rows are historical/non-actionable;
  * market_regime is always UNAVAILABLE until an approved regime layer exists.

No new models/migrations, only SELECT queries and the existing read-only
CrossSectionalMomentumEngine.get_live_ranking service. No writes, no scheduler/
scanner/execution calls. Not a trading signal and not ResearchGate approval.
"""
import logging
import math
import re
from collections import defaultdict
from datetime import timedelta, timezone as dt_timezone
from statistics import median

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Max
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.core import config_profiles
from apps.core.asset_risk_v1 import (
    RISK_CONFIRMED,
    load_asset_risk_assessment,
)
from apps.core.regime_router import (
    REGIME_MIXED,
    REGIME_UNKNOWN,
    load_regime_assessment,
)
from apps.core.system_health import collect_system_health
from apps.exchanges.models import TradingPair
from apps.market_data.asset_risk import asset_flags_by_symbol
from apps.market_data.models import Candle, CarrySnapshot, MoveEvent
from apps.strategies.cross_sectional import CrossSectionalMomentumEngine
from apps.strategies.models import ArbScan

logger = logging.getLogger(__name__)

FORMULA_VERSION = "RANK_V0_DRAFT"
RANKING_V1_CONTRACT = "RANK_V1"
STALE_AFTER = timedelta(hours=24)

SIGNAL_STATE_NO_SIGNAL = "NO_SIGNAL"
SIGNAL_STATE_INCOMPLETE_DATA = "INCOMPLETE_DATA"
SIGNAL_STATE_UNAVAILABLE = "UNAVAILABLE"
SIGNAL_STATE_STALE = "STALE"
SIGNAL_STATE_FILTERED_OUT = "FILTERED_OUT"
SIGNAL_STATE_PRESENT = "SIGNAL_PRESENT"


def classify_signal_data_state(*, has_signal: bool, data_state: str,
                               filtered_out: bool = False) -> str:
    """Distinguish the 5 signal/data states from 07a s2 (+ SIGNAL_PRESENT)."""
    state_u = str(data_state or "").upper()
    if state_u == "UNAVAILABLE":
        return SIGNAL_STATE_UNAVAILABLE
    if state_u == "STALE":
        return SIGNAL_STATE_STALE
    if state_u in ("INCOMPLETE", "PARTIAL", "MISSING", "ERROR", "LEGACY_UNTRUSTED"):
        return SIGNAL_STATE_INCOMPLETE_DATA if has_signal else SIGNAL_STATE_UNAVAILABLE
    if not has_signal:
        return SIGNAL_STATE_NO_SIGNAL
    if filtered_out:
        return SIGNAL_STATE_FILTERED_OUT
    return SIGNAL_STATE_PRESENT
N_MIN = 5
CS_TIMEFRAME = "1d"
CS_LOOKBACK = 14
CS_TOP_K = 3
VOLUME_SPIKE_RATIO = 5.0
MANIP_PENALTY = 0.20

WEIGHTS = dict(config_profiles.DEFAULT_RANKING_WEIGHTS)

FACTOR_LABELS = {
    "edge": "Edge (источниковая доходность/преимущество)",
    "data_quality": "Качество исходных данных",
    "freshness": "Свежесть",
    "liquidity": "Ликвидность (turnover proxy)",
    "volatility": "Волатильность",
    "market_regime": "Рыночный режим",
    "manipulation_risk": "Риск манипуляции (Asset Risk эвристики)",
    "confirmation": "Подтверждение независимыми источниками",
}
FACTOR_ORDER = tuple(WEIGHTS.keys())

PRICE_RE = re.compile(r"цена bid ([+-]\d+(?:\.\d+)?)%")

SOURCE_NOTES = (
    "Формула RANK_V0_DRAFT — исследовательский preview; не торговый сигнал и не допуск ResearchGate.",
    "Нормализация только внутри класса (когорты); между классами score не сравнивается.",
    "Отсутствующие факторы помечены UNAVAILABLE: вклад 0, confidence снижается (без перенормировки).",
    "Рыночный режим всегда UNAVAILABLE: утверждённого regime-слоя нет, нулём не подменяется.",
    "Ликвидность — proxy по последней 1d-свече (close × volume); волатильность — среднее |return| 1h за 200 баров.",
    "Риск манипуляции — эвристики Asset Risk (не подтверждённый факт); отсутствие данных даёт UNAVAILABLE.",
)

FAMILY_LABELS = {
    "carry": "Carry",
    "arbitrage": "Arbitrage",
    "cross_sectional": "Cross-sectional",
    "move_event": "MoveEvent",
}


def _safe(fn, default=None, label=""):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - research panel must degrade
        logger.warning("Opportunity ranking [%s] unavailable: %s", label, exc)
        return default


def _num(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v and abs(v) != float("inf") else None


def _as_dict(value):
    if isinstance(value, dict):
        return value
    return {}


def _fmt_ts(ts):
    if ts is None:
        return None
    try:
        return timezone.localtime(ts).strftime("%d.%m.%Y %H:%M")
    except Exception:  # noqa: BLE001
        return ts.strftime("%d.%m.%Y %H:%M")


def _quote_ccy(symbol):
    s = str(symbol or "")
    if "/" in s:
        tail = s.split("/", 1)[1]
        return tail.split(":", 1)[0] or "—"
    return "—"


def _clamp(value, lo, hi):
    return max(lo, min(hi, value))


# --------------------------------------------------------------------------
# Pure math helpers (tested explicitly; formula RANK_V0_DRAFT)
# --------------------------------------------------------------------------

def percentile_normalize(records, value_key, n_min=N_MIN):
    """Percentile rank in [0,1] inside one cohort; None when cohort < n_min.

    Deterministic tie-break: (value, symbol, row_id). Missing values excluded
    and stay None (never imputed with 0/average).
    """
    valid = [r for r in records if _num(r.get(value_key)) is not None]
    out = {r.get("row_id"): None for r in records}
    if len(valid) < n_min:
        return out
    valid.sort(key=lambda r: (float(r[value_key]), str(r.get("symbol") or ""),
                              str(r.get("row_id") or "")))
    n = len(valid)
    for i, r in enumerate(valid):
        out[r.get("row_id")] = i / (n - 1) if n > 1 else None
    return out


def freshness_factor(ts, now, max_age_h):
    """FRESH/STALE/MISSING/UNAVAILABLE + gate and freshness factor."""
    if ts is None:
        return {"status": "MISSING", "gate": 0, "r": None,
                "reason": "нет отметки времени", "age_h": None}
    try:
        age_h = max(0.0, (now - ts).total_seconds()) / 3600.0
    except TypeError:
        return {"status": "UNAVAILABLE", "gate": 0, "r": None,
                "reason": "некорректное время", "age_h": None}
    if age_h > max_age_h:
        return {"status": "STALE", "gate": 0, "r": 0.0,
                "reason": "STALE (возраст %.1f ч > %.1f ч)" % (age_h, max_age_h),
                "age_h": round(age_h, 1)}
    return {"status": "FRESH", "gate": 1,
            "r": _clamp(1.0 - age_h / max_age_h, 0.0, 1.0),
            "reason": "", "age_h": round(age_h, 1)}


def quality_factor(status, complete):
    """Spec §3.2 map: FRESH+complete=1.0, FRESH+incomplete=0.75,
    INCOMPLETE/STALE=0.5, MISSING/UNAVAILABLE=0.0."""
    if status == "FRESH":
        return 1.0 if complete else 0.75
    if status in ("INCOMPLETE", "STALE"):
        return 0.5
    return 0.0


def score_factors(factor_values, weights=None):
    """S = sum(w*r) over available factors; C = sum(w) over available.

    Missing factors contribute 0 and are NOT renormalized; gate is applied by
    the caller: RankScore = 100 * S * gate.
    """
    weights = weights or WEIGHTS
    s = 0.0
    confidence = 0.0
    contributions = []
    for code in FACTOR_ORDER:
        w = weights[code]
        r = factor_values.get(code)
        if r is None:
            contributions.append({"code": code, "weight": w, "r": None,
                                  "contribution": 0.0})
            continue
        r = _clamp(float(r), 0.0, 1.0)
        s += w * r
        confidence += w
        contributions.append({"code": code, "weight": w, "r": r,
                              "contribution": w * r})
    return {"s": s, "c": confidence, "contributions": contributions}


# --------------------------------------------------------------------------
# Data loading (SELECT only)
# --------------------------------------------------------------------------

def _liquidity_raw_for(symbol, pair_cache, query_cache):
    key = symbol.lower()
    if key in query_cache:
        return query_cache[key]
    if key not in pair_cache:
        pair_cache[key] = _safe(lambda: TradingPair.objects.filter(
            symbol__iexact=symbol).order_by("id").first(), None, "pair:" + symbol)
    pair = pair_cache[key]
    if pair is None:
        query_cache[key] = None
        return None
    row = _safe(lambda: Candle.objects.filter(
        pair=pair, timeframe="1d").order_by("-timestamp")
        .values_list("close", "volume").first(), None, "liq:" + symbol)
    if not row:
        query_cache[key] = None
        return None
    close, volume = _num(row[0]), _num(row[1])
    if close is None or volume is None or close < 0 or volume < 0:
        query_cache[key] = None
        return None
    query_cache[key] = round(close * volume, 2)
    return query_cache[key]


def _candle_stats_for(symbol, pair_cache, stats_cache):
    key = symbol.lower()
    if key in stats_cache:
        return stats_cache[key]
    if key not in pair_cache:
        pair_cache[key] = _safe(lambda: TradingPair.objects.filter(
            symbol__iexact=symbol).order_by("id").first(), None, "pair:" + symbol)
    pair = pair_cache[key]
    out = {"found": False, "bars": 0, "last_ts": None,
           "volatility_pct": None, "volume_spike_ratio": None,
           "volume_spike": False, "flags": []}
    if pair is None:
        stats_cache[key] = out
        return out
    rows = _safe(lambda: list(
        Candle.objects.filter(pair=pair, timeframe="1h")
        .order_by("-timestamp").values_list("timestamp", "close", "volume")[:200]),
        None, "candles:" + symbol)
    if not rows:
        stats_cache[key] = out
        return out
    rows.reverse()
    out["found"] = True
    out["bars"] = len(rows)
    out["last_ts"] = rows[-1][0]
    closes = [_num(r[1]) for r in rows]
    volumes = [_num(r[2]) for r in rows]
    returns = []
    for a, b in zip(closes, closes[1:]):
        if a and b and a > 0:
            returns.append(abs((b / a - 1.0) * 100.0))
    if returns:
        out["volatility_pct"] = round(sum(returns) / len(returns), 3)
    if len(volumes) >= 30:
        prev = [v for v in volumes[:-24] if v is not None]
        last24 = [v for v in volumes[-24:] if v is not None]
        if prev and last24:
            med = median(prev)
            if med > 0:
                ratio = round(max(last24) / med, 2)
                out["volume_spike_ratio"] = ratio
                if ratio >= VOLUME_SPIKE_RATIO:
                    out["volume_spike"] = True
                    out["flags"].append("volume_spike")
    stats_cache[key] = out
    return out


def _fresh_move_directions(now):
    """Read fresh MoveEvent directions (UP->LONG, DOWN->SHORT) for confirmation."""
    rows = _safe(lambda: list(
        MoveEvent.objects.filter(
            alerted_at__gte=now - STALE_AFTER).order_by("-alerted_at")
        .values_list("symbol", "evidence")[:500]), None, "moves")
    out = defaultdict(set)
    if not rows:
        return out
    for symbol, evidence in rows:
        ev = _as_dict(evidence)
        m = PRICE_RE.search(str(ev.get("reason") or ""))
        if not m:
            continue
        direction = "LONG" if not m.group(1).startswith("-") else "SHORT"
        out[symbol.lower()].add(direction)
    return out


def _carry_candidates(now, notes):
    out = []
    latest = _safe(lambda: CarrySnapshot.objects.aggregate(
        m=Max("timestamp"))["m"], None, "carry:latest")
    if latest is None:
        notes.append("CarrySnapshot: данных нет")
        return out
    rows = _safe(lambda: list(
        CarrySnapshot.objects.filter(timestamp=latest)
        .select_related("pair", "pair__exchange")
        .order_by("-is_actionable", "-net_apr_pct")), None, "carry:rows")
    if rows is None:
        notes.append("CarrySnapshot: UNAVAILABLE (ошибка чтения)")
        return out
    for c in rows:
        pair = c.pair
        sym = pair.symbol if pair is not None else "—"
        exch = (pair.exchange.exchange_id
                if pair is not None and pair.exchange is not None else None)
        edge = _num(c.net_apr_pct)
        interval = int(c.interval_hours or 8)
        tf = "%dh" % interval
        ccy = _quote_ccy(sym)
        out.append({
            "row_id": "carry:%s:%s" % (c.pk, sym),
            "family": "carry", "source": "CarrySnapshot",
            "symbol": sym, "exchange": exch,
            "direction": "SHORT PERP / LONG SPOT", "direction_key": "NEUTRAL",
            "timeframe": tf, "quote_ccy": ccy,
            "class_id": "carry | net_apr_pct | NEUTRAL | %s | %s" % (tf, ccy),
            "ts": c.timestamp, "max_age_h": 24.0,
            "edge_raw": edge,
            "edge_text": ("%s%% net APR" % edge) if edge is not None else "—",
            "complete": bool(sym != "—" and pair is not None and edge is not None),
            "metrics_text": "net APR %s%% · gross %s%% · actionable=%s" % (
                c.net_apr_pct, c.gross_apr_pct, bool(c.is_actionable)),
            "details_url": "/carry/",
            "actionable": bool(c.is_actionable),
        })
    return out


def _arbitrage_candidates(now, notes):
    out = []
    scan = _safe(lambda: ArbScan.objects.order_by("-created_at").first(), None,
                 "arb:scan")
    if scan is None:
        notes.append("ArbScan: данных нет")
        return out
    payload = scan.payload_json if isinstance(scan.payload_json, dict) else {}
    ts = scan.created_at
    for op in payload.get("price_opportunities") or []:
        if not isinstance(op, dict):
            continue
        sym = str(op.get("symbol") or "")
        if not sym:
            continue
        buy = str(op.get("buy_exchange") or "?")
        sell = str(op.get("sell_exchange") or "?")
        exch = "%s → %s" % (buy, sell)
        edge = _num(op.get("net_spread_pct"))
        ccy = _quote_ccy(sym)
        out.append({
            "row_id": "arb-price:%s:%s:%s" % (scan.pk, sym, exch),
            "family": "arbitrage", "source": "ArbScan (price)",
            "symbol": sym, "exchange": exch,
            "direction": "BUY %s → SELL %s" % (buy, sell),
            "direction_key": "NEUTRAL",
            "timeframe": "scan", "quote_ccy": ccy,
            "class_id": "arbitrage | net_spread_pct | NEUTRAL | scan | %s" % ccy,
            "ts": ts, "max_age_h": 24.0,
            "edge_raw": edge,
            "edge_text": ("%s%% net spread" % edge) if edge is not None else "—",
            "complete": edge is not None,
            "metrics_text": "net spread %s%% · gross %s%% · est profit $%s · actionable=%s" % (
                op.get("net_spread_pct"), op.get("gross_spread_pct"),
                op.get("est_profit_usd"), op.get("actionable")),
            "details_url": "/arbitrage/",
            "actionable": op.get("actionable") if isinstance(op.get("actionable"), bool) else None,
        })
    for op in payload.get("funding_opportunities") or []:
        if not isinstance(op, dict):
            continue
        sym = str(op.get("symbol") or "")
        if not sym:
            continue
        lng = str(op.get("long_exchange") or "?")
        sht = str(op.get("short_exchange") or "?")
        exch = "%s → %s" % (lng, sht)
        edge = _num(op.get("net_apr_pct"))
        ccy = _quote_ccy(sym)
        out.append({
            "row_id": "arb-funding:%s:%s:%s" % (scan.pk, sym, exch),
            "family": "arbitrage", "source": "ArbScan (funding)",
            "symbol": sym, "exchange": exch,
            "direction": "LONG %s / SHORT %s" % (lng, sht),
            "direction_key": "NEUTRAL",
            "timeframe": "scan", "quote_ccy": ccy,
            "class_id": "arbitrage | net_apr_pct | NEUTRAL | scan | %s" % ccy,
            "ts": ts, "max_age_h": 24.0,
            "edge_raw": edge,
            "edge_text": ("%s%% net APR" % edge) if edge is not None else "—",
            "complete": edge is not None,
            "metrics_text": "funding diff %s%% · gross APR %s%% · net APR %s%% · est profit $%s · actionable=%s" % (
                op.get("funding_diff_pct"), op.get("gross_apr_pct"),
                op.get("net_apr_pct"), op.get("est_profit_usd"),
                op.get("actionable")),
            "details_url": "/arbitrage/",
            "actionable": op.get("actionable") if isinstance(op.get("actionable"), bool) else None,
        })
    return out


def _cross_sectional_candidates(now, notes):
    out = []
    research_pairs = _safe(lambda: list(
        TradingPair.objects.filter(exchange__name__startswith="Research")
        .values_list("symbol", "exchange__exchange_id")), None, "cs:pairs")
    if research_pairs is None:
        notes.append("Cross-sectional: UNAVAILABLE (ошибка чтения Research-пар)")
        return out
    if not research_pairs:
        notes.append("Cross-sectional: нет Research-пар")
        return out
    ranking = _safe(lambda: CrossSectionalMomentumEngine.get_live_ranking(
        lookback_bars=CS_LOOKBACK, top_k=CS_TOP_K, timeframe=CS_TIMEFRAME),
        None, "cs:service")
    if not isinstance(ranking, dict):
        notes.append("Cross-sectional: сервис вернул ошибку/UNAVAILABLE")
        return out
    if not ranking.get("available"):
        notes.append("Cross-sectional: ranking.available=False (недостаточно данных)")
        return out
    exch_by_symbol = {sym: exch for sym, exch in research_pairs}
    ts = ranking.get("as_of")
    tf = ranking.get("timeframe") or CS_TIMEFRAME
    tf_h = 24.0 if tf == "1d" else 24.0
    max_age_h = max(24.0, 2.0 * tf_h)
    for bucket, direction in (("longs", "LONG"), ("shorts", "SHORT")):
        for item in ranking.get(bucket) or []:
            if not isinstance(item, dict):
                continue
            sym = str(item.get("symbol") or "")
            if not sym:
                continue
            raw_score = _num(item.get("score"))
            # short direction: more negative score = stronger short edge
            edge = raw_score if direction == "LONG" else (
                -raw_score if raw_score is not None else None)
            ccy = _quote_ccy(sym)
            out.append({
                "row_id": "cs:%s:%s:%s" % (direction, sym, ranking.get("as_of")),
                "family": "cross_sectional",
                "source": "CrossSectionalMomentumEngine",
                "symbol": sym, "exchange": exch_by_symbol.get(sym),
                "direction": direction, "direction_key": direction,
                "timeframe": tf, "quote_ccy": ccy,
                "class_id": "cross_sectional | score | %s | %s | %s" % (
                    direction, tf, ccy),
                "ts": ts, "max_age_h": max_age_h,
                "edge_raw": edge,
                "edge_text": ("score %s → edge %s" % (raw_score, round(edge, 2))
                              if edge is not None else "—"),
                "complete": raw_score is not None and item.get("return_pct") is not None,
                "metrics_text": "score %s · return %s%% · vol %s%% · funding %s%%" % (
                    item.get("score"), item.get("return_pct"),
                    item.get("vol_pct"), item.get("funding_pct")),
                "details_url": "/research/",
                "actionable": None,
            })
    return out


# --------------------------------------------------------------------------
# Factor assembly and scoring
# --------------------------------------------------------------------------

def _factor(code, r, raw_text="", reason="", weights=None):
    weights = weights or WEIGHTS
    r_ok = r is not None
    return {
        "code": code, "label": FACTOR_LABELS[code], "weight": weights[code],
        "r": None if not r_ok else round(_clamp(float(r), 0.0, 1.0), 4),
        "r_text": ("%.3f" % _clamp(float(r), 0.0, 1.0)) if r_ok else "UNAVAILABLE",
        "raw_text": raw_text or "", "available": r_ok,
        "reason": "" if r_ok else (reason or "недоступно"),
        "badge": "ds-badge-long" if r_ok and float(r) >= 0.5 else (
            "ds-badge-warn" if r_ok else "ds-badge-muted"),
    }


def _build_records(now, notes):
    records = []
    records.extend(_carry_candidates(now, notes))
    records.extend(_arbitrage_candidates(now, notes))
    records.extend(_cross_sectional_candidates(now, notes))
    return records


def build_ranking(now=None, weights=None, profile_info=None):
    """Build the full read-only ranking preview (pure DB reads)."""
    now = now or timezone.now()
    if weights is None:
        weights, profile_info = config_profiles.get_active_ranking_weights()
    else:
        weights = {c: float(weights[c]) for c in FACTOR_ORDER}
        profile_info = profile_info or {
            "source": "explicit", "active": False, "version": None,
            "profile_id": None, "hash": None, "note": "",
            "table_available": True, "errors": [],
        }
    notes = []
    records = _build_records(now, notes)

    # freshness/quality/gate per record
    for rec in records:
        fr = freshness_factor(rec.get("ts"), now, rec.get("max_age_h") or 24.0)
        rec["freshness_status"] = fr["status"]
        rec["age_h"] = fr["age_h"]
        rec["ts_text"] = _fmt_ts(rec.get("ts"))
        rec["freshness_factor"] = fr["r"]
        rec["freshness_reason"] = fr["reason"]
        rec["quality_raw"] = quality_factor(fr["status"], bool(rec.get("complete")))
        rec["gate"] = 1 if fr["gate"] else 0
        rec["gate_reason"] = "OK" if rec["gate"] else (
            fr["status"] if fr["status"] in ("STALE", "MISSING", "UNAVAILABLE")
            else "GATED")

    event_flags = _safe(lambda: asset_flags_by_symbol(now), None, "asset-flags")
    now_utc = (
        now.astimezone(dt_timezone.utc)
        if getattr(now, "tzinfo", None) is not None
        else now.replace(tzinfo=dt_timezone.utc)
    )
    system_health_res = _safe(
        lambda: collect_system_health(evaluation_time=now_utc),
        None, "system-health",
    )
    pair_cache, liq_cache, stats_cache = {}, {}, {}
    regime_cache, risk_v1_cache = {}, {}

    def _pair_for(sym):
        k = sym.lower()
        if k not in pair_cache:
            pair_cache[k] = _safe(lambda: TradingPair.objects.filter(
                symbol__iexact=sym).order_by("id").first(), None, "pair:" + sym)
        return pair_cache[k]

    def _regime_for(sym):
        k = sym.lower()
        if k not in regime_cache:
            pair = _pair_for(sym)
            if pair is None:
                regime_cache[k] = None
            else:
                regime_cache[k] = _safe(
                    lambda: load_regime_assessment(
                        pair, timeframe="1h", evaluation_time=now_utc,
                    ),
                    None, "regime:" + sym,
                )
        return regime_cache[k]

    def _risk_v1_for(sym):
        k = sym.lower()
        if k not in risk_v1_cache:
            pair = _pair_for(sym)
            if pair is None:
                risk_v1_cache[k] = None
            else:
                risk_v1_cache[k] = _safe(
                    lambda: load_asset_risk_assessment(
                        pair, evaluation_time=now_utc,
                    ),
                    None, "risk_v1:" + sym,
                )
        return risk_v1_cache[k]

    # confirmation families (fresh sources only, same symbol + direction)
    families = defaultdict(set)
    for rec in records:
        if rec["freshness_status"] == "FRESH":
            families[(rec["symbol"].lower(), rec["direction_key"])].add(rec["family"])
    fresh_moves = _fresh_move_directions(now)
    for sym_l, dirs in fresh_moves.items():
        for d in dirs:
            families[(sym_l, d)].add("move_event")

    # group by comparable class
    groups = defaultdict(list)
    for rec in records:
        groups[rec["class_id"]].append(rec)

    all_rows = []
    class_rows = []
    for class_id in sorted(groups):
        cohort = groups[class_id]
        # raw values needed for percentile factors
        for rec in cohort:
            sym = rec["symbol"]
            liq = _liquidity_raw_for(sym, pair_cache, liq_cache)
            rec["liquidity_raw"] = (math.log10(1.0 + max(liq, 0.0))
                                    if liq is not None else None)
            rec["liquidity_proxy_usd"] = liq
            stats = _candle_stats_for(sym, pair_cache, stats_cache)
            rec["candle_stats"] = stats
            rec["volatility_raw"] = stats.get("volatility_pct")

        edge_map = percentile_normalize(cohort, "edge_raw")
        liq_map = percentile_normalize(cohort, "liquidity_raw")
        vol_map = percentile_normalize(cohort, "volatility_raw")

        for rec in cohort:
            rid = rec["row_id"]
            stats = rec["candle_stats"]
            family = rec["family"]

            # manipulation risk (heuristic flags only, never a confirmed fact)
            has_events = (event_flags is not None
                          and rec["symbol"] in event_flags)
            has_candles = bool(stats.get("found"))
            if not has_events and not has_candles:
                manip_r = None
                manip_raw = "нет данных MoveEvent/Candle"
                manip_reason = "нет данных для оценки"
                manip_flags = []
            else:
                manip_flags = []
                for f in (event_flags or {}).get(rec["symbol"], []):
                    code = f.get("code") if isinstance(f, dict) else f
                    if code and code not in manip_flags:
                        manip_flags.append(str(code))
                manip_flags += [f for f in stats.get("flags", [])
                                if f not in manip_flags]
                k = len(manip_flags)
                manip_r = _clamp(1.0 - MANIP_PENALTY * k, 0.0, 1.0)
                manip_raw = "флаги: %s" % (
                    ", ".join(manip_flags) if manip_flags else "нет")
                manip_reason = ""

            # confirmation
            fams = families.get((rec["symbol"].lower(), rec["direction_key"]),
                                set())
            k_src = len(fams)
            confirm_r = min(1.0, max(k_src - 1, 0) / 2.0)
            confirm_raw = "k_src=%d (%s)" % (
                k_src, ", ".join(sorted(fams)) if fams else "—")

            reg_res = _regime_for(rec["symbol"])
            if (
                reg_res is not None
                and reg_res.state != REGIME_UNKNOWN
                and reg_res.confidence is not None
            ):
                regime_r = (
                    round(0.5 * reg_res.confidence, 4)
                    if reg_res.state == REGIME_MIXED
                    else round(reg_res.confidence, 4)
                )
                regime_raw = "%s (conf=%.2f)" % (reg_res.state, reg_res.confidence)
                regime_reason = ""
            else:
                regime_r = None
                regime_raw = "—"
                regime_reason = (
                    "режим UNKNOWN (%s)" % ", ".join(reg_res.reasons)
                    if reg_res is not None and reg_res.reasons
                    else "regime-слой отсутствует (не подменяется)"
                )

            risk_v1 = _risk_v1_for(rec["symbol"])
            risk_v1_dict = risk_v1.to_dict() if risk_v1 is not None else None
            confirmed_risk_blocked = bool(
                risk_v1 is not None and risk_v1.risk_level == RISK_CONFIRMED
            )

            factors = {
                "edge": _factor("edge", edge_map.get(rid),
                                rec.get("edge_text", ""),
                                "когорта < %d или нет значения" % N_MIN,
                                weights=weights),
                "data_quality": _factor(
                    "data_quality", rec["quality_raw"],
                    "status=%s, complete=%s" % (
                        rec["freshness_status"], rec["complete"]),
                    "источник MISSING/UNAVAILABLE", weights=weights),
                "freshness": _factor(
                    "freshness", rec["freshness_factor"],
                    "age=%s ч" % rec["age_h"],
                    rec["freshness_reason"] or "нет отметки времени",
                    weights=weights),
                "liquidity": _factor(
                    "liquidity", liq_map.get(rid),
                    ("$%s" % format(rec["liquidity_proxy_usd"], ",.0f"))
                    if rec.get("liquidity_proxy_usd") is not None else "—",
                    "когорта < %d или нет данных Candle 1d" % N_MIN,
                    weights=weights),
                "volatility": _factor(
                    "volatility",
                    (None if family == "cross_sectional" else
                     ((1.0 - vol_map[rid])
                      if (vol_map.get(rid) is not None) else None)),
                    ("%s%%" % stats.get("volatility_pct")
                     if stats.get("volatility_pct") is not None else "—"),
                    ("направление фактора для класса не утверждено"
                     if family == "cross_sectional"
                     else "когорта < %d или нет 1h свечей" % N_MIN),
                    weights=weights),
                "market_regime": _factor(
                    "market_regime", regime_r, regime_raw,
                    regime_reason, weights=weights),
                "manipulation_risk": _factor(
                    "manipulation_risk", manip_r, manip_raw, manip_reason,
                    weights=weights),
                "confirmation": _factor(
                    "confirmation", confirm_r, confirm_raw, "",
                    weights=weights),
            }
            sc = score_factors({c: f["r"] for c, f in factors.items()},
                               weights=weights)
            s_val, c_val = sc["s"], sc["c"]
            gate = 0 if confirmed_risk_blocked else rec["gate"]
            if confirmed_risk_blocked:
                rec["gate"] = 0
                rec["gate_reason"] = "CONFIRMED_ASSET_RISK"
            rank_score = 100.0 * s_val * gate
            signal_data_state = classify_signal_data_state(
                has_signal=True,
                data_state=(
                    "FRESH"
                    if rec["freshness_status"] == "FRESH" and rec.get("complete")
                    else ("INCOMPLETE" if rec["freshness_status"] == "FRESH"
                          else rec["freshness_status"])
                ),
                filtered_out=(gate == 0),
            )
            rec.update({
                "factors": factors,
                "factor_order": FACTOR_ORDER,
                "s": round(s_val, 6), "s_text": "%.4f" % s_val,
                "c": round(c_val, 6), "c_text": "%.4f" % c_val,
                "rank_score": round(rank_score, 2),
                "opportunity_score": round(rank_score, 2),
                "execution_readiness": "NOT_EVALUATED_BY_RANKING",
                "signal_data_state": signal_data_state,
                "regime_assessment": reg_res.to_dict() if reg_res is not None else None,
                "asset_risk_v1": risk_v1_dict,
                "rank_score_text": "%.2f" % rank_score,
                "contributions": sc["contributions"],
                "confirmation_sources": sorted(fams),
                "manipulation_flags": manip_flags,
                "family_label": FAMILY_LABELS.get(family, family),
            })
            all_rows.append(rec)

        active = [r for r in cohort if r["gate"] == 1]
        historical = [r for r in cohort if r["gate"] != 1]
        active.sort(key=lambda r: (-r["rank_score"], -r["c"],
                                   -(r["ts"].timestamp() if r.get("ts") else 0.0),
                                   r["symbol"], r["row_id"]))
        historical.sort(key=lambda r: (r["symbol"], r["row_id"]))
        class_rows.append({
            "class_id": class_id,
            "family": cohort[0]["family"] if cohort else "",
            "family_label": FAMILY_LABELS.get(
                cohort[0]["family"] if cohort else "", ""),
            "total": len(cohort),
            "active_count": len(active),
            "historical_count": len(historical),
            "cohort_below_min": len(cohort) < N_MIN,
            "active": active,
            "historical": historical,
        })

    active_total = sum(1 for r in all_rows if r["gate"] == 1)
    historical_total = len(all_rows) - active_total
    weights_rows = [
        {"code": c, "label": FACTOR_LABELS[c], "weight": weights[c],
         "weight_text": "%.2f" % weights[c]}
        for c in FACTOR_ORDER
    ]
    return {
        "formula_version": FORMULA_VERSION,
        "v1_contract": RANKING_V1_CONTRACT,
        "system_health": (
            system_health_res.to_dict()
            if system_health_res is not None
            else {"state": "UNAVAILABLE", "ranking_is_current": False}
        ),
        "ranking_is_current": (
            bool(system_health_res.ranking_is_current)
            if system_health_res is not None
            else False
        ),
        "as_of": now, "as_of_text": _fmt_ts(now),
        "n_min": N_MIN,
        "weights": weights,
        "weights_rows": weights_rows,
        "weights_sum": round(sum(weights.values()), 6),
        "profile_info": profile_info,
        "factor_order": FACTOR_ORDER,
        "classes": class_rows,
        "candidates_total": len(all_rows),
        "active_total": active_total,
        "historical_total": historical_total,
        "classes_total": len(class_rows),
        "notes": notes,
        "source_notes": SOURCE_NOTES,
        "rows": all_rows,
    }


@login_required
@require_GET
def opportunity_ranking_view(request):
    """Unified Opportunity Ranking preview: read-only staff page, GET only."""
    if not request.user.is_staff:
        raise PermissionDenied("Opportunity Ranking доступен только staff.")
    data = build_ranking(timezone.now())
    context = {"nav_active": "opportunity_ranking", **data}
    return render(request, "opportunity_ranking.html", context)
