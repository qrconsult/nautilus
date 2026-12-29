"""Market Data Reliability Dashboard v1.1 - read-only staff page (GET only).

Status taxonomy: FRESH / STALE / MISSING / INCOMPLETE / UNAVAILABLE.

Only SELECT queries over existing models are used.  There are no scheduler,
scanner, collector or provider calls, no writes and no automatic data repair.
All freshness/age calculations use timezone-aware UTC; display timestamps are UTC.
"""
import logging
import math
import re
from datetime import datetime, timedelta, timezone as dt_timezone
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Max, Min, Q
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.decision.models import SignalVerdict
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.models import SignalIdea
from apps.market_data.liquidity_hunter.models import LiquidityHunterEvent
from apps.market_data.models import (
    Candle,
    CandleObservation,
    CarrySnapshot,
    DerivativesMetric,
    FundingHistory,
    MoveEvent,
    MoveScan,
    OpenInterestHistory,
)
from apps.strategies.models import ArbScan

logger = logging.getLogger(__name__)

STALE_AFTER = timedelta(hours=24)
STALE_AFTER_HOURS = 24.0
CANDLE_TIMEFRAMES = ("5m", "15m", "1h", "4h", "12h", "1d")
TRUSTED_CANDLE_TIMEFRAMES = ("5m", "15m", "1h", "4h", "1d")
EXCLUDED_CANDLE_TIMEFRAMES = ("12h",)
NOT_AVAILABLE = "NOT_AVAILABLE"
TF_MINUTES = {"5m": 5, "15m": 15, "1h": 60, "4h": 240, "12h": 720, "1d": 1440}
DETAIL_DEFAULT_LIMIT = 300
DETAIL_MAX_LIMIT = 1000
DETAIL_MIN_LIMIT = 30
MATRIX_PAGE_SIZE = 100
MATRIX_PAIR_LIMIT = 200
# FundingHistory stores interval_hours (validated by services as 1..24).
FUNDING_TIMEFRAMES = tuple("%dh" % hours for hours in range(1, 25))
MATRIX_TIMEFRAME_OPTIONS = tuple(dict.fromkeys(
    list(CANDLE_TIMEFRAMES) + list(FUNDING_TIMEFRAMES) + ["snapshot"]))
SOURCE_TIMEFRAME_SUPPORT = {
    "Candle (OHLCV)": tuple(TRUSTED_CANDLE_TIMEFRAMES),
    "FundingHistory": tuple(FUNDING_TIMEFRAMES),
    "OpenInterestHistory": ("snapshot",),
    "DerivativesMetric": ("5m",),
}

STATUS_BADGE = {
    "FRESH": "ds-badge-long",
    "STALE": "ds-badge-warn",
    "MISSING": "ds-badge-short",
    "INCOMPLETE": "ds-badge-info",
    "UNAVAILABLE": "ds-badge-muted",
    "NOT_APPLICABLE": "ds-badge-muted",
    "EXCLUDED_FROM_TRUSTED": "ds-badge-muted",
    "ERROR": "ds-badge-short",
}

DEPENDENCY_BADGE = {
    "READY": "ds-badge-long",
    "LIMITED": "ds-badge-warn",
    "BLOCKED": "ds-badge-short",
    "DEPENDENCY_UNKNOWN": "ds-badge-muted",
}

SEVERITY_BADGE = {
    "CRITICAL": "ds-badge-short",
    "HIGH": "ds-badge-warn",
    "MEDIUM": "ds-badge-info",
    "LOW": "ds-badge-muted",
}

MATRIX_SOURCES = (
    ("candle", "Candle (OHLCV)"),
    ("funding", "FundingHistory"),
    ("oi", "OpenInterestHistory"),
    ("derivatives", "DerivativesMetric"),
)
MATRIX_SOURCE_BY_KEY = dict(MATRIX_SOURCES)
MATRIX_SOURCE_KEY_BY_LABEL = {label: key for key, label in MATRIX_SOURCES}

MATRIX_SORTS = (
    ("priority", "Сначала проблемы"),
    ("coverage_asc", "Покрытие: по возрастанию"),
    ("coverage_desc", "Покрытие: по убыванию"),
    ("age_desc", "Возраст данных: сначала старые"),
    ("exchange", "Биржа"),
    ("symbol", "Символ"),
    ("timeframe", "Таймфрейм"),
    ("source", "Источник"),
)

SOURCE_META = {
    "Candle (OHLCV)": {
        "expected_interval_minutes": 5,
        "expected_interval_text": "5 мин (market_data_collector)",
        "criticality": 5,
        "action": "Восстановить сбор свечей (market_data_collector) и проверить полноту по pair/timeframe в Coverage Matrix.",
    },
    "FundingHistory": {
        "expected_interval_minutes": 60,
        "expected_interval_text": "60 мин (backfill_funding; расчёт funding обычно 8 ч)",
        "criticality": 4,
        "action": "Проверить/запустить backfill_funding и наличие settled funding по активным деривативным парам.",
    },
    "OpenInterestHistory": {
        "expected_interval_minutes": None,
        "expected_interval_text": "не задан (ручной sync_history / import_history)",
        "criticality": 3,
        "action": "Запустить sync_history/import_history для OI-истории; проверить fallback на DerivativesMetric.",
    },
    "DerivativesMetric": {
        "expected_interval_minutes": 5,
        "expected_interval_text": "5 мин (market_data_collector / fetch_and_save_derivatives)",
        "criticality": 4,
        "action": "Проверить сбор DerivativesMetric (market_data_collector; funding/OI/mark/spot).",
    },
    "MoveEvent": {
        "expected_interval_minutes": 1,
        "expected_interval_text": "1 мин (job market_moves)",
        "criticality": 3,
        "action": "Проверить job market_moves и запись событий MoveTracker.",
    },
    "MoveScan": {
        "expected_interval_minutes": 1,
        "expected_interval_text": "1 мин (job market_moves)",
        "criticality": 3,
        "action": "Проверить job market_moves и обновление MoveScan.",
    },
    "CarrySnapshot": {
        "expected_interval_minutes": None,
        "expected_interval_text": "не задан (по запросу / carry-сканер)",
        "criticality": 3,
        "action": "Проверить carry-сканер и обновление CarrySnapshot.",
    },
    "ArbScan": {
        "expected_interval_minutes": None,
        "expected_interval_text": "не задан (по запросу / arbitrage-сканер)",
        "criticality": 2,
        "action": "Проверить arbitrage-сканер и запись ArbScan.",
    },
    "SignalIdea": {
        "expected_interval_minutes": None,
        "expected_interval_text": "не задан (зависит от цикла сигналов)",
        "criticality": 1,
        "action": "Проверить генерацию SignalIdea.",
    },
    "SignalVerdict": {
        "expected_interval_minutes": None,
        "expected_interval_text": "не задан (зависит от прогона вердиктов)",
        "criticality": 1,
        "action": "Проверить прогон SignalVerdict / настройку провайдера.",
    },
    "LiquidityHunterEvent": {
        "expected_interval_minutes": None,
        "expected_interval_text": "не задан (модуль не подключён к сбору)",
        "criticality": 2,
        "action": "Подключить/восстановить LIQUIDITY_HUNTER_V1 и сбор LiquidityHunterEvent.",
    },
    "TradeFlow / LocalOrderBook / CVD": {
        "expected_interval_minutes": None,
        "expected_interval_text": "не задан (in-memory WebSocket, не персистится)",
        "criticality": 2,
        "action": "Обеспечить сбор/персистенцию TradeFlow/LocalOrderBook/CVD (вне read-only dashboard).",
    },
    "Pre-pump / Order-flow (ORDER_FLOW_V1)": {
        "expected_interval_minutes": None,
        "expected_interval_text": "не задан (к сбору не подключён)",
        "criticality": 2,
        "action": "Подключить ORDER_FLOW_V1 / pre-pump к сбору данных.",
    },
}

SCORE_FORMULA = (
    "Reliability Score источника = 100 × коэффициент свежести × коэффициент покрытия. "
    "Коэффициент свежести: 1.00 при возрасте ≤ 24 ч, иначе 24 / возраст_ч. "
    "Для Candle учитываются покрытие ТФ (наличие ТФ / 6) и покрытие пар (пары с данными / все TradingPair); "
    "для FundingHistory/OpenInterestHistory/DerivativesMetric — покрытие пар; для событийных источников покрытие пар неприменимо (1.00). "
    "STALE и численно оцениваемые INCOMPLETE ограничены сверху 99.9; "
    "будущий timestamp — исключение: статус INCOMPLETE, score=None, score_state=UNAVAILABLE (численная оценка недостоверна и не ограничивается 99.9); "
    "MISSING = 0.0; UNAVAILABLE не получает число (оценка UNAVAILABLE) и исключается из среднего. "
    "Оценка по паре×ТФ = 100 × (уникальные бары / ожидаемые бары) × коэффициент свежести × (1 − дубликаты / бары); "
    "для будущего timestamp score также None и score_state=UNAVAILABLE. "
    "Это качество данных, а не вероятность прибыльности."
)
PRIORITY_FORMULA = (
    "priority_score = база_статуса (MISSING 90, STALE 75, INCOMPLETE 55, UNAVAILABLE 100) × "
    "(0.5 + 0.5 × доля_затронутого_покрытия) × (критичность_источника / 5) × "
    "коэффициент_свежести (1.0; для STALE: 1.0 + min(0.5, (возраст_ч − 24) / 96)) × "
    "(1 + 0.15 × min(число_затронутых_подсистем, 4)). "
    "Порог: CRITICAL ≥ 75, HIGH ≥ 40, MEDIUM ≥ 22, иначе LOW. Это рекомендации оператору, не автоматические действия."
)


def _safe(fn, default=None, label=""):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - diagnostics must degrade independently
        logger.warning("Data quality [%s] unavailable: %s", label, exc)
        return default


def _as_aware(ts):
    if ts is None:
        return None
    if timezone.is_naive(ts):
        return timezone.make_aware(ts, dt_timezone.utc)
    return ts.astimezone(dt_timezone.utc)


def _fmt_ts(ts, now=None):
    if ts is None:
        return None
    try:
        return _as_aware(ts).strftime("%d.%m.%Y %H:%M UTC")
    except Exception:  # noqa: BLE001
        try:
            return ts.strftime("%d.%m.%Y %H:%M UTC")
        except Exception:  # noqa: BLE001
            return str(ts)


def _age_hours(ts, now):
    if ts is None or now is None:
        return None
    try:
        return round(max(0.0, (_as_aware(now) - _as_aware(ts)).total_seconds()) / 3600.0, 1)
    except (TypeError, ValueError, OverflowError):
        return None


def _is_future(ts, now):
    if ts is None or now is None:
        return False
    try:
        return _as_aware(ts) > _as_aware(now)
    except (TypeError, ValueError, OverflowError):
        return False


def _freshness_status(last_ts, now):
    """FRESH / STALE / MISSING / UNAVAILABLE for a single timestamp."""
    if last_ts is None:
        return "MISSING"
    age = _age_hours(last_ts, now)
    if age is None:
        return "UNAVAILABLE"
    return "STALE" if age > STALE_AFTER_HOURS else "FRESH"


def _status_reason(status, age_hours=None, coverage_text=None, note="", error=False):
    if status == "EXCLUDED_FROM_TRUSTED":
        return ("EXCLUDED_FROM_TRUSTED: Candle timeframe 12h исключён из trusted "
                "Candle inputs; FundingHistory interval_hours=12 остаётся независимым.")
    if status == "ERROR":
        return "ERROR: " + (note or "получена CandleObservation ERROR; данные не считаются trusted")
    if status == "UNAVAILABLE":
        if error:
            return "UNAVAILABLE: ошибка чтения источника; пустой результат не трактуется как отсутствие данных"
        return "UNAVAILABLE: " + (note or "источник недоступен / не подключён; численная оценка невозможна")
    if status == "MISSING":
        return "MISSING: запрос успешен, записей 0; отсутствие истории отличается от текущего отставания"
    if status == "STALE":
        return "STALE: последние данные старше порога %g ч (возраст %s ч)" % (
            STALE_AFTER_HOURS, age_hours if age_hours is not None else "—")
    if status == "INCOMPLETE":
        return "INCOMPLETE: данные свежие, но покрытие неполное (%s)" % (
            coverage_text or "см. покрытие")
    return "FRESH: данные свежие (возраст %s ч ≤ %g ч), покрытие полное" % (
        age_hours if age_hours is not None else "—", STALE_AFTER_HOURS)


def _source(name, status, rows=None, last_ts=None, now=None, kind="", note="",
            coverage=None, coverage_status=None, extra=None, *,
            status_reason=None, coverage_ratio=None, coverage_kind="none",
            pair_coverage=None, pair_coverage_ratio=None,
            last_success_at=None, checked_at=None, error=False):
    meta = SOURCE_META.get(name, {})
    age_hours = _age_hours(last_ts, now) if now is not None else None
    checked = checked_at if checked_at is not None else now
    reason = status_reason or _status_reason(
        status, age_hours=age_hours, coverage_text=coverage,
        note=note, error=error)
    return {
        "name": name, "kind": kind, "status": status,
        "badge": STATUS_BADGE.get(status, "ds-badge-muted"),
        "rows": rows, "last_ts": last_ts,
        "last_text": _fmt_ts(last_ts, now) if now is not None else None,
        "age_hours": age_hours,
        "age_text": str(age_hours) if age_hours is not None else "—",
        "rows_text": (" · строк: %s" % rows) if rows is not None else "",
        "coverage": coverage,
        "coverage_status": coverage_status,
        "coverage_badge": STATUS_BADGE.get(coverage_status or "UNAVAILABLE",
                                           "ds-badge-muted"),
        "coverage_ratio": coverage_ratio,
        "coverage_kind": coverage_kind,
        "pair_coverage": pair_coverage,
        "pair_coverage_ratio": pair_coverage_ratio,
        "expected_interval_minutes": meta.get("expected_interval_minutes"),
        "expected_interval_text": meta.get("expected_interval_text", "не задан"),
        "criticality": meta.get("criticality", 1),
        "checked_at": checked,
        "checked_text": _fmt_ts(checked, now) if checked is not None else None,
        "last_success_at": last_success_at,
        "last_success_text": _fmt_ts(last_success_at, now) if last_success_at is not None else None,
        "future_ts": _is_future(last_ts, now),
        "status_reason": reason,
        "note": note, "extra": extra or [],
        "trusted": None,
        "provenance_status": None,
        "legacy_untrusted": False,
        "legacy_rows": None,
        "excluded_from_trusted": False,
        "observation_status": None,
        "observation_reason": None,
        "contract_reasons": [],
        "score": None,
        "score_state": "UNAVAILABLE",
        "score_text": "UNAVAILABLE",
        "score_reason": "Оценка ещё не рассчитана",
        "score_factors": [],
    }


