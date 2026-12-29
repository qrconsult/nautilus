"""Unified active strategy resolver bridging Strategy Studio and built-in strategies."""

from __future__ import annotations

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.signal_validation import manual_params
from apps.market_data.models import Candle
from apps.market_data.quality import _active_cache, closed_candle_cutoff, evaluation_cache
from apps.strategies.services import (
    FundingOISqueezeStrategy,
    MeanReversionStrategy,
    ModerateTrendStrategy,
    TrendBreakoutStrategy,
    TripleSuperTrendStrategy,
    VolatilitySqueezeStrategy,
)
from apps.strategies.studio import StrategyStudioService, config_hash
from apps.strategies.watchlist import PLAN_STRATEGY_LABELS, links_for_symbol, plan_timeframes


VALID_RADAR_TIMEFRAMES: tuple[str, ...] = ('1h', '4h', '12h', '1d')
DISPLAY_TF_ORDER: tuple[str, ...] = ('1h', '4h', '12h', '1d')


def _strategy_label_for(strat, tf: str, prefix: str = '') -> str:
    if isinstance(strat, FundingOISqueezeStrategy):
        base = 'Funding / OI Squeeze'
    elif isinstance(strat, TrendBreakoutStrategy):
        base = f'Пробой канала ({tf})'
    elif isinstance(strat, VolatilitySqueezeStrategy):
        base = f'Сжатие волатильности ({tf})'
    elif isinstance(strat, MeanReversionStrategy):
        base = f'Возврат к среднему ({tf})'
    elif isinstance(strat, TripleSuperTrendStrategy):
        base = f'Triple SuperTrend ({tf})'
    else:
        base = 'Moderate Trend'
    return f'{prefix}{base}' if prefix else base


def _latest_closed_candle_iso(pair: TradingPair, timeframe: str) -> str | None:
    tf = timeframe if timeframe in ('15m', '1h', '4h', '12h', '1d') else '4h'
    ts = (
        Candle.objects.filter(
            pair=pair,
            timeframe=tf,
            timestamp__lte=closed_candle_cutoff(tf),
        )
        .order_by('-timestamp')
        .values_list('timestamp', flat=True)
        .first()
    )
    return ts.isoformat() if ts is not None else None


def _compute_risk_metrics(entry, stop, tp) -> tuple[float | None, float | None, float | None]:
    try:
        e = float(entry) if entry is not None else 0.0
    except (TypeError, ValueError):
        return None, None, None
    if e <= 0:
        return None, None, None

    stop_pct = None
    tp_pct = None
    rr_ratio = None
    try:
        if stop is not None and float(stop) > 0:
            stop_pct = round(abs(e - float(stop)) / e * 100.0, 2)
    except (TypeError, ValueError):
        stop_pct = None

    try:
        if tp is not None and float(tp) > 0:
            tp_pct = round(abs(float(tp) - e) / e * 100.0, 2)
    except (TypeError, ValueError):
        tp_pct = None

    if stop_pct and tp_pct and stop_pct > 0:
        rr_ratio = round(tp_pct / stop_pct, 2)
    return stop_pct, tp_pct, rr_ratio


