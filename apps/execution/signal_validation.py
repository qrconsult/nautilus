"""Offline fixed-plan validation. No exchange calls or LIVE backtest writes."""

from datetime import datetime, timedelta
from math import ceil

from apps.execution.outcome_evaluator import HORIZON_HOURS, SignalOutcomeEvaluator
from apps.strategies.backtest import BacktestEngine, TIMEFRAME_MINUTES, _compact_folds
from apps.strategies.models import SignalValidation


def holding_bars(timeframe):
    """Whole candles from next open, counting the entry candle as one."""
    if timeframe not in HORIZON_HOURS or timeframe not in TIMEFRAME_MINUTES:
        return None
    count, remainder = divmod(HORIZON_HOURS[timeframe] * 60, TIMEFRAME_MINUTES[timeframe])
    return count if count > 0 and not remainder else None


def manual_params(strategy, timeframe, params, step_r=None):
    plan = dict(params)
    plan['max_hold_bars'] = holding_bars(timeframe)
    if strategy == 'trend_breakout':
        plan['step_r'] = step_r
    return plan


class ManualEngine(BacktestEngine):
    MANUAL_PLAN = True
    TAKER_FEE = SignalOutcomeEvaluator.TAKER_FEE
    SLIPPAGE = SignalOutcomeEvaluator.SLIPPAGE

    @classmethod
    def load_data(cls, pair, timeframe, **kwargs):
        bars, funding = super().load_data(pair, timeframe, **kwargs)
        delta = timedelta(minutes=TIMEFRAME_MINUTES[timeframe])
        if any(bar.ts.timestamp() % delta.total_seconds() for bar in bars) or any(
            right.ts - left.ts != delta for left, right in zip(bars, bars[1:])
        ):
            raise ValueError('Пропуски или смещение свечей относительно границ таймфрейма.')
        return bars, funding


def _fixed_plan(pair, strategy, timeframe):
    from apps.strategies.resolver import _builtin_strategy, VALID_RADAR_TIMEFRAMES
    from apps.strategies.gate import ResearchGate
    from apps.strategies.studio import StrategyStudioService

    if not holding_bars(timeframe):
        raise ValueError('Не определён горизонт для этого таймфрейма.')
    if strategy == 'studio_rules':
        cfg = StrategyStudioService.get_active_strategy()
        if not cfg or cfg.get('timeframe') != timeframe:
            raise ValueError('Нет активного рецепта Studio на этом таймфрейме.')
        # evaluate_live scores the recipe before advice; only Alts makes the veto mandatory.
        rules = cfg['rules']
        veto = rules['alts_vwma']['enabled'] and rules['rag_arbiter']['enabled']
        if veto or any(rules[key]['enabled'] for key in ('funding_oi', 'dca_pifagor', 'safety_trade')):
            raise ValueError('Рецепт содержит правила без эквивалентной исторической симуляции.')
        return manual_params(strategy, timeframe, cfg)
    if strategy not in ResearchGate.ALL_STRATEGIES or timeframe not in VALID_RADAR_TIMEFRAMES:
        raise ValueError('Стратегия или таймфрейм не поддерживается.')
    instance, _ = _builtin_strategy(strategy.upper(), pair.symbol, pair.exchange, timeframe)
    if instance.timeframe != timeframe:
        raise ValueError('Стратегия использует другой таймфрейм.')
    if instance.params.get('min_oi_change_24h_pct') and not ManualEngine.load_oi(pair):
        raise ValueError('Нет истории открытого интереса для фильтра OI.')
    return manual_params(strategy, timeframe, instance.params, getattr(instance, 'DEFAULT_STEP_R', None))


def validate_signal(pair, strategy, timeframe):
    """Run one fixed grid point on local closed candles and record even failed runs."""
    fields = dict(pair=pair, strategy=strategy, timeframe=timeframe, engine_version=ManualEngine.ENGINE_VERSION)
    try:
        plan = _fixed_plan(pair, strategy, timeframe)
        train_days = ceil(ManualEngine._warmup_bars(strategy, plan) * TIMEFRAME_MINUTES[timeframe] / 1440)
        run = ManualEngine.run_walk_forward(
            pair, strategy, timeframe, train_days=train_days, test_days=30, step_days=30,
            grid=[plan], persist=False,
        )
    except ValueError as exc:
        return SignalValidation.objects.create(**fields, status='INSUFFICIENT', failure_reason=str(exc))
    metrics = run['metrics']
    folds = _compact_folds(run['folds'])
    return SignalValidation.objects.create(
        **fields, status=run['status'], failure_reason=run['failure_reason'],
        data_end=datetime.fromisoformat(folds[-1]['test_end']) if folds else None,
        params=plan, folds=len(folds), fold_results=folds,
        oos_net_return_pct=metrics.get('net_return_pct', 0), oos_trades=metrics.get('trades', 0),
        oos_max_drawdown_pct=metrics.get('max_drawdown_pct', 0),
        deflated_sharpe_multiplicity=metrics.get('deflated_sharpe_multiplicity'),
        deflated_sharpe_trials=metrics.get('deflated_sharpe_trials'),
    )