def _apply_source_score(source):
    """Attach a transparent 0..100 data-quality score to one source."""
    status = source["status"]
    if status in ("UNAVAILABLE", "ERROR", "EXCLUDED_FROM_TRUSTED"):
        if status == "ERROR":
            source["score"] = None
            source["score_state"] = "UNAVAILABLE"
            source["score_text"] = "UNAVAILABLE"
            source["score_reason"] = ("UNAVAILABLE: CandleObservation ERROR; "
                                      "численная оценка не рассчитывается и не приравнена к 0.")
            source["score_factors"] = ["ERROR-наблюдение → score UNAVAILABLE."]
            return
        if status == "EXCLUDED_FROM_TRUSTED":
            source["score"] = None
            source["score_state"] = "UNAVAILABLE"
            source["score_text"] = "UNAVAILABLE"
            source["score_reason"] = ("UNAVAILABLE: Candle 12h исключён из trusted inputs; "
                                      "численная trusted-оценка не применима (FundingHistory interval 12 независим).")
            source["score_factors"] = ["Candle 12h EXCLUDED_FROM_TRUSTED → score UNAVAILABLE."]
            return
        if status == "UNAVAILABLE":
            source["score"] = None
            source["score_state"] = "UNAVAILABLE"
            source["score_text"] = "UNAVAILABLE"
            source["score_reason"] = "UNAVAILABLE: нет успешного чтения источника; численная оценка невозможна и не приравнивается к 0 или 100."
            source["score_factors"] = ["Источник UNAVAILABLE → оценка не рассчитывается."]
            return
    if status == "MISSING":
        source["score"] = 0.0
        source["score_state"] = "SCORED"
        source["score_text"] = "0.0 / 100"
        source["score_reason"] = "MISSING: запрос успешен, но записей 0; 0 не является хорошим состоянием."
        source["score_factors"] = ["Записей нет (MISSING) → 0.0 / 100."]
        return
    if source.get("future_ts"):
        source["status"] = "INCOMPLETE"
        source["badge"] = STATUS_BADGE["INCOMPLETE"]
        source["score"] = None
        source["score_state"] = "UNAVAILABLE"
        source["score_text"] = "UNAVAILABLE"
        source["score_reason"] = (
            "UNAVAILABLE: timestamp последних данных находится в будущем; "
            "численная оценка качества недостоверна и не рассчитывается.")
        source["score_factors"] = [
            "Обнаружен будущий timestamp → источник не FRESH, score UNAVAILABLE."
        ]
        return
    age = source.get("age_hours")
    if age is None:
        source["score"] = None
        source["score_state"] = "UNAVAILABLE"
        source["score_text"] = "UNAVAILABLE"
        source["score_reason"] = "UNAVAILABLE: невозможно определить возраст последних данных."
        source["score_factors"] = ["Возраст данных не определён → численная оценка невозможна."]
        return
    fresh_factor = 1.0 if age <= STALE_AFTER_HOURS else max(0.0, STALE_AFTER_HOURS / age)
    factors = [
        "Свежесть: возраст %s ч, порог %g ч → коэффициент %.2f" % (
            age, STALE_AFTER_HOURS, fresh_factor),
    ]
    kind = source.get("coverage_kind", "none")
    if kind == "candle":
        tf_ratio = source.get("coverage_ratio")
        pair_ratio = source.get("pair_coverage_ratio")
        if tf_ratio is None or pair_ratio is None:
            source["score"] = None
            source["score_state"] = "UNAVAILABLE"
            source["score_text"] = "UNAVAILABLE"
            source["score_reason"] = "UNAVAILABLE: покрытие ТФ/пар не определено; численная оценка невозможна."
            source["score_factors"] = ["Покрытие ТФ или пар неизвестно → оценка UNAVAILABLE."]
            return
        coverage_factor = max(0.0, min(1.0, tf_ratio)) * max(0.0, min(1.0, pair_ratio))
        factors.append("Покрытие ТФ: %s → коэффициент %.2f" % (
            source.get("coverage") or "—", tf_ratio))
        factors.append("Покрытие пар: %s → коэффициент %.2f" % (
            source.get("pair_coverage") or "—", pair_ratio))
    elif kind == "pairs":
        ratio = source.get("coverage_ratio")
        if ratio is None:
            source["score"] = None
            source["score_state"] = "UNAVAILABLE"
            source["score_text"] = "UNAVAILABLE"
            source["score_reason"] = "UNAVAILABLE: покрытие пар не определено; численная оценка невозможна."
            source["score_factors"] = ["Покрытие пар неизвестно → оценка UNAVAILABLE."]
            return
        coverage_factor = max(0.0, min(1.0, ratio))
        factors.append("Покрытие пар: %s → коэффициент %.2f" % (
            source.get("coverage") or "—", coverage_factor))
    else:
        coverage_factor = 1.0
        factors.append("Покрытие пар: не применимо (событийный/сканерный источник) → коэффициент 1.00")
    score = round(100.0 * fresh_factor * coverage_factor, 1)
    if status != "FRESH":
        score = min(score, 99.9)
    factors.append("Итог: 100 × %.2f × %.2f = %.1f%s" % (
        fresh_factor, coverage_factor, score,
        " (ограничено 99.9 для не-FRESH)" if status != "FRESH" and score >= 99.9 else ""))
    source["score"] = score
    source["score_state"] = "SCORED"
    source["score_text"] = "%.1f / 100" % score
    source["score_reason"] = "Оценка качества данных (не прибыльности): 100 × свежесть × покрытие."
    source["score_factors"] = factors


def _mark_source_unavailable(source, reason):
    """Propagate a matrix read failure to the global source health state."""
    source["status"] = "UNAVAILABLE"
    source["badge"] = STATUS_BADGE["UNAVAILABLE"]
    source["status_reason"] = reason
    source["score"] = None
    source["score_state"] = "UNAVAILABLE"
    source["score_text"] = "UNAVAILABLE"
    source["score_reason"] = (
        "UNAVAILABLE: источник не прочитан из-за ошибки; численная оценка "
        "невозможна и не приравнивается к 0 или 100.")
    source["score_factors"] = [
        "Ошибка чтения источника → score UNAVAILABLE, не 0 и не MISSING."
    ]
    source["last_success_at"] = None
    source["last_success_text"] = None


def _build_sources(now):
    """All known market-data sources with reliability status and score."""
    sources = []
    pairs_total = _safe(lambda: TradingPair.objects.count(), None, "pairs")

    def coverage_of(pairs):
        if pairs is None or not pairs_total:
            return "UNAVAILABLE", "UNKNOWN", None
        ratio = pairs / pairs_total
        pct = round(100.0 * ratio, 1)
        st = "COMPLETE" if pairs == pairs_total else "INCOMPLETE"
        return "%d / %d пар (%s%%)" % (pairs, pairs_total, pct), st, ratio

    # --- Candle OHLCV (global freshness + timeframe/pair coverage) ----------
    legacy_filter = Q(
        event_timestamp__isnull=True, collection_timestamp__isnull=True,
        source_exchange__isnull=True, status__isnull=True,
        schema_ingestion_version__isnull=True,
    )
    trusted_filter = Q(
        status="OK", event_timestamp__isnull=False,
        collection_timestamp__isnull=False, source_exchange__isnull=False,
        schema_ingestion_version__isnull=False,
    )
    candle_agg = _safe(lambda: Candle.objects.aggregate(
        rows=Count("id"), pairs=Count("pair_id", distinct=True),
        last=Max("timestamp"),
        legacy_rows=Count("id", filter=legacy_filter),
        trusted_rows=Count("id", filter=trusted_filter)), None, "candle")
    obs_rows = _safe(lambda: list(
        CandleObservation.objects.values("status", "reason_code").annotate(
            count=Count("id"), latest=Max("collection_timestamp"))
    ), [], "candle-obs")
    obs_status = obs_reason = None
    if obs_rows:
        def _obs_key(row):
            ts = row.get("latest")
            return _as_aware(ts) if ts is not None else datetime.min.replace(tzinfo=dt_timezone.utc)
        latest_obs = max(obs_rows, key=_obs_key)
        if any(r.get("status") == "ERROR" for r in obs_rows):
            error_obs = max(
                (r for r in obs_rows if r.get("status") == "ERROR"),
                key=_obs_key,
            )
            obs_status, obs_reason = "ERROR", error_obs.get("reason_code")
        else:
            obs_status, obs_reason = latest_obs.get("status"), latest_obs.get("reason_code")
    tfs_present, tf_error = [], False
    if candle_agg is not None:
        tf_rows = _safe(lambda: list(
            Candle.objects.filter(timeframe__in=CANDLE_TIMEFRAMES)
            .values_list("timeframe", flat=True).distinct()
        ), None, "candle-tf")
        if tf_rows is None:
            tf_error = True
        else:
            tfs_present = [tf for tf in CANDLE_TIMEFRAMES if tf in set(tf_rows)]
    if candle_agg is None or tf_error:
        sources.append(_source(
            "Candle (OHLCV)", "UNAVAILABLE", now=now, kind="OHLCV",
            note="ошибка чтения источника", status_reason=_status_reason(
                "UNAVAILABLE", error=True), error=True,
            coverage_kind="candle", last_success_at=None, checked_at=now))
        sources[-1].update(provenance_status="UNAVAILABLE", trusted=False)
    elif candle_agg["rows"] == 0 and obs_status == "ERROR":
        pair_text, pair_st, pair_ratio = coverage_of(candle_agg.get("pairs") or 0)
        reason = _status_reason("ERROR", note=obs_reason or "CandleObservation ERROR")
        sources.append(_source(
            "Candle (OHLCV)", "ERROR", rows=0, last_ts=None, now=now,
            kind="OHLCV", note="CandleObservation ERROR",
            status_reason=reason, pair_coverage=pair_text,
            pair_coverage_ratio=pair_ratio, coverage_kind="candle",
            last_success_at=None, checked_at=now))
        sources[-1].update(
            trusted=False, provenance_status="ERROR",
            observation_status=obs_status, observation_reason=obs_reason,
            contract_reasons=[obs_reason or "ERROR"],
        )
    elif candle_agg["rows"] == 0:
        pair_text, pair_st, pair_ratio = coverage_of(candle_agg.get("pairs") or 0)
        sources.append(_source(
            "Candle (OHLCV)", "MISSING", rows=0, last_ts=None, now=now,
            kind="OHLCV", note="свечей нет",
            pair_coverage=pair_text, pair_coverage_ratio=pair_ratio,
            coverage_kind="candle", last_success_at=now, checked_at=now))
        sources[-1]["status_reason"] = _status_reason(
            "MISSING", note="свечей нет") + (
            "; покрытие пар: %s" % pair_text if pair_st != "UNKNOWN" else "")
        sources[-1].update(
            trusted=False,
            provenance_status="MISSING" if obs_status != "MISSING" else "MISSING",
            observation_status=obs_status, observation_reason=obs_reason,
            contract_reasons=[obs_reason] if obs_reason else ["NO_CANDLES"],
        )
    else:
        last = candle_agg["last"]
        fresh = _freshness_status(last, now)
        trusted_present = [tf for tf in TRUSTED_CANDLE_TIMEFRAMES if tf in tfs_present]
        tf_cov = "%d / %d ТФ" % (len(trusted_present), len(TRUSTED_CANDLE_TIMEFRAMES))
        tf_cov_status = ("COMPLETE" if len(trusted_present) == len(TRUSTED_CANDLE_TIMEFRAMES)
                         else "INCOMPLETE")
        tf_ratio = len(trusted_present) / float(len(TRUSTED_CANDLE_TIMEFRAMES))
        pair_text, pair_st, pair_ratio = coverage_of(candle_agg.get("pairs") or 0)
        status = fresh
        if status == "FRESH" and tf_cov_status != "COMPLETE":
            status = "INCOMPLETE"
        age = _age_hours(last, now)
        if _is_future(last, now):
            status = "INCOMPLETE"
            reason = ("INCOMPLETE: FUTURE_TIMESTAMPS; последняя метка timestamp "
                      "в будущем относительно now UTC")
        elif status == "INCOMPLETE":
            reason = _status_reason("INCOMPLETE", coverage_text=(
                "%s; %s" % (tf_cov, pair_text or "покрытие пар неизвестно")))
        else:
            reason = _status_reason(status, age_hours=age)
            if pair_st == "INCOMPLETE":
                reason += "; покрытие пар неполное: %s" % pair_text
        legacy_rows = int(candle_agg.get("legacy_rows") or 0)
        trusted_rows = int(candle_agg.get("trusted_rows") or 0)
        total_rows = int(candle_agg["rows"] or 0)
        if obs_status == "ERROR":
            status = "ERROR"
            reason = _status_reason(
                "ERROR", note=obs_reason or "CandleObservation ERROR")
        if legacy_rows:
            provenance_status = "LEGACY_UNTRUSTED"
            trusted_flag = False
            reason += ("; LEGACY_UNTRUSTED: legacy-строки (%d) остаются "
                       "untrusted и не изменяются." % legacy_rows)
        elif obs_status == "ERROR":
            provenance_status = "ERROR"
            trusted_flag = False
        elif total_rows and trusted_rows == total_rows:
            provenance_status = "TRUSTED"
            trusted_flag = (status == "FRESH")
        else:
            provenance_status = "UNVERIFIED"
            trusted_flag = False
        contract_reasons = []
        if legacy_rows:
            contract_reasons.append("LEGACY_ROW")
        if "12h" in tfs_present:
            contract_reasons.append("CANDLE_12H_EXCLUDED")
        if obs_status == "ERROR":
            contract_reasons.append(obs_reason or "ERROR")
        if _is_future(last, now):
            contract_reasons.append("FUTURE_TIMESTAMPS")
        extra = []
        for tf in CANDLE_TIMEFRAMES:
            extra.append({
                "tf": tf,
                "present": tf in tfs_present,
                "excluded": tf in EXCLUDED_CANDLE_TIMEFRAMES,
                "trusted": tf in TRUSTED_CANDLE_TIMEFRAMES,
            })
        sources.append(_source(
            "Candle (OHLCV)", status, rows=candle_agg["rows"], last_ts=last,
            now=now, kind="OHLCV",
            coverage=tf_cov, coverage_status=tf_cov_status,
            coverage_ratio=tf_ratio, coverage_kind="candle",
            pair_coverage=pair_text, pair_coverage_ratio=pair_ratio,
            note="Trusted ТФ: " + (", ".join(trusted_present) or "—") +
                 "; 12h исключён из trusted Candle inputs (FundingHistory interval 12 независим)",
            status_reason=reason, last_success_at=now, checked_at=now,
            extra=extra))
        sources[-1].update(
            trusted=trusted_flag, provenance_status=provenance_status,
            legacy_untrusted=legacy_rows > 0, legacy_rows=legacy_rows,
            excluded_from_trusted=False,
            observation_status=obs_status, observation_reason=obs_reason,
            contract_reasons=contract_reasons,
        )

    # --- simple sources with last timestamp + pair coverage -----------------
    def add_simple(name, agg_fn, kind, note="", cov_pairs_key="pairs",
                   label=None):
        agg = _safe(agg_fn, None, "src:" + (label or name))
        if agg is None:
            sources.append(_source(
                name, "UNAVAILABLE", now=now, kind=kind,
                note="ошибка чтения источника",
                status_reason=_status_reason("UNAVAILABLE", error=True),
                error=True, coverage_kind="pairs" if cov_pairs_key else "none",
                last_success_at=None, checked_at=now))
            return
        rows = agg.get("rows")
        last = agg.get("last")
        pairs = agg.get(cov_pairs_key) if cov_pairs_key else None
        cov_text, cov_st, ratio = coverage_of(pairs) if cov_pairs_key else (None, None, None)
        if rows == 0:
            pair_text = (cov_text if cov_pairs_key
                         else "не применимо (событийный/сканерный источник)")
            reason = _status_reason("MISSING", note=note or "данных нет")
            if pair_text and cov_st != "UNKNOWN":
                reason += "; покрытие пар: %s" % pair_text
            sources.append(_source(
                name, "MISSING", rows=0, last_ts=None, now=now, kind=kind,
                note=note or "данных нет", status_reason=reason,
                coverage_kind="pairs" if cov_pairs_key else "none",
                pair_coverage=pair_text, pair_coverage_ratio=ratio,
                last_success_at=now, checked_at=now))
            return
        fresh = _freshness_status(last, now)
        age = _age_hours(last, now)
        status = fresh
        if status == "FRESH" and cov_st == "INCOMPLETE":
            status = "INCOMPLETE"
        if _is_future(last, now):
            status = "INCOMPLETE"
            reason = ("INCOMPLETE: FUTURE_TIMESTAMPS; последняя метка timestamp "
                      "в будущем относительно now UTC")
        elif status == "INCOMPLETE":
            reason = _status_reason("INCOMPLETE", coverage_text=cov_text or "покрытие пар неполное")
        else:
            reason = _status_reason(status, age_hours=age)
        sources.append(_source(
            name, status, rows=rows, last_ts=last, now=now, kind=kind, note=note,
            coverage=cov_text, coverage_status=cov_st, coverage_ratio=ratio,
            coverage_kind="pairs" if cov_pairs_key else "none",
            pair_coverage=(cov_text if cov_pairs_key
                           else "не применимо (событийный/сканерный источник)"),
            pair_coverage_ratio=ratio,
            status_reason=reason, last_success_at=now, checked_at=now))

    add_simple("FundingHistory",
               lambda: FundingHistory.objects.aggregate(
                   rows=Count("id"), pairs=Count("pair_id", distinct=True),
                   last=Max("timestamp")),
               "FUNDING", "settled funding; уникальность (pair, timestamp)")
    add_simple("OpenInterestHistory",
               lambda: OpenInterestHistory.objects.aggregate(
                   rows=Count("id"), pairs=Count("pair_id", distinct=True),
                   last=Max("timestamp")),
               "OI", "исторические снимки OI")
    add_simple("DerivativesMetric",
               lambda: DerivativesMetric.objects.aggregate(
                   rows=Count("id"), pairs=Count("pair_id", distinct=True),
                   last=Max("timestamp")),
               "METRICS", "снимки funding/OI/mark/spot")
    add_simple("MoveEvent",
               lambda: MoveEvent.objects.aggregate(
                   rows=Count("id"), last=Max("alerted_at")),
               "MOVES", "PRICE_MOMENTUM_V1; события (не таймсерия)",
               cov_pairs_key=None)

    # MoveScan: aggregate count + last timestamp only; do not load JSON snapshots.
    scan = _safe(lambda: MoveScan.objects.aggregate(
        rows=Count("id"), last=Max("seen_at")), None, "movescan")
    if scan is None:
        sources.append(_source(
            "MoveScan", "UNAVAILABLE", now=now, kind="MOVES",
            note="ошибка чтения источника",
            status_reason=_status_reason("UNAVAILABLE", error=True), error=True,
            last_success_at=None, checked_at=now))
    elif scan["rows"] == 0:
        sources.append(_source(
            "MoveScan", "MISSING", rows=0, now=now, kind="MOVES",
            note="последний скан не найден",
            status_reason=_status_reason("MISSING", note="последний скан не найден"),
            last_success_at=now, checked_at=now))
    else:
        last = scan["last"]
        status = _freshness_status(last, now)
        if _is_future(last, now):
            status = "INCOMPLETE"
            reason = "INCOMPLETE: timestamp последнего скана в будущем относительно now UTC"
        else:
            reason = _status_reason(status, age_hours=_age_hours(last, now))
        sources.append(_source(
            "MoveScan", status, rows=scan["rows"], last_ts=last, now=now,
            kind="MOVES", note="время последнего скана (job market_moves)",
            pair_coverage="не применимо (событийный/сканерный источник)",
            status_reason=reason, last_success_at=now, checked_at=now))

    add_simple("CarrySnapshot",
               lambda: CarrySnapshot.objects.aggregate(
                   rows=Count("id"), last=Max("timestamp")),
               "CARRY", "снимки carry-сканера", cov_pairs_key=None)
    add_simple("ArbScan",
               lambda: ArbScan.objects.aggregate(
                   rows=Count("id"), last=Max("created_at")),
               "ARBITRAGE", "сканы арбитража", cov_pairs_key=None)
    add_simple("SignalIdea",
               lambda: SignalIdea.objects.aggregate(
                   rows=Count("id"), last=Max("created_at")),
               "SIGNALS", "", cov_pairs_key=None)
    add_simple("SignalVerdict",
               lambda: SignalVerdict.objects.aggregate(
                   rows=Count("id"), last=Max("created_at")),
               "SIGNALS", "ИИ-вердикты", cov_pairs_key=None)

    lh = _safe(lambda: LiquidityHunterEvent.objects.aggregate(
        rows=Count("id"), last=Max("detected_at")), None, "lh")
    if lh is None:
        sources.append(_source(
            "LiquidityHunterEvent", "UNAVAILABLE", now=now, kind="MOVES",
            note="ошибка чтения источника",
            status_reason=_status_reason("UNAVAILABLE", error=True), error=True,
            last_success_at=None, checked_at=now))
    elif lh["rows"] == 0:
        sources.append(_source(
            "LiquidityHunterEvent", "MISSING", rows=0, now=now, kind="MOVES",
            note="модуль не подключён (0 записей)",
            status_reason=_status_reason("MISSING", note="модуль не подключён (0 записей)"),
            last_success_at=now, checked_at=now))
    else:
        last = lh["last"]
        status = _freshness_status(last, now)
        if _is_future(last, now):
            status = "INCOMPLETE"
            reason = "INCOMPLETE: timestamp последнего события в будущем относительно now UTC"
        else:
            reason = _status_reason(status, age_hours=_age_hours(last, now))
        sources.append(_source(
            "LiquidityHunterEvent", status, rows=lh["rows"], last_ts=last, now=now,
            kind="MOVES", note="LIQUIDITY_HUNTER_V1",
            pair_coverage="не применимо (событийный/сканерный источник)",
            status_reason=reason, last_success_at=now, checked_at=now))

    # --- static known-unavailable subsystems --------------------------------
    for name, kind, note in (
        ("TradeFlow / LocalOrderBook / CVD", "STREAM",
         "in-memory поток (WebSocket), в БД не персистится"),
        ("Pre-pump / Order-flow (ORDER_FLOW_V1)", "PREPUMP",
         "код есть, не подключён к сбору; данных в БД нет"),
    ):
        sources.append(_source(
            name, "UNAVAILABLE", now=now, kind=kind, note=note,
            pair_coverage="не применимо (источник не подключён)",
            status_reason=_status_reason("UNAVAILABLE", note=note),
            last_success_at=None, checked_at=now))

    for source in sources:
        _apply_source_score(source)
    return sources, pairs_total


