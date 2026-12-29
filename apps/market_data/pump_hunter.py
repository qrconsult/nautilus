"""Pump Hunter research view - read-only staff page (GET only).

Built on existing data: MoveTracker (MoveEvent/MoveScan) outcomes and the
status of existing pump-detection components (pre_pump, order_flow, TradeFlow /
LocalOrderBook, LiquidityHunter). No writes, no scheduler/scanner/backtest calls.

The page separates notions explicitly:
  * обнаруженное движение      -> MoveEvent.stage == 'impulse'
  * потенциальный ранний сигнал -> MoveEvent.stage == 'early'
  * подтверждённое движение    -> observation.status == 'hit' (+5% within window)
  * исторический результат     -> finished events with an outcome status
"""
import json
import logging
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Max
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.exchanges.models import ExchangeAccount
from apps.market_data.liquidity_hunter.models import LiquidityHunterEvent
from apps.market_data.models import MoveEvent, MoveScan

logger = logging.getLogger(__name__)

STALE_AFTER = timedelta(hours=24)
EVENT_LIMIT = 25
EVENTS_SCAN_CAP = 2000

STAGE_INFO = {
    "early": ("потенциальный ранний сигнал", "ds-badge-info"),
    "impulse": ("обнаруженное движение", "ds-badge-warn"),
}
OUTCOME_INFO = {
    "hit": ("подтверждено (+5% в окне)", "ds-badge-long"),
    "miss": ("не подтверждено", "ds-badge-muted"),
    "thin": ("ликвидность ушла", "ds-badge-warn"),
    "missing": ("пропуск данных", "ds-badge-muted"),
    "none": ("в наблюдении / без исхода", "ds-badge-muted"),
}
OUTCOME_ORDER = ("hit", "miss", "thin", "missing", "none")
STAGE_ORDER = ("early", "impulse")
STATUS_BADGE = {"FRESH": "ds-badge-long", "STALE": "ds-badge-warn",
                "MISSING": "ds-badge-short", "UNAVAILABLE": "ds-badge-muted"}


def _safe(fn, default=None, label=""):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - research panel must degrade
        logger.warning("Pump Hunter [%s] unavailable: %s", label, exc)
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


def _fmt_ts(ts):
    if ts is None:
        return None
    try:
        return timezone.localtime(ts).strftime("%d.%m.%Y %H:%M")
    except Exception:  # noqa: BLE001
        return ts.strftime("%d.%m.%Y %H:%M")


def _freshness(ts, now):
    if ts is None:
        return {"status": "MISSING", "age_hours": None}
    try:
        age_h = max(0.0, (now - ts).total_seconds()) / 3600.0
    except TypeError:
        return {"status": "UNAVAILABLE", "age_hours": None}
    return {"status": "STALE" if age_h > STALE_AFTER.total_seconds() / 3600.0
            else "FRESH", "age_hours": round(age_h, 1)}


def _outcome_of(observation):
    obs = _as_dict(observation)
    st = obs.get("status")
    return st if st in OUTCOME_INFO else "none"


