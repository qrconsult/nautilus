"""Unified active strategy resolver bridging Strategy Studio and built-in strategies."""

from __future__ import annotations

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.services import (
    FundingOISqueezeStrategy,
    ModerateTrendStrategy,
    TripleSuperTrendStrategy,
)
from apps.strategies.studio import StrategyStudioService


def _builtin_strategy(strategy_mode: str, symbol: str, account: ExchangeAccount):
    if strategy_mode == 'TRIPLE_SUPERTREND':
        return TripleSuperTrendStrategy(), 'Triple SuperTrend (4h)'
    if strategy_mode == 'MODERATE_TREND':
        return ModerateTrendStrategy.from_db(symbol, account), 'Moderate Trend'
    if strategy_mode == 'FUNDING_SQUEEZE':
        return FundingOISqueezeStrategy.from_db(symbol, account), 'Funding / OI Squeeze'
    return None, str(strategy_mode or 'HOLD')


def evaluate_active_strategy(
    pair: TradingPair,
    account: ExchangeAccount,
    global_settings: SystemGlobalSettings | None = None,
) -> dict:
    """Evaluate active strategy (preferring active custom Studio strategy, else global built-in)."""
    gs = global_settings or SystemGlobalSettings.get_settings()

    active_studio = StrategyStudioService.get_active_strategy()
    if active_studio and not active_studio.get('builtin', False):
        try:
            res = StrategyStudioService.evaluate_live(active_studio, pair)
            return {
                'action': str(res.get('action') or 'HOLD').upper(),
                'strategy': active_studio.get('id') or 'studio_custom',
                'strategy_label': active_studio.get('name') or 'Strategy Studio',
                'source': 'studio',
                'timeframe': active_studio.get('timeframe') or '4h',
                'entry_price': res.get('entry_price'),
                'stop_loss': res.get('stop_loss'),
                'take_profit': res.get('take_profit'),
                'reason': str(res.get('reason') or ''),
                'metrics': res.get('metrics') or {},
                'rule_votes': res.get('rule_votes') or [],
            }
        except Exception:
            # Safe fallback to built-in if custom strategy fails
            pass

    strat, label = _builtin_strategy(gs.strategy_mode, pair.symbol, account)
    if strat is None:
        return {
            'action': 'HOLD',
            'strategy': str(gs.strategy_mode or 'carry_only').lower(),
            'strategy_label': label,
            'source': 'builtin',
            'timeframe': '4h',
            'entry_price': None,
            'stop_loss': None,
            'take_profit': None,
            'reason': 'Направленные входы отключены режимом стратегии.',
            'metrics': {},
            'rule_votes': [],
        }

    raw = strat.analyze(pair.symbol, account=account) or {}
    return {
        'action': str(raw.get('action') or 'HOLD').upper(),
        'strategy': str(raw.get('strategy') or gs.strategy_mode or 'triple_supertrend'),
        'strategy_label': label,
        'source': 'builtin',
        'timeframe': str(raw.get('timeframe') or '4h'),
        'entry_price': raw.get('entry_price'),
        'stop_loss': raw.get('stop_loss') or raw.get('stop_loss_price'),
        'take_profit': raw.get('take_profit') or raw.get('take_profit_price'),
        'reason': str(raw.get('reason') or ''),
        'metrics': raw.get('metrics') or {},
        'rule_votes': raw.get('rule_votes') or [],
    }