def _filter_options():
    exchanges = _safe(lambda: sorted({
        str(x) for x in ExchangeAccount.objects.values_list(
            "exchange_id", flat=True).distinct() if x
    }), [], "opt:exchanges")
    return {
        "exchanges": exchanges or [],
        "timeframes": list(MATRIX_TIMEFRAME_OPTIONS),
        "sources": [{"value": key, "label": label} for key, label in MATRIX_SOURCES],
        "sorts": list(MATRIX_SORTS),
    }


def _parse_filters(request, options):
    def raw(name):
        return (request.GET.get(name) or "").strip()

    exchange = raw("exchange")[:64]
    if exchange not in {str(x) for x in options.get("exchanges") or []}:
        exchange = ""
    symbol = (raw("symbol") or raw("pair"))[:64]
    raw_tf = raw("timeframe")[:16]
    matrix_tf = raw_tf
    if matrix_tf and matrix_tf not in MATRIX_TIMEFRAME_OPTIONS:
        matrix_tf = ""
    detail_tf = raw_tf if raw_tf in TF_MINUTES else "1h"
    source = (raw("source") or raw("data_source"))[:64]
    if source in MATRIX_SOURCE_KEY_BY_LABEL:
        source = MATRIX_SOURCE_KEY_BY_LABEL[source]
    if source not in MATRIX_SOURCE_BY_KEY:
        source = ""
    sort = raw("sort")[:32]
    if sort not in dict(MATRIX_SORTS):
        sort = "priority"
    try:
        limit = int(request.GET.get("limit") or DETAIL_DEFAULT_LIMIT)
    except (TypeError, ValueError):
        limit = DETAIL_DEFAULT_LIMIT
    limit = max(DETAIL_MIN_LIMIT, min(DETAIL_MAX_LIMIT, limit))
    try:
        page = int(request.GET.get("matrix_page") or 1)
    except (TypeError, ValueError):
        page = 1
    page = max(1, page)
    return {
        "exchange": exchange,
        "symbol": symbol,
        "timeframe": matrix_tf,
        "detail_timeframe": detail_tf,
        "source": source,
        "sort": sort,
        "limit": limit,
        "matrix_page": page,
        "raw_timeframe": raw_tf,
    }


def _source_allowed(filters, key):
    return not filters.get("source") or filters["source"] == key


def _matrix_empty_row(source_key, source_name, exchange, symbol, timeframe, *,
                      status, reason, expected_interval_minutes=None,
                      contract_reasons=None, observation_status=None,
                      observation_reason=None):
    """UNAVAILABLE / NOT_APPLICABLE / ERROR / EXCLUDED row without fabricated data."""
    exchange = exchange or "—"
    symbol = symbol or "—"
    is_unavailable = status == "UNAVAILABLE"
    is_error = status == "ERROR"
    is_excluded = status == "EXCLUDED_FROM_TRUSTED"
    is_not_applicable = status == "NOT_APPLICABLE"
    score_state = "UNAVAILABLE" if (is_unavailable or is_error or is_excluded) else "NOT_APPLICABLE"
    if is_error:
        score_reason = "UNAVAILABLE: ERROR-наблюдение; численная оценка не рассчитывается."
        factors = ["CandleObservation ERROR → score UNAVAILABLE."]
    elif is_excluded:
        score_reason = ("UNAVAILABLE: Candle 12h EXCLUDED_FROM_TRUSTED; "
                        "trusted-оценка не применима (FundingHistory interval 12 независим).")
        factors = ["Candle 12h → EXCLUDED_FROM_TRUSTED, score UNAVAILABLE."]
    elif is_unavailable:
        score_reason = (
            "UNAVAILABLE: источник не прочитан из-за ошибки; численная оценка "
            "невозможна, строка не является MISSING.")
        factors = ["Ошибка чтения → score UNAVAILABLE, не 0 и не MISSING."]
    else:
        score_reason = (
            "NOT_APPLICABLE: комбинация источник×таймфрейм не поддерживается; "
            "численная оценка не применима.")
        factors = ["Интервал не поддерживается источником → оценка NOT_APPLICABLE."]
    na_values = is_excluded or is_error
    return {
        "source_key": source_key, "source": source_name,
        "exchange": exchange, "symbol": symbol, "timeframe": timeframe,
        "present": False, "unavailable": is_unavailable,
        "not_applicable": is_not_applicable,
        "excluded_from_trusted": is_excluded,
        "error": is_error,
        "bars": None, "unique_bars": None,
        "first_ts": None, "last_ts": None, "first_text": None, "last_text": None,
        "age_hours": None, "age_text": "—",
        "expected_interval_minutes": expected_interval_minutes,
        "expected_bars": NOT_AVAILABLE if na_values else None,
        "expected_text": str(NOT_AVAILABLE) if na_values else "—",
        "missing_bars": NOT_AVAILABLE if na_values else None,
        "missing_text": str(NOT_AVAILABLE) if na_values else "—",
        "coverage_pct": NOT_AVAILABLE if na_values else None,
        "coverage_text": str(NOT_AVAILABLE) if na_values else "—",
        "duplicates": None, "duplicates_scope": "pair_timeframe",
        "stale": None, "freshness_status": status,
        "status": status, "badge": STATUS_BADGE.get(status, "ds-badge-muted"),
        "status_reason": reason,
        "trusted": False, "provenance_status": status,
        "legacy_untrusted": False, "legacy_rows": 0,
        "observation_status": observation_status,
        "observation_reason": observation_reason,
        "contract_reasons": list(contract_reasons or []),
        "score": None, "score_state": score_state, "score_text": score_state,
        "score_reason": score_reason,
        "score_factors": factors,
        "detail_url": None,
    }