def _stats_and_components(now):
    """Aggregate MoveEvent outcomes + availability of pump-detection components."""
    rows = _safe(lambda: list(MoveEvent.objects.values_list(
        "stage", "finished", "observation", "control")), None, "moveevents")
    out = {"error": rows is None, "total": 0, "finished": 0,
           "by_stage": {s: 0 for s in STAGE_ORDER},
           "by_outcome": {o: 0 for o in OUTCOME_ORDER},
           "matrix": {s: {o: 0 for o in OUTCOME_ORDER} for s in STAGE_ORDER},
           "paired": 0, "obs_hits": 0, "control_hits": 0,
           "hit_seconds_avg": None, "hit_seconds_max": None}
    if rows is None:
        return out, None
    hit_secs = []
    for stage, finished, observation, control in rows:
        out["total"] += 1
        if finished:
            out["finished"] += 1
        obs = _as_dict(observation)
        ctl = _as_dict(control)
        outcome = _outcome_of(obs)
        if stage in out["by_stage"]:
            out["by_stage"][stage] += 1
            out["matrix"][stage][outcome] += 1
        out["by_outcome"][outcome] += 1
        if outcome == "hit":
            hs = obs.get("hit_seconds")
            if isinstance(hs, (int, float)):
                hit_secs.append(hs)
        if (finished and obs.get("status") in ("hit", "miss")
                and ctl.get("status") in ("hit", "miss")):
            out["paired"] += 1
            if obs.get("status") == "hit":
                out["obs_hits"] += 1
            if ctl.get("status") == "hit":
                out["control_hits"] += 1
    if hit_secs:
        out["hit_seconds_avg"] = round(sum(hit_secs) / len(hit_secs), 1)
        out["hit_seconds_max"] = round(max(hit_secs), 1)

    scan = _safe(lambda: MoveScan.objects.order_by("-seen_at").first(), None,
                 "movescan")
    scan_ts = getattr(scan, "seen_at", None)
    last_event = _safe(lambda: MoveEvent.objects.aggregate(
        last=Max("alerted_at")), None, "moveevent-last")
    last_event_ts = last_event["last"] if last_event else None
    mt_fresh = _freshness(scan_ts or last_event_ts, now)
    if out["total"] == 0:
        mt_status, mt_note = "MISSING", "MoveEvent пуст"
    else:
        mt_status = mt_fresh["status"]
        mt_note = "MoveEvent: %d; последний скан: %s" % (
            out["total"], _fmt_ts(scan_ts) or "—")

    lh = _safe(lambda: (
        LiquidityHunterEvent.objects.count(),
        LiquidityHunterEvent.objects.aggregate(last=Max("detected_at"))["last"]),
        None, "lh")
    if lh is None:
        lh_status, lh_note = "UNAVAILABLE", "ошибка чтения"
    elif lh[0] == 0:
        lh_status, lh_note = "MISSING", "0 записей; модуль не подключён"
    else:
        lh_status = _freshness(lh[1], now)["status"]
        lh_note = "%d событий; последнее: %s" % (lh[0], _fmt_ts(lh[1]))

    components = [
        {"name": "MoveTracker (MoveEvent / MoveScan)", "status": mt_status,
         "badge": STATUS_BADGE.get(mt_status, "ds-badge-muted"),
         "note": mt_note, "scan_at": _fmt_ts(scan_ts),
         "last_event_at": _fmt_ts(last_event_ts)},
        {"name": "Pre-pump (pre_pump.py)", "status": "UNAVAILABLE",
         "badge": STATUS_BADGE["UNAVAILABLE"],
         "note": "код есть, не подключён к сбору; данных в БД нет"},
        {"name": "Order-flow / CVD (order_flow.py, ORDER_FLOW_V1)",
         "status": "UNAVAILABLE", "badge": STATUS_BADGE["UNAVAILABLE"],
         "note": "код есть, не подключён; TradeFlow/LocalOrderBook — in-memory, не персистится"},
        {"name": "LiquidityHunter (LiquidityHunterEvent)", "status": lh_status,
         "badge": STATUS_BADGE.get(lh_status, "ds-badge-muted"),
         "note": lh_note},
    ]
    return out, components


def _parse_filters(request, exchange_options):
    def raw(name):
        return (request.GET.get(name) or "").strip()

    exchange = raw("exchange")[:64]
    if exchange not in exchange_options:
        exchange = ""
    stage = raw("stage")[:16]
    if stage not in STAGE_INFO:
        stage = ""
    outcome = raw("outcome")[:16]
    if outcome not in OUTCOME_INFO:
        outcome = ""
    return {"exchange": exchange, "symbol": raw("symbol")[:64],
            "stage": stage, "outcome": outcome}


