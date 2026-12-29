"""Asset Risk research view (E-v0) - read-only staff page (GET only).

Safe research contour for scam / rug / honeypot risk assessment.

Important boundaries:
  * NO external APIs, NO on-chain / contract / holder / pool sources: those
    confirmation channels are reported as UNAVAILABLE. Hence there are zero
    CONFIRMED signs in v0 - that is NOT a statement that an asset is safe.
  * Existing market-data heuristics (MoveEvent evidence, Candle OHLCV) can only
    produce SUSPICIOUS SIGNS with explicit thresholds. A heuristic is never
    presented as a confirmed fact.
  * Missing data is NO_DATA, absence of flags with no confirmation sources is
    INSUFFICIENT_EVIDENCE. Neither is rendered as "safe" or as a fake zero.
  * Only SELECT queries over existing models; no writes, no scheduler/scanner/
    collector calls, no new models/migrations.
"""
import json
import logging
from datetime import timedelta
from statistics import median

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Max
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.exchanges.models import TradingPair
from apps.market_data.liquidity_hunter.models import LiquidityHunterEvent
from apps.market_data.models import (
    Candle,
    MoveBookSnapshot,
    MoveEvent,
    MoveFeatureSnapshot,
)

logger = logging.getLogger(__name__)

STALE_AFTER = timedelta(hours=24)

# Documented presentation thresholds (research heuristics, NOT proof).
THIN_DEPTH_USD = 5000.0
LOW_TURNOVER_USD = 250000.0
WIDE_SPREAD_BPS = 30.0          # agrees with pre_pump DEFAULT_THRESHOLDS spread_bps_max
DEEP_DRAWDOWN_PCT = -5.0
PUMP_PEAK_PCT = 5.0
PUMP_DRAWDOWN_PCT = -3.0
VOLUME_SPIKE_RATIO = 5.0

CANDLE_TIMEFRAME = "1h"
CANDLE_WINDOW = 200
ASSET_LIMIT = 50
MOVE_SCAN_CAP = 5000

CATEGORY_INFO = {
    "CONFIRMED": ("подтверждённые признаки", "ds-badge-short"),
    "SUSPICIOUS": ("подозрительные признаки (эвристика)", "ds-badge-warn"),
    "INSUFFICIENT_EVIDENCE": ("недостаточно доказательств", "ds-badge-muted"),
    "NO_DATA": ("нет данных", "ds-badge-muted"),
    "UNAVAILABLE": ("UNAVAILABLE", "ds-badge-muted"),
}

STATUS_BADGE = {
    "FRESH": "ds-badge-long",
    "STALE": "ds-badge-warn",
    "MISSING": "ds-badge-short",
    "INCOMPLETE": "ds-badge-info",
    "UNAVAILABLE": "ds-badge-muted",
}

# Heuristic rule catalogue (the single source for thresholds and labels).
RULES = (
    {"code": "thin_depth", "label": "Тонкая ликвидность стакана",
     "threshold": "depth_usd < %s USD" % format(THIN_DEPTH_USD, ",.0f"),
     "source": "MoveEvent.evidence.depth_usd",
     "description": "Глубина стакана у цели ниже порога в момент события."},
    {"code": "low_turnover", "label": "Низкий оборот",
     "threshold": "turnover < %s USD" % format(LOW_TURNOVER_USD, ",.0f"),
     "source": "MoveEvent.evidence.quote.turnover",
     "description": "Суточный оборот инструмента в момент события ниже порога."},
    {"code": "wide_spread", "label": "Широкий спред",
     "threshold": "spread > %s bps" % format(WIDE_SPREAD_BPS, "g"),
     "source": "MoveEvent.evidence.spread",
     "description": "Относительный спред bid/ask в момент события выше порога."},
    {"code": "deep_drawdown", "label": "Глубокий откат после движения",
     "threshold": "drawdown <= %s%%" % format(DEEP_DRAWDOWN_PCT, "g"),
     "source": "MoveEvent.observation.drawdown",
     "description": "После сигнала цена откатывала глубже порога (историческое наблюдение)."},
    {"code": "pump_reversal", "label": "Рост с последующим откатом",
     "threshold": "peak >= +%s%% и drawdown <= %s%%" % (
         format(PUMP_PEAK_PCT, "g"), format(PUMP_DRAWDOWN_PCT, "g")),
     "source": "MoveEvent.observation.peak/drawdown",
     "description": "Движение дало существенный рост, затем заметный откат (похоже на импульс-разворот; не доказательство манипуляции)."},
    {"code": "volume_spike", "label": "Аномальный всплеск объёма",
     "threshold": "max volume / median >= %s (1h, последние 24 бара)" % format(
         VOLUME_SPIKE_RATIO, "g"),
     "source": "Candle.volume (1h)",
     "description": "Всплеск объёма относительно медианы предыдущих баров (детальная проверка по символу)."},
)
RULE_BY_CODE = {r["code"]: r for r in RULES}
EVENT_RULE_CODES = ("thin_depth", "low_turnover", "wide_spread",
                    "deep_drawdown", "pump_reversal")

