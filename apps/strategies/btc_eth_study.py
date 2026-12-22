"""Fixed-entry comparison for the BTC/ETH manual research plan. No trading writes."""

from bisect import bisect_right
from datetime import datetime, timedelta
from math import fsum

from apps.execution.signal_validation import ManualEngine, _fixed_plan
from apps.strategies.backtest import TIMEFRAME_MINUTES, _trade_json


def history_bounds(bars, tf):
    start = bars[0].ts
    end = bars[-1].ts + timedelta(minutes=TIMEFRAME_MINUTES[tf])
    return start, start + (end-start) * .7, end


def qualifies(values):
    return len(values) >= 30 and 2 * sum(x > 0 for x in values) > len(values) and fsum(values) > 0


def daily_context(bars):
    day = timedelta(days=1)
    if any(b.ts - a.ts != day for a, b in zip(bars, bars[1:])):
        raise ValueError('Missing daily candles')
    closes = [b.close for b in bars]
    ends = [b.ts + day for b in bars]
    # Only the first band of each indicator is needed in this experiment.
    def vwma(i, length):
        window = bars[i+1-length:i+1]
        volume = fsum(b.volume for b in window)
        if volume <= 0:
            raise ValueError('Missing daily volume')
        return fsum(b.close * b.volume for b in window) / volume

    def lookup(entry, side):
        i = bisect_right(ends, entry) - 1
        if i < 88 or entry - ends[i] >= day:
            raise ValueError('Insufficient daily history for trade')
        close, prior = closes[i], closes[i-30]
        regime = 'up' if close > prior * 1.05 else 'down' if close < prior * .95 else 'flat'
        sma12 = fsum(closes[i-11:i+1]) / 12
        if side == 'LONG':
            return regime, close < sma12 * 1.13, close < vwma(i, 40) * 1.414, close < vwma(i, 89) / 2
        return regime, close > sma12 * .91, close > vwma(i, 40) / 1.414, False

    return lookup


def split_trades(trades, cutoff, tf):
    rows = []
    for t in trades:
        entry = datetime.fromisoformat(t['entry_time'])
        close = datetime.fromisoformat(t['exit_time']) + timedelta(minutes=TIMEFRAME_MINUTES[tf])
        if entry < cutoff < close:
            continue
        rows.append(dict(period='last30' if entry >= cutoff else 'early', entry=entry, exit=t['exit_time'],
                         side=t['side'], r=t['pnl'] / t['risk_usd']))
    return rows


def stats(rows):
    values = [t['r'] for t in rows]
    n = len(values)
    return {'n': n, 'wins': sum(x > 0 for x in values), 'sum_r': fsum(values),
            'avg_r': fsum(values) / n if n else None}


def study(pair, strategy, tf, context):
    params = _fixed_plan(pair, strategy, tf)
    bars, funding = ManualEngine.load_data(pair, tf)
    warmup = ManualEngine._warmup_bars(strategy, params)
    if len(bars) * .7 <= warmup:
        raise ValueError('Insufficient history for warmup')
    # Continuous replay also covers the unfinished calendar window. The official
    # SignalValidation remains a separate check over complete 30-day folds.
    start, cutoff, end = history_bounds(bars, tf)
    run = ManualEngine.simulate(bars, funding, params, strategy=strategy, timeframe=tf,
                                trade_start_index=warmup)
    trades = [_trade_json(t) for t in run['trades']]
    rows = split_trades(trades, cutoff, tf)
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
    result['holdout_passed'] = qualifies([t['r'] for t in rows if t['period'] == 'last30'])
    return result, rows
