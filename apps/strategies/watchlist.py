"""Рабочий набор: связки «пара + стратегия + таймфрейм», отобранные walk-forward.

Режим WATCHLIST оценивает только связки из плана, а не все стратегии на всех
парах: иначе статистика живых исходов размывается по рынку и по режимам,
которые бэктест забраковал.
"""

from __future__ import annotations

from apps.market_data.quality import _active_cache

TF_ORDER: tuple[str, ...] = ('1h', '4h', '12h', '1d')

# Пустой план не должен останавливать сбор свечей: графики и радар живут
# на этих таймфреймах независимо от того, что попало в рабочий набор.
FALLBACK_TIMEFRAMES: tuple[str, ...] = ('1h', '4h')

PLAN_STRATEGY_LABELS: dict[str, str] = {
    'trend_breakout': 'Пробой канала',
    'triple_supertrend': 'Triple SuperTrend',
    'volatility_squeeze': 'Сжатие волатильности',
    'mean_reversion': 'Возврат к среднему',
}


def enabled_links(account) -> list:
    """Включённые связки аккаунта в порядке приоритета."""
    if account is None:
        return []

    cache = _active_cache()
    key = ('watchlist', account.id)
    if cache is not None and key in cache:
        return cache[key]

    from apps.strategies.models import SignalPlanLink

    links = list(
        SignalPlanLink.objects.filter(pair__exchange=account, is_enabled=True)
        .select_related('pair')
        .order_by('priority', 'id')
    )
    if cache is not None:
        cache[key] = links
    return links


def links_for_symbol(account, symbol: str) -> list:
    """Связки плана, относящиеся к одной паре."""
    return [link for link in enabled_links(account) if link.pair.symbol == symbol]


def plan_timeframes(account) -> tuple[str, ...]:
    """Таймфреймы включённых связок; пустой план даёт базовый набор."""
    used = {link.timeframe for link in enabled_links(account)}
    ordered = tuple(tf for tf in TF_ORDER if tf in used)
    return ordered or FALLBACK_TIMEFRAMES