def _builtin_strategies(
    strategy_mode: str,
    symbol: str,
    account: ExchangeAccount,
    timeframe: str | None = None,
) -> list[tuple[object, str]]:
    tf = timeframe if timeframe in VALID_RADAR_TIMEFRAMES else '4h'
    if strategy_mode == 'ALL':
        strats = [
            TrendBreakoutStrategy(tf),
            VolatilitySqueezeStrategy(tf),
            MeanReversionStrategy(tf),
            TripleSuperTrendStrategy(timeframe=tf),
            ModerateTrendStrategy.from_db(symbol, account),
            FundingOISqueezeStrategy.from_db(symbol, account),
        ]
        return [(s, _strategy_label_for(s, tf, prefix='ALL → ')) for s in strats]
    if strategy_mode == 'AUTO':
        from apps.execution.terminal_api import _resolve_auto_strategies

        strats = _resolve_auto_strategies(symbol, account, timeframe=tf)
        return [(s, _strategy_label_for(s, tf, prefix='AUTO → ')) for s in strats]
    if strategy_mode == 'TREND_BREAKOUT':
        return [(TrendBreakoutStrategy(tf), f'Пробой канала по тренду ({tf})')]
    if strategy_mode == 'VOLATILITY_SQUEEZE':
        return [(VolatilitySqueezeStrategy(tf), f'Пробой сжатия волатильности ({tf})')]
    if strategy_mode == 'MEAN_REVERSION':
        return [(MeanReversionStrategy(tf), f'Возврат к среднему во флэте ({tf})')]
    if strategy_mode == 'TRIPLE_SUPERTREND':
        return [(TripleSuperTrendStrategy(timeframe=tf), f'Triple SuperTrend ({tf})')]
    if strategy_mode == 'MODERATE_TREND':
        return [(ModerateTrendStrategy.from_db(symbol, account), 'Moderate Trend')]
    if strategy_mode == 'FUNDING_SQUEEZE':
        return [(FundingOISqueezeStrategy.from_db(symbol, account), 'Funding / OI Squeeze')]
    if strategy_mode == 'WATCHLIST':
        items: list[tuple[object, str]] = []
        for link in links_for_symbol(account, symbol):
            tf_link = link.timeframe
            if link.strategy == 'trend_breakout':
                strat = TrendBreakoutStrategy(tf_link)
            elif link.strategy == 'triple_supertrend':
                strat = TripleSuperTrendStrategy(timeframe=tf_link)
            elif link.strategy == 'volatility_squeeze':
                strat = VolatilitySqueezeStrategy(tf_link)
            elif link.strategy == 'mean_reversion':
                strat = MeanReversionStrategy(tf_link)
            else:
                continue
            label = PLAN_STRATEGY_LABELS.get(link.strategy, link.strategy)
            items.append((strat, f'{label} ({tf_link})'))
        return items
    return []


def _builtin_strategy(
    strategy_mode: str,
    symbol: str,
    account: ExchangeAccount,
    timeframe: str | None = None,
):
    items = _builtin_strategies(strategy_mode, symbol, account, timeframe=timeframe)
    return items[0] if items else (None, str(strategy_mode or 'HOLD'))


def _evaluate_studio_strategy(
    active_studio: dict,
    pair: TradingPair,
    explicit_tf: str | None,
    *, manual: bool,
) -> dict:
    eff_tf = explicit_tf or active_studio.get('timeframe') or '4h'
    studio_cfg = {**active_studio, 'timeframe': eff_tf}
    res = StrategyStudioService.evaluate_live(studio_cfg, pair)
    entry_price = res.get('entry_price')
    stop_loss = res.get('stop_loss')
    take_profit = res.get('take_profit')
    stop_pct, tp_pct, rr_ratio = _compute_risk_metrics(entry_price, stop_loss, take_profit)
    return {
        'pair': pair.symbol,
        'action': str(res.get('action') or 'HOLD').upper(),
        'strategy': active_studio.get('id') or 'studio_custom',
        'strategy_label': active_studio.get('name') or 'Strategy Studio',
        'source': 'studio',
        'timeframe': eff_tf,
        **({'params': manual_params('studio_rules', eff_tf, {'config_hash': config_hash(studio_cfg)})}
           if manual else {}),
        'signal_at': res.get('signal_at') or _latest_closed_candle_iso(pair, eff_tf),
        'entry_price': entry_price,
        'entry_type': str(res.get('entry_type') or active_studio.get('entry_type') or 'MARKET').upper(),
        'stop_loss': stop_loss,
        'take_profit': take_profit,
        'stop_pct': stop_pct,
        'take_profit_pct': tp_pct,
        'rr_ratio': rr_ratio,
        'step_r': active_studio.get('trailing_step_r'),
        'trailing_ladder': [],
        'long_votes': res.get('long_votes', 0),
        'short_votes': res.get('short_votes', 0),
        'setup_strength': res.get('setup_strength', 0.0),
        'require_reduce_only_stop': bool(res.get('require_reduce_only_stop', False)),
        'enforce_arbiter_veto': bool(res.get('enforce_arbiter_veto', False)),
        'reason': str(res.get('reason') or ''),
        'metrics': res.get('metrics') or {},
        'rule_votes': res.get('rule_votes') or [],
    }


