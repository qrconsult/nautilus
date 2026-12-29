"""Strategy Management v1 - read-only staff catalog of strategies and configs.

Shows the real strategy landscape (engine strategies, Strategy Studio configs,
B1 Strategy/StrategyVersion, working-set links) and points to the EXISTING
management screens. It does not edit StudioStrategy, StrategyVersion or any
settings: editing/activation stays in /strategies/ (Studio UI, staff),
/ research/ (walk-forward) and StrategyLifecycleService (B1, fail-closed
ResearchGate/DSR). Only SELECT queries.
"""
import json
import logging

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Count
from django.shortcuts import render
from django.views.decorators.http import require_GET

from apps.strategies.backtest import BacktestEngine
from apps.strategies.gate import ResearchGate
from apps.strategies.models import (
    BacktestResult,
    SignalPlanLink,
    Strategy,
    StrategyVersion,
    StudioStrategy,
)

logger = logging.getLogger(__name__)

# Presentation list of engine strategies (agrees with BacktestEngine._default_grid
# and ResearchGate.ALL_STRATEGIES). Not an execution registry.
ENGINE_STRATEGIES = (
    "trend_breakout", "volatility_squeeze", "mean_reversion",
    "triple_supertrend", "moderate_trend", "funding_squeeze",
    "wave_reversal", "ema_supertrend", "studio_rules",
)

MANAGEMENT_LINKS = (
    {"title": "Strategy Studio (редактор)", "url": "/strategies/",
     "icon": "bi-sliders2-vertical",
     "desc": "Создание/изменение/активация Studio-стратегий и walk-forward (staff, существующий API /api/studio/…)."},
    {"title": "Research / Backtest Lab", "url": "/research/",
     "icon": "bi-shield-check",
     "desc": "Walk-forward, BacktestResult, история исследований, cross-sectional ranking."},
    {"title": "Сигналы / рабочий набор", "url": "/signals/",
     "icon": "bi-broadcast",
     "desc": "Карточки сигналов, радар, активный рабочий набор (SignalPlanLink)."},
    {"title": "Настройки профиля", "url": "/profile/settings/",
     "icon": "bi-sliders",
     "desc": "Профиль, риск-лимиты, execution-mode (staff-секция), ключи и депозит."},
    {"title": "Control Center", "url": "/control/",
     "icon": "bi-speedometer2", "desc": "Сводка подсистем и навигация."},
    {"title": "Market Intelligence", "url": "/market-intelligence/",
     "icon": "bi-compass", "desc": "Рыночная разведка (read-only)."},
    {"title": "Data Quality", "url": "/data-quality/",
     "icon": "bi-clipboard-pulse", "desc": "Надёжность и покрытие рыночных данных."},
    {"title": "Pump Hunter", "url": "/pump-hunter/",
     "icon": "bi-lightning-charge", "desc": "Исследовательский контур движений (read-only)."},
    {"title": "Asset Risk", "url": "/asset-risk/",
     "icon": "bi-shield-exclamation", "desc": "Исследовательская оценка риска актива (read-only)."},
    {"title": "Opportunity Ranking", "url": "/opportunity-ranking/",
     "icon": "bi-trophy", "desc": "Unified Ranking preview (read-only, RANK_V0_DRAFT)."},
    {"title": "Config Profiles", "url": "/config-profiles/",
     "icon": "bi-layers", "desc": "Версионируемые research-профили (веса Ranking) + аудит."},
    {"title": "Django admin", "url": "/admin/",
     "icon": "bi-wrench-adjustable",
     "desc": "Прямой доступ к моделям (StrategyParams и др.) — только staff."},
)


def _safe(fn, default=None, label=""):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - catalog must degrade, not crash
        logger.warning("Strategy management [%s] unavailable: %s", label, exc)
        return default


