"""Control Center v0 - read-only staff overview (GET only).

Only SELECT queries through the ORM. Deliberately avoids helpers that may write:
  * SystemGlobalSettings.get_settings() performs get_or_create(pk=1);
  * StrategyStudioService.* may import defaults / save StudioStrategy rows.

ResearchGate / DSR are NOT evaluated here: the page only renders the existing
code constants and the stored SystemGlobalSettings values. Legacy BacktestResult
rows and validation_status='PASSED' are not evidence of ResearchGate approval.
"""
import logging
from datetime import timedelta, timezone as dt_timezone

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Max
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.accounts.models import SystemGlobalSettings
from apps.core.system_health import collect_system_health
from apps.decision.models import SignalVerdict
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.models import SignalIdea, TradeProposal
from apps.market_data.liquidity_hunter.models import LiquidityHunterEvent
from apps.market_data.models import (
    Candle,
    CarrySnapshot,
    MoveBookSnapshot,
    MoveEvent,
    MoveFeatureSnapshot,
)
from apps.strategies.dsr import TRIALS_MULTIPLICITY
from apps.strategies.gate import ResearchGate
from apps.strategies.models import (
    ArbScan,
    BacktestResult,
    LabJob,
    Portfolio,
    Strategy,
    StrategyVersion,
    StudioStrategy,
)

logger = logging.getLogger(__name__)
STALE_AFTER = timedelta(hours=24)


def _probe(fetch):
    """Read one metric. On failure -> UNAVAILABLE, never a fake zero."""
    try:
        return {"value": fetch(), "error": None}
    except Exception as exc:  # noqa: BLE001 - dashboard must degrade, not crash
        logger.warning("Control Center metric unavailable: %s", exc)
        return {"value": None, "error": "UNAVAILABLE"}


def _overview_metrics():
    specs = (
        ("ExchangeAccount", "биржевые аккаунты",
         lambda: ExchangeAccount.objects.count()),
        ("TradingPair (всего)", "инструменты в БД",
         lambda: TradingPair.objects.count()),
        ("TradingPair (активные)", "is_active=True",
         lambda: TradingPair.objects.filter(is_active=True).count()),
        ("Perpetual-пары", "символы с ':' (perp)",
         lambda: TradingPair.objects.filter(symbol__contains=":").count()),
        ("Стратегии движка (ALL_STRATEGIES)", "ResearchGate.ALL_STRATEGIES",
         lambda: len(ResearchGate.ALL_STRATEGIES)),
        ("StudioStrategy (активных)", "StudioStrategy.is_active=True",
         lambda: StudioStrategy.objects.filter(is_active=True).count()),
        ("LabJob", "фоновые research-задачи",
         lambda: LabJob.objects.count()),
        ("BacktestResult", "включая legacy-строки",
         lambda: BacktestResult.objects.count()),
        ("SignalIdea", "идеи сигналов",
         lambda: SignalIdea.objects.count()),
        ("SignalVerdict", "ИИ-вердикты",
         lambda: SignalVerdict.objects.count()),
        ("TradeProposal", "предложения",
         lambda: TradeProposal.objects.count()),
        ("MoveEvent", "обнаруженные движения",
         lambda: MoveEvent.objects.count()),
        ("Portfolio", "B2-портфели",
         lambda: Portfolio.objects.count()),
    )
    return [
        {"label": label, "meta": meta, "metric": _probe(fetch)}
        for label, meta, fetch in specs
    ]


def _settings_row():
    """SELECT-only read; NOT get_settings() (that may INSERT a default row)."""
    try:
        return SystemGlobalSettings.objects.order_by("pk").first()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Control Center settings unavailable: %s", exc)
        return None


def _fmt(value):
    return "UNAVAILABLE" if value is None else str(value)