CONFIRMED_SOURCES = (
    {"name": "Симуляция honeypot / контракт (buy-sell-transfer)",
     "storage": "внешний on-chain / контрактный источник",
     "note": "не подключён; внешние API не вызываются"},
    {"name": "Концентрация владения / адреса держателей",
     "storage": "on-chain holders / tokenomics",
     "note": "не подключён; данных в БД нет"},
    {"name": "Ликвидность пула DEX / lock LP",
     "storage": "DEX pool / lock registry",
     "note": "не подключён; данных в БД нет"},
    {"name": "Аудит контракта / права владельца (mint, blacklist, pause)",
     "storage": "contract source / verified ABI",
     "note": "не подключён; данных в БД нет"},
)


def _safe(fn, default=None, label=""):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - research panel must degrade
        logger.warning("Asset risk [%s] unavailable: %s", label, exc)
        return default


def _as_dict(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def _num(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v and abs(v) != float("inf") else None


def _fmt_ts(ts):
    if ts is None:
        return None
    try:
        return timezone.localtime(ts).strftime("%d.%m.%Y %H:%M")
    except Exception:  # noqa: BLE001
        return ts.strftime("%d.%m.%Y %H:%M")


def _age_hours(ts, now):
    if ts is None:
        return None
    try:
        return round(max(0.0, (now - ts).total_seconds()) / 3600.0, 1)
    except TypeError:
        return None


def _freshness(ts, now):
    if ts is None:
        return "MISSING"
    age = _age_hours(ts, now)
    if age is None:
        return "UNAVAILABLE"
    return "STALE" if age > STALE_AFTER.total_seconds() / 3600.0 else "FRESH"


def _money(value):
    if value is None:
        return "—"
    return "$%s" % format(value, ",.0f")


def _pct(value):
    if value is None:
        return "—"
    return "%s%%" % format(value, "g")


def _flag(code, value_text):
    rule = RULE_BY_CODE[code]
    return {
        "code": code, "label": rule["label"], "value": value_text,
        "threshold": rule["threshold"], "source": rule["source"],
        "description": rule["description"], "badge": "ds-badge-warn",
    }


def _assess(flags, has_data):
    """Return (code, label, badge) - never CONFIRMED in v0."""
    if flags:
        code = "SUSPICIOUS"
    elif not has_data:
        code = "NO_DATA"
    else:
        code = "INSUFFICIENT_EVIDENCE"
    label, badge = CATEGORY_INFO[code]
    return {"code": code, "label": label, "badge": badge}


def _aggregate_events(now):
    """Aggregate MoveEvent evidence/observation per symbol (SELECT only)."""
    total = _safe(lambda: MoveEvent.objects.count(), None, "events:count")
    rows = _safe(lambda: list(
        MoveEvent.objects.order_by("-alerted_at")
        .values_list("symbol", "alerted_at", "stage", "evidence",
                     "observation", "finished")[:MOVE_SCAN_CAP]),
        None, "events:rows")
    if rows is None:
        return None, total
    assets = {}
    finished = 0
    for symbol, alerted_at, stage, evidence, observation, is_finished in rows:
        if is_finished:
            finished += 1
        ev = _as_dict(evidence)
        obs = _as_dict(observation)
        quote = ev.get("quote") if isinstance(ev.get("quote"), dict) else {}
        a = assets.setdefault(symbol, {
            "symbol": symbol, "events": 0, "last_alert": None,
            "stages": {}, "finished": 0, "data_points": 0,
            "min_depth": None, "max_spread": None, "min_turnover": None,
            "max_peak": None, "min_drawdown": None,
            "hit": 0, "miss": 0,
        })
        a["events"] += 1
        if alerted_at is not None and (a["last_alert"] is None
                                       or alerted_at > a["last_alert"]):
            a["last_alert"] = alerted_at
        a["stages"][stage] = a["stages"].get(stage, 0) + 1
        if is_finished:
            a["finished"] += 1
        status = obs.get("status")
        if status == "hit":
            a["hit"] += 1
        elif status == "miss":
            a["miss"] += 1

        depth = _num(ev.get("depth_usd"))
        if depth is not None:
            a["data_points"] += 1
            a["min_depth"] = depth if a["min_depth"] is None else min(a["min_depth"], depth)
        spread = _num(ev.get("spread"))
        if spread is not None:
            a["data_points"] += 1
            a["max_spread"] = spread if a["max_spread"] is None else max(a["max_spread"], spread)
        turnover = _num(quote.get("turnover"))
        if turnover is not None:
            a["data_points"] += 1
            a["min_turnover"] = (turnover if a["min_turnover"] is None
                                 else min(a["min_turnover"], turnover))
        peak = _num(obs.get("peak"))
        if peak is not None:
            a["data_points"] += 1
            a["max_peak"] = peak if a["max_peak"] is None else max(a["max_peak"], peak)
        drawdown = _num(obs.get("drawdown"))
        if drawdown is not None:
            a["data_points"] += 1
            a["min_drawdown"] = (drawdown if a["min_drawdown"] is None
                                 else min(a["min_drawdown"], drawdown))

    flag_counts = {code: 0 for code in EVENT_RULE_CODES}
    result = []
    for symbol, a in assets.items():
        flags = []
        if a["min_depth"] is not None and a["min_depth"] < THIN_DEPTH_USD:
            flags.append(_flag("thin_depth", _money(a["min_depth"])))
        if a["min_turnover"] is not None and a["min_turnover"] < LOW_TURNOVER_USD:
            flags.append(_flag("low_turnover", _money(a["min_turnover"])))
        if a["max_spread"] is not None and a["max_spread"] > WIDE_SPREAD_BPS:
            flags.append(_flag("wide_spread", "%s bps" % format(a["max_spread"], "g")))
        if a["min_drawdown"] is not None and a["min_drawdown"] <= DEEP_DRAWDOWN_PCT:
            flags.append(_flag("deep_drawdown", _pct(a["min_drawdown"])))
        if (a["max_peak"] is not None and a["min_drawdown"] is not None
                and a["max_peak"] >= PUMP_PEAK_PCT
                and a["min_drawdown"] <= PUMP_DRAWDOWN_PCT):
            flags.append(_flag("pump_reversal", "peak %s / drawdown %s" % (
                _pct(a["max_peak"]), _pct(a["min_drawdown"]))))
        for f in flags:
            flag_counts[f["code"]] += 1
        assessment = _assess(flags, a["data_points"] > 0)
        result.append({
            "symbol": symbol, "events": a["events"],
            "last_alert": a["last_alert"],
            "last_alert_text": _fmt_ts(a["last_alert"]),
            "age_hours": _age_hours(a["last_alert"], now),
            "freshness": _freshness(a["last_alert"], now),
            "finished": a["finished"], "hit": a["hit"], "miss": a["miss"],
            "min_depth": a["min_depth"], "min_depth_text": _money(a["min_depth"]),
            "max_spread": a["max_spread"],
            "max_spread_text": ("%s bps" % format(a["max_spread"], "g")
                                if a["max_spread"] is not None else "—"),
            "min_turnover": a["min_turnover"],
            "min_turnover_text": _money(a["min_turnover"]),
            "max_peak": a["max_peak"], "max_peak_text": _pct(a["max_peak"]),
            "min_drawdown": a["min_drawdown"],
            "min_drawdown_text": _pct(a["min_drawdown"]),
            "flags": flags, "flag_count": len(flags),
            "assessment": assessment,
        })
    result.sort(key=lambda r: (-r["flag_count"], -r["events"], r["symbol"]))
    meta = {"total": total, "loaded": len(rows), "finished": finished,
            "truncated": bool(total is not None and total > len(rows)),
            "flag_counts": flag_counts}
    return {"assets": result, "meta": meta}, total


def _sources(now, events_meta):
    """Availability of existing data sources and external confirmation."""
    rows = []
    # MoveEvent evidence + outcomes
    total = events_meta.get("total") if events_meta else None
    last = _safe(lambda: MoveEvent.objects.aggregate(
        last=Max("alerted_at"))["last"], None, "events:last")
    if total is None:
        rows.append({"name": "MoveEvent (evidence + observation)",
                     "status": "UNAVAILABLE", "badge": STATUS_BADGE["UNAVAILABLE"],
                     "rows_text": "—", "last_text": "—", "note": "ошибка чтения"})
    elif total == 0:
        rows.append({"name": "MoveEvent (evidence + observation)",
                     "status": "MISSING", "badge": STATUS_BADGE["MISSING"],
                     "rows_text": "строк: 0", "last_text": "—",
                     "note": "событий нет — оценки активов отсутствуют"})
    else:
        st = _freshness(last, now)
        rows.append({"name": "MoveEvent (evidence + observation)",
                     "status": st, "badge": STATUS_BADGE.get(st, "ds-badge-muted"),
                     "rows_text": "строк: %s" % total,
                     "last_text": _fmt_ts(last) or "—",
                     "note": "спред, глубина, оборот, исход наблюдения (эвристики)"})

    for label, model in (
        ("MoveBookSnapshot", MoveBookSnapshot),
        ("MoveFeatureSnapshot", MoveFeatureSnapshot),
        ("LiquidityHunterEvent", LiquidityHunterEvent),
    ):
        cnt = _safe(lambda m=model: m.objects.count(), None, "cnt:" + label)
        if cnt is None:
            rows.append({"name": label, "status": "UNAVAILABLE",
                         "badge": STATUS_BADGE["UNAVAILABLE"], "rows_text": "—",
                         "last_text": "—", "note": "ошибка чтения"})
        elif cnt == 0:
            rows.append({"name": label, "status": "MISSING",
                         "badge": STATUS_BADGE["MISSING"], "rows_text": "строк: 0",
                         "last_text": "—", "note": "модуль не подключён к сбору"})
        else:
            rows.append({"name": label, "status": "FRESH",
                         "badge": "ds-badge-info", "rows_text": "строк: %s" % cnt,
                         "last_text": "—", "note": "данные есть (используются отдельно)"})

    candle = _safe(lambda: Candle.objects.aggregate(
        rows=Count("id"), last=Max("timestamp")), None, "candles")
    if candle is None:
        rows.append({"name": "Candle (OHLCV)", "status": "UNAVAILABLE",
                     "badge": STATUS_BADGE["UNAVAILABLE"], "rows_text": "—",
                     "last_text": "—", "note": "ошибка чтения"})
    elif not candle["rows"]:
        rows.append({"name": "Candle (OHLCV)", "status": "MISSING",
                     "badge": STATUS_BADGE["MISSING"], "rows_text": "строк: 0",
                     "last_text": "—", "note": "свечей нет"})
    else:
        st = _freshness(candle["last"], now)
        rows.append({"name": "Candle (OHLCV)", "status": st,
                     "badge": STATUS_BADGE.get(st, "ds-badge-muted"),
                     "rows_text": "строк: %s" % candle["rows"],
                     "last_text": _fmt_ts(candle["last"]) or "—",
                     "note": "используется для детальной проверки объёма/волатильности"})

    confirmed = []
    for src in CONFIRMED_SOURCES:
        confirmed.append({
            "name": src["name"], "storage": src["storage"], "note": src["note"],
            "status": "UNAVAILABLE", "badge": STATUS_BADGE["UNAVAILABLE"],
        })
    return rows, confirmed


def _candle_metrics(symbol, now):
    """Per-symbol OHLCV metrics for the detail view (SELECT only)."""
    out = {"requested": True, "pair_found": False, "found": False,
           "symbol": symbol, "bars": 0, "message": "", "flags": [],
           "metrics": {}, "stale": None, "freshness": "UNAVAILABLE"}
    pair = _safe(lambda: TradingPair.objects.filter(
        symbol__iexact=symbol).order_by("id").first(), None, "detail:pair")
    if pair is None:
        out["message"] = "Инструмент не найден в TradingPair."
        return out
    out["pair_found"] = True
    rows = _safe(lambda: list(
        Candle.objects.filter(pair=pair, timeframe=CANDLE_TIMEFRAME)
        .order_by("-timestamp").values_list("timestamp", "close", "volume")[:CANDLE_WINDOW]),
        None, "detail:candles")
    if rows is None:
        out["message"] = "Ошибка чтения свечей."
        out["freshness"] = "UNAVAILABLE"
        return out
    rows.reverse()
    out["bars"] = len(rows)
    if not rows:
        out["message"] = "Свечей %s по инструменту нет — недостаточно данных." % CANDLE_TIMEFRAME
        out["freshness"] = "MISSING"
        return out
    out["found"] = True
    last_ts = rows[-1][0]
    age = _age_hours(last_ts, now)
    out["last_text"] = _fmt_ts(last_ts)
    out["age_hours"] = age
    out["freshness"] = _freshness(last_ts, now)
    out["stale"] = out["freshness"] == "STALE"

    closes = [_num(r[1]) for r in rows]
    volumes = [_num(r[2]) for r in rows]
    returns = []
    for a, b in zip(closes, closes[1:]):
        if a and b and a > 0:
            returns.append(abs((b / a - 1.0) * 100.0))
    volatility = round(sum(returns) / len(returns), 3) if returns else None
    # max peak-to-trough decline on close series
    max_dd = None
    peak = None
    for c in closes:
        if c is None:
            continue
        peak = c if peak is None else max(peak, c)
        if peak and peak > 0:
            dd = (c / peak - 1.0) * 100.0
            max_dd = dd if max_dd is None else min(max_dd, dd)
    # volume spike: last 24 bars max vs median of preceding bars
    spike_ratio = None
    if len(volumes) >= 30:
        prev = [v for v in volumes[:-24] if v is not None]
        last24 = [v for v in volumes[-24:] if v is not None]
        if prev and last24:
            med = median(prev)
            if med > 0:
                spike_ratio = round(max(last24) / med, 2)
    out["metrics"] = {
        "volatility": volatility, "volatility_text": _pct(volatility),
        "max_drawdown": max_dd, "max_drawdown_text": _pct(
            round(max_dd, 2) if max_dd is not None else None),
        "volume_spike_ratio": spike_ratio,
        "volume_spike_text": ("%sx" % format(spike_ratio, "g")
                              if spike_ratio is not None else "—"),
    }
    if spike_ratio is not None and spike_ratio >= VOLUME_SPIKE_RATIO:
        out["flags"].append(_flag("volume_spike", "%sx" % format(spike_ratio, "g")))
    if out["freshness"] == "STALE":
        out["message"] = "Данные свечей устарели (порог 24 ч) — оценка историческая."
    elif not out["flags"]:
        out["message"] = "Эвристических флагов по свечам нет; это не доказывает безопасность."
    else:
        out["message"] = "Обнаружены подозрительные признаки (эвристика, не подтверждение)."
    return out


def _parse_filters(request):
    symbol = (request.GET.get("symbol") or "").strip()[:64]
    category = (request.GET.get("category") or "").strip().upper()[:24]
    if category not in ("SUSPICIOUS", "INSUFFICIENT_EVIDENCE", "NO_DATA"):
        category = ""
    return {"symbol": symbol, "category": category}


def asset_flags_by_symbol(now=None):
    """Public read-only map {symbol: [heuristic flags]} for other research pages."""
    now = now or timezone.now()
    agg, _total = _aggregate_events(now)
    if agg is None:
        return None
    return {a["symbol"]: a["flags"] for a in agg["assets"]}


@login_required
@require_GET
def asset_risk_view(request):
    """Asset Risk research contour: read-only staff page, GET only."""
    if not request.user.is_staff:
        raise PermissionDenied("Asset Risk доступен только staff.")
    now = timezone.now()
    agg, total = _aggregate_events(now)
    assets = agg["assets"] if agg else None
    events_meta = agg["meta"] if agg else None
    sources, confirmed_sources = _sources(now, events_meta)

    filters = _parse_filters(request)
    shown = list(assets or [])
    if filters["symbol"]:
        needle = filters["symbol"].lower()
        shown = [a for a in shown if needle in a["symbol"].lower()]
    if filters["category"]:
        shown = [a for a in shown
                 if a["assessment"]["code"] == filters["category"]]
    filtered_total = len(shown)
    truncated = filtered_total > ASSET_LIMIT
    shown = shown[:ASSET_LIMIT]

    counts = {"SUSPICIOUS": 0, "INSUFFICIENT_EVIDENCE": 0, "NO_DATA": 0,
              "CONFIRMED": 0}
    for a in (assets or []):
        code = a["assessment"]["code"]
        counts[code] = counts.get(code, 0) + 1
    flag_counts = {r["code"]: 0 for r in RULES}
    for a in (assets or []):
        for f in a["flags"]:
            flag_counts[f["code"]] = flag_counts.get(f["code"], 0) + 1

    rules = []
    for r in RULES:
        rules.append({
            "code": r["code"], "label": r["label"], "threshold": r["threshold"],
            "source": r["source"], "description": r["description"],
            "flagged": flag_counts.get(r["code"], 0),
            "scope": ("детальная проверка по символу"
                      if r["code"] == "volume_spike"
                      else "агрегировано по MoveEvent"),
        })

    detail = {"requested": bool(filters["symbol"]), "symbol": filters["symbol"]}
    if filters["symbol"]:
        asset = _safe(lambda: next(
            (a for a in (assets or [])
             if a["symbol"].lower() == filters["symbol"].lower()), None),
            None, "detail:asset")
        candles = _candle_metrics(filters["symbol"], now)
        detail_flags = list(asset["flags"]) if asset else []
        if candles["found"]:
            detail_flags.extend(candles["flags"])
            has_data = bool(asset) or candles["bars"] > 0
        else:
            has_data = bool(asset and asset["events"] > 0)
        assessment = _assess(detail_flags, has_data)
        detail.update({
            "asset": asset, "candles": candles, "flags": detail_flags,
            "assessment": assessment,
            "found": bool(asset) or candles["found"],
            "message": ("" if asset or candles["found"]
                        else "Инструмент не найден ни в MoveEvent, ни в TradingPair/Candle — нет данных."),
        })

    context = {
        "nav_active": "asset_risk",
        "filters": filters,
        "assets": shown if assets is not None else None,
        "assets_error": assets is None,
        "assets_truncated": truncated,
        "assets_filtered_total": filtered_total,
        "assets_shown": len(shown),
        "assets_limit": ASSET_LIMIT,
        "counts": counts,
        "flags_total": sum(flag_counts.values()),
        "events_total": total,
        "events_meta": events_meta,
        "rules": rules,
        "sources": sources,
        "confirmed_sources": confirmed_sources,
        "confirmed_count": 0,
        "detail": detail,
        "stale_after_hours": int(STALE_AFTER.total_seconds() // 3600),
        "thresholds": {
            "thin_depth": THIN_DEPTH_USD, "low_turnover": LOW_TURNOVER_USD,
            "wide_spread": WIDE_SPREAD_BPS, "deep_drawdown": DEEP_DRAWDOWN_PCT,
            "pump_peak": PUMP_PEAK_PCT, "pump_drawdown": PUMP_DRAWDOWN_PCT,
            "volume_spike": VOLUME_SPIKE_RATIO,
        },
    }
    return render(request, "asset_risk.html", context)