def _matrix_row(source_key, source_name, exchange, symbol, timeframe, *,
                present, rows, distinct_ts, first_ts, last_ts, now,
                expected_interval_minutes, status_reason_extra="",
                legacy_rows=0, trusted_rows=None, observation_status=None,
                observation_reason=None, off_grid=False):
    exchange = exchange or "—"
    symbol = symbol or "—"
    source = source_name
    badge = STATUS_BADGE.get("MISSING", "ds-badge-muted")
    if source_key == "candle" and timeframe in EXCLUDED_CANDLE_TIMEFRAMES:
        return _matrix_empty_row(
            source_key, source_name, exchange, symbol, timeframe,
            status="EXCLUDED_FROM_TRUSTED",
            reason=("EXCLUDED_FROM_TRUSTED: Candle timeframe 12h исключён "
                    "из trusted Candle inputs; FundingHistory interval_hours=12 "
                    "остаётся независимым."),
            expected_interval_minutes=expected_interval_minutes,
            contract_reasons=["CANDLE_12H_EXCLUDED"],
            observation_status=observation_status,
            observation_reason=observation_reason,
        )
    if not present:
        if observation_status == "ERROR":
            status = "ERROR"
            reason = ("ERROR: CandleObservation ERROR (%s)" % (
                observation_reason or "ERROR")) + (
                "; " + status_reason_extra if status_reason_extra else "")
            score = None
            score_state = "UNAVAILABLE"
            score_text = "UNAVAILABLE"
            score_reason = "UNAVAILABLE: CandleObservation ERROR; численная оценка не рассчитывается."
            score_factors = ["CandleObservation ERROR → score UNAVAILABLE."]
            contract_reasons = [observation_reason or "ERROR"]
        else:
            status = "MISSING"
            reason = "MISSING: записи по паре/ТФ/источнику отсутствуют" + (
                "; " + status_reason_extra if status_reason_extra else "")
            if observation_status == "MISSING" and observation_reason:
                reason += "; CandleObservation MISSING: %s" % observation_reason
            score = 0.0
            score_state = "SCORED"
            score_text = "0.0 / 100"
            score_reason = "MISSING: записей нет; 0 не является хорошим состоянием."
            score_factors = ["Записей нет (MISSING) → 0.0 / 100."]
            contract_reasons = ["NO_CANDLES"] + (
                [observation_reason] if observation_reason else [])
        row = {
            "source_key": source_key, "source": source,
            "exchange": exchange, "symbol": symbol, "timeframe": timeframe,
            "present": False, "unavailable": False, "not_applicable": False,
            "excluded_from_trusted": False, "error": status == "ERROR",
            "bars": 0, "unique_bars": 0,
            "first_ts": None, "last_ts": None, "first_text": None, "last_text": None,
            "age_hours": None, "age_text": "—",
            "expected_interval_minutes": expected_interval_minutes,
            "expected_bars": NOT_AVAILABLE if status == "ERROR" else None,
            "expected_text": str(NOT_AVAILABLE) if status == "ERROR" else "—",
            "missing_bars": NOT_AVAILABLE if status == "ERROR" else None,
            "missing_text": str(NOT_AVAILABLE) if status == "ERROR" else "—",
            "coverage_pct": NOT_AVAILABLE if status == "ERROR" else 0.0,
            "coverage_text": str(NOT_AVAILABLE) if status == "ERROR" else "0.0%",
            "duplicates": 0, "duplicates_scope": "pair_timeframe",
            "stale": False, "freshness_status": status,
            "status": status, "badge": STATUS_BADGE.get(status, "ds-badge-muted"),
            "status_reason": reason,
            "trusted": False,
            "provenance_status": "ERROR" if status == "ERROR" else "MISSING",
            "legacy_untrusted": bool(legacy_rows),
            "legacy_rows": legacy_rows,
            "observation_status": observation_status,
            "observation_reason": observation_reason,
            "contract_reasons": contract_reasons,
            "score": score, "score_state": score_state, "score_text": score_text,
            "score_reason": score_reason, "score_factors": score_factors,
            "detail_url": None,
        }
    else:
        bars = int(rows or 0)
        unique = int(distinct_ts) if distinct_ts is not None else bars
        duplicates = max(0, bars - unique)
        age = _age_hours(last_ts, now)
        first_aware = _as_aware(first_ts) if first_ts is not None else None
        last_aware = _as_aware(last_ts) if last_ts is not None else None
        future = bool(last_aware is not None and now is not None
                      and last_aware > _as_aware(now))
        if (source_key == "candle" and not off_grid
                and expected_interval_minutes
                and isinstance(expected_interval_minutes, (int, float))
                and not isinstance(expected_interval_minutes, bool)
                and expected_interval_minutes > 0):
            interval_sec = expected_interval_minutes * 60.0
            if interval_sec > 0:
                for edge in (first_aware, last_aware):
                    if edge is None:
                        continue
                    if (edge.microsecond != 0
                            or abs(edge.timestamp() - round(edge.timestamp())) > 1e-6
                            or int(round(edge.timestamp())) % int(interval_sec) != 0):
                        off_grid = True
                        break
        stale = bool(age is not None and age > STALE_AFTER_HOURS and not future)
        expected_bars = None
        missing_bars = None
        coverage_pct = None
        if (expected_interval_minutes and first_aware is not None
                and last_aware is not None and last_aware >= first_aware):
            interval_sec = expected_interval_minutes * 60.0
            if interval_sec > 0:
                span_sec = (last_aware - first_aware).total_seconds()
                expected_bars = int(math.ceil(span_sec / interval_sec)) + 1
                if expected_bars > 0:
                    missing_bars = max(0, expected_bars - unique)
                    coverage_pct = min(100.0, round(
                        100.0 * min(unique, expected_bars) / expected_bars, 1))
                else:
                    expected_bars = missing_bars = coverage_pct = NOT_AVAILABLE
        na_coverage = bool(future or off_grid or observation_status == "ERROR")
        if na_coverage:
            expected_bars = missing_bars = coverage_pct = NOT_AVAILABLE
        if observation_status == "ERROR":
            status = "ERROR"
            reason = ("ERROR: CandleObservation ERROR (%s); данные не считаются "
                      "trusted" % (observation_reason or "ERROR"))
        elif future:
            status = "INCOMPLETE"
            reason = ("INCOMPLETE: timestamp в будущем относительно текущего UTC; "
                      "FUTURE_TIMESTAMPS; не FRESH")
        elif off_grid:
            status = "INCOMPLETE"
            reason = ("INCOMPLETE: OFF_GRID_TIMESTAMPS; off-grid series excluded "
                      "from trusted coverage; expected/missing/coverage NOT_AVAILABLE")
        elif expected_bars == NOT_AVAILABLE:
            status = "INCOMPLETE"
            reason = ("INCOMPLETE: ZERO_DENOMINATOR; expected/missing/coverage "
                      "NOT_AVAILABLE")
        elif duplicates > 0:
            status = "INCOMPLETE"
            reason = ("INCOMPLETE: дубликаты=%s; DUPLICATES (pair×timeframe); "
                      "строка не trusted" % duplicates)
        elif stale:
            status = "STALE"
            reason = _status_reason("STALE", age_hours=age)
        elif isinstance(missing_bars, int) and missing_bars > 0:
            status = "INCOMPLETE"
            reason = "INCOMPLETE: пропущено баров=%s, дубликатов=%s" % (
                missing_bars, duplicates)
        elif expected_bars is None:
            status = "FRESH"
            reason = ("FRESH: данные свежие; фиксированная временная сетка "
                      "не задана, покрытие баров не рассчитывается")
        else:
            status = "FRESH"
            reason = "FRESH: пропусков и дубликатов нет; покрытие 100%"
        if legacy_rows:
            status_provenance = "LEGACY_UNTRUSTED"
            reason += ("; LEGACY_UNTRUSTED: legacy-строки (%d) не считаются trusted "
                       "и не изменяются" % legacy_rows)
        elif observation_status == "ERROR":
            status_provenance = "ERROR"
        elif future or off_grid:
            status_provenance = "INCOMPLETE"
        elif duplicates or status == "INCOMPLETE":
            status_provenance = "UNTRUSTED"
        else:
            status_provenance = "TRUSTED"
        if status_reason_extra:
            reason += "; " + status_reason_extra
        badge = STATUS_BADGE.get(status, "ds-badge-muted")

        if observation_status == "ERROR":
            score = None
            score_state = "UNAVAILABLE"
            score_text = "UNAVAILABLE"
            score_reason = ("UNAVAILABLE: CandleObservation ERROR; численная оценка "
                            "не рассчитывается.")
            score_factors = ["CandleObservation ERROR → score UNAVAILABLE."]
        elif future or off_grid:
            score = None
            score_state = "UNAVAILABLE"
            score_text = "UNAVAILABLE"
            score_reason = (
                "UNAVAILABLE: %s; численная оценка качества недостоверна и "
                "не рассчитывается." % (
                    "timestamp в будущем (FUTURE_TIMESTAMPS)" if future
                    else "off-grid series (OFF_GRID_TIMESTAMPS)"))
            score_factors = [
                "Future/off-grid timestamp → строка INCOMPLETE, "
                "expected/missing/coverage NOT_AVAILABLE, score UNAVAILABLE."
            ]
        elif expected_bars is None or not expected_interval_minutes or not isinstance(expected_bars, (int, float)):
            score = None
            score_state = "UNAVAILABLE"
            score_text = "UNAVAILABLE"
            score_reason = ("UNAVAILABLE: для источника нет фиксированной "
                            "временной сетки/ожидаемого интервала; численная "
                            "оценка покрытия невозможна.")
            score_factors = ["Ожидаемый интервал/сетка не заданы → оценка UNAVAILABLE."]
        else:
            fresh_factor = (
                1.0 if (age is not None and age <= STALE_AFTER_HOURS)
                else max(0.0, STALE_AFTER_HOURS / age) if age else 0.0)
            coverage_factor = (min(1.0, max(0.0, unique / expected_bars))
                               if expected_bars else 0.0)
            dup_factor = max(0.0, 1.0 - (duplicates / float(max(1, bars))))
            score = round(100.0 * coverage_factor * fresh_factor * dup_factor, 1)
            if status != "FRESH":
                score = min(score, 99.9)
            score_state = "SCORED"
            score_text = "%.1f / 100" % score
            score_reason = ("Оценка качества данных по паре×ТФ: 100 × покрытие × "
                            "свежесть × (1 − дубликаты/бары).")
            score_factors = [
                "Покрытие: %d/%d баров → %.2f" % (
                    min(unique, expected_bars), expected_bars, coverage_factor),
                "Свежесть: возраст %s ч, порог %g ч → %.2f" % (
                    age if age is not None else "—", STALE_AFTER_HOURS, fresh_factor),
                "Дубликаты: %d → %.2f" % (duplicates, dup_factor),
                "Итог: 100 × %.2f × %.2f × %.2f = %.1f" % (
                    coverage_factor, fresh_factor, dup_factor, score),
            ]
        contract_reasons = []
        if legacy_rows:
            contract_reasons.append("LEGACY_ROW")
        if observation_status == "ERROR":
            contract_reasons.append(observation_reason or "ERROR")
        if future:
            contract_reasons.append("FUTURE_TIMESTAMPS")
        if off_grid:
            contract_reasons.append("OFF_GRID_TIMESTAMPS")
        if duplicates:
            contract_reasons.append("DUPLICATES")
        if isinstance(missing_bars, int) and missing_bars > 0:
            contract_reasons.append("MISSING_BARS")
        trusted_flag = bool(
            status == "FRESH" and not legacy_rows and not future and not off_grid
            and duplicates == 0 and not (isinstance(missing_bars, int) and missing_bars > 0)
            and observation_status != "ERROR"
            and (trusted_rows is None or trusted_rows >= bars)
        )
        provenance_status = status_provenance
        if legacy_rows:
            provenance_status = "LEGACY_UNTRUSTED"
        elif trusted_flag:
            provenance_status = "TRUSTED"
        elif observation_status == "ERROR":
            provenance_status = "ERROR"
        elif future or off_grid:
            provenance_status = "INCOMPLETE"
        elif duplicates or status == "INCOMPLETE":
            provenance_status = "UNTRUSTED"
        detail_url = None
        if source_key == "candle" and exchange != "—":
            detail_url = "/data-quality/?" + urlencode({
                "exchange": exchange,
                "symbol": symbol,
                "timeframe": timeframe,
                "limit": DETAIL_DEFAULT_LIMIT,
            })
        row = {
            "source_key": source_key, "source": source,
            "exchange": exchange, "symbol": symbol, "timeframe": timeframe,
            "present": True, "unavailable": False, "not_applicable": False,
            "excluded_from_trusted": False, "error": observation_status == "ERROR",
            "bars": bars, "unique_bars": unique,
            "first_ts": first_ts, "last_ts": last_ts,
            "first_text": _fmt_ts(first_ts), "last_text": _fmt_ts(last_ts),
            "age_hours": age, "age_text": str(age) if age is not None else "—",
            "expected_interval_minutes": expected_interval_minutes,
            "expected_bars": expected_bars,
            "expected_text": (str(expected_bars) if expected_bars is not None else "—"),
            "missing_bars": missing_bars,
            "missing_text": (str(missing_bars) if missing_bars is not None else "—"),
            "coverage_pct": coverage_pct,
            "coverage_text": (
                ("%s%%" % coverage_pct) if isinstance(coverage_pct, (int, float))
                else (str(coverage_pct) if coverage_pct is not None else "— (нет сетки)")
            ),
            "duplicates": duplicates, "duplicates_scope": "pair_timeframe",
            "stale": stale,
            "freshness_status": (
                "ERROR" if observation_status == "ERROR"
                else "INCOMPLETE" if (future or off_grid or duplicates > 0)
                else ("STALE" if stale else "FRESH")
            ),
            "integrity_status": (
                "ERROR" if observation_status == "ERROR"
                else "INCOMPLETE" if (duplicates > 0 or off_grid or future or
                                      (isinstance(missing_bars, int) and missing_bars > 0))
                else "OK"
            ),
            "status": status, "badge": badge, "status_reason": reason,
            "trusted": trusted_flag,
            "provenance_status": provenance_status,
            "legacy_untrusted": bool(legacy_rows),
            "legacy_rows": legacy_rows,
            "observation_status": observation_status,
            "observation_reason": observation_reason,
            "contract_reasons": contract_reasons,
            "score": score, "score_state": score_state, "score_text": score_text,
            "score_reason": score_reason, "score_factors": score_factors,
            "detail_url": detail_url,
        }
    return row


def _matrix_sort_key(row, sort):
    status_order = {
        "UNAVAILABLE": 0, "ERROR": 1, "MISSING": 2, "STALE": 3,
        "INCOMPLETE": 4, "FRESH": 5, "EXCLUDED_FROM_TRUSTED": 6,
        "NOT_APPLICABLE": 7,
    }
    base = (row.get("exchange") or "", row.get("symbol") or "",
            row.get("timeframe") or "", row.get("source") or "")
    raw_cov = row.get("coverage_pct")
    cov = raw_cov if isinstance(raw_cov, (int, float)) else None
    if sort == "coverage_asc":
        return (cov is None, cov if cov is not None else 0.0,
                status_order.get(row["status"], 9)) + base
    if sort == "coverage_desc":
        return (cov is None, -(cov if cov is not None else 0.0),
                status_order.get(row["status"], 9)) + base
    if sort == "age_desc":
        age = row.get("age_hours")
        return (age is None, -(age if age is not None else 0.0),
                status_order.get(row["status"], 9)) + base
    if sort == "exchange":
        return (row.get("exchange") or "", row.get("symbol") or "",
                row.get("timeframe") or "", row.get("source") or "")
    if sort == "symbol":
        return (row.get("symbol") or "", row.get("exchange") or "",
                row.get("timeframe") or "", row.get("source") or "")
    if sort == "timeframe":
        return (row.get("timeframe") or "", row.get("exchange") or "",
                row.get("symbol") or "", row.get("source") or "")
    if sort == "source":
        return (row.get("source") or "", row.get("exchange") or "",
                row.get("symbol") or "", row.get("timeframe") or "")
    return (status_order.get(row["status"], 9),
            cov if cov is not None else 999.0,
            row.get("age_hours") is None,
            -(row.get("age_hours") or 0.0)) + base


def _url_with_params(params):
    clean = {k: v for k, v in params.items() if v not in (None, "")}
    return "/data-quality/?" + urlencode(clean)