def _events(filters, owned_ids, now):
    qs = (MoveEvent.objects.select_related("account")
          .order_by("-alerted_at", "-pk"))
    if filters["exchange"]:
        qs = qs.filter(account__exchange_id=filters["exchange"])
    if filters["symbol"]:
        qs = qs.filter(symbol__icontains=filters["symbol"])
    if filters["stage"]:
        qs = qs.filter(stage=filters["stage"])
    try:
        raw_events = list(qs[:EVENTS_SCAN_CAP])
    except Exception as exc:  # noqa: BLE001
        logger.warning("Pump Hunter [events] unavailable: %s", exc)
        return None, False, 0
    matched = []
    for ev in raw_events:
        obs = _as_dict(ev.observation)
        outcome = _outcome_of(obs)
        if filters["outcome"] and outcome != filters["outcome"]:
            continue
        matched.append((ev, obs, outcome))
    matched_total = len(matched)
    truncated = matched_total > EVENT_LIMIT
    rows = []
    for ev, obs, outcome in matched[:EVENT_LIMIT]:
        acc = ev.account
        owned = acc is not None and acc.pk in owned_ids
        details = (("/signals/?account_id=%d&fragment=moves#move-%d" % (acc.pk, ev.pk))
                   if owned else "/signals/")
        s_label, s_badge = STAGE_INFO.get(ev.stage, (ev.stage, "ds-badge-muted"))
        o_label, o_badge = OUTCOME_INFO.get(outcome, OUTCOME_INFO["none"])
        rows.append({
            "id": ev.pk, "symbol": ev.symbol,
            "exchange": acc.exchange_id if acc is not None else None,
            "alerted_at": ev.alerted_at,
            "stage": ev.stage, "stage_label": s_label, "stage_badge": s_badge,
            "outcome": outcome, "outcome_label": o_label,
            "outcome_badge": o_badge,
            "finished": bool(ev.finished),
            "hit_seconds": obs.get("hit_seconds"),
            "peak": obs.get("peak"),
            "drawdown": obs.get("drawdown"),
            "details_url": details,
        })
    return rows, truncated, matched_total


@login_required
@require_GET
def pump_hunter_view(request):
    """Pump Hunter research page: read-only staff view, GET only."""
    if not request.user.is_staff:
        raise PermissionDenied("Pump Hunter доступен только staff.")
    now = timezone.now()
    accounts = _safe(lambda: list(
        ExchangeAccount.objects.filter(user=request.user).order_by("id")), [],
        "accounts")
    account = accounts[0] if accounts else None
    owned_ids = {a.pk for a in accounts}
    exchange_options = _safe(lambda: sorted({
        x for x in ExchangeAccount.objects.values_list("exchange_id", flat=True).distinct() if x
    }), [], "opt:exchanges")
    filters = _parse_filters(request, exchange_options)
    stats, components = _stats_and_components(now)
    events, truncated, matched_total = _events(filters, owned_ids, now)

    context = {
        "nav_active": "pump_hunter",
        "account": account,
        "filters": filters,
        "exchange_options": exchange_options,
        "stage_filter_options": [("", "Все")] + [
            (k, v[0]) for k, v in STAGE_INFO.items()],
        "outcome_filter_options": [("", "Все")] + [
            (k, v[0]) for k, v in OUTCOME_INFO.items()],
        "stats": stats,
        "matrix_rows": [{
            "stage": s, "label": STAGE_INFO[s][0],
            "cells": [stats["matrix"][s][o] for o in OUTCOME_ORDER],
            "total": stats["by_stage"][s],
        } for s in STAGE_ORDER],
        "components": components,
        "events": events,
        "events_error": events is None,
        "events_truncated": truncated,
        "events_matched": matched_total,
        "events_shown": len(events or []),
        "event_limit": EVENT_LIMIT,
        "stale_after_hours": int(STALE_AFTER.total_seconds() // 3600),
    }
    return render(request, "pump_hunter.html", context)