def evaluate_active_strategy(
    pair: TradingPair,
    account: ExchangeAccount,
    global_settings: SystemGlobalSettings | None = None,
    timeframe: str | None = None,
    strategy_mode: str | None = None,
    *,
    manual: bool = False,
    readonly: bool = False,
) -> dict:
    """Evaluate active strategy cleanly across built-in modes and Strategy Studio.

    When readonly=True, never triggers StrategyStudioService._ensure_imported()
    writes (safe for GET request paths).
    """
    gs = global_settings or SystemGlobalSettings.get_settings()
    manual = manual or gs.execution_mode == 'SIGNALS'
    explicit_tf = timeframe if timeframe in VALID_RADAR_TIMEFRAMES else None
    mode = (strategy_mode or gs.strategy_mode or 'AUTO').upper()

    if readonly:
        # Read-only: query StudioStrategy directly without triggering _ensure_imported() writes.
        from apps.strategies.models import StudioStrategy
        active_studio = None
        for row in StudioStrategy.objects.all():
            cfg = row.config or {}
            if cfg.get('active'):
                active_studio = cfg
                break
    else:
        active_studio = StrategyStudioService.get_active_strategy()
    use_studio = mode != 'WATCHLIST' and (
        mode == 'STUDIO_ACTIVE'
        or (strategy_mode is None and active_studio and not active_studio.get('builtin', False))
    )
    if use_studio:
        if active_studio:
            try:
                return _evaluate_studio_strategy(active_studio, pair, explicit_tf, manual=manual)
            except Exception as exc:
                if mode == 'STUDIO_ACTIVE':
                    return {
                        'action': 'HOLD',
                        'strategy': 'studio_active',
                        'strategy_label': active_studio.get('name') or 'Strategy Studio',
                        'source': 'studio',
                        'timeframe': explicit_tf or active_studio.get('timeframe') or '4h',
                        'signal_at': _latest_closed_candle_iso(pair, explicit_tf or active_studio.get('timeframe') or '4h'),
                        'entry_price': None,
                        'stop_loss': None,
                        'take_profit': None,
                        'stop_pct': None,
                        'take_profit_pct': None,
                        'rr_ratio': None,
                        'reason': f"Ошибка оценки стратегии Studio: {exc}",
                        'metrics': {},
                        'rule_votes': [],
                    }
        elif mode == 'STUDIO_ACTIVE':
            return {
                'action': 'HOLD',
                'strategy': 'studio_active',
                'strategy_label': 'Strategy Studio',
                'source': 'studio',
                'timeframe': explicit_tf or '4h',
                'signal_at': _latest_closed_candle_iso(pair, explicit_tf or '4h'),
                'entry_price': None,
                'stop_loss': None,
                'take_profit': None,
                'stop_pct': None,
                'take_profit_pct': None,
                'rr_ratio': None,
                'reason': 'В Strategy Studio не выбрана активная стратегия.',
                'metrics': {},
                'rule_votes': [],
            }

    candidates = _builtin_strategies(mode, pair.symbol, account, timeframe=explicit_tf)
    if not candidates:
        return {
            'action': 'HOLD',
            'strategy': str(mode or 'carry_only').lower(),
            'strategy_label': str(mode or 'HOLD'),
            'source': 'builtin',
            'timeframe': explicit_tf or '4h',
            'signal_at': _latest_closed_candle_iso(pair, explicit_tf or '4h'),
            'entry_price': None,
            'stop_loss': None,
            'take_profit': None,
            'stop_pct': None,
            'take_profit_pct': None,
            'rr_ratio': None,
            'reason': 'Направленные входы отключены режимом стратегии.',
            'metrics': {},
            'rule_votes': [],
        }

    evaluated = _evaluate_candidates(
        candidates, pair, account, mode, explicit_tf, stop_at_actionable=True, manual=manual,
    )
    return evaluated[0]