def _intel_links(account, values):
    """Existing routes only. `values` - already-read metric values (or None)."""
    moves_url = "/signals/?fragment=moves"
    if account is not None:
        moves_url = "/signals/?account_id=%d&fragment=moves" % account.pk
    return [
        {"title": "Market Universe", "url": "/terminal/", "icon": "bi-globe2",
         "desc": "Терминал: аккаунты, торговые пары, избранное, графики",
         "state": "%s пар (%s активных) · %s аккаунтов" % (
             _fmt(values.get("TradingPair (всего)")),
             _fmt(values.get("TradingPair (активные)")),
             _fmt(values.get("ExchangeAccount")),
         )},
        {"title": "Strategy Studio", "url": "/strategies/",
         "icon": "bi-sliders2-vertical",
         "desc": "Конструктор стратегий (Studio): рецепты и активация",
         "state": "StudioStrategy активных: %s" % _fmt(values.get("StudioStrategy (активных)"))},
        {"title": "Research / Backtest Lab", "url": "/research/",
         "icon": "bi-shield-check",
         "desc": "Walk-forward, BacktestResult, история исследований",
         "state": "BacktestResult: %s · LabJob: %s" % (
             _fmt(values.get("BacktestResult")), _fmt(values.get("LabJob")))},
        {"title": "Market Signals", "url": "/signals/", "icon": "bi-broadcast",
         "desc": "Сигналы, радар, карточки пропозиций",
         "state": "SignalIdea: %s · SignalVerdict: %s · TradeProposal: %s" % (
             _fmt(values.get("SignalIdea")), _fmt(values.get("SignalVerdict")),
             _fmt(values.get("TradeProposal")))},
        {"title": "Market Moves", "url": moves_url, "icon": "bi-lightning-charge",
         "desc": "Фрагмент раздела сигналов: обнаруженные резкие движения",
         "state": "MoveEvent: %s" % _fmt(values.get("MoveEvent"))},
        {"title": "Data Quality", "url": "/data-quality/",
         "icon": "bi-clipboard-pulse",
         "desc": "Надёжность и покрытие рыночных данных (FRESH/STALE/MISSING/INCOMPLETE/UNAVAILABLE)",
         "state": "read-only диагностика источников"},
        {"title": "Strategy Management", "url": "/strategy-management/",
         "icon": "bi-diagram-3",
         "desc": "Каталог стратегий и конфигураций + переходы к существующим редакторам",
         "state": "StudioStrategy активных: %s" % _fmt(values.get("StudioStrategy (активных)"))},
        {"title": "Pump Hunter", "url": "/pump-hunter/",
         "icon": "bi-lightning-charge",
         "desc": "Исследовательский контур: ранние сигналы, движения, исходы (read-only)",
         "state": "MoveEvent: %s" % _fmt(values.get("MoveEvent"))},
        {"title": "Asset Risk", "url": "/asset-risk/",
         "icon": "bi-shield-exclamation",
         "desc": "Scam/Rug/Honeypot research: эвристики, недостаточно доказательств, нет данных",
         "state": "подтверждающие on-chain источники: UNAVAILABLE"},
        {"title": "Opportunity Ranking", "url": "/opportunity-ranking/",
         "icon": "bi-trophy",
         "desc": "Unified Ranking preview (RANK_V0_DRAFT): классы, факторы, gate, explainability",
         "state": "read-only preview; не ResearchGate"},
        {"title": "Config Profiles", "url": "/config-profiles/",
         "icon": "bi-layers",
         "desc": "Версионируемые/аудируемые research-профили (веса Ranking)",
         "state": "staff-only; whitelist + аудит"},
        {"title": "Carry", "url": "/carry/", "icon": "bi-radar",
         "desc": "Carry Radar: спреды и ставки финансирования",
         "state": ""},
        {"title": "Arbitrage", "url": "/arbitrage/", "icon": "bi-arrow-left-right",
         "desc": "Межбиржевой арбитраж",
         "state": ""},
        {"title": "Portfolio Studio", "url": "/portfolios/", "icon": "bi-briefcase",
         "desc": "Портфели B2 (M1-M5), PAPER snapshot",
         "state": "Portfolio: %s" % _fmt(values.get("Portfolio"))},
        {"title": "Advisor", "url": "/advisor/", "icon": "bi-chat-square-text",
         "desc": "ИИ-советник (Advisor)",
         "state": ""},
    ]