def _engine_rows():
    all_set = set(ResearchGate.ALL_STRATEGIES)
    rows = []
    for name in ENGINE_STRATEGIES:
        warmup, grid, note = None, None, ""
        if name == "studio_rules":
            note = "рецепт Strategy Studio; фиксированной сетки нет (см. /strategies/)"
        else:
            warmup = _safe(lambda n=name: BacktestEngine._warmup_bars(n), None,
                           "warmup:" + name)
            grid = _safe(lambda n=name: len(
                BacktestEngine._default_grid(n, has_oi=False)), None,
                "grid:" + name)
            if name == "funding_squeeze":
                grid_oi = _safe(lambda: len(
                    BacktestEngine._default_grid("funding_squeeze", has_oi=True)),
                    None, "grid-oi")
                note = "с OI: %s · без OI: %s" % (
                    grid_oi if grid_oi is not None else "UNAVAILABLE",
                    grid if grid is not None else "UNAVAILABLE")
        rows.append({
            "name": name, "in_all": name in all_set,
            "warmup": warmup, "warmup_text": (str(warmup)
                                              if warmup is not None else "—"),
            "grid": grid, "grid_text": (str(grid)
                                        if grid is not None else "—"),
            "note": note,
        })
    return rows


def _studio_rows():
    out = []
    try:
        for s in StudioStrategy.objects.order_by("id"):
            cfg = s.config
            if isinstance(cfg, str):
                try:
                    cfg = json.loads(cfg)
                except ValueError:
                    cfg = {}
            if not isinstance(cfg, dict):
                cfg = {}
            rules = cfg.get("rules") if isinstance(cfg.get("rules"), dict) else {}
            enabled = sum(1 for r in rules.values()
                          if isinstance(r, dict) and r.get("enabled"))
            out.append({
                "id": s.pk,
                "name": cfg.get("name") or str(s.pk),
                "timeframe": cfg.get("timeframe") or "—",
                "builtin": bool(s.builtin), "active": bool(s.is_active),
                "version": s.version,
                "config_hash": (s.config_hash or "")[:12],
                "rules_total": len(rules), "rules_enabled": enabled,
            })
    except Exception as exc:  # noqa: BLE001
        logger.warning("Strategy management [studio] unavailable: %s", exc)
        return None
    return out


def _b1_summary():
    try:
        strategies = list(Strategy.objects.order_by("key")
                          .values("id", "key", "name"))
        versions = list(
            StrategyVersion.objects.select_related("strategy")
            .order_by("-created_at")[:10])
        status_counts = {r["status"]: r["n"] for r in
                         StrategyVersion.objects.values("status")
                         .annotate(n=Count("id"))}
        return {
            "strategies": strategies,
            "count_strategy": Strategy.objects.count(),
            "count_version": StrategyVersion.objects.count(),
            "status_counts": status_counts,
            "linked_backtests": BacktestResult.objects.filter(
                version__isnull=False).count(),
            "versions": [{
                "id": str(v.pk), "key": v.strategy.key,
                "version_number": v.version_number, "status": v.status,
                "created_at": v.created_at,
                "config_hash": (v.config_hash or "")[:12],
            } for v in versions],
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("Strategy management [b1] unavailable: %s", exc)
        return None


def _watchlist():
    try:
        links = list(
            SignalPlanLink.objects.select_related("pair")
            .order_by("-is_enabled", "priority", "pair__symbol")[:50])
        rows = [{
            "id": l.pk,
            "pair": l.pair.symbol if l.pair is not None else "—",
            "strategy": l.strategy, "timeframe": l.timeframe,
            "priority": l.priority, "enabled": bool(l.is_enabled),
            "note": l.note or "",
        } for l in links]
        total = SignalPlanLink.objects.count()
        enabled = SignalPlanLink.objects.filter(is_enabled=True).count()
        return {"rows": rows, "total": total, "enabled": enabled}
    except Exception as exc:  # noqa: BLE001
        logger.warning("Strategy management [watchlist] unavailable: %s", exc)
        return None


@login_required
@require_GET
def strategy_management_view(request):
    """Strategy Management: read-only catalog + links to existing editors."""
    if not request.user.is_staff:
        raise PermissionDenied("Strategy Management доступен только staff.")

    studio = _studio_rows()
    context = {
        "nav_active": "strategy_management",
        "engine_rows": _engine_rows(),
        "studio_rows": studio,
        "studio_error": studio is None,
        "studio_active": sum(1 for r in (studio or []) if r["active"]),
        "b1": _b1_summary(),
        "watchlist": _watchlist(),
        "links": MANAGEMENT_LINKS,
        "all_strategies": list(ResearchGate.ALL_STRATEGIES),
        "engine_version": ResearchGate.ENGINE_VERSION,
    }
    return render(request, "strategy_management.html", context)