def _build_coverage_matrix(now, filters, pairs_total, source_health=None):
    """Build global coverage rows and a filtered display view.

    SQL aggregates are always evaluated for the global pair scope (up to
    MATRIX_PAIR_LIMIT) so Dependency Impact and Remediation Priorities do not
    depend on matrix filters. Read errors are tracked per source and produce
    explicit UNAVAILABLE rows; they never become fake MISSING rows.
    """
    errors = []
    source_errors = {}
    enabled = {key: _source_allowed(filters, key)
               for key, _label in MATRIX_SOURCES}
    pairs_truncated = False
    pair_read_error = False
    try:
        fetched = list(TradingPair.objects.select_related("exchange").order_by(
            "exchange__exchange_id", "symbol", "id")[:MATRIX_PAIR_LIMIT + 1])
        pairs_truncated = len(fetched) > MATRIX_PAIR_LIMIT
        pairs = fetched[:MATRIX_PAIR_LIMIT]
    except Exception as exc:  # noqa: BLE001
        logger.warning("Data quality [matrix:pairs] unavailable: %s", exc)
        pair_read_error = True
        pair_error = (
            "UNAVAILABLE: ошибка чтения TradingPair: %s; источники, зависящие "
            "от universe пар, помечены UNAVAILABLE (fail-closed)." % exc)
        errors.append(pair_error)
        for key, _label in MATRIX_SOURCES:
            source_errors[key] = pair_error
        pairs = []
    pair_meta = []
    for pair in pairs:
        pair_meta.append({
            "id": pair.pk,
            "exchange": pair.exchange.exchange_id if pair.exchange else None,
            "symbol": pair.symbol,
        })
    meta_by_id = {pm["id"]: pm for pm in pair_meta}
    pair_ids = [p["id"] for p in pair_meta]

    health = source_health or {}

    def health_failed(key):
        src = health.get(MATRIX_SOURCE_BY_KEY[key])
        return bool(src and src.get("status") == "UNAVAILABLE")

    def fail_source(key, message=None):
        name = MATRIX_SOURCE_BY_KEY[key]
        if message is None:
            src = health.get(name)
            message = (src or {}).get("status_reason") or (
                "UNAVAILABLE: источник %s недоступен" % name)
        if key not in source_errors:
            source_errors[key] = message
            errors.append(message)

    failed = {key: False for key, _label in MATRIX_SOURCES}
    candle_groups = {}
    observation_groups = {}
    funding_groups = []
    oi_groups = []
    derivatives_groups = []
    legacy_filter = Q(
        event_timestamp__isnull=True, collection_timestamp__isnull=True,
        source_exchange__isnull=True, status__isnull=True,
        schema_ingestion_version__isnull=True,
    )
    trusted_filter = Q(
        status="OK", event_timestamp__isnull=False,
        collection_timestamp__isnull=False, source_exchange__isnull=False,
        schema_ingestion_version__isnull=False,
    )

    for key in ("candle", "funding", "oi", "derivatives"):
        if health_failed(key):
            failed[key] = True
            fail_source(key)
            continue
        if not pair_ids:
            continue
        try:
            if key == "candle":
                rows = (Candle.objects.filter(pair_id__in=pair_ids)
                        .values("pair_id", "timeframe").annotate(
                            rows=Count("id"),
                            distinct_ts=Count("timestamp", distinct=True),
                            first=Min("timestamp"), last=Max("timestamp"),
                            legacy_rows=Count("id", filter=legacy_filter),
                            trusted_rows=Count("id", filter=trusted_filter)))
                for g in rows:
                    candle_groups[(g["pair_id"], g["timeframe"])] = g
            elif key == "funding":
                funding_groups = list(
                    FundingHistory.objects.filter(pair_id__in=pair_ids)
                    .values("pair_id", "interval_hours").annotate(
                        rows=Count("id"),
                        distinct_ts=Count("timestamp", distinct=True),
                        first=Min("timestamp"), last=Max("timestamp")))
            elif key == "oi":
                oi_groups = list(
                    OpenInterestHistory.objects.filter(pair_id__in=pair_ids)
                    .values("pair_id").annotate(
                        rows=Count("id"),
                        distinct_ts=Count("timestamp", distinct=True),
                        first=Min("timestamp"), last=Max("timestamp")))
            elif key == "derivatives":
                derivatives_groups = list(
                    DerivativesMetric.objects.filter(pair_id__in=pair_ids)
                    .values("pair_id").annotate(
                        rows=Count("id"),
                        distinct_ts=Count("timestamp", distinct=True),
                        first=Min("timestamp"), last=Max("timestamp")))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Data quality [matrix:%s] unavailable: %s", key, exc)
            failed[key] = True
            fail_source(key, "UNAVAILABLE: ошибка чтения %s: %s; строки не "
                              "трактуются как отсутствие данных" % (
                                  MATRIX_SOURCE_BY_KEY[key], exc))

    if pair_ids:
        try:
            obs_rows = list(
                CandleObservation.objects.filter(pair_id__in=pair_ids)
                .values("pair_id", "timeframe", "status", "reason_code")
                .annotate(count=Count("id"), last=Max("collection_timestamp"))
            )
            for o in obs_rows:
                observation_groups.setdefault(
                    (o["pair_id"], o["timeframe"]), []).append(o)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Data quality [matrix:candle-observations] unavailable: %s", exc)

    def _observation_for(pid, tf):
        rows = observation_groups.get((pid, tf), [])
        if not rows:
            return None, None
        error_rows = [r for r in rows if r.get("status") == "ERROR"]
        pool = error_rows or rows
        latest = max(
            pool,
            key=lambda r: _as_aware(r.get("last")) if r.get("last") is not None
            else datetime.min.replace(tzinfo=dt_timezone.utc),
        )
        return latest.get("status"), latest.get("reason_code")

    global_rows = []
    lookup = {}
    global_by_pair = {}

    def add_global(row, pair_id):
        global_rows.append(row)
        global_by_pair.setdefault((row["source_key"], pair_id), []).append(row)
        lookup[(row["source_key"], pair_id, row["timeframe"])] = row

    # --- Candle: all supported timeframes per pair -------------------------
    for pm in pair_meta:
        pid, ex, sym = pm["id"], pm["exchange"], pm["symbol"]
        for tf in CANDLE_TIMEFRAMES:
            obs_status, obs_reason = _observation_for(pid, tf)
            if tf in EXCLUDED_CANDLE_TIMEFRAMES:
                row = _matrix_empty_row(
                    "candle", "Candle (OHLCV)", ex, sym, tf,
                    status="EXCLUDED_FROM_TRUSTED",
                    reason=("EXCLUDED_FROM_TRUSTED: Candle timeframe 12h исключён "
                            "из trusted Candle inputs; FundingHistory interval_hours=12 "
                            "остаётся независимым."),
                    expected_interval_minutes=TF_MINUTES[tf],
                    contract_reasons=["CANDLE_12H_EXCLUDED"],
                    observation_status=obs_status,
                    observation_reason=obs_reason,
                )
            elif failed["candle"]:
                row = _matrix_empty_row(
                    "candle", "Candle (OHLCV)", ex, sym, tf,
                    status="UNAVAILABLE", reason=source_errors["candle"],
                    expected_interval_minutes=TF_MINUTES[tf],
                    observation_status=obs_status,
                    observation_reason=obs_reason)
            else:
                g = candle_groups.get((pid, tf))
                if g:
                    off_grid = False
                    if g.get("first") is not None and g.get("last") is not None:
                        diag_edges = _diagnose_stamps(
                            [g["first"], g["last"]], TF_MINUTES[tf], now)
                        off_grid = bool(diag_edges["misaligned"] > 0)
                    row = _matrix_row(
                        "candle", "Candle (OHLCV)", ex, sym, tf,
                        present=True, rows=g["rows"],
                        distinct_ts=g["distinct_ts"], first_ts=g["first"],
                        last_ts=g["last"], now=now,
                        expected_interval_minutes=TF_MINUTES[tf],
                        legacy_rows=int(g.get("legacy_rows") or 0),
                        trusted_rows=int(g.get("trusted_rows") or 0),
                        observation_status=obs_status,
                        observation_reason=obs_reason,
                        off_grid=off_grid)
                else:
                    row = _matrix_row(
                        "candle", "Candle (OHLCV)", ex, sym, tf,
                        present=False, rows=0, distinct_ts=0, first_ts=None,
                        last_ts=None, now=now,
                        expected_interval_minutes=TF_MINUTES[tf],
                        legacy_rows=0,
                        observation_status=obs_status,
                        observation_reason=obs_reason)
            add_global(row, pid)

    # --- FundingHistory: actual intervals, default 8h only when no data ----
    observed_funding = {}
    if not failed["funding"]:
        for g in funding_groups:
            pid = g["pair_id"]
            pm = meta_by_id.get(pid)
            if pm is None:
                continue
            hours = int(g.get("interval_hours") or 8)
            tf = "%dh" % hours
            observed_funding.setdefault(pid, set()).add(tf)
            row = _matrix_row(
                "funding", "FundingHistory", pm["exchange"], pm["symbol"], tf,
                present=True, rows=g["rows"], distinct_ts=g["distinct_ts"],
                first_ts=g["first"], last_ts=g["last"], now=now,
                expected_interval_minutes=hours * 60)
            add_global(row, pid)
    for pm in pair_meta:
        pid, ex, sym = pm["id"], pm["exchange"], pm["symbol"]
        if failed["funding"]:
            row = _matrix_empty_row(
                "funding", "FundingHistory", ex, sym, "8h",
                status="UNAVAILABLE", reason=source_errors["funding"],
                expected_interval_minutes=8 * 60)
            add_global(row, pid)
        elif pid not in observed_funding:
            row = _matrix_row(
                "funding", "FundingHistory", ex, sym, "8h",
                present=False, rows=0, distinct_ts=0, first_ts=None,
                last_ts=None, now=now, expected_interval_minutes=8 * 60,
                status_reason_extra="интервал по умолчанию 8h при отсутствии данных")
            add_global(row, pid)

    # --- OpenInterestHistory: snapshot only --------------------------------
    oi_seen = set()
    if not failed["oi"]:
        for g in oi_groups:
            pid = g["pair_id"]
            pm = meta_by_id.get(pid)
            if pm is None:
                continue
            oi_seen.add(pid)
            row = _matrix_row(
                "oi", "OpenInterestHistory", pm["exchange"], pm["symbol"],
                "snapshot", present=True, rows=g["rows"],
                distinct_ts=g["distinct_ts"], first_ts=g["first"],
                last_ts=g["last"], now=now, expected_interval_minutes=None,
                status_reason_extra="временная сетка не задана")
            add_global(row, pid)
    for pm in pair_meta:
        pid, ex, sym = pm["id"], pm["exchange"], pm["symbol"]
        if failed["oi"]:
            row = _matrix_empty_row(
                "oi", "OpenInterestHistory", ex, sym, "snapshot",
                status="UNAVAILABLE", reason=source_errors["oi"],
                expected_interval_minutes=None)
            add_global(row, pid)
        elif pid not in oi_seen:
            row = _matrix_row(
                "oi", "OpenInterestHistory", ex, sym, "snapshot",
                present=False, rows=0, distinct_ts=0, first_ts=None,
                last_ts=None, now=now, expected_interval_minutes=None)
            add_global(row, pid)

    # --- DerivativesMetric: 5m collector cadence only ----------------------
    deriv_seen = set()
    if not failed["derivatives"]:
        for g in derivatives_groups:
            pid = g["pair_id"]
            pm = meta_by_id.get(pid)
            if pm is None:
                continue
            deriv_seen.add(pid)
            row = _matrix_row(
                "derivatives", "DerivativesMetric", pm["exchange"],
                pm["symbol"], "5m", present=True, rows=g["rows"],
                distinct_ts=g["distinct_ts"], first_ts=g["first"],
                last_ts=g["last"], now=now, expected_interval_minutes=5)
            add_global(row, pid)
    for pm in pair_meta:
        pid, ex, sym = pm["id"], pm["exchange"], pm["symbol"]
        if failed["derivatives"]:
            row = _matrix_empty_row(
                "derivatives", "DerivativesMetric", ex, sym, "5m",
                status="UNAVAILABLE", reason=source_errors["derivatives"],
                expected_interval_minutes=5)
            add_global(row, pid)
        elif pid not in deriv_seen:
            row = _matrix_row(
                "derivatives", "DerivativesMetric", ex, sym, "5m",
                present=False, rows=0, distinct_ts=0, first_ts=None,
                last_ts=None, now=now, expected_interval_minutes=5)
            add_global(row, pid)

    # --- Filtered display rows (filters never alter global_rows) ------------
    def pair_matches(pm):
        if filters["exchange"] and pm["exchange"] != filters["exchange"]:
            return False
        if filters["symbol"] and filters["symbol"].lower() not in pm["symbol"].lower():
            return False
        return True

    filtered_pairs = [pm for pm in pair_meta if pair_matches(pm)]
    tf_filter = filters["timeframe"]
    display_rows = []

    def support_text(key):
        name = MATRIX_SOURCE_BY_KEY[key]
        values = SOURCE_TIMEFRAME_SUPPORT[name]
        if key == "funding":
            return "1h..24h (funding interval; по умолчанию 8h)"
        return ", ".join(values)

    def expected_minutes_for(key, tf):
        if key == "candle":
            return TF_MINUTES.get(tf)
        if key == "funding":
            m = re.match(r"^(\d+)h$", tf or "")
            return int(m.group(1)) * 60 if m else None
        if key == "derivatives":
            return 5
        return None

    def supported_tf(key, tf, pid):
        if key == "candle":
            return tf in TRUSTED_CANDLE_TIMEFRAMES
        if key == "funding":
            if tf in FUNDING_TIMEFRAMES:
                return True
            return tf in observed_funding.get(pid, set())
        if key == "oi":
            return tf == "snapshot"
        if key == "derivatives":
            return tf == "5m"
        return False

    for pm in filtered_pairs:
        pid, ex, sym = pm["id"], pm["exchange"], pm["symbol"]
        for key, _label in MATRIX_SOURCES:
            if not enabled[key]:
                continue
            name = MATRIX_SOURCE_BY_KEY[key]
            if not tf_filter:
                for row in global_by_pair.get((key, pid), []):
                    display_rows.append(row)
                continue
            if key == "candle" and tf_filter in EXCLUDED_CANDLE_TIMEFRAMES:
                row = lookup.get((key, pid, tf_filter))
                if row is None:
                    obs_status, obs_reason = _observation_for(pid, tf_filter)
                    row = _matrix_empty_row(
                        key, name, ex, sym, tf_filter,
                        status="EXCLUDED_FROM_TRUSTED",
                        reason=("EXCLUDED_FROM_TRUSTED: Candle timeframe 12h "
                                "исключён из trusted Candle inputs; FundingHistory "
                                "interval_hours=12 остаётся независимым."),
                        expected_interval_minutes=TF_MINUTES.get(tf_filter),
                        contract_reasons=["CANDLE_12H_EXCLUDED"],
                        observation_status=obs_status,
                        observation_reason=obs_reason)
                display_rows.append(row)
                continue
            if not supported_tf(key, tf_filter, pid):
                display_rows.append(_matrix_empty_row(
                    key, name, ex, sym, tf_filter, status="NOT_APPLICABLE",
                    reason=("NOT_APPLICABLE: источник %s не поддерживает "
                            "интервал %s; поддерживаются: %s") % (
                                name, tf_filter, support_text(key)),
                    expected_interval_minutes=expected_minutes_for(key, tf_filter)))
                continue
            if failed[key]:
                display_rows.append(_matrix_empty_row(
                    key, name, ex, sym, tf_filter, status="UNAVAILABLE",
                    reason=source_errors[key],
                    expected_interval_minutes=expected_minutes_for(key, tf_filter)))
                continue
            if key == "candle":
                row = lookup.get((key, pid, tf_filter))
                if row is None:
                    obs_status, obs_reason = _observation_for(pid, tf_filter)
                    row = _matrix_row(
                        key, name, ex, sym, tf_filter, present=False, rows=0,
                        distinct_ts=0, first_ts=None, last_ts=None, now=now,
                        expected_interval_minutes=TF_MINUTES.get(tf_filter),
                        observation_status=obs_status,
                        observation_reason=obs_reason)
                display_rows.append(row)
            elif key == "funding":
                observed = observed_funding.get(pid, set())
                if tf_filter in observed:
                    display_rows.append(lookup[(key, pid, tf_filter)])
                elif not observed:
                    display_rows.append(_matrix_row(
                        key, name, ex, sym, tf_filter, present=False, rows=0,
                        distinct_ts=0, first_ts=None, last_ts=None, now=now,
                        expected_interval_minutes=expected_minutes_for(key, tf_filter)))
                else:
                    display_rows.append(_matrix_empty_row(
                        key, name, ex, sym, tf_filter, status="NOT_APPLICABLE",
                        reason=("NOT_APPLICABLE: у пары наблюдаемый интервал "
                                "FundingHistory %s; запрошенный %s не применим") % (
                                    ", ".join(sorted(observed)), tf_filter),
                        expected_interval_minutes=expected_minutes_for(key, tf_filter)))
            elif key == "oi":
                row = lookup.get((key, pid, "snapshot"))
                if row is not None:
                    display_rows.append(row)
            elif key == "derivatives":
                row = lookup.get((key, pid, "5m"))
                if row is not None:
                    display_rows.append(row)

    outside_filter_state = "NO_MATCH"
    outside_filter_match = False
    if pairs_truncated and (filters["exchange"] or filters["symbol"]):
        try:
            q = TradingPair.objects.all()
            if filters["exchange"]:
                q = q.filter(exchange__exchange_id=filters["exchange"])
            if filters["symbol"]:
                q = q.filter(symbol__icontains=filters["symbol"])
            if pair_ids:
                q = q.exclude(pk__in=pair_ids)
            matched = bool(q.exists())
            outside_filter_state = "MATCH" if matched else "NO_MATCH"
            outside_filter_match = matched
        except Exception as exc:  # noqa: BLE001
            logger.warning("Data quality [matrix:outside-filter] unavailable: %s", exc)
            outside_filter_state = "UNAVAILABLE"
            outside_filter_match = None
            errors.append(
                "UNAVAILABLE: auxiliary-запрос проверки совпадений фильтра за "
                "пределами глобальной выборки (TradingPair) завершился ошибкой: "
                "%s; состояние совпадения неизвестно, нельзя утверждать "
                "отсутствие совпадений." % exc)

    display_rows.sort(key=lambda r: _matrix_sort_key(r, filters["sort"]))
    total = len(display_rows)
    pages = max(1, int(math.ceil(total / float(MATRIX_PAGE_SIZE)))) if total else 1
    page = max(1, min(filters["matrix_page"], pages))
    start_idx = (page - 1) * MATRIX_PAGE_SIZE
    shown = display_rows[start_idx:start_idx + MATRIX_PAGE_SIZE]
    base_params = {
        "exchange": filters["exchange"], "symbol": filters["symbol"],
        "timeframe": filters["timeframe"], "source": filters["source"],
        "sort": filters["sort"] if filters["sort"] != "priority" else "",
    }
    prev_url = next_url = None
    if page > 1:
        prev_url = _url_with_params(dict(base_params, matrix_page=page - 1))
    if page < pages:
        next_url = _url_with_params(dict(base_params, matrix_page=page + 1))
    return {
        "rows": shown,
        "all_rows": global_rows,
        "global_rows": global_rows,
        "total": total,
        "pages": pages,
        "page": page,
        "limit": MATRIX_PAGE_SIZE,
        "shown": len(shown),
        "truncated": total > MATRIX_PAGE_SIZE,
        "pairs_truncated": pairs_truncated,
        "pair_limit": MATRIX_PAIR_LIMIT,
        "errors": errors,
        "source_errors": source_errors,
        "pair_read_error": pair_read_error,
        "filter_outside_global_sample": outside_filter_match,
        "filter_outside_state": outside_filter_state,
        "prev_url": prev_url,
        "next_url": next_url,
        "pairs_considered": len(filtered_pairs),
        "pairs_total": pairs_total,
    }


