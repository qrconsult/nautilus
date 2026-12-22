"""Research evidence for the signals desk. Never grants trading permission."""

from functools import cache
from math import isfinite

from apps.strategies.backtest import BacktestEngine
from apps.strategies.gate import GateDecision, ResearchGate
from apps.strategies.models import SignalValidation
from apps.execution.signal_validation import holding_bars


@cache
def _required_keys(strategy):
    # Use the grid only for the required keys, never to fill missing values.
    keys = frozenset(BacktestEngine._default_grid(strategy, has_oi=True)[0])
    return keys | {'step_r'} if strategy == 'trend_breakout' else keys


def _configuration(strategy, params):
    if not isinstance(params, dict):
        return None
    limit = params.get('max_hold_bars')
    if type(limit) is not int or limit <= 0:
        return None
    if strategy == 'studio_rules':
        recipe = params.get('config_hash')
        if isinstance(recipe, str) and recipe.strip():
            return recipe, limit
        return None

    if not _required_keys(strategy) <= params.keys():
        return None
    for key, value in params.items():
        if key == 'trend_filter':
            if type(value) is not bool:
                return None
        elif type(value) is not int and (type(value) is not float or not isfinite(value)):
            return None
    return params


def classify_signal(pair, signal: dict, result, settings) -> GateDecision:
    """Confirm only a fixed configuration supported by the latest matching run."""
    strategy = 'studio_rules' if signal.get('source') == 'studio' else signal.get('strategy')
    timeframe = signal.get('timeframe')
    if (not timeframe or strategy not in (*ResearchGate.ALL_STRATEGIES, 'studio_rules')
            or signal.get('pair') != pair.symbol or signal.get('action') not in ('LONG', 'SHORT')):
        return GateDecision(False, 'Не подтверждены пара, направление, стратегия или таймфрейм.')
    if not isinstance(result, SignalValidation) or not result.pk or not pair.pk or settings is None:
        return GateDecision(False, 'Нет результата проверки или настроек исследования.')

    latest = SignalValidation.objects.filter(
        pair=pair, strategy=strategy, timeframe=timeframe,
    ).order_by('-created_at', '-pk').first()
    if latest is None or latest.pk != result.pk:
        return GateDecision(False, 'Нужен последний бэктест этой пары, стратегии и таймфрейма.')

    params = _configuration(strategy, signal.get('params'))
    if (params is None or params != _configuration(strategy, latest.params)
            or latest.params['max_hold_bars'] != holding_bars(timeframe)
            or signal.get('entry_type', 'MARKET') != 'MARKET'):
        return GateDecision(False, 'Не подтверждены параметры входа, выхода или лимит удержания.', latest)
    step_key = 'trailing_step_r' if strategy == 'studio_rules' else 'step_r'
    if (signal.get('step_r') != latest.params.get(step_key) and 'step_r' in signal
            or signal.get('max_hold_bars', latest.params['max_hold_bars']) != latest.params['max_hold_bars']):
        return GateDecision(False, 'Условия выхода сигнала расходятся с бэктестом.', latest)
    folds = latest.fold_results
    if (not isinstance(folds, list) or not folds or len(folds) != latest.folds
            or any(not isinstance(fold, dict) or _configuration(strategy, fold.get('params')) != params
                   for fold in folds)):
        return GateDecision(False, 'Нужна отдельная проверка фиксированных параметров на всех окнах.', latest)
    return ResearchGate.evaluate_evidence(latest, settings)