_CONFIG_SECTIONS = (
    {
        "title": "User Profile",
        "description": "Личный торговый профиль: режим (PAPER/LIVE), онбординг, "
                       "персональные AI-переопределения, API-ключи и депозит аккаунта.",
        "storage": "accounts.UserTradingProfile · exchanges.ExchangeAccount",
        "url": "/profile/settings/",
        "link_label": "/profile/settings/",
        "channels": [("UI", "ds-badge-info")],
    },
    {
        "title": "Trading Preferences",
        "description": "Терминал: таймфрейм, набор индикаторов, режим тикета, вкладки, "
                       "избранные символы (на аккаунт).",
        "storage": "UserTradingProfile.terminal_preferences (JSON)",
        "url": "/terminal/",
        "link_label": "/terminal/",
        "channels": [("UI", "ds-badge-info")],
    },
    {
        "title": "Strategy Configuration",
        "description": "Режим стратегий (strategy_mode), Studio-рецепты, StrategyParams. "
                       "Сетки бэктест-движка (BacktestEngine._default_grid) заданы в коде.",
        "storage": "SystemGlobalSettings.strategy_mode · strategies.StudioStrategy · "
                   "strategies.StrategyParams",
        "url": "/strategies/",
        "link_label": "/strategies/",
        "channels": [("UI (staff)", "ds-badge-info"), ("admin", "ds-badge-muted"),
                     ("grids: hardcoded", "ds-badge-warn")],
    },
    {
        "title": "Research / DSR",
        "description": "Пороги ResearchGate: min_deflated_sharpe, min_oos_trades, "
                       "max_oos_drawdown_pct, research_max_age_days, require_research_approval.",
        "storage": "SystemGlobalSettings",
        "url": "/admin/",
        "link_label": "/admin/ (Django admin)",
        "channels": [("admin only", "ds-badge-warn")],
    },
    {
        "title": "Execution / Risk",
        "description": "Режим исполнения (execution_mode), YOLO-лимиты (yolo_*), "
                       "allow_live_trading; риск-политика аккаунта и RiskSettings.",
        "storage": "SystemGlobalSettings.execution_mode/yolo_* · risk.RiskSettings · "
                   "ExchangeAccount",
        "url": "/profile/settings/",
        "link_label": "/profile/settings/ (staff-секция)",
        "channels": [("UI (staff)", "ds-badge-info"), ("admin", "ds-badge-muted")],
    },
    {
        "title": "AI / Advisor",
        "description": "Провайдер/модель LLM по умолчанию, профили провайдеров, "
                       "теневые ИИ-вердикты (ai_verdict_*).",
        "storage": "SystemGlobalSettings · decision.LLMProviderProfile",
        "url": "/advisor/",
        "link_label": "/advisor/",
        "channels": [("UI", "ds-badge-info"), ("admin", "ds-badge-muted")],
    },
    {
        "title": "Carry / Arbitrage",
        "description": "Пороги carry_* (APR, basis, плечо, буфер, лимиты) и arb_* "
                       "(net spread, profit USD, fee).",
        "storage": "SystemGlobalSettings.carry_* / arb_*",
        "url": "/carry/",
        "link_label": "/carry/ · /arbitrage/",
        "channels": [("admin only", "ds-badge-warn")],
    },
)