def _diagnose_stamps(stamps, minutes, now, legacy_compat=False):
    """Pure temporal diagnostics for an arbitrary timestamp sequence.

    out_of_order is defined for the supplied input sequence BEFORE sorting.
    DB-backed detail queries use SQL ORDER BY timestamp and do not have a
    persisted insertion sequence, so the view does not claim that check.

    legacy_compat is used only for DB-backed detail of an all-legacy Candle
    series (no P3-05A provenance columns): such rows remain untrusted and are
    reported as LEGACY_UNTRUSTED, while their historical numeric gap view is
    preserved for backward compatibility. New/trusted and mixed series always
    use strict NOT_AVAILABLE semantics for off-grid timestamps.
    """
    from collections import Counter
    raw = list(stamps or [])
    interval_sec = (
        minutes * 60.0
        if isinstance(minutes, (int, float)) and not isinstance(minutes, bool)
        and minutes > 0 else None
    )
    now_aware = _as_aware(now) if now is not None else None
    normalized = [None if ts is None else _as_aware(ts) for ts in raw]
    none_timestamps = sum(1 for ts in raw if ts is None)

    non_none = [v for v in normalized if v is not None]
    counts = Counter(non_none)
    duplicates = sum(c - 1 for c in counts.values() if c > 1)

    out_of_order = 0
    prev = None
    for cur in normalized:
        if cur is None:
            continue
        if prev is not None and cur < prev:
            out_of_order += 1
        prev = cur

    naive = sum(1 for ts in raw if ts is not None and timezone.is_naive(ts))
    misaligned = 0
    future_bars = 0
    invalid_aware = []
    for ts, aware in zip(raw, normalized):
        if ts is None or aware is None:
            continue
        bad = False
        if timezone.is_naive(ts):
            bad = True
        if (aware.microsecond != 0
                or abs(aware.timestamp() - round(aware.timestamp())) > 1e-6):
            misaligned += 1
            bad = True
        elif interval_sec is not None and int(round(aware.timestamp())) % int(interval_sec) != 0:
            misaligned += 1
            bad = True
        if now_aware is not None and aware > now_aware:
            future_bars += 1
            bad = True
        if bad:
            invalid_aware.append(aware)
    invalid_timestamps = len(invalid_aware) + none_timestamps

    unique_aware = sorted({v for v in normalized if v is not None})
    gaps = []
    missing_bars = 0
    if interval_sec is not None:
        for a, b in zip(unique_aware, unique_aware[1:]):
            delta_sec = (b - a).total_seconds()
            ratio = delta_sec / interval_sec
            nearest = round(ratio)
            steps = int(nearest) if abs(ratio - nearest) <= 1e-9 else int(math.ceil(ratio))
            if steps > 1:
                miss = steps - 1
                missing_bars += miss
                gaps.append({
                    "after": a, "before": b, "missing": miss,
                    "after_text": _fmt_ts(a), "before_text": _fmt_ts(b),
                })
    na_coverage = bool(
        (misaligned and not legacy_compat)
        or future_bars or naive or none_timestamps
        or not unique_aware or interval_sec is None
    )
    expected_bars = None
    coverage_pct = None
    if not na_coverage:
        expected_bars = len(unique_aware) + missing_bars
        if expected_bars > 0:
            coverage_pct = min(100.0, round(
                100.0 * len(unique_aware) / expected_bars, 1))
        else:
            expected_bars = NOT_AVAILABLE
            coverage_pct = NOT_AVAILABLE
    if na_coverage:
        expected_bars = NOT_AVAILABLE
        missing_bars = NOT_AVAILABLE
        coverage_pct = NOT_AVAILABLE
    contract_reasons = []
    if future_bars:
        contract_reasons.append("FUTURE_TIMESTAMPS")
    if misaligned:
        contract_reasons.append("OFF_GRID_TIMESTAMPS")
    if naive:
        contract_reasons.append("NAIVE_TIMESTAMPS")
    if duplicates:
        contract_reasons.append("DUPLICATES")
    if isinstance(missing_bars, int) and missing_bars > 0:
        contract_reasons.append("MISSING_BARS")
    if none_timestamps or invalid_timestamps:
        contract_reasons.append("INVALID_TIMESTAMPS")
    if not unique_aware:
        contract_reasons.append("ZERO_DENOMINATOR")
    if isinstance(expected_bars, (int, float)) and not isinstance(expected_bars, bool):
        if expected_bars <= 0:
            expected_bars = NOT_AVAILABLE
            missing_bars = NOT_AVAILABLE
            coverage_pct = NOT_AVAILABLE
            if "ZERO_DENOMINATOR" not in contract_reasons:
                contract_reasons.append("ZERO_DENOMINATOR")
    trusted_series = bool(
        unique_aware and not duplicates and not misaligned and not future_bars
        and not naive and not none_timestamps and interval_sec is not None
        and (isinstance(missing_bars, int) and missing_bars == 0)
    )

    first_problem = last_problem = None
    if gaps:
        def gap_view(g):
            return {
                "kind": "gap", "after": g["after"], "before": g["before"],
                "missing": g["missing"], "after_text": g["after_text"],
                "before_text": g["before_text"],
                "timestamp_text": "%s → %s" % (g["after_text"], g["before_text"]),
            }
        first_problem = gap_view(gaps[0])
        last_problem = gap_view(gaps[-1])
    elif duplicates:
        dup_vals = sorted(v for v, c in counts.items()
                          if v is not None and c > 1)
        if dup_vals:
            first_problem = {"kind": "duplicate", "timestamp": dup_vals[0],
                             "timestamp_text": _fmt_ts(dup_vals[0])}
            last_problem = {"kind": "duplicate", "timestamp": dup_vals[-1],
                            "timestamp_text": _fmt_ts(dup_vals[-1])}
    if first_problem is None and (invalid_aware or none_timestamps):
        if invalid_aware:
            first_ts = min(invalid_aware)
            last_ts = max(invalid_aware)
        else:
            first_ts = last_ts = None
        first_problem = {"kind": "invalid_timestamp", "timestamp": first_ts,
                         "timestamp_text": _fmt_ts(first_ts)}
        last_problem = {"kind": "invalid_timestamp", "timestamp": last_ts,
                        "timestamp_text": _fmt_ts(last_ts)}

    return {
        "duplicates": duplicates,
        "duplicates_scope": "pair_timeframe",
        "out_of_order": out_of_order,
        "misaligned": misaligned,
        "naive": naive,
        "future_bars": future_bars,
        "none_timestamps": none_timestamps,
        "invalid_timestamps": invalid_timestamps,
        "gap_count": len(gaps),
        "missing_bars": missing_bars,
        "expected_bars": expected_bars,
        "unique_bars": len(unique_aware),
        "coverage_pct": coverage_pct,
        "off_grid": misaligned > 0,
        "trusted": trusted_series,
        "provenance_status": (
            "INCOMPLETE" if (misaligned or future_bars)
            else ("UNTRUSTED" if (duplicates or not trusted_series) else "TRUSTED")
        ),
        "contract_reasons": contract_reasons,
        "gaps": gaps,
        "first_problem": first_problem,
        "last_problem": last_problem,
    }