def _evaluate_candidates(
    candidates,
    pair,
    account,
    mode: str,
    explicit_tf: str | None,
    *,
    stop_at_actionable: bool = True,
    manual: bool = True,
) -> list[dict]:
    """Прогнать стратегии-кандидаты по паре и вернуть их решения по порядку.

    stop_at_actionable сохраняет прежнее поведение evaluate_active_strategy:
    первая сработавшая связка считается ответом. Для рабочего набора нужен
    полный список — у пары бывает несколько связок, и каждая должна быть
    видна отдельно.
    """
    evaluated: list[dict] = []
    cache = _active_cache()
    strat_cache = cache.setdefault('strat_results', {}) if cache is not None else None
    for strat, label in candidates:
        strat_key = None
        if strat_cache is not None and pair.id is not None:
            if isinstance(strat, (ModerateTrendStrategy, FundingOISqueezeStrategy)):
                strat_key = (type(strat).__name__, pair.id, 'fixed')
            else:
                strat_key = (type(strat).__name__, pair.id, getattr(strat, 'timeframe', explicit_tf or '4h'), manual)
        if strat_key is not None and strat_key in strat_cache:
            raw = strat_cache[strat_key]
        else:
            options = {'manual': True} if manual and isinstance(strat, TripleSuperTrendStrategy) else {}
            raw = strat.analyze(pair.symbol, account=account, **options) or {}
            if strat_key is not None:
                strat_cache[strat_key] = raw
        input_tf = getattr(strat, 'timeframe', None) if manual else None
        resolved_tf = str(raw.get('timeframe') or input_tf or explicit_tf or '4h')
        entry_price = raw.get('entry_price')
        stop_loss = raw.get('stop_loss') or raw.get('stop_loss_price')
        take_profit = raw.get('take_profit') or raw.get('take_profit_price')
        stop_pct, tp_pct, rr_ratio = _compute_risk_metrics(entry_price, stop_loss, take_profit)
        key = getattr(strat, 'STRATEGY_KEY', None) if manual else None
        strategy = str(raw.get('strategy') or key or mode or 'auto')
        entry = {
            'pair': raw.get('pair') or pair.symbol,
            'action': str(raw.get('action') or 'HOLD').upper(),
            'strategy': strategy,
            'strategy_label': label,
            'source': 'builtin',
            'timeframe': resolved_tf,
            'signal_at': raw.get('signal_at') or _latest_closed_candle_iso(pair, resolved_tf),
            'entry_price': entry_price,
            'entry_type': str(raw.get('entry_type') or 'MARKET').upper(),
            'stop_loss': stop_loss,
            'take_profit': take_profit,
            'stop_pct': stop_pct,
            'take_profit_pct': tp_pct,
            'rr_ratio': rr_ratio,
            'step_r': raw.get('step_r'),
            'trailing_ladder': raw.get('trailing_ladder') or [],
            'reason': str(raw.get('reason') or ''),
            'metrics': raw.get('metrics') or {},
            'rule_votes': raw.get('rule_votes') or [],
        }
        if manual:
            params = raw.get('params', getattr(strat, 'params', {})) or {}
            entry['params'] = manual_params(strategy, resolved_tf, params, raw.get('step_r'))
        if entry['action'] in ('LONG', 'SHORT') and stop_at_actionable:
            return [entry]
        evaluated.append(entry)

    return evaluated


def evaluate_plan_links(
    pair,
    account,
    global_settings=None,
) -> list[dict]:
    """Оценить каждую связку рабочего набора по отдельности.

    У пары может быть несколько связок: у BTC — trend_breakout и
    triple_supertrend на 1d, у DOGE — triple_supertrend 1d и
    volatility_squeeze 12h. evaluate_active_strategy возвращает только одну
    из них, поэтому вторая связка не попадала ни в радар, ни в статусы.
    """
    candidates = _builtin_strategies('WATCHLIST', pair.symbol, account)
    if not candidates:
        return []
    return _evaluate_candidates(
        candidates, pair, account, 'WATCHLIST', None, stop_at_actionable=False,
    )