def _safety_rows(gs):
    """Stored settings + existing constants only; nothing is recomputed here."""

    def value_of(attr):
        if gs is None:
            return None
        try:
            return getattr(gs, attr, None)
        except Exception:  # noqa: BLE001
            return None

    rows = [
        ("ResearchGate engine", ResearchGate.ENGINE_VERSION,
         "ResearchGate.ENGINE_VERSION"),
        ("ResearchGate ALL_STRATEGIES",
         "%d: %s" % (len(ResearchGate.ALL_STRATEGIES),
                     ", ".join(ResearchGate.ALL_STRATEGIES)),
         "ResearchGate.ALL_STRATEGIES"),
        ("DSR multiplicity (trials)", TRIALS_MULTIPLICITY,
         "apps.strategies.dsr.TRIALS_MULTIPLICITY"),
        ("min_deflated_sharpe", value_of("min_deflated_sharpe"),
         "SystemGlobalSettings"),
        ("min_oos_trades", value_of("min_oos_trades"), "SystemGlobalSettings"),
        ("max_oos_drawdown_pct", value_of("max_oos_drawdown_pct"),
         "SystemGlobalSettings"),
        ("research_max_age_days", value_of("research_max_age_days"),
         "SystemGlobalSettings"),
        ("allow_live_trading", value_of("allow_live_trading"),
         "SystemGlobalSettings"),
        ("require_research_approval", value_of("require_research_approval"),
         "SystemGlobalSettings"),
    ]
    return [
        {"label": label, "value": value, "note": note,
         "available": value is not None}
        for label, value, note in rows
    ]


def _result_blockers(gs, now):
    """Read-only list of reasons the system cannot produce a result now.

    Only stored data and constants are inspected; no gates are evaluated and
    no state is changed. A blocker is a fact about missing/stale data or empty
    lifecycle tables, not a trading recommendation.
    """
    blockers = []

    def age_text(value):
        if value is None:
            return "нет данных"
        try:
            hours = round(max(0.0, (now - value).total_seconds()) / 3600.0, 1)
        except TypeError:
            return "UNAVAILABLE"
        if hours > STALE_AFTER.total_seconds() / 3600.0:
            return "STALE (%.0f ч)" % hours
        return "FRESH (%.1f ч)" % hours

    # --- market data freshness ------------------------------------------------
    fresh_probes = (
        ("Candle", lambda: Candle.objects.aggregate(m=Max("timestamp"))["m"]),
        ("MoveEvent", lambda: MoveEvent.objects.aggregate(m=Max("alerted_at"))["m"]),
        ("CarrySnapshot", lambda: CarrySnapshot.objects.aggregate(m=Max("timestamp"))["m"]),
        ("ArbScan", lambda: ArbScan.objects.aggregate(m=Max("created_at"))["m"]),
    )
    parts, stale_labels = [], []
    for label, fetch in fresh_probes:
        probe = _probe(fetch)
        parts.append("%s: %s" % (label, "UNAVAILABLE" if probe["error"]
                                 else age_text(probe["value"])))
        if probe["error"] or probe["value"] is None:
            stale_labels.append(label)
        else:
            try:
                if now - probe["value"] > STALE_AFTER:
                    stale_labels.append(label)
            except TypeError:
                stale_labels.append(label)
    if stale_labels:
        blockers.append({
            "badge": "ds-badge-warn",
            "title": "Рыночные данные неактуальны или отсутствуют",
            "detail": "; ".join(parts) + ". Актуальные рыночные возможности не формируются; "
                      "страница Data Quality показывает источники, свежесть и покрытие.",
            "url": "/data-quality/", "link_label": "Data Quality",
        })

    # --- components without data ---------------------------------------------
    comp_probes = (
        ("LiquidityHunterEvent", lambda: LiquidityHunterEvent.objects.count()),
        ("MoveBookSnapshot", lambda: MoveBookSnapshot.objects.count()),
        ("MoveFeatureSnapshot", lambda: MoveFeatureSnapshot.objects.count()),
    )
    empty = []
    unknown = []
    for label, fetch in comp_probes:
        probe = _probe(fetch)
        if probe["error"]:
            unknown.append(label)
        elif probe["value"] == 0:
            empty.append(label)
    if empty or unknown:
        detail = []
        if empty:
            detail.append("0 записей: " + ", ".join(empty))
        if unknown:
            detail.append("UNAVAILABLE: " + ", ".join(unknown))
        blockers.append({
            "badge": "ds-badge-warn",
            "title": "Компоненты сбора/снимков не дают данных",
            "detail": "; ".join(detail) + ". Соответствующие сигналы (LiquidityHunter, "
                      "pre-pump/order-flow, стакан/фичи) не создаются; UNAVAILABLE не подменяется нулём.",
            "url": "/pump-hunter/", "link_label": "Pump Hunter",
        })

    # --- strategies / lifecycle ----------------------------------------------
    studio_active = _probe(lambda: StudioStrategy.objects.filter(is_active=True).count())
    if studio_active["error"] or studio_active["value"] == 0:
        blockers.append({
            "badge": "ds-badge-warn",
            "title": "Нет активных Studio-стратегий",
            "detail": ("StudioStrategy.is_active=True: %s. Пока активных рецептов нет, "
                       "Studio-контур не выдаёт сигналов." %
                       ("UNAVAILABLE" if studio_active["error"] else "0")),
            "url": "/strategy-management/", "link_label": "Strategy Management",
        })

    b1_strat = _probe(lambda: Strategy.objects.count())
    b1_ver = _probe(lambda: StrategyVersion.objects.count())
    linked_bt = _probe(lambda: BacktestResult.objects.filter(
        version__isnull=False).count())
    total_bt = _probe(lambda: BacktestResult.objects.count())
    if (b1_strat["error"] or b1_ver["error"] or b1_strat["value"] == 0
            or b1_ver["value"] == 0):
        vals = [
            "Strategy: %s" % ("UNAVAILABLE" if b1_strat["error"] else b1_strat["value"]),
            "StrategyVersion: %s" % ("UNAVAILABLE" if b1_ver["error"] else b1_ver["value"]),
            "BacktestResult всего: %s" % ("UNAVAILABLE" if total_bt["error"] else total_bt["value"]),
            "привязанных к версии: %s" % ("UNAVAILABLE" if linked_bt["error"] else linked_bt["value"]),
        ]
        blockers.append({
            "badge": "ds-badge-warn",
            "title": "B1 lifecycle: нет Strategy / StrategyVersion",
            "detail": "; ".join(vals) + ". Без версии и штатного ResearchGate/DSR допуск "
                      "невозможен; legacy validation_status='PASSED' не является approval.",
            "url": "/strategy-management/", "link_label": "Strategy Management",
        })

    if gs is None:
        blockers.append({
            "badge": "ds-badge-warn",
            "title": "Настройки системы недоступны (SystemGlobalSettings)",
            "detail": "Строка настроек отсутствует или не читается: пороги ResearchGate/DSR "
                      "и режим исполнения показаны как UNAVAILABLE. Страница не создаёт запись.",
            "url": "/admin/", "link_label": "Django admin",
        })
    return blockers