def _pair_detail(request, now, filters=None):
    """Per-pair/timeframe gap & duplicate check on the last N closed candles."""
    if filters is None:
        symbol = (request.GET.get("symbol") or "").strip()[:64]
        raw_tf = (request.GET.get("timeframe") or "1h").strip()[:16]
        tf = raw_tf if raw_tf in TF_MINUTES else "1h"
        try:
            limit = int(request.GET.get("limit") or DETAIL_DEFAULT_LIMIT)
        except (TypeError, ValueError):
            limit = DETAIL_DEFAULT_LIMIT
        limit = max(DETAIL_MIN_LIMIT, min(DETAIL_MAX_LIMIT, limit))
        exchange = (request.GET.get("exchange") or "").strip()[:64]
    else:
        symbol = filters["symbol"]
        tf = filters["detail_timeframe"]
        limit = filters["limit"]
        exchange = filters["exchange"]
    out = {
        "symbol": symbol, "timeframe": tf, "limit": limit,
        "exchange": exchange,
        "requested": bool(symbol), "found": False, "status": None,
        "badge": "ds-badge-muted", "message": "", "gaps": [],
        "gap_count": 0, "missing_bars": NOT_AVAILABLE, "duplicates": 0,
        "duplicates_scope": "pair_timeframe",
        "bars": 0, "unique_bars": 0, "first_text": None, "last_text": None,
        "age_hours": None, "coverage_pct": NOT_AVAILABLE,
        "expected_bars": NOT_AVAILABLE,
        "out_of_order": None,
        "order_semantics": "sql_sorted_no_persisted_sequence",
        "misaligned": 0, "naive": 0, "future_bars": 0,
        "none_timestamps": 0, "invalid_timestamps": 0, "has_history": False,
        "freshness_status": "MISSING", "integrity_status": "MISSING",
        "window_limited": False, "gaps_truncated": False,
        "first_problem": None, "last_problem": None,
        "expected_text": str(NOT_AVAILABLE), "coverage_text": str(NOT_AVAILABLE),
        "age_text": "—",
        "trusted": False, "provenance_status": "MISSING",
        "legacy_untrusted": False, "legacy_rows": 0,
        "excluded_from_trusted": False,
        "contract_reasons": [], "off_grid": False,
        "observation_status": None, "observation_reason": None,
        "observation_detail": None,
        "score": None, "score_state": "UNAVAILABLE", "score_text": "UNAVAILABLE",
    }
    if not symbol:
        out["message"] = "Укажите инструмент (symbol) и таймфрейм для проверки разрывов и дубликатов."
        return out
    pair_qs = TradingPair.objects.select_related("exchange").filter(
        symbol__iexact=symbol)
    if exchange:
        pair_qs = pair_qs.filter(exchange__exchange_id=exchange)
    try:
        matches = list(pair_qs.order_by("id"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Data quality [detail:pair] unavailable: %s", exc)
        out["status"] = "UNAVAILABLE"
        out["badge"] = STATUS_BADGE["UNAVAILABLE"]
        out["freshness_status"] = "UNAVAILABLE"
        out["integrity_status"] = "UNAVAILABLE"
        out["provenance_status"] = "UNAVAILABLE"
        out["message"] = "Ошибка чтения TradingPair; отсутствие пары не утверждается."
        return out
    if not matches:
        out["message"] = "Инструмент не найден: %s" % symbol
        return out
    if len(matches) > 1 and not exchange:
        exchanges = []
        for item in matches:
            ex_id = item.exchange.exchange_id if item.exchange else "—"
            if ex_id not in exchanges:
                exchanges.append(ex_id)
        out["ambiguous"] = True
        out["status"] = "UNAVAILABLE"
        out["badge"] = STATUS_BADGE["UNAVAILABLE"]
        out["freshness_status"] = "UNAVAILABLE"
        out["integrity_status"] = "UNAVAILABLE"
        out["provenance_status"] = "UNAVAILABLE"
        out["message"] = (
            "Символ %s найден на нескольких биржах (%s); укажите exchange в фильтре. "
            "Detail-диагностика не выбирает пару молча." % (
                symbol, ", ".join(exchanges)))
        return out
    pair = matches[0]
    out["found"] = True
    out["pair_label"] = "%s (id=%s)" % (pair.symbol, pair.pk)
    out["exchange"] = pair.exchange.exchange_id if pair.exchange else "—"
    if tf in EXCLUDED_CANDLE_TIMEFRAMES:
        out.update({
            "status": "EXCLUDED_FROM_TRUSTED",
            "badge": STATUS_BADGE["EXCLUDED_FROM_TRUSTED"],
            "freshness_status": "EXCLUDED_FROM_TRUSTED",
            "integrity_status": "EXCLUDED_FROM_TRUSTED",
            "excluded_from_trusted": True,
            "trusted": False,
            "provenance_status": "EXCLUDED_FROM_TRUSTED",
            "contract_reasons": ["CANDLE_12H_EXCLUDED"],
            "expected_bars": NOT_AVAILABLE,
            "missing_bars": NOT_AVAILABLE,
            "coverage_pct": NOT_AVAILABLE,
            "expected_text": str(NOT_AVAILABLE),
            "coverage_text": str(NOT_AVAILABLE),
            "score": None,
            "score_state": "UNAVAILABLE",
            "score_text": "UNAVAILABLE",
            "message": ("EXCLUDED_FROM_TRUSTED: Candle timeframe 12h исключён из "
                        "trusted Candle inputs; FundingHistory interval_hours=12 "
                        "остаётся независимым."),
        })
        return out
    try:
        raw_desc = list(
            Candle.objects.filter(pair=pair, timeframe=tf)
            .order_by("-timestamp").values_list(
                "timestamp", "event_timestamp", "collection_timestamp",
                "source_exchange", "status", "schema_ingestion_version",
            )[:limit + 1])
    except Exception as exc:  # noqa: BLE001
        logger.warning("Data quality [detail] unavailable: %s", exc)
        out["status"] = "UNAVAILABLE"
        out["badge"] = STATUS_BADGE["UNAVAILABLE"]
        out["freshness_status"] = "UNAVAILABLE"
        out["integrity_status"] = "UNAVAILABLE"
        out["provenance_status"] = "UNAVAILABLE"
        out["message"] = "Ошибка чтения свечей; пустой результат не трактуется как отсутствие данных."
        return out
    if len(raw_desc) > limit:
        out["window_limited"] = True
        raw_desc = raw_desc[:limit]
    desc = list(reversed(raw_desc))
    stamps = [row[0] for row in desc]
    out["bars"] = len(stamps)
    legacy_rows = sum(
        1 for row in desc
        if all(value is None for value in row[1:])
    )
    trusted_rows = sum(
        1 for row in desc
        if row[4] == "OK" and all(value is not None for value in row[1:5])
    )
    out["legacy_rows"] = legacy_rows
    out["legacy_untrusted"] = legacy_rows > 0
    try:
        latest_obs = (
            CandleObservation.objects.filter(pair=pair, timeframe=tf)
            .order_by("-collection_timestamp", "-id")
            .values("status", "reason_code", "detail").first()
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Data quality [detail:observation] unavailable: %s", exc)
        latest_obs = None
    if latest_obs:
        out["observation_status"] = latest_obs.get("status")
        out["observation_reason"] = latest_obs.get("reason_code")
        out["observation_detail"] = latest_obs.get("detail")
    if not stamps:
        if latest_obs and latest_obs.get("status") == "ERROR":
            status = "ERROR"
            badge = STATUS_BADGE["ERROR"]
            provenance = "ERROR"
            message = ("ERROR: CandleObservation ERROR (%s) по паре/ТФ; "
                       "данные не считаются trusted." % (
                           latest_obs.get("reason_code") or "ERROR"))
            reasons = [latest_obs.get("reason_code") or "ERROR"]
        else:
            status = "MISSING"
            badge = STATUS_BADGE["MISSING"]
            provenance = "MISSING"
            message = "Свечей по паре/таймфрейму нет (история отсутствует)."
            if latest_obs and latest_obs.get("reason_code"):
                message += " CandleObservation: %s." % latest_obs.get("reason_code")
            reasons = [
                latest_obs.get("reason_code") if latest_obs and latest_obs.get("reason_code")
                else "NO_CANDLES"
            ]
        out.update({
            "status": status, "badge": badge, "message": message,
            "freshness_status": status, "integrity_status": status,
            "provenance_status": provenance,
            "contract_reasons": reasons,
            "expected_bars": NOT_AVAILABLE,
            "missing_bars": NOT_AVAILABLE,
            "coverage_pct": NOT_AVAILABLE,
            "expected_text": str(NOT_AVAILABLE),
            "coverage_text": str(NOT_AVAILABLE),
            "score": None, "score_state": "UNAVAILABLE", "score_text": "UNAVAILABLE",
        })
        return out
    legacy_only = bool(desc) and legacy_rows == len(desc)
    out["legacy_only"] = legacy_only
    diag = _diagnose_stamps(
        stamps, TF_MINUTES[tf], now, legacy_compat=legacy_only)
    out.update({
        "has_history": True,
        "unique_bars": diag["unique_bars"],
        "duplicates": diag["duplicates"],
        "duplicates_scope": "pair_timeframe",
        # DB query is ORDER BY timestamp; no persisted insertion sequence exists.
        "out_of_order": None,
        "order_semantics": "sql_sorted_no_persisted_sequence",
        "misaligned": diag["misaligned"],
        "naive": diag["naive"],
        "future_bars": diag["future_bars"],
        "none_timestamps": diag["none_timestamps"],
        "invalid_timestamps": diag["invalid_timestamps"],
        "gaps": diag["gaps"][:5],
        "gap_count": diag["gap_count"],
        "missing_bars": diag["missing_bars"],
        "gaps_truncated": diag["gap_count"] > 5,
        "expected_bars": diag["expected_bars"],
        "coverage_pct": diag["coverage_pct"],
        "off_grid": diag["off_grid"],
        "first_problem": diag["first_problem"],
        "last_problem": diag["last_problem"],
        "first_text": _fmt_ts(stamps[0]),
        "last_text": _fmt_ts(stamps[-1]),
        "age_hours": _age_hours(stamps[-1], now),
    })
    fresh = _freshness_status(stamps[-1], now)
    if diag["future_bars"] > 0 or diag["naive"] > 0 or diag["misaligned"] > 0:
        fresh = "INCOMPLETE"
    stale = fresh == "STALE" and diag["future_bars"] == 0 and not diag["off_grid"]
    integrity_bad = bool(
        diag["gap_count"] > 0 or diag["duplicates"] > 0
        or diag["misaligned"] > 0 or diag["naive"] > 0
        or diag["future_bars"] > 0 or diag["none_timestamps"] > 0)
    contract_reasons = list(diag["contract_reasons"])
    if legacy_rows:
        contract_reasons.append("LEGACY_ROW")
    obs_error = bool(latest_obs and latest_obs.get("status") == "ERROR")
    if latest_obs and latest_obs.get("status"):
        contract_reasons.append(
            "OBSERVATION_%s" % latest_obs.get("status"))
    if latest_obs and latest_obs.get("reason_code"):
        if latest_obs.get("reason_code") not in contract_reasons:
            contract_reasons.append(latest_obs.get("reason_code"))
    if legacy_rows:
        provenance = "LEGACY_UNTRUSTED"
    elif obs_error:
        provenance = "ERROR"
    elif diag["off_grid"] or diag["future_bars"] > 0:
        provenance = "INCOMPLETE"
    elif diag["duplicates"] or integrity_bad:
        provenance = "UNTRUSTED"
    elif trusted_rows != len(desc):
        provenance = "UNVERIFIED"
    else:
        provenance = "TRUSTED"
    trusted_flag = bool(
        provenance == "TRUSTED" and diag["trusted"]
        and not legacy_rows and diag["duplicates"] == 0 and not obs_error
    )
    if obs_error:
        for key in ("expected_bars", "missing_bars", "coverage_pct"):
            out[key] = NOT_AVAILABLE
        out["expected_text"] = str(NOT_AVAILABLE)
        out["coverage_text"] = str(NOT_AVAILABLE)
        fresh = "ERROR"
        status = "ERROR"
        message = ("ERROR: CandleObservation ERROR (%s); данные не считаются "
                   "trusted; score UNAVAILABLE." % (
                       latest_obs.get("reason_code") or "ERROR"))
    elif diag["future_bars"] > 0:
        status = "INCOMPLETE"
        message = ("Обнаружены timestamp в будущем; FUTURE_TIMESTAMPS; "
                   "expected/missing/coverage NOT_AVAILABLE, score UNAVAILABLE, не FRESH.")
    elif diag["off_grid"]:
        status = "INCOMPLETE"
        message = ("INCOMPLETE: OFF_GRID_TIMESTAMPS; off-grid series excluded "
                   "from trusted coverage; expected/missing/coverage NOT_AVAILABLE.")
    elif diag["duplicates"] > 0:
        status = "INCOMPLETE"
        message = ("INCOMPLETE: DUPLICATES (pair×timeframe); строка не trusted; "
                   "дубликаты не увеличивают unique/expected/coverage.")
    elif stale:
        status = "STALE"
        message = "Последняя свеча устарела (порог %d ч)." % int(STALE_AFTER_HOURS)
        if integrity_bad:
            message += " Также обнаружены нарушения полноты/последовательности."
    elif integrity_bad:
        status = "INCOMPLETE"
        message = "Обнаружены разрывы и/или некорректные timestamp."
        if diag["duplicates"]:
            message += "; DUPLICATES (pair×timeframe)"
    else:
        status = "FRESH"
        message = "Разрывов и дубликатов не найдено."
    if legacy_rows:
        message += (" LEGACY_UNTRUSTED: legacy-строки (%d) не считаются trusted "
                    "и не изменяются." % legacy_rows)
    if out["window_limited"]:
        message += " Анализируются последние %d свечей (окно ограничено)." % limit
    if trusted_flag and status == "FRESH" and isinstance(diag["coverage_pct"], (int, float)):
        score = float(diag["coverage_pct"])
        score_state = "SCORED"
        score_text = "%.1f / 100" % score
    else:
        score = None
        score_state = "UNAVAILABLE"
        score_text = "UNAVAILABLE"
    out.update({
        "status": status,
        "badge": STATUS_BADGE.get(status, "ds-badge-muted"),
        "message": message,
        "freshness_status": fresh,
        "integrity_status": (
            "ERROR" if obs_error else ("INCOMPLETE" if integrity_bad else "OK")
        ),
        "trusted": trusted_flag,
        "provenance_status": provenance,
        "legacy_untrusted": legacy_rows > 0,
        "legacy_rows": legacy_rows,
        "contract_reasons": contract_reasons,
        "score": score,
        "score_state": score_state,
        "score_text": score_text,
        "age_text": str(out["age_hours"]) if out["age_hours"] is not None else "—",
        "expected_text": (
            str(out["expected_bars"]) if out["expected_bars"] is not None else "—"
        ),
        "coverage_text": (
            ("%s%%" % out["coverage_pct"])
            if isinstance(out["coverage_pct"], (int, float))
            else (str(out["coverage_pct"]) if out["coverage_pct"] is not None else "—")
        ),
    })
    return out


def _build_dependencies(sources, matrix_rows):
    source_map = {s["name"]: s for s in sources}
    specs = [
        {
            "subsystem": "Funding / Carry research",
            "critical": ["FundingHistory", "DerivativesMetric"],
            "supporting": [],
            "researched": True,
            "modules": "CarryEngine/CarryAnalyzer, Market Intelligence carry",
            "impact": "Funding/carry исследования и расчёт carry-кандидатов ограничены или недоступны.",
        },
        {
            "subsystem": "Funding + OI Squeeze strategy",
            "critical": ["Candle (OHLCV)", "DerivativesMetric"],
            "supporting": ["OpenInterestHistory"],
            "researched": True,
            "modules": "apps/strategies/services.py::FundingOISqueezeStrategy",
            "impact": "Стратегия Funding+OI Squeeze не может надёжно подтверждать входы по Funding/OI; сигналы по паре/ТФ 1h ограничены.",
        },
        {
            "subsystem": "Candle-based strategy evaluation",
            "critical": ["Candle (OHLCV)"],
            "supporting": [],
            "researched": True,
            "modules": "DataQualityChecker / run_market_data_scheduler / стратегии на Candle",
            "impact": "Для проблемных pair/timeframe свечи нельзя считать актуальными; расчёт сигналов и бэктестов по ним ограничен.",
        },
        {
            "subsystem": "Market Intelligence — Carry opportunities",
            "critical": ["CarrySnapshot"],
            "supporting": [],
            "researched": True,
            "modules": "apps/core/market_intelligence.py (_carry_block)",
            "impact": "Carry-блок Market Intelligence ограничен или недоступен.",
        },
        {
            "subsystem": "Market Intelligence — Arbitrage opportunities",
            "critical": ["ArbScan"],
            "supporting": [],
            "researched": True,
            "modules": "apps/core/market_intelligence.py (_arbitrage_block)",
            "impact": "Арбитражный блок Market Intelligence ограничен или недоступен.",
        },
        {
            "subsystem": "Market Intelligence — Cross-sectional momentum",
            "critical": ["Candle (OHLCV)"],
            "supporting": [],
            "researched": True,
            "modules": "apps/core/market_intelligence.py (_cross_sectional_block)",
            "impact": "Кросс-секционная панель Market Intelligence ограничена или недоступна.",
        },
        {
            "subsystem": "Pump Hunter — MoveTracker",
            "critical": ["MoveEvent", "MoveScan"],
            "supporting": [],
            "researched": True,
            "modules": "apps/market_data/move_tracker.py, apps/market_data/pump_hunter.py",
            "impact": "Обнаружение движений и история Pump Hunter ограничены или недоступны.",
        },
        {
            "subsystem": "Pump Hunter — LiquidityHunter confirmation",
            "critical": ["LiquidityHunterEvent"],
            "supporting": [],
            "researched": True,
            "modules": "LIQUIDITY_HUNTER_V1 / LiquidityHunterEvent",
            "impact": "Подтверждение ликвидности/пумпа по LiquidityHunter недоступно или ограничено.",
        },
        {
            "subsystem": "Pump Hunter — Order-flow / Pre-pump confirmation",
            "critical": ["TradeFlow / LocalOrderBook / CVD",
                         "Pre-pump / Order-flow (ORDER_FLOW_V1)"],
            "supporting": [],
            "researched": True,
            "modules": "order_flow.py, pre_pump.py, market_stream.py (in-memory)",
            "impact": "Order-flow подтверждение (CVD/стакан/pre-pump) недоступно.",
        },
        {
            "subsystem": "Asset Risk",
            "critical": ["Candle (OHLCV)", "MoveEvent"],
            "supporting": [],
            "researched": True,
            "modules": "apps/market_data/asset_risk.py",
            "impact": "Оценка риска актива ограничена или недоступна.",
        },
        {
            "subsystem": "Unknown dependencies — Opportunity Ranking / Strategy Studio / прочие стратегии",
            "critical": [],
            "supporting": [],
            "researched": False,
            "modules": "apps/core/opportunity_ranking.py, Strategy Studio, прочие модули",
            "impact": "Влияние неизвестно; статус блокировки не утверждается без исследования реальных зависимостей.",
        },
    ]

    def dep_status(critical, supporting):
        if not critical and not supporting:
            return "DEPENDENCY_UNKNOWN"
        bad = {"MISSING", "UNAVAILABLE", "ERROR"}
        c_states = [source_map.get(n, {}).get("status", "UNAVAILABLE")
                    for n in critical]
        s_states = [source_map.get(n, {}).get("status", "UNAVAILABLE")
                    for n in supporting]
        if not any(st not in bad for st in c_states):
            return "BLOCKED"
        if any(st in bad for st in c_states + s_states):
            return "LIMITED"
        if any(st in {"STALE", "INCOMPLETE"} for st in c_states + s_states):
            return "LIMITED"
        return "READY"

    candle_bad_rows = [
        r for r in matrix_rows
        if r["source_key"] == "candle"
        and r["status"] not in ("FRESH", "EXCLUDED_FROM_TRUSTED")
    ]
    candle_bad_rows.sort(key=lambda r: _matrix_sort_key(r, "priority"))
    dependencies = []
    for spec in specs:
        critical = spec["critical"]
        supporting = spec["supporting"]
        required = critical + supporting
        researched = spec["researched"]
        if not researched:
            status = "DEPENDENCY_UNKNOWN"
            source_states = []
            reason = "Реальные зависимости не исследованы в v1.1; статус блокировки не утверждается."
            remediation = "Провести аудит реальных зависимостей; после исследования добавить источники в карту зависимостей."
            details = []
        else:
            status = dep_status(critical, supporting)
            source_states = []
            for name in required:
                s = source_map.get(name)
                if s is None:
                    source_states.append({
                        "name": name, "status": "UNAVAILABLE",
                        "badge": STATUS_BADGE["UNAVAILABLE"],
                        "reason": "источник не зарегистрирован в Source Health",
                        "last_text": None, "age_text": "—",
                        "score_text": "UNAVAILABLE",
                    })
                else:
                    source_states.append({
                        "name": name, "status": s["status"], "badge": s["badge"],
                        "reason": s["status_reason"], "last_text": s["last_text"],
                        "age_text": s["age_text"], "score_text": s["score_text"],
                    })
            details = []
            if "Candle (OHLCV)" in required and candle_bad_rows:
                details = [
                    "%s %s %s: %s" % (
                        r["exchange"], r["symbol"], r["timeframe"], r["status"])
                    for r in candle_bad_rows[:10]
                ]
            # Recompute final status first; reason/remediation below MUST match it.
            if status == "READY" and details:
                status = "LIMITED"
            non_fresh = [str(s["name"]) + "=" + s["status"] for s in source_states
                         if s["status"] != "FRESH"]
            unavailable_reasons = []
            for state in source_states:
                if state["status"] == "UNAVAILABLE" and state["reason"]:
                    if state["reason"] not in unavailable_reasons:
                        unavailable_reasons.append(state["reason"])
            if status == "READY":
                reason = "Все требуемые источники доступны и свежи: %s" % (
                    ", ".join("%s=%s" % (s["name"], s["status"])
                              for s in source_states))
                remediation = "Действий не требуется."
            else:
                prefix = "Заблокировано" if status == "BLOCKED" else "Ограничено"
                if non_fresh:
                    reason = "%s: не готовы/ограничены источники: %s" % (
                        prefix, ", ".join(non_fresh))
                else:
                    reason = ("%s: проблемные pair/timeframe свечей в "
                              "Coverage Matrix" % prefix)
                if unavailable_reasons:
                    reason += ". Причина UNAVAILABLE: " + "; ".join(
                        unavailable_reasons)
                if details:
                    reason += ". Проблемные pair/timeframe свечей: " + "; ".join(details)
                    if len(candle_bad_rows) > 10:
                        reason += " … (показаны первые 10 из %d)" % len(candle_bad_rows)
                missing_actions = []
                for name in required:
                    s = source_map.get(name)
                    if s is None or s["status"] != "FRESH":
                        action = SOURCE_META.get(name, {}).get(
                            "action", "Проверить источник.")
                        if action not in missing_actions:
                            missing_actions.append(action)
                if any("TradingPair" in item for item in unavailable_reasons):
                    remediation = (
                        "Восстановить чтение TradingPair (universe пар): "
                        "проверить доступность/целостность БД и повторить диагностику.")
                elif missing_actions:
                    remediation = " ".join(missing_actions)
                elif details:
                    remediation = (
                        "Восстановить свежесть/полноту свечей по указанным "
                        "pair/timeframe в Coverage Matrix.")
                else:
                    remediation = "Проверить проблемные источники/строки в Coverage Matrix."
        dependencies.append({
            "subsystem": spec["subsystem"],
            "status": status,
            "badge": DEPENDENCY_BADGE.get(status, "ds-badge-muted"),
            "researched": researched,
            "required_sources": required,
            "critical_sources": critical,
            "supporting_sources": supporting,
            "source_states": source_states,
            "impact": spec["impact"],
            "reason": reason,
            "remediation": remediation,
            "modules": spec.get("modules", ""),
            "details": details,
        })
    counts = {k: sum(1 for d in dependencies if d["status"] == k)
              for k in ("READY", "LIMITED", "BLOCKED", "DEPENDENCY_UNKNOWN")}
    return dependencies, counts


def _build_priorities(sources, dependencies, matrix_rows):
    status_base = {"UNAVAILABLE": 100.0, "ERROR": 95.0, "MISSING": 90.0,
                   "STALE": 75.0, "INCOMPLETE": 55.0}
    priorities = []
    for source in sources:
        source_status = source["status"]
        name = source["name"]
        rows = [r for r in matrix_rows if r["source"] == name]
        affected_rows = [
            r for r in rows
            if r["status"] not in ("FRESH", "EXCLUDED_FROM_TRUSTED", "NOT_APPLICABLE")
        ]
        status = source_status
        if source_status == "FRESH":
            if not affected_rows:
                continue
            status = max(
                (r["status"] for r in affected_rows),
                key=lambda st: status_base.get(st, 0.0))
        elif source_status not in status_base:
            continue
        if rows:
            scope = len(affected_rows) / float(len(rows))
        else:
            scope = 0.0
        if scope <= 0.0:
            if status == "INCOMPLETE":
                ratio = source.get("coverage_ratio")
                if ratio is None:
                    ratio = source.get("pair_coverage_ratio")
                scope = max(0.0, 1.0 - ratio) if ratio is not None else 1.0
            elif status == "STALE":
                ratio = source.get("pair_coverage_ratio")
                if ratio is None:
                    ratio = source.get("coverage_ratio")
                scope = ratio if ratio is not None else 1.0
            else:
                scope = 1.0
        scope = max(0.0, min(1.0, scope))
        affected_subsystems = sorted({
            d["subsystem"] for d in dependencies
            if name in d["required_sources"]
            and d["status"] in ("LIMITED", "BLOCKED")
        })
        criticality = int(source.get("criticality") or 1)
        scale_factor = 0.5 + 0.5 * scope
        crit_factor = criticality / 5.0
        age = source.get("age_hours")
        if status == "STALE" and age is not None:
            fresh_factor = 1.0 + min(
                0.5, max(0.0, (age - STALE_AFTER_HOURS) / (4.0 * STALE_AFTER_HOURS)))
        else:
            fresh_factor = 1.0
        affected_factor = 1.0 + 0.15 * min(len(affected_subsystems), 4)
        base = status_base[status]
        score = round(base * scale_factor * crit_factor * fresh_factor * affected_factor, 1)
        if score >= 75:
            severity = "CRITICAL"
        elif score >= 40:
            severity = "HIGH"
        elif score >= 22:
            severity = "MEDIUM"
        else:
            severity = "LOW"
        rationale = [
            "Статус %s%s: база %.0f" % (
                status,
                " (Source Health: %s)" % source_status
                if source_status != status else "",
                base),
            "Масштаб: затронуто %.1f%% доступного покрытия/строк (коэффициент %.2f)" % (
                scope * 100.0, scale_factor),
            "Критичность источника: %d/5 (коэффициент %.2f)" % (
                criticality, crit_factor),
            "Свежесть: %s (коэффициент %.2f)" % (
                "возраст %s ч, порог %g ч" % (age, STALE_AFTER_HOURS)
                if age is not None else "возраст не определён",
                fresh_factor),
            "Затронуто подсистем: %d%s (коэффициент %.2f)" % (
                len(affected_subsystems),
                " — " + ", ".join(affected_subsystems) if affected_subsystems else "",
                affected_factor),
            "priority_score = %.0f × %.2f × %.2f × %.2f × %.2f = %.1f → %s" % (
                base, scale_factor, crit_factor, fresh_factor, affected_factor,
                score, severity),
        ]
        if affected_rows:
            examples = "; ".join(
                "%s %s %s: %s" % (r["exchange"], r["symbol"], r["timeframe"], r["status"])
                for r in affected_rows[:3])
            rationale.append("Примеры проблемных строк: " + examples)
        action = SOURCE_META.get(name, {}).get("action", "Проверить источник данных.")
        reason = source["status_reason"]
        if source_status == "FRESH" and affected_rows:
            reason += "; при этом Coverage Matrix содержит проблемные строки."
        priorities.append({
            "source": name,
            "status": status,
            "source_status": source_status,
            "title": "%s — %s" % (name, status),
            "severity": severity,
            "badge": SEVERITY_BADGE[severity],
            "priority_score": score,
            "priority_score_text": "%.1f" % score,
            "status_base": base,
            "scope_fraction": scope,
            "scope_factor": scale_factor,
            "criticality": criticality,
            "criticality_factor": crit_factor,
            "freshness_factor": fresh_factor,
            "affected_factor": affected_factor,
            "affected_subsystems": affected_subsystems,
            "affected_count": len(affected_subsystems),
            "reason": reason,
            "rationale": rationale,
            "action": action,
            "affected_rows_count": len(affected_rows),
        })
    order = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
    priorities.sort(key=lambda p: (-p["priority_score"], order[p["severity"]],
                                   p["source"]))
    counts = {k: sum(1 for p in priorities if p["severity"] == k)
              for k in ("CRITICAL", "HIGH", "MEDIUM", "LOW")}
    return priorities, counts


def _overall_health(sources, priorities, status_counts):
    scored = [s for s in sources if s.get("score") is not None]
    unscored = [s["name"] for s in sources if s.get("score") is None]
    score = (round(sum(s["score"] for s in scored) / float(len(scored)), 1)
             if scored else None)
    critical_count = sum(1 for p in priorities if p["severity"] == "CRITICAL")
    if score is None:
        state, badge = "UNAVAILABLE", "ds-badge-muted"
        reason = "Нет источников с численной оценкой; Overall Data Health недоступен."
    elif critical_count:
        state, badge = "CRITICAL", "ds-badge-short"
        reason = ("Есть критические проблемы данных (%d); оценка %.1f/100 рассчитана "
                  "по %d измеримым источникам; UNAVAILABLE-источники (%d) не "
                  "приравнены к 0 или 100 и исключены из среднего." % (
                      critical_count, score, len(scored), len(unscored)))
    elif priorities or any(s["status"] != "FRESH" for s in sources):
        state, badge = "DEGRADED", "ds-badge-warn"
        reason = ("Есть проблемы данных или несвежие/неполные источники; оценка %.1f/100 "
                  "по %d измеримым источникам; UNAVAILABLE-источники (%d) не приравнены "
                  "к 0 или 100." % (score, len(scored), len(unscored)))
    else:
        state, badge = "HEALTHY", "ds-badge-long"
        reason = "Все источники FRESH; оценка %.1f/100." % score
    return {
        "state": state,
        "badge": badge,
        "score": score,
        "score_state": "SCORED" if score is not None else "UNAVAILABLE",
        "score_text": ("%.1f / 100" % score) if score is not None else "UNAVAILABLE",
        "reason": reason,
        "scored_sources": [s["name"] for s in scored],
        "unscored_sources": unscored,
        "scored_count": len(scored),
        "unscored_count": len(unscored),
        "counts": status_counts,
        "top_priorities": priorities[:3],
    }


@login_required
@require_GET
def data_quality_view(request):
    """Market Data Reliability Dashboard: read-only staff diagnostics."""
    if not request.user.is_staff:
        raise PermissionDenied("Data Quality доступен только staff.")
    now = timezone.now()
    sources, pairs_total = _build_sources(now)
    source_health = {s["name"]: s for s in sources}
    if pairs_total is None:
        pair_count_error = (
            "UNAVAILABLE: ошибка чтения TradingPair (не удалось определить "
            "universe пар); источники, зависящие от покрытия пар, помечены "
            "UNAVAILABLE (fail-closed).")
        for name in ("Candle (OHLCV)", "FundingHistory",
                     "OpenInterestHistory", "DerivativesMetric"):
            if name in source_health:
                _mark_source_unavailable(source_health[name], pair_count_error)
    options = _filter_options()
    filters = _parse_filters(request, options)
    matrix = _build_coverage_matrix(
        now, filters, pairs_total, source_health=source_health)
    # A DB read error in a matrix source makes that source globally UNAVAILABLE;
    # dependencies/priorities then use UNAVAILABLE, never a fabricated MISSING.
    for key, reason in (matrix.get("source_errors") or {}).items():
        source = source_health.get(MATRIX_SOURCE_BY_KEY.get(key))
        if source is not None:
            _mark_source_unavailable(source, reason)
    detail = _pair_detail(request, now, filters)
    dependencies, dependency_counts = _build_dependencies(
        sources, matrix["all_rows"])
    priorities, priority_counts = _build_priorities(
        sources, dependencies, matrix["all_rows"])
    counts = {st: sum(1 for s in sources if s["status"] == st)
              for st in ("FRESH", "STALE", "MISSING", "INCOMPLETE", "UNAVAILABLE", "ERROR")}
    global_scope = "GLOBAL_LIMITED" if matrix["pairs_truncated"] else "GLOBAL"
    matrix_scope = "FILTERED_LIMITED" if matrix["pairs_truncated"] else "FILTERED"
    overall = _overall_health(sources, priorities, counts)
    pair_scores = sorted(
        matrix["all_rows"],
        key=lambda r: (r["score"] is None,
                       r["score"] if r["score"] is not None else 999.0,
                       r["exchange"], r["symbol"], r["timeframe"], r["source"]))
    context = {
        "nav_active": "data_quality",
        "sources": sources,
        "sources_total": len(sources),
        "status_counts": counts,
        "pairs_total": pairs_total,
        "overall_health": overall,
        "filter_options": options,
        "filters": filters,
        "matrix": matrix["rows"],
        "matrix_total": matrix["total"],
        "matrix_shown": matrix["shown"],
        "matrix_page": matrix["page"],
        "matrix_pages": matrix["pages"],
        "matrix_limit": matrix["limit"],
        "matrix_truncated": matrix["truncated"],
        "matrix_pair_truncated": matrix["pairs_truncated"],
        "matrix_pair_limit": matrix["pair_limit"],
        "matrix_pairs_considered": matrix["pairs_considered"],
        "matrix_errors": matrix["errors"],
        "matrix_pair_read_error": matrix.get("pair_read_error", False),
        "matrix_filter_outside_global_sample": matrix.get(
            "filter_outside_global_sample", False),
        "matrix_filter_outside_state": matrix.get(
            "filter_outside_state", "NO_MATCH"),
        "matrix_prev_url": matrix["prev_url"],
        "matrix_next_url": matrix["next_url"],
        "matrix_scope": matrix_scope,
        "global_scope": global_scope,
        "source_timeframe_support": SOURCE_TIMEFRAME_SUPPORT,
        "trusted_candle_timeframes": TRUSTED_CANDLE_TIMEFRAMES,
        "excluded_candle_timeframes": EXCLUDED_CANDLE_TIMEFRAMES,
        "not_available_token": NOT_AVAILABLE,
        "detail": detail,
        "detail_timeframes": CANDLE_TIMEFRAMES,
        "stale_after_hours": int(STALE_AFTER_HOURS),
        "dependencies": dependencies,
        "dependency_counts": dependency_counts,
        "dependency_scope": global_scope,
        "priorities": priorities,
        "priority_counts": priority_counts,
        "priorities_scope": global_scope,
        "pair_scores": pair_scores,
        "pair_scores_total": len(pair_scores),
        "score_formula": SCORE_FORMULA,
        "priority_formula": PRIORITY_FORMULA,
        "limitations": [
            "Coverage Matrix строится SQL-агрегатами (COUNT/MIN/MAX/DISTINCT) по существующим моделям; отдельные Candle rows в Python не загружаются.",
            "Coverage Matrix рассматривает до %d пар в глобальной выборке; при наличии большего числа пар scope помечается GLOBAL_LIMITED (это не полная глобальная картина), а фильтры exchange/symbol/timeframe/source влияют только на отображаемую матрицу и detail-диагностику. Страница показывает до %d строк." % (
                MATRIX_PAIR_LIMIT, MATRIX_PAGE_SIZE),
            "Gap & Duplicate Diagnostics анализирует последние N свечей выбранной пары/ТФ (N ≤ %d); границы окна отображаются явно." % DETAIL_MAX_LIMIT,
            "UNAVAILABLE-источники не получают численный score и исключены из среднего; MISSING получает 0 и не считается нормой.",
            "Dependency Impact для непроверенных зависимостей возвращает DEPENDENCY_UNKNOWN, а не BLOCKED.",
            "Страница read-only (GET): автоматическое исправление, запись или удаление данных не выполняются.",
        ],
    }
    return render(request, "data_quality.html", context)
