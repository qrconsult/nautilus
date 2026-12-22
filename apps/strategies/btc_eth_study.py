"""Fixed-entry comparison for the BTC/ETH manual research plan. No trading writes."""

from bisect import bisect_right
from datetime import datetime, timedelta
from math import ceil, fsum

from apps.execution.signal_validation import ManualEngine, _fixed_plan
from apps.market_data.indicators import _alts_strategy_bands, _safety_trade_bands, _trader_01_bands
from apps.strategies.backtest import TIMEFRAME_MINUTES


def qualifies(values):
    return len(values) >= 30 and 2 * sum(x > 0 for x in values) > len(values) and fsum(values) > 0


def daily_context(bars):
    day = timedelta(days=1)
    if any(b.ts - a.ts != day for a, b in zip(bars, bars[1:])):
        raise ValueError('Missing daily candles')
    closes = [b.close for b in bars]
    ends = [b.ts + day for b in bars]
    safety = _safety_trade_bands(closes)
    trader = _trader_01_bands(bars)
    _, upper, _ = _alts_strategy_bands(bars)

    def lookup(entry, side):
        i = bisect_right(ends, entry) - 1
        if i < 88 or entry - ends[i] >= day or upper[i] is None:
            raise ValueError('Insufficient daily history for trade')
        close, prior = closes[i], closes[i-30]
        regime = 'up' if close > prior * 1.05 else 'down' if close < prior * .95 else 'flat'
        if side == 'LONG':
            return regime, close < safety['short_1'][i], close < trader['upper_1'][i], close < upper[i]
        return regime, close > safety['long_1'][i], close > trader['lower_1'][i], False

    return lookup


def split_trades(trades, cutoff):
    rows = []
    for t in trades:
        entry = datetime.fromisoformat(t['entry_time'])
        if entry < cutoff <= datetime.fromisoformat(t['exit_time']):
            continue
        rows.append(dict(period='last30' if entry >= cutoff else 'early', entry=entry,
                         side=t['side'], r=t['pnl'] / t['risk_usd']))
    return rows


def stats(rows):
    values = [t['r'] for t in rows]
    n = len(values)
    return {'n': n, 'wins': sum(x > 0 for x in values), 'sum_r': fsum(values),
            'avg_r': fsum(values) / n if n else None, 'passes_sample': qualifies(values)}


def study(pair, strategy, tf, context):
    params = _fixed_plan(pair, strategy, tf)
    warmup = ceil(ManualEngine._warmup_bars(strategy, params) * TIMEFRAME_MINUTES[tf] / 1440)
    run = ManualEngine.run_walk_forward(pair, strategy, tf, train_days=warmup, test_days=30,
                                         step_days=30, grid=[params], persist=False)
    folds = run['folds']
    if not folds or any(f['params'] != params for f in folds):
        raise ValueError('No fixed configuration evidence')
    start = datetime.fromisoformat(folds[0]['test_start'])
    end = datetime.fromisoformat(folds[-1]['test_end'])
    cutoff = start + (end - start) * .7
    trades = [t for fold in folds for t in fold['oos_trade_list']]
    rows = split_trades(trades, cutoff)
    for t in rows:
        regime, safety, trader, alts = context(t['entry'], t['side'])
        t.update(regime=regime, safety=safety, trader=trader, alts=alts)
    result = dict(symbol=pair.symbol, strategy=strategy, tf=tf, params=params, start=start,
                  end=end, cutoff=cutoff, excluded_crossings=len(trades)-len(rows), metrics=run['metrics'])
    for period in ('early', 'last30'):
        sample = [t for t in rows if t['period'] == period]
        groups = {'base': stats(sample)}
        for side in ('LONG', 'SHORT'):
            subset = [t for t in sample if t['side'] == side]
            groups[side] = stats(subset)
            for regime in ('up', 'flat', 'down'):
                groups[f'{side}_{regime}'] = stats([t for t in subset if t['regime'] == regime])
        for key in ('safety', 'trader', 'alts'):
            pool = sample if key != 'alts' else [t for t in sample if t['side'] == 'LONG']
            groups[key] = stats([t for t in pool if t[key]])
            groups[key+'_excluded'] = stats([t for t in pool if not t[key]])
        result[period] = groups
    return result, rows