@login_required
@require_GET
def control_center_view(request):
    """Control Center v0: read-only staff dashboard, GET only."""
    if not request.user.is_staff:
        raise PermissionDenied("Control Center доступен только staff.")

    account = None
    try:
        account = (ExchangeAccount.objects
                   .filter(user=request.user).order_by("id").first())
    except Exception as exc:  # noqa: BLE001
        logger.warning("Control Center account lookup unavailable: %s", exc)

    metrics = _overview_metrics()
    values = {m["label"]: m["metric"]["value"] for m in metrics
              if not m["metric"]["error"]}
    gs = _settings_row()
    now = timezone.now()
    now_utc = (
        now.astimezone(dt_timezone.utc)
        if now.tzinfo is not None else now
    )
    health = collect_system_health(
        evaluation_time=now_utc,
        settings_row=gs,
        settings_checked=True,
    )

    context = {
        "nav_active": "control",
        "account": account,
        "overview_metrics": metrics,
        "intel_links": _intel_links(account, values),
        "config_sections": _CONFIG_SECTIONS,
        "safety_rows": _safety_rows(gs),
        "settings_available": gs is not None,
        "blockers": _result_blockers(gs, now),
        "blockers_checked_at": now,
        "system_health": health.to_dict(),
        "ranking_is_current": health.ranking_is_current,
    }
    return render(request, "control_center.html", context)