def evaluate_active_strategy_multitf(
    pair: TradingPair,
    account: ExchangeAccount,
    global_settings: SystemGlobalSettings | None = None,
    timeframes: tuple[str, ...] = ('4h', '1h', '12h', '1d'),
    strategy_mode: str | None = None,
) -> dict:
    """Evaluate active strategy across multiple timeframes, keeping the full 1h..24h matrix."""
    gs = global_settings or SystemGlobalSettings.get_settings()
    mode = str(strategy_mode or gs.strategy_mode or 'AUTO').upper()
    if mode == 'WATCHLIST':
        # У связки ровно один таймфрейм: матрица по четырём была бы выдумкой.
        res = evaluate_active_strategy(pair, account, gs, strategy_mode='WATCHLIST', manual=True)
        res['tf_matrix'] = []
        res['evals_by_tf'] = {}
        return res
    evals: list[dict] = []
    active_evals: list[dict] = []
    eval_by_req_tf: dict[str, dict] = {}
    with evaluation_cache():
        for tf in timeframes:
            res = evaluate_active_strategy(pair, account, gs, timeframe=tf, strategy_mode=strategy_mode, manual=True)
            evals.append(res)
            eval_by_req_tf[tf] = res
            if res.get('action') in ('LONG', 'SHORT'):
                active_evals.append(res)

    tf_matrix: list[dict] = []
    for tf_key in DISPLAY_TF_ORDER:
        item = eval_by_req_tf.get(tf_key)
        if item is None:
            continue
        metrics = item.get('metrics') or {}
        tf_matrix.append({
            'timeframe': tf_key,
            'tf_display': '24h' if tf_key == '1d' else tf_key,
            'action': str(item.get('action') or 'HOLD').upper(),
            'strategy_label': item.get('strategy_label') or '',
            'reason': item.get('reason') or '',
            'signal_at': item.get('signal_at'),
            'stop_pct': item.get('stop_pct'),
            'take_profit_pct': item.get('take_profit_pct'),
            'rr_ratio': item.get('rr_ratio'),
            'rsi': metrics.get('rsi'),
            'adx': metrics.get('adx'),
        })

    if active_evals:
        chosen = dict(active_evals[0])
        chosen['active_timeframes'] = [item.get('timeframe') for item in active_evals if item.get('timeframe')]
        chosen['tf_matrix'] = tf_matrix
        chosen['evals_by_tf'] = eval_by_req_tf
        return chosen

    fallback = next((e for e in evals if e.get('timeframe') == '4h'), evals[0] if evals else None)
    if fallback is None:
        res = evaluate_active_strategy(pair, account, gs, strategy_mode=strategy_mode, manual=True)
        res['tf_matrix'] = tf_matrix
        res['evals_by_tf'] = eval_by_req_tf
        return res
    chosen = dict(fallback)
    chosen['checked_timeframes'] = [tf for tf in timeframes]
    chosen['active_timeframes'] = []
    chosen['tf_matrix'] = tf_matrix
    chosen['evals_by_tf'] = eval_by_req_tf
    return chosen


def required_candle_timeframes(strategy_mode: str | None, account=None) -> tuple[str, ...]:
    """Return candle timeframes needed for a scheduled cycle of the given strategy_mode."""
    mode = str(strategy_mode or 'AUTO').upper()
    if mode == 'WATCHLIST':
        return plan_timeframes(account) if account is not None else ('12h', '1d')
    if mode == 'STUDIO_ACTIVE':
        active_studio = StrategyStudioService.get_active_strategy()
        st_tf = (active_studio or {}).get('timeframe') or '4h'
        tfs = ['1h']
        if st_tf not in tfs:
            tfs.append(st_tf)
        return tuple(tfs)
    if mode in ('AUTO', 'TRIPLE_SUPERTREND', 'TREND_BREAKOUT', 'VOLATILITY_SQUEEZE', 'MEAN_REVERSION'):
        return ('1h', '4h')
    return ('1h',)
