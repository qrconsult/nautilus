import bisect
import hashlib
import json
import logging
import math
import statistics
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal

from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.market_data.funding_admission import load_admitted_funding
from apps.market_data.models import Candle
from apps.market_data.oi_admission import load_admitted_oi
from apps.market_data.quality import closed_candle_cutoff, load_admitted_candles
from apps.strategies.dsr import (
    TRIALS_MULTIPLICITY,
    _deflated_sharpe,
    _norm_cdf,
    _norm_cdf_inv,
    deflated_sharpe_multiplicity,
    effective_dsr,
    quantize_dsr,
)
from apps.strategies.gate import ResearchGate
from apps.strategies.models import BacktestResult

logger = logging.getLogger(__name__)


TIMEFRAME_MINUTES = {'15m': 15, '1h': 60, '4h': 240, '12h': 720, '1d': 1440}


@dataclass(frozen=True)
class Bar:
    ts: object
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class FundingPoint:
    ts: object
    rate: float
    interval_hours: int


@dataclass(frozen=True)
class OIPoint:
    ts: object
    value_usd: float


def _trade_json(trade: dict) -> dict:
    out = dict(trade)
    for key in ('entry_time', 'exit_time'):
        if hasattr(out.get(key), 'isoformat'):
            out[key] = out[key].isoformat()
    return out


def _ema(values: list[float], period: int) -> list[float | None]:
    if period <= 0:
        return [None] * len(values)
    result: list[float | None] = [None] * len(values)
    if len(values) < period:
        return result
    seed = sum(values[:period]) / period
    result[period - 1] = seed
    alpha = 2.0 / (period + 1.0)
    prev = seed
    for i in range(period, len(values)):
        prev = values[i] * alpha + prev * (1.0 - alpha)
        result[i] = prev
    return result


def _rsi(values: list[float], period: int = 14) -> list[float | None]:
    result: list[float | None] = [None] * len(values)
    if len(values) <= period:
        return result
    gains, losses = 0.0, 0.0
    for i in range(1, period + 1):
        change = values[i] - values[i - 1]
        gains += max(change, 0.0)
        losses += max(-change, 0.0)
    avg_gain = gains / period
    avg_loss = losses / period
    result[period] = 100.0 if avg_loss == 0 else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    for i in range(period + 1, len(values)):
        change = values[i] - values[i - 1]
        gain = max(change, 0.0)
        loss = max(-change, 0.0)
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
        result[i] = 100.0 if avg_loss == 0 else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    return result


def _atr(bars: list[Bar], period: int = 14) -> list[float | None]:
    result: list[float | None] = [None] * len(bars)
    if len(bars) <= period:
        return result
    trs = []
    for i in range(1, period + 1):
        trs.append(max(
            bars[i].high - bars[i].low,
            abs(bars[i].high - bars[i - 1].close),
            abs(bars[i].low - bars[i - 1].close),
        ))
    atr = sum(trs) / period
    result[period] = atr
    for i in range(period + 1, len(bars)):
        tr = max(
            bars[i].high - bars[i].low,
            abs(bars[i].high - bars[i - 1].close),
            abs(bars[i].low - bars[i - 1].close),
        )
        atr = (atr * (period - 1) + tr) / period
        result[i] = atr
    return result


def _sma(values: list[float | None], period: int) -> list[float | None]:
    result: list[float | None] = [None] * len(values)
    if period <= 0 or len(values) < period:
        return result
    window_sum = 0.0
    valid_count = 0
    for i, val in enumerate(values):
        if val is not None:
            window_sum += val
            valid_count += 1
        if i >= period:
            old = values[i - period]
            if old is not None:
                window_sum -= old
                valid_count -= 1
        if i >= period - 1 and valid_count == period:
            result[i] = window_sum / period
    return result


def _vwma(bars: list[Bar], period: int) -> list[float | None]:
    """Volume-Weighted Moving Average with zero lookahead."""
    n = len(bars)
    result: list[float | None] = [None] * n
    if period <= 0 or n < period:
        return result
    pv_sum = 0.0
    vol_sum = 0.0
    for i, b in enumerate(bars):
        vol = max(0.0, float(b.volume))
        pv_sum += float(b.close) * vol
        vol_sum += vol
        if i >= period:
            old = bars[i - period]
            old_vol = max(0.0, float(old.volume))
            pv_sum -= float(old.close) * old_vol
            vol_sum -= old_vol
        if i >= period - 1 and vol_sum > 0.0:
            result[i] = pv_sum / vol_sum
    return result


def _bollinger_stats(closes: list[float], period: int = 20, std_mult: float = 2.0) -> tuple[
    list[float | None], list[float | None], list[float | None], list[float | None]
]:
    """Return (mid, upper, lower, z_score) strictly without lookahead in O(N) time."""
    n = len(closes)
    mid: list[float | None] = [None] * n
    upper: list[float | None] = [None] * n
    lower: list[float | None] = [None] * n
    zscore: list[float | None] = [None] * n
    if period <= 1 or n < period:
        return mid, upper, lower, zscore

    reanchor_step = max(period, 256)

    def _window_sums(start: int) -> tuple[float, float, float]:
        anch = closes[start]
        s_d = 0.0
        s_d2 = 0.0
        for j in range(start, start + period):
            d = closes[j] - anch
            s_d += d
            s_d2 += d * d
        return anch, s_d, s_d2

    def _record(idx: int, anch: float, s_d: float, s_d2: float) -> None:
        mean_d = s_d / period
        m = anch + mean_d
        var = max(0.0, (s_d2 / period) - mean_d * mean_d)
        sd = math.sqrt(var)
        mid[idx] = m
        upper[idx] = m + std_mult * sd
        lower[idx] = m - std_mult * sd
        zscore[idx] = ((closes[idx] - m) / sd) if sd > 1e-12 else 0.0

    anchor, sum_d, sum_d2 = _window_sums(0)
    _record(period - 1, anchor, sum_d, sum_d2)

    for i in range(period, n):
        start = i - period + 1
        if start % reanchor_step == 0:
            anchor, sum_d, sum_d2 = _window_sums(start)
        else:
            d_new = closes[i] - anchor
            d_old = closes[i - period] - anchor
            sum_d += d_new - d_old
            sum_d2 += d_new * d_new - d_old * d_old
        _record(i, anchor, sum_d, sum_d2)

    return mid, upper, lower, zscore


def _donchian(bars: list[Bar], lookback: int) -> tuple[list[float | None], list[float | None]]:
    """Return Donchian (upper, lower) over previous `lookback` bars in O(N) time without lookahead."""
    n = len(bars)
    upper: list[float | None] = [None] * n
    lower: list[float | None] = [None] * n
    if lookback <= 0 or n <= lookback:
        return upper, lower

    max_dq: deque[int] = deque()
    min_dq: deque[int] = deque()

    for i in range(n):
        expired = i - lookback - 1
        while max_dq and max_dq[0] <= expired:
            max_dq.popleft()
        while min_dq and min_dq[0] <= expired:
            min_dq.popleft()

        if i >= lookback:
            upper[i] = bars[max_dq[0]].high
            lower[i] = bars[min_dq[0]].low

        h_i = bars[i].high
        while max_dq and bars[max_dq[-1]].high <= h_i:
            max_dq.pop()
        max_dq.append(i)

        l_i = bars[i].low
        while min_dq and bars[min_dq[-1]].low >= l_i:
            min_dq.pop()
        min_dq.append(i)

    return upper, lower


def _adx(bars: list[Bar], period: int = 14) -> list[float | None]:
    """Wilder ADX(period) strictly without lookahead."""
    n = len(bars)
    result: list[float | None] = [None] * n
    if period <= 0 or n <= period * 2:
        return result

    tr_list = [0.0] * n
    plus_dm = [0.0] * n
    minus_dm = [0.0] * n
    for i in range(1, n):
        up = bars[i].high - bars[i - 1].high
        down = bars[i - 1].low - bars[i].low
        plus_dm[i] = up if (up > down and up > 0) else 0.0
        minus_dm[i] = down if (down > up and down > 0) else 0.0
        tr_list[i] = max(
            bars[i].high - bars[i].low,
            abs(bars[i].high - bars[i - 1].close),
            abs(bars[i].low - bars[i - 1].close),
        )

    sm_tr = sum(tr_list[1:period + 1])
    sm_plus = sum(plus_dm[1:period + 1])
    sm_minus = sum(minus_dm[1:period + 1])

    dx_vals: list[float | None] = [None] * n
    for i in range(period, n):
        if i > period:
            sm_tr = sm_tr - (sm_tr / period) + tr_list[i]
            sm_plus = sm_plus - (sm_plus / period) + plus_dm[i]
            sm_minus = sm_minus - (sm_minus / period) + minus_dm[i]
        if sm_tr > 1e-12:
            pdi = 100.0 * sm_plus / sm_tr
            mdi = 100.0 * sm_minus / sm_tr
            denom = pdi + mdi
            dx_vals[i] = (100.0 * abs(pdi - mdi) / denom) if denom > 1e-12 else 0.0
        else:
            dx_vals[i] = 0.0

    seed_slice = [v for v in dx_vals[period:period * 2] if v is not None]
    if len(seed_slice) < period:
        return result
    adx_val = sum(seed_slice) / period
    result[period * 2 - 1] = adx_val
    for i in range(period * 2, n):
        dx = dx_vals[i]
        if dx is not None:
            adx_val = (adx_val * (period - 1) + dx) / period
            result[i] = adx_val
    return result


def _supertrend(bars: list[Bar], period: int = 10, multiplier: float = 3.0) -> tuple[list[float | None], list[int | None]]:
    """Standard Wilder-ATR SuperTrend without lookahead. Returns (active_band, direction)."""
    n = len(bars)
    band: list[float | None] = [None] * n
    direction: list[int | None] = [None] * n
    atr = _atr(bars, period)
    if n <= period:
        return band, direction

    final_upper: list[float | None] = [None] * n
    final_lower: list[float | None] = [None] * n

    for i in range(period, n):
        a = atr[i]
        if a is None:
            continue
        hl2 = (bars[i].high + bars[i].low) / 2.0
        basic_upper = hl2 + multiplier * a
        basic_lower = hl2 - multiplier * a

        if i == period or final_upper[i - 1] is None or final_lower[i - 1] is None:
            fu = basic_upper
            fl = basic_lower
            d = 1 if bars[i].close >= hl2 else -1
        else:
            prev_fu = final_upper[i - 1]
            prev_fl = final_lower[i - 1]
            prev_close = bars[i - 1].close
            fu = basic_upper if (basic_upper < prev_fu or prev_close > prev_fu) else prev_fu
            fl = basic_lower if (basic_lower > prev_fl or prev_close < prev_fl) else prev_fl

            prev_d = direction[i - 1] or 1
            if prev_d == 1:
                d = -1 if bars[i].close < fl else 1
            else:
                d = 1 if bars[i].close > fu else -1

        final_upper[i] = fu
        final_lower[i] = fl
        direction[i] = d
        band[i] = fl if d == 1 else fu

    return band, direction


def _wavetrend(bars: list[Bar], n1: int = 10, n2: int = 21) -> tuple[list[float | None], list[float | None]]:
    """WaveTrend oscillator (CCI-style smoothed typical price) without repainting."""
    n = len(bars)
    if n < n1 + n2:
        return [None] * n, [None] * n

    hlc3 = [(b.high + b.low + b.close) / 3.0 for b in bars]
    esa = _ema(hlc3, n1)
    abs_diff: list[float] = [
        abs(hlc3[i] - esa[i]) if esa[i] is not None else 0.0
        for i in range(n)
    ]
    d = _ema(abs_diff, n1)

    ci: list[float] = [0.0] * n
    ci_valid_start = None
    for i in range(n):
        if esa[i] is not None and d[i] is not None:
            if ci_valid_start is None:
                ci_valid_start = i
            denom = 0.015 * d[i]
            ci[i] = (hlc3[i] - esa[i]) / denom if denom > 1e-12 else 0.0

    if ci_valid_start is None:
        return [None] * n, [None] * n

    wt1_slice = _ema(ci[ci_valid_start:], n2)
    wt1: list[float | None] = [None] * ci_valid_start + wt1_slice
    wt2 = _sma(wt1, 4)
    return wt1, wt2


def _max_drawdown_pct(curve: list[tuple[object, float]]) -> float:
    peak = -math.inf
    max_dd = 0.0
    for _, value in curve:
        peak = max(peak, value)
        if peak > 0:
            max_dd = max(max_dd, (peak - value) / peak * 100.0)
    return max_dd


def _curve_returns(curve: list[tuple[object, float]]) -> list[float]:
    """Периодические доходности по кривой капитала.

    Шаги, где предыдущее значение не положительно, пропускаются:
    относительное изменение от нуля или минуса смысла не имеет.
    """
    returns = []
    for i in range(1, len(curve)):
        prev = curve[i - 1][1]
        if prev > 0:
            returns.append(curve[i][1] / prev - 1.0)
    return returns


def _metrics(curve: list[tuple[object, float]], trades: list[dict],
             initial_equity: float, timeframe: str, trials: int = 1) -> dict:
    if not curve:
        return {}
    values = [v for _, v in curve]
    final = values[-1]
    net_return = (final / initial_equity - 1.0) * 100.0 if initial_equity > 0 else 0.0
    returns = _curve_returns(curve)

    periods_per_year = 365.0 * 24.0 * 60.0 / TIMEFRAME_MINUTES.get(timeframe, 60)
    mean_r = statistics.fmean(returns) if returns else 0.0
    std_r = statistics.pstdev(returns) if len(returns) > 1 else 0.0
    sharpe = (mean_r / std_r * math.sqrt(periods_per_year)) if std_r > 0 else 0.0

    downside = [r for r in returns if r < 0]
    down_std = statistics.pstdev(downside) if len(downside) > 1 else 0.0
    sortino = (mean_r / down_std * math.sqrt(periods_per_year)) if down_std > 0 else 0.0

    trade_returns = [t['return_pct'] for t in trades]
    wins = [r for r in trade_returns if r > 0]
    losses = [r for r in trade_returns if r < 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    profit_factor = (gross_win / gross_loss) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
    win_rate = (len(wins) / len(trade_returns) * 100.0) if trade_returns else 0.0
    expectancy = statistics.fmean(trade_returns) if trade_returns else 0.0

    deflated = _deflated_sharpe(returns, trials)
    deflated_mult = deflated_sharpe_multiplicity(returns)

    return {
        'initial_equity': round(initial_equity, 2),
        'final_equity': round(final, 2),
        'net_return_pct': round(net_return, 4),
        'max_drawdown_pct': round(_max_drawdown_pct(curve), 4),
        'sharpe': round(sharpe, 4),
        'sortino': round(sortino, 4),
        'profit_factor': round(profit_factor, 4),
        'win_rate_pct': round(win_rate, 2),
        'expectancy_pct': round(expectancy, 4),
        'trades': len(trades),
        'fees_paid': round(sum(t['fees'] for t in trades), 4),
        'funding_net': round(sum(t['funding'] for t in trades), 4),
        'turnover_usd': round(sum(t['notional'] * 2 for t in trades), 2),
        'exposure_pct': round(
            100.0 * sum(1 for t in trades for _ in range(t['hold_bars'])) / max(1, len(returns) + 1),
            2,
        ),
        'avg_hold_bars': round(statistics.fmean([t['hold_bars'] for t in trades]), 2) if trades else 0,
        'deflated_sharpe': float(quantize_dsr(deflated)),
        'deflated_sharpe_multiplicity': float(quantize_dsr(deflated_mult)),
        'deflated_sharpe_trials': TRIALS_MULTIPLICITY,
        'trials': trials,
    }


def _gross_split(trades: list[dict]) -> tuple[float, float]:
    """Сумма выигрышей и сумма проигрышей в процентах от сделки.

    Нужны, чтобы профит-фактор по пулу считался по сделкам, а не
    усреднением готовых PF по парам.
    """
    win = sum(t['return_pct'] for t in trades if t['return_pct'] > 0)
    loss = sum(t['return_pct'] for t in trades if t['return_pct'] < 0)
    return round(win, 4), round(loss, 4)


def _compact_folds(folds: list[dict]) -> list[dict]:
    """Фолды без кривых капитала и списков сделок.

    Массовый прогон на 800 связок писал бы ~450 МБ JSON, а `fold_results`
    не читает ни одна страница и ни один гейт.
    """
    keep = (
        'train_start', 'train_end', 'test_start', 'test_end', 'params',
        'trials', 'oos_net_return_pct', 'oos_max_drawdown_pct', 'oos_sharpe',
        'oos_trades', 'oos_deflated_sharpe', 'confidence',
        'oos_gross_win_pct', 'oos_gross_loss_pct',
    )
    return [{k: fold[k] for k in keep if k in fold} for fold in folds]


class BacktestEngine:
    """
    Walk-forward бэктестер для умеренной торговли (1h/4h, удержание часы-дни).

    Принципы:
    - сигнал считается только по закрытой свече, вход — по open следующей;
    - при одновременном касании stop и take-profit внутри бара выбирается stop;
    - комиссии taker + slippage на вход и выход;
    - funding начисляется на расчётных границах, а не «размазывается»;
    - параметры подбираются на train, метрики считаются только на OOS.
    """
    ENGINE_VERSION = 'wf-v1'
    OOS_ENGINE_VERSION = 'wf-oos-v2-p2'
    TAKER_FEE = 0.0005
    SLIPPAGE = 0.0002
    MAX_HOLD_BARS = 48
    COOLDOWN_BARS = 1
    # Manual research counts the entry bar and excludes truncated trades.
    MANUAL_PLAN = False

    @classmethod
    def load_data(cls, pair, timeframe='1h', start=None, end=None, *,
                  require_admitted_candles: bool = False):
        now_utc = timezone.now().astimezone(dt_timezone.utc)
        if require_admitted_candles:
            c_res = load_admitted_candles(
                pair, timeframe=timeframe, lookback=5000, evaluation_time=now_utc,
            )
            bars = [
                Bar(ts, float(o), float(h), float(l), float(c), float(v))
                for ts, o, h, l, c, v in (c_res.bars if c_res.trusted else ())
                if (start is None or ts >= start) and (end is None or ts <= end)
            ]
        else:
            qs = Candle.objects.filter(pair=pair, timeframe=timeframe).order_by('timestamp')
            # Бэктест не должен использовать текущую незакрытую свечу.
            qs = qs.filter(timestamp__lte=closed_candle_cutoff(timeframe))
            if start:
                qs = qs.filter(timestamp__gte=start)
            if end:
                qs = qs.filter(timestamp__lte=end)
            bars = [
                Bar(c.timestamp, float(c.open), float(c.high), float(c.low), float(c.close), float(c.volume))
                for c in qs
            ]

        funding = []
        try:
            f_res = load_admitted_funding(
                pair, lookback=5000, evaluation_time=now_utc, max_age_hours=24.0 * 3650.0,
            )
        except Exception:
            f_res = None
        if f_res is not None and f_res.trusted and f_res.points:
            f_start = (start - timedelta(days=1)) if start else None
            funding = [
                FundingPoint(pt.event_timestamp, float(pt.rate), int(pt.interval_hours or 8))
                for pt in f_res.points
                if (f_start is None or pt.event_timestamp >= f_start)
                and (end is None or pt.event_timestamp <= end)
            ]
        return bars, funding

    @classmethod
    def load_oi(cls, pair, start=None, end=None) -> list[OIPoint]:
        """Загружает историю Open Interest строго через admitted OI API (без fallback на DerivativesMetric)."""
        now_utc = timezone.now().astimezone(dt_timezone.utc)
        try:
            o_res = load_admitted_oi(
                pair, evaluation_time=now_utc, lookback=5000, max_age_hours=24.0 * 3650.0,
            )
        except Exception:
            return []
        if not o_res.trusted or not o_res.points:
            return []
        oi_start = (start - timedelta(days=2)) if start else None
        return [
            OIPoint(pt.event_timestamp, float(pt.open_interest_usd or pt.open_interest))
            for pt in o_res.points
            if (pt.open_interest_usd or pt.open_interest or 0) > 0
            and (oi_start is None or pt.event_timestamp >= oi_start)
            and (end is None or pt.event_timestamp <= end)
        ]

    @classmethod
    def _oi_change_24h_pct(
        cls,
        oi: list[OIPoint],
        oi_ts: list,
        bar_ts,
        timeframe: str = '1h',
    ) -> float | None:
        """Изменение OI (%) за последние 24ч строго до закрытия бара (без lookahead)."""
        if not oi:
            return None
        close_ts = bar_ts + timedelta(minutes=TIMEFRAME_MINUTES.get(timeframe, 60))
        cur_idx = bisect.bisect_right(oi_ts, close_ts) - 1
        if cur_idx < 0:
            return None
        cur_pt = oi[cur_idx]
        # Не используем устаревший OI (старше 6 часов от закрытия свечи)
        if (close_ts - cur_pt.ts).total_seconds() > 6 * 3600:
            return None
        prev_target = cur_pt.ts - timedelta(hours=24)
        prev_idx = bisect.bisect_right(oi_ts, prev_target) - 1
        if prev_idx < 0:
            return None
        prev_pt = oi[prev_idx]
        # Допускаем зазор до 6ч от ровно -24ч (если были пропуски)
        if abs((prev_target - prev_pt.ts).total_seconds()) > 6 * 3600 or prev_pt.value_usd <= 0:
            return None
        return (cur_pt.value_usd - prev_pt.value_usd) / prev_pt.value_usd * 100.0

    @classmethod
    def _funding_index(cls, funding: list[FundingPoint], ts) -> int:
        return bisect.bisect_right([f.ts for f in funding], ts) - 1

    @classmethod
    def _signal_funding(
        cls,
        bars,
        funding,
        i,
        params,
        timeframe='1h',
        oi: list[OIPoint] | None = None,
        oi_ts: list | None = None,
        funding_ts: list | None = None,
    ):
        close_ts = bars[i].ts + timedelta(minutes=TIMEFRAME_MINUTES.get(timeframe, 60))
        f_ts = funding_ts if funding_ts is not None else [f.ts for f in funding]
        idx = bisect.bisect_right(f_ts, close_ts) - 1
        if idx < 0:
            return None
        rate = funding[idx].rate
        side = None
        if rate >= params['high_threshold']:
            side = -1
        elif rate <= params['low_threshold']:
            side = 1
        if side is None:
            return None

        min_oi_delta = float(params.get('min_oi_change_24h_pct', 0.0) or 0.0)
        if min_oi_delta > 0 and oi:
            delta = cls._oi_change_24h_pct(oi, oi_ts if oi_ts is not None else [p.ts for p in oi], bars[i].ts, timeframe=timeframe)
            if delta is None or delta < min_oi_delta:
                return None
        return {'side': side, 'stop_pct': params['sl_pct'], 'tp_pct': params['tp_pct']}

    @classmethod
    def _signal_breakout(cls, bars, funding, i, params, indicators, timeframe='1h', funding_ts: list | None = None):
        lookback = int(params.get('lookback', 20))
        if i < lookback:
            return None
        close = bars[i].close
        ema_trend = indicators['ema_trend'][i]
        atr = indicators['atr'][i]
        if None in (ema_trend, atr) or close <= 0:
            return None
        atr_pct = atr / close
        if atr_pct < params.get('min_atr_pct', 0.004) or atr_pct > params.get('max_atr_pct', 0.08):
            return None

        # Канал считается по предыдущим барам, без текущего (иначе close >= high
        # почти никогда не выполняется).
        dc_upper = indicators.get('dc_upper')
        dc_lower = indicators.get('dc_lower')
        if dc_upper is not None and dc_lower is not None:
            upper = dc_upper[i]
            lower = dc_lower[i]
            if upper is None or lower is None:
                return None
        else:
            upper = max(b.high for b in bars[i - lookback:i])
            lower = min(b.low for b in bars[i - lookback:i])
        rate = 0.0
        if funding:
            close_ts = bars[i].ts + timedelta(minutes=TIMEFRAME_MINUTES.get(timeframe, 60))
            f_ts = funding_ts if funding_ts is not None else [f.ts for f in funding]
            idx = bisect.bisect_right(f_ts, close_ts) - 1
            if idx >= 0:
                rate = funding[idx].rate

        stop_pct = min(0.08, max(0.005, atr_pct * params['atr_stop_mult']))
        tp_pct = min(0.25, max(0.01, atr_pct * params['atr_tp_mult']))
        if close >= upper and close > ema_trend and rate <= params.get('max_funding_long', 0.0008):
            return {'side': 1, 'stop_pct': stop_pct, 'tp_pct': tp_pct}
        if close <= lower and close < ema_trend and rate >= params.get('min_funding_short', -0.0008):
            return {'side': -1, 'stop_pct': stop_pct, 'tp_pct': tp_pct}
        return None

    @classmethod
    def _signal_trend(cls, bars, funding, i, params, indicators, timeframe='1h', funding_ts: list | None = None):
        close = bars[i].close
        ema_fast = indicators['ema_fast'][i]
        ema_slow = indicators['ema_slow'][i]
        ema_trend = indicators['ema_trend'][i]
        rsi = indicators['rsi'][i]
        atr = indicators['atr'][i]
        if None in (ema_fast, ema_slow, ema_trend, rsi, atr) or close <= 0:
            return None
        atr_pct = atr / close
        if atr_pct < params.get('min_atr_pct', 0.004) or atr_pct > params.get('max_atr_pct', 0.08):
            return None

        rate = 0.0
        if funding:
            close_ts = bars[i].ts + timedelta(minutes=TIMEFRAME_MINUTES.get(timeframe, 60))
            f_ts = funding_ts if funding_ts is not None else [f.ts for f in funding]
            idx = bisect.bisect_right(f_ts, close_ts) - 1
            if idx >= 0:
                rate = funding[idx].rate

        uptrend = ema_fast > ema_slow and close > ema_trend
        downtrend = ema_fast < ema_slow and close < ema_trend
        if uptrend and rsi <= params['rsi_buy_max'] and rate <= params.get('max_funding_long', 0.0008):
            return {
                'side': 1,
                'stop_pct': min(0.08, max(0.005, atr_pct * params['atr_stop_mult'])),
                'tp_pct': min(0.2, max(0.01, atr_pct * params['atr_tp_mult'])),
            }
        if downtrend and rsi >= params['rsi_sell_min'] and rate >= params.get('min_funding_short', -0.0008):
            return {
                'side': -1,
                'stop_pct': min(0.08, max(0.005, atr_pct * params['atr_stop_mult'])),
                'tp_pct': min(0.2, max(0.01, atr_pct * params['atr_tp_mult'])),
            }
        return None

    EMA200_STRATEGIES = (
        'moderate_trend',
        'trend_breakout',
        'wave_reversal',
        'ema_supertrend',
        'triple_supertrend',
    )

    @classmethod
    def _warmup_bars(cls, strategy: str, params: dict | None = None) -> int:
        """Число бар прогрева: 220 при включённом EMA>=200, иначе 50."""
        if strategy == 'studio_rules':
            ema = ((params or {}).get('rules') or {}).get('ema_trend') or {}
            try:
                period = int(ema.get('period', 0) or 0)
            except (TypeError, ValueError):
                period = 0
            if ema.get('enabled') and period >= 200:
                return 220
            return 50
        return 220 if strategy in cls.EMA200_STRATEGIES else 50

    @classmethod
    def _funding_rate_at(cls, funding: list[FundingPoint], funding_ts: list, bar_ts, timeframe: str) -> float:
        if not funding:
            return 0.0
        close_ts = bar_ts + timedelta(minutes=TIMEFRAME_MINUTES.get(timeframe, 60))
        idx = bisect.bisect_right(funding_ts, close_ts) - 1
        return funding[idx].rate if idx >= 0 else 0.0

    @classmethod
    def _signal_wave_reversal(cls, bars, funding, funding_ts, i, params, indicators, timeframe='4h'):
        """Crypto FrontMan Wave Reversal Signals: WaveTrend turn on bar close + EMA200 & volume alignment."""
        if i < 2:
            return None
        wt1 = indicators['wt1']
        wt2 = indicators['wt2']
        ema_trend = indicators['ema_trend'][i]
        atr = indicators['atr'][i]
        vol_sma = indicators['vol_sma'][i]
        close = bars[i].close
        if None in (wt1[i], wt1[i - 1], wt1[i - 2], wt2[i], ema_trend, atr) or close <= 0:
            return None

        atr_pct = atr / close
        if atr_pct < params.get('min_atr_pct', 0.004) or atr_pct > params.get('max_atr_pct', 0.08):
            return None

        vol_mult = float(params.get('vol_mult', 0.0))
        if vol_mult > 0 and vol_sma and bars[i].volume < vol_sma * vol_mult:
            return None

        level = float(params.get('level', 50.0))
        panic = float(params.get('panic_level', 85.0))
        trend_filter = bool(params.get('trend_filter', True))
        rate = cls._funding_rate_at(funding, funding_ts, bars[i].ts, timeframe)

        stop_pct = min(0.08, max(0.006, atr_pct * float(params.get('atr_stop_mult', 1.5))))
        tp_pct = min(0.25, max(0.012, atr_pct * float(params.get('atr_tp_mult', 3.0))))

        # Zero-repaint reversal turn strictly on closed bar i after oversold/overbought excursion on i-1.
        bull_extreme = wt1[i - 1] <= -level and (panic <= 0 or wt1[i - 1] > -panic)
        bull_turn = wt1[i] > wt1[i - 1] and (wt1[i - 1] <= wt1[i - 2] or wt1[i] > wt2[i])
        if bull_extreme and bull_turn:
            if (not trend_filter or close > ema_trend) and rate <= params.get('max_funding_long', 0.0008):
                return {'side': 1, 'stop_pct': stop_pct, 'tp_pct': tp_pct}

        bear_extreme = wt1[i - 1] >= level and (panic <= 0 or wt1[i - 1] < panic)
        bear_turn = wt1[i] < wt1[i - 1] and (wt1[i - 1] >= wt1[i - 2] or wt1[i] < wt2[i])
        if bear_extreme and bear_turn:
            if (not trend_filter or close < ema_trend) and rate >= params.get('min_funding_short', -0.0008):
                return {'side': -1, 'stop_pct': stop_pct, 'tp_pct': tp_pct}

        return None

    @classmethod
    def _signal_ema_supertrend(cls, bars, funding, funding_ts, i, params, indicators, timeframe='4h'):
        """Crypto FrontMan EMA 20/200 + SuperTrend pullback with SuperTrend SL & flip exit."""
        close = bars[i].close
        ema_fast = indicators['ema_fast'][i]
        ema_trend = indicators['ema_trend'][i]
        st_band = indicators['st_band'][i]
        st_dir = indicators['st_dir'][i]
        if None in (ema_fast, ema_trend, st_band, st_dir) or close <= 0:
            return None

        rate = cls._funding_rate_at(funding, funding_ts, bars[i].ts, timeframe)
        rr = float(params.get('rr', 2.0))

        # LONG: EMA20 > EMA200, green SuperTrend, pullback touches EMA20 and closes above EMA20.
        if ema_fast > ema_trend and st_dir == 1 and close > st_band:
            if bars[i].low <= ema_fast and close > ema_fast and rate <= params.get('max_funding_long', 0.0008):
                stop_pct = (close - st_band) / close
                if 0.005 <= stop_pct <= 0.08:
                    return {'side': 1, 'stop_pct': stop_pct, 'tp_pct': min(0.25, stop_pct * rr)}

        # SHORT: EMA20 < EMA200, red SuperTrend, pullback touches EMA20 and closes below EMA20.
        if ema_fast < ema_trend and st_dir == -1 and close < st_band:
            if bars[i].high >= ema_fast and close < ema_fast and rate >= params.get('min_funding_short', -0.0008):
                stop_pct = (st_band - close) / close
                if 0.005 <= stop_pct <= 0.08:
                    return {'side': -1, 'stop_pct': stop_pct, 'tp_pct': min(0.25, stop_pct * rr)}

        return None

    @classmethod
    def _signal_triple_supertrend(cls, bars, funding, funding_ts, i, params, indicators, timeframe='1h'):
        """Crypto FrontMan Triple SuperTrend with stepped 0.75R trailing stop."""
        if i < 1:
            return None
        close = bars[i].close
        ema_trend = indicators['ema_trend'][i]
        dirs_now = [indicators[f'st{k}_dir'][i] for k in (1, 2, 3)]
        dirs_prev = [indicators[f'st{k}_dir'][i - 1] for k in (1, 2, 3)]
        bands_now = [indicators[f'st{k}_band'][i] for k in (1, 2, 3)]
        if close <= 0 or any(v is None for v in dirs_now + dirs_prev + bands_now) or ema_trend is None:
            return None

        min_confirm = int(params.get('min_confirm', 2))
        trend_filter = bool(params.get('trend_filter', True))
        rate = cls._funding_rate_at(funding, funding_ts, bars[i].ts, timeframe)

        bull_now = sum(1 for d in dirs_now if d == 1)
        bull_prev = sum(1 for d in dirs_prev if d == 1)
        if bull_now >= min_confirm and bull_prev < min_confirm:
            if (not trend_filter or close > ema_trend) and rate <= params.get('max_funding_long', 0.0008):
                support_bands = [b for b, d in zip(bands_now, dirs_now) if d == 1 and b < close]
                if support_bands:
                    stop_pct = (close - min(support_bands)) / close
                    stop_pct = min(0.08, max(0.008, stop_pct))
                    return {
                        'side': 1,
                        'stop_pct': stop_pct,
                        'tp_pct': min(0.40, stop_pct * 10.0),
                        'step_r': float(params.get('step_r', 0.75)),
                    }

        bear_now = sum(1 for d in dirs_now if d == -1)
        bear_prev = sum(1 for d in dirs_prev if d == -1)
        if bear_now >= min_confirm and bear_prev < min_confirm:
            if (not trend_filter or close < ema_trend) and rate >= params.get('min_funding_short', -0.0008):
                resist_bands = [b for b, d in zip(bands_now, dirs_now) if d == -1 and b > close]
                if resist_bands:
                    stop_pct = (max(resist_bands) - close) / close
                    stop_pct = min(0.08, max(0.008, stop_pct))
                    return {
                        'side': -1,
                        'stop_pct': stop_pct,
                        'tp_pct': min(0.40, stop_pct * 10.0),
                        'step_r': float(params.get('step_r', 0.75)),
                    }

        return None

    @classmethod
    def _signal_mean_reversion(cls, bars, funding, funding_ts, i, params, indicators, timeframe='4h'):
        """Mean Reversion во флэте: ADX < max_adx + экстремум Z-Score / Bollinger + RSI."""
        close = bars[i].close
        adx = indicators['adx'][i]
        zscore = indicators['bb_z'][i]
        bb_mid = indicators['bb_mid'][i]
        rsi = indicators['rsi'][i]
        atr = indicators['atr'][i]
        if None in (adx, zscore, bb_mid, rsi, atr) or close <= 0:
            return None

        # Строгий фильтр бокового режима: не торгуем против сильного тренда
        if adx > float(params.get('max_adx', 24.0)):
            return None

        atr_pct = atr / close
        if atr_pct < params.get('min_atr_pct', 0.004) or atr_pct > params.get('max_atr_pct', 0.10):
            return None

        z_entry = float(params.get('z_entry', 2.0))
        rsi_low = float(params.get('rsi_low', 35.0))
        rsi_high = float(params.get('rsi_high', 65.0))
        rate = cls._funding_rate_at(funding, funding_ts, bars[i].ts, timeframe)

        stop_pct = min(0.08, max(0.008, atr_pct * float(params.get('atr_stop_mult', 1.8))))
        # Цель — возврат к средней (bb_mid), ограниченный разумным диапазоном
        dist_to_mid = abs(bb_mid - close) / close
        tp_pct = min(0.15, max(0.01, max(dist_to_mid, atr_pct * float(params.get('atr_tp_mult', 2.0)))))

        if zscore <= -z_entry and rsi <= rsi_low and rate <= params.get('max_funding_long', 0.0008):
            return {'side': 1, 'stop_pct': stop_pct, 'tp_pct': tp_pct}
        if zscore >= z_entry and rsi >= rsi_high and rate >= params.get('min_funding_short', -0.0008):
            return {'side': -1, 'stop_pct': stop_pct, 'tp_pct': tp_pct}
        return None

    @classmethod
    def _signal_volatility_squeeze(
        cls, bars, funding, funding_ts, i, params, indicators, timeframe='4h',
        oi: list[OIPoint] | None = None, oi_ts: list | None = None,
    ):
        """Пробой сжатия волатильности: Bollinger внутри Keltner >= min_squeeze баров + импульсный выход."""
        min_sq = int(params.get('min_squeeze_bars', 4))
        if i < min_sq + 1:
            return None
        close = bars[i].close
        bb_up = indicators['bb_upper']
        bb_lo = indicators['bb_lower']
        kc_up = indicators['kc_upper']
        kc_lo = indicators['kc_lower']
        atr = indicators['atr'][i]
        vol_sma = indicators['vol_sma'][i]
        if None in (bb_up[i], bb_lo[i], kc_up[i], kc_lo[i], atr) or close <= 0:
            return None

        # Проверяем, что предыдущие min_sq свечей (i-min_sq .. i-1) были в сжатии (BB внутри KC)
        for k in range(i - min_sq, i):
            if None in (bb_up[k], bb_lo[k], kc_up[k], kc_lo[k]):
                return None
            if not (bb_up[k] <= kc_up[k] and bb_lo[k] >= kc_lo[k]):
                return None

        vol_mult = float(params.get('vol_mult', 1.2))
        if vol_mult > 0 and vol_sma and bars[i].volume < vol_sma * vol_mult:
            return None

        atr_pct = atr / close
        if atr_pct < params.get('min_atr_pct', 0.004) or atr_pct > params.get('max_atr_pct', 0.10):
            return None

        rate = cls._funding_rate_at(funding, funding_ts, bars[i].ts, timeframe)
        stop_pct = min(0.08, max(0.008, atr_pct * float(params.get('atr_stop_mult', 1.8))))
        tp_pct = min(0.30, max(0.02, atr_pct * float(params.get('atr_tp_mult', 4.5))))
        step_r = float(params.get('step_r', 1.0))

        side = None
        if close > bb_up[i] and rate <= params.get('max_funding_long', 0.0008):
            side = 1
        elif close < bb_lo[i] and rate >= params.get('min_funding_short', -0.0008):
            side = -1
        if side is None:
            return None

        min_oi = float(params.get('min_oi_change_24h_pct', 0.0) or 0.0)
        if min_oi > 0 and oi:
            delta = cls._oi_change_24h_pct(oi, oi_ts if oi_ts is not None else [p.ts for p in oi], bars[i].ts, timeframe=timeframe)
            if delta is None or delta < min_oi:
                return None

        return {'side': side, 'stop_pct': stop_pct, 'tp_pct': tp_pct, 'step_r': step_r}

    @classmethod
    def simulate(
        cls,
        bars: list[Bar],
        funding: list[FundingPoint],
        params: dict,
        strategy: str = 'funding_squeeze',
        timeframe: str = '1h',
        initial_equity: float = 10000.0,
        risk_pct: float = 1.0,
        max_leverage: float = 3.0,
        max_position_pct: float = 100.0,
        max_hold_bars: int | None = None,
        trade_start_index: int = 0,
        oi: list[OIPoint] | None = None,
        precomputed_indicators: dict | None = None,
    ) -> dict:
        if not isinstance(strategy, str) or strategy not in (
            'funding_squeeze', 'moderate_trend', 'trend_breakout', 'wave_reversal',
            'ema_supertrend', 'triple_supertrend', 'mean_reversion', 'volatility_squeeze',
            'studio_rules',
        ):
            raise ValueError(f"Неизвестная стратегия бэктеста: {strategy!r}")

        if len(bars) < 3:
            return {'curve': [], 'trades': [], 'metrics': {}, 'params': params}

        indicators = precomputed_indicators if precomputed_indicators is not None else cls._build_indicators(bars, strategy, params)

        funding_ts = [f.ts for f in funding]
        oi_points = oi or []
        oi_ts = [p.ts for p in oi_points]
        tf_minutes = TIMEFRAME_MINUTES.get(timeframe, 60)
        max_hold = max_hold_bars or int(params.get('max_hold_bars', cls.MAX_HOLD_BARS))
        cash = float(initial_equity)
        curve: list[tuple[object, float]] = []
        trades: list[dict] = []
        position = None
        cooldown_until = -1

        def mark_equity(price):
            if position is None:
                return cash
            unrealized = (price - position['entry']) * position['qty'] * position['side']
            return cash + unrealized

        for i, bar in enumerate(bars):
            # Вход по сигналу предыдущей закрытой свечи — по open текущей.
            # trade_start_index > 0 означает: бары до него нужны только для
            # прогрева индикаторов, торговать на них нельзя (OOS-чистота).
            full_window = not cls.MANUAL_PLAN or i + max_hold <= len(bars)
            if full_window and position is None and i > 0 and i >= cooldown_until and i >= max(1, trade_start_index):
                if strategy == 'moderate_trend':
                    signal = cls._signal_trend(
                        bars, funding, i - 1, params, indicators, timeframe=timeframe, funding_ts=funding_ts,
                    )
                elif strategy == 'trend_breakout':
                    signal = cls._signal_breakout(
                        bars, funding, i - 1, params, indicators, timeframe=timeframe, funding_ts=funding_ts,
                    )
                elif strategy == 'wave_reversal':
                    signal = cls._signal_wave_reversal(
                        bars, funding, funding_ts, i - 1, params, indicators, timeframe=timeframe
                    )
                elif strategy == 'ema_supertrend':
                    signal = cls._signal_ema_supertrend(
                        bars, funding, funding_ts, i - 1, params, indicators, timeframe=timeframe
                    )
                elif strategy == 'triple_supertrend':
                    signal = cls._signal_triple_supertrend(
                        bars, funding, funding_ts, i - 1, params, indicators, timeframe=timeframe
                    )
                elif strategy == 'mean_reversion':
                    signal = cls._signal_mean_reversion(
                        bars, funding, funding_ts, i - 1, params, indicators, timeframe=timeframe
                    )
                elif strategy == 'volatility_squeeze':
                    signal = cls._signal_volatility_squeeze(
                        bars, funding, funding_ts, i - 1, params, indicators, timeframe=timeframe,
                        oi=oi_points, oi_ts=oi_ts,
                    )
                elif strategy == 'studio_rules':
                    # Правила Studio считаются по закрытой свече i-1; вход —
                    # по open текущей. Стоп/TP от _compute_stop_tp переводятся
                    # в проценты, чтобы использовать общую машину сделок.
                    from apps.strategies.studio import _compute_stop_tp, _score_bar

                    action, _, _, _ = _score_bar(i - 1, bars, indicators, params)
                    signal = None
                    if action in ('LONG', 'SHORT'):
                        side = 1 if action == 'LONG' else -1
                        ref = bar.open
                        stop, tp = _compute_stop_tp(
                            action, ref, indicators['atr'][i - 1], params,
                        )
                        signal = {
                            'side': side,
                            'stop_pct': abs(ref - stop) / ref if ref > 0 else 0.0,
                            # None = нет TP в рецепте; 0.0 дал бы фантомный TP по цене входа.
                            'tp_pct': abs(tp - ref) / ref if tp and ref > 0 else None,
                            'step_r': float(params.get('trailing_step_r') or 0.0),
                        }
                else:
                    signal = cls._signal_funding(
                        bars, funding, i - 1, params, timeframe=timeframe,
                        oi=oi_points, oi_ts=oi_ts, funding_ts=funding_ts,
                    )
                if signal:
                    raw_entry = bar.open
                    entry = raw_entry * (1.0 + cls.SLIPPAGE * signal['side'])
                    stop_pct = signal['stop_pct']
                    tp_pct = signal['tp_pct']
                    risk_usd = max(0.0, cash) * risk_pct / 100.0
                    notional = risk_usd / stop_pct if stop_pct > 0 else 0.0
                    notional = min(notional, max(0.0, cash) * max_leverage,
                                   max(0.0, cash) * max_position_pct / 100.0)
                    qty = notional / entry if entry > 0 else 0.0
                    if qty > 0 and notional >= 5.0:
                        entry_fee = notional * cls.TAKER_FEE
                        cash -= entry_fee
                        position = {
                            'side': signal['side'], 'entry': entry, 'qty': qty,
                            'notional': notional, 'entry_fee': entry_fee,
                            'stop': entry * (1 - stop_pct) if signal['side'] == 1 else entry * (1 + stop_pct),
                            'tp': (entry * (1 + tp_pct) if signal['side'] == 1 else entry * (1 - tp_pct)) if tp_pct else None,
                            'risk_dist': entry * stop_pct,
                            # Фактический риск позиции: notional мог быть урезан
                            # плечом или лимитом доли капитала, и намеренный
                            # риск (cash * risk_pct / 100) завысил бы R-мультипликатор.
                            'risk_usd': notional * stop_pct,
                            'stop_pct': stop_pct,
                            'step_r': params.get('step_r', signal.get('step_r')) if cls.MANUAL_PLAN else signal.get('step_r'),
                            'entry_index': i, 'entry_time': bar.ts,
                            'funding': 0.0, 'last_funding_ts': bar.ts,
                            'max_hold': max_hold,
                        }

            if position is not None:
                side = position['side']
                exit_price = None
                reason = None

                if side == 1:
                    if bar.low <= position['stop']:
                        exit_price = min(bar.open, position['stop']) * (1.0 - cls.SLIPPAGE)
                        reason = 'stop'
                    elif position['tp'] is not None and bar.high >= position['tp']:
                        exit_price = position['tp'] * (1.0 - cls.SLIPPAGE)
                        reason = 'take'
                else:
                    if bar.high >= position['stop']:
                        exit_price = max(bar.open, position['stop']) * (1.0 + cls.SLIPPAGE)
                        reason = 'stop'
                    elif position['tp'] is not None and bar.low <= position['tp']:
                        exit_price = position['tp'] * (1.0 + cls.SLIPPAGE)
                        reason = 'take'

                # Ранний выход при смене цвета SuperTrend по закрытию свечи (правило EMA+SuperTrend).
                if exit_price is None and strategy == 'ema_supertrend':
                    st_dir = indicators['st_dir'][i]
                    if st_dir is not None and st_dir == -side:
                        exit_price = bar.close * (1.0 - cls.SLIPPAGE * side)
                        reason = 'st_flip'

                # Ранний выход при возврате цены к средней линии Bollinger (правило Mean Reversion).
                if exit_price is None and strategy == 'mean_reversion' and not cls.MANUAL_PLAN:
                    bb_mid = indicators['bb_mid'][i]
                    if bb_mid is not None:
                        if (side == 1 and bar.close >= bb_mid) or (side == -1 and bar.close <= bb_mid):
                            exit_price = bar.close * (1.0 - cls.SLIPPAGE * side)
                            reason = 'mean_revert'

                if exit_price is None and (i - position['entry_index'] + int(cls.MANUAL_PLAN)) >= position['max_hold']:
                    exit_price = bar.close * (1.0 - cls.SLIPPAGE * side)
                    reason = 'max_hold'

                if exit_price is not None:
                    gross = (exit_price - position['entry']) * position['qty'] * side
                    exit_fee = position['qty'] * exit_price * cls.TAKER_FEE
                    cash += gross - exit_fee
                    pnl = gross - position['entry_fee'] - exit_fee + position['funding']
                    trades.append({
                        'side': 'LONG' if side == 1 else 'SHORT',
                        'entry_time': position['entry_time'],
                        'exit_time': bar.ts,
                        'entry': position['entry'],
                        'exit': exit_price,
                        'qty': position['qty'],
                        'notional': position['notional'],
                        'pnl': pnl,
                        'return_pct': (pnl / position['notional'] * 100.0) if position['notional'] else 0.0,
                        'fees': position['entry_fee'] + exit_fee,
                        'funding': position['funding'],
                        'hold_bars': i - position['entry_index'],
                        'reason': reason,
                        'risk_usd': position['risk_usd'],
                        'stop_pct': position['stop_pct'],
                    })
                    position = None
                    cooldown_until = i + cls.COOLDOWN_BARS
                else:
                    # Ступенчатый трейлинг-стоп (step_r=0.75R): обновляется на закрытии бара для следующего бара.
                    step_r = position.get('step_r')
                    risk_dist = position.get('risk_dist') or 0.0
                    if step_r and risk_dist > 0:
                        if side == 1:
                            r_reached = (bar.high - position['entry']) / risk_dist
                            if r_reached >= step_r:
                                steps = int(r_reached // step_r)
                                new_stop = position['entry'] + (steps - 1) * step_r * risk_dist
                                if new_stop > position['stop']:
                                    position['stop'] = new_stop
                        else:
                            r_reached = (position['entry'] - bar.low) / risk_dist
                            if r_reached >= step_r:
                                steps = int(r_reached // step_r)
                                new_stop = position['entry'] - (steps - 1) * step_r * risk_dist
                                if new_stop < position['stop']:
                                    position['stop'] = new_stop

                    # Funding начисляется только если позиция пережила бар.
                    if funding:
                        bar_end = bar.ts + timedelta(minutes=tf_minutes)
                        fp_idx = bisect.bisect_right(funding_ts, position['last_funding_ts'])
                        while fp_idx < len(funding) and funding[fp_idx].ts <= bar_end:
                            fp = funding[fp_idx]
                            notional = position['qty'] * bar.close
                            payment = -position['side'] * fp.rate * notional
                            cash += payment
                            position['funding'] += payment
                            position['last_funding_ts'] = fp.ts
                            fp_idx += 1

            if i >= trade_start_index:
                curve.append((bar.ts, mark_equity(bar.close)))

        if position is not None:
            bar = bars[-1]
            exit_price = bar.close * (1.0 - cls.SLIPPAGE * position['side'])
            gross = (exit_price - position['entry']) * position['qty'] * position['side']
            exit_fee = position['qty'] * exit_price * cls.TAKER_FEE
            cash += gross - exit_fee
            pnl = gross - position['entry_fee'] - exit_fee + position['funding']
            trades.append({
                'side': 'LONG' if position['side'] == 1 else 'SHORT',
                'entry_time': position['entry_time'], 'exit_time': bar.ts,
                'entry': position['entry'], 'exit': exit_price, 'qty': position['qty'],
                'notional': position['notional'], 'pnl': pnl,
                'return_pct': (pnl / position['notional'] * 100.0) if position['notional'] else 0.0,
                'fees': position['entry_fee'] + exit_fee, 'funding': position['funding'],
                'hold_bars': len(bars) - 1 - position['entry_index'], 'reason': 'end',
                'risk_usd': position['risk_usd'],
                'stop_pct': position['stop_pct'],
            })
            if curve:
                curve[-1] = (curve[-1][0], cash)

        metrics = _metrics(curve, trades, initial_equity, timeframe, trials=int(params.get('_trials', 1)))
        return {'curve': curve, 'trades': trades, 'metrics': metrics, 'params': params}

    @classmethod
    def _default_grid(cls, strategy: str, has_oi: bool = False) -> list[dict]:
        if strategy not in (
            'funding_squeeze', 'moderate_trend', 'trend_breakout', 'wave_reversal',
            'ema_supertrend', 'triple_supertrend', 'mean_reversion', 'volatility_squeeze',
            'studio_rules',
        ):
            raise ValueError(f"Неизвестная стратегия для сетки параметров: {strategy!r}")
        if strategy == 'wave_reversal':
            return [
                {'wt_n1': 10, 'wt_n2': 21, 'ema_trend': 200,
                 'level': level, 'panic_level': 85.0, 'trend_filter': tf,
                 'vol_mult': 0.8, 'atr_stop_mult': stop, 'atr_tp_mult': tp,
                 'min_atr_pct': 0.004, 'max_atr_pct': 0.08,
                 'max_funding_long': 0.0008, 'min_funding_short': -0.0008,
                 'max_hold_bars': 48}
                for level in (45.0, 55.0)
                for tf in (True, False)
                for stop in (1.5, 2.0)
                for tp in (2.5, 3.5, 4.5)
            ]
        if strategy == 'ema_supertrend':
            return [
                {'ema_fast': 20, 'ema_trend': 200,
                 'st_period': st_p, 'st_mult': st_m, 'rr': rr,
                 'max_funding_long': 0.0008, 'min_funding_short': -0.0008,
                 'max_hold_bars': 60}
                for st_p in (10, 14)
                for st_m in (2.5, 3.0, 3.5)
                for rr in (2.0, 2.5, 3.0)
            ]
        if strategy == 'triple_supertrend':
            return [
                {'ema_trend': 200, 'min_confirm': mc, 'trend_filter': tf,
                 'step_r': step_r,
                 'max_funding_long': 0.0008, 'min_funding_short': -0.0008,
                 'max_hold_bars': 96}
                for mc in (2, 3)
                for tf in (True, False)
                for step_r in (0.75, 1.0, 1.25)
            ]
        if strategy == 'trend_breakout':
            return [
                {'lookback': lookback, 'ema_trend': ema_trend,
                 'atr_stop_mult': stop, 'atr_tp_mult': tp,
                 'min_atr_pct': 0.004, 'max_atr_pct': 0.08,
                 'max_funding_long': 0.0008, 'min_funding_short': -0.0008,
                 'max_hold_bars': 60}
                for lookback in (20, 55)
                for ema_trend in (100, 200)
                for stop in (2.0, 3.0)
                for tp in (4.0, 6.0)
            ]
        if strategy == 'mean_reversion':
            return [
                {'bb_period': 20, 'bb_std': 2.0, 'max_adx': max_adx,
                 'z_entry': z_entry, 'rsi_low': 35.0, 'rsi_high': 65.0,
                 'atr_stop_mult': stop, 'atr_tp_mult': 2.0,
                 'max_funding_long': 0.0008, 'min_funding_short': -0.0008,
                 'max_hold_bars': 30}
                for max_adx in (20.0, 25.0)
                for z_entry in (1.8, 2.2)
                for stop in (1.5, 2.2)
            ]
        if strategy == 'volatility_squeeze':
            return [
                {'bb_period': 20, 'bb_std': 2.0, 'kc_mult': kc_m,
                 'min_squeeze_bars': sq_bars, 'vol_mult': vol_m,
                 'atr_stop_mult': stop, 'atr_tp_mult': 4.5, 'step_r': 1.0,
                 'max_funding_long': 0.0008, 'min_funding_short': -0.0008,
                 'max_hold_bars': 72}
                for kc_m in (1.5, 1.8)
                for sq_bars in (3, 6)
                for vol_m in (1.0, 1.4)
                for stop in (1.5, 2.2)
            ]
        if strategy == 'moderate_trend':
            return [
                {'ema_fast': 20, 'ema_slow': 50, 'ema_trend': 200,
                 'rsi_buy_max': rsi_buy, 'rsi_sell_min': rsi_sell,
                 'atr_stop_mult': stop, 'atr_tp_mult': tp,
                 'min_atr_pct': 0.004, 'max_atr_pct': 0.08,
                 'max_funding_long': 0.0008, 'min_funding_short': -0.0008,
                 'max_hold_bars': 48}
                for rsi_buy in (40.0, 45.0, 50.0)
                for rsi_sell in (50.0, 55.0, 60.0)
                for stop in (1.5, 2.0, 2.5)
                for tp in (2.0, 3.0, 4.0)
            ]
        if strategy == 'studio_rules':
            # Один активный рецепт: никакого перебора параметров.
            from apps.strategies.studio import StrategyStudioService

            active = StrategyStudioService.get_active_strategy()
            return [active] if active else []
        if has_oi:
            return [
                {'high_threshold': high, 'low_threshold': low,
                 'sl_pct': sl, 'tp_pct': tp,
                 'min_oi_change_24h_pct': min_oi,
                 'max_hold_bars': 48}
                for high in (0.0002, 0.0004, 0.0007)
                for low in (-0.0007, -0.0004, -0.0002)
                for sl in (0.015, 0.025)
                for tp in (0.03, 0.05)
                for min_oi in (0.0, 2.5, 5.0)
                if low < high
            ]
        return [
            {'high_threshold': high, 'low_threshold': low,
             'sl_pct': sl, 'tp_pct': tp, 'max_hold_bars': 48}
            for high in (0.0002, 0.0003, 0.0005, 0.0008)
            for low in (-0.0008, -0.0005, -0.0003, -0.0001)
            for sl in (0.01, 0.015, 0.02, 0.03)
            for tp in (0.02, 0.03, 0.045, 0.06)
            if low < high
        ]

    @classmethod
    def _indicator_cache_key(cls, strategy: str, params: dict) -> tuple:
        if strategy == 'studio_rules':
            # Разные рецепты не должны делить кэш индикаторов.
            return (
                strategy,
                str(params.get('config_hash') or json.dumps(params, sort_keys=True, default=str)),
            )
        if strategy == 'moderate_trend':
            return (
                strategy,
                int(params.get('ema_fast', 20)),
                int(params.get('ema_slow', 50)),
                int(params.get('ema_trend', 200)),
            )
        if strategy == 'trend_breakout':
            return (
                strategy,
                int(params.get('ema_fast', 20)),
                int(params.get('ema_slow', 50)),
                int(params.get('ema_trend', 200)),
                int(params.get('lookback', 20)),
            )
        if strategy == 'wave_reversal':
            return (
                strategy,
                int(params.get('wt_n1', 10)),
                int(params.get('wt_n2', 21)),
                int(params.get('ema_trend', 200)),
            )
        if strategy == 'ema_supertrend':
            return (
                strategy,
                int(params.get('ema_fast', 20)),
                int(params.get('ema_trend', 200)),
                int(params.get('st_period', 10)),
                float(params.get('st_mult', 3.0)),
            )
        if strategy == 'triple_supertrend':
            return (strategy, int(params.get('ema_trend', 200)))
        if strategy == 'mean_reversion':
            return (strategy, int(params.get('bb_period', 20)), float(params.get('bb_std', 2.0)))
        if strategy == 'volatility_squeeze':
            return (
                strategy,
                int(params.get('bb_period', 20)),
                float(params.get('bb_std', 2.0)),
                float(params.get('kc_mult', 1.5)),
            )
        return (strategy,)

    @classmethod
    def _build_indicators(cls, bars: list[Bar], strategy: str, params: dict) -> dict:
        closes = [b.close for b in bars]
        if strategy == 'studio_rules':
            from apps.strategies.studio import _precompute_series

            return _precompute_series(bars, params)
        if strategy in ('moderate_trend', 'trend_breakout'):
            ind = {
                'ema_fast': _ema(closes, int(params.get('ema_fast', 20))),
                'ema_slow': _ema(closes, int(params.get('ema_slow', 50))),
                'ema_trend': _ema(closes, int(params.get('ema_trend', 200))),
                'rsi': _rsi(closes, 14),
                'atr': _atr(bars, 14),
            }
            if strategy == 'trend_breakout':
                dc_upper, dc_lower = _donchian(bars, int(params.get('lookback', 20)))
                ind['dc_upper'] = dc_upper
                ind['dc_lower'] = dc_lower
            return ind
        if strategy == 'wave_reversal':
            wt1, wt2 = _wavetrend(bars, int(params.get('wt_n1', 10)), int(params.get('wt_n2', 21)))
            return {
                'wt1': wt1,
                'wt2': wt2,
                'ema_trend': _ema(closes, int(params.get('ema_trend', 200))),
                'atr': _atr(bars, 14),
                'vol_sma': _sma([b.volume for b in bars], 20),
            }
        if strategy == 'ema_supertrend':
            st_band, st_dir = _supertrend(
                bars,
                int(params.get('st_period', 10)),
                float(params.get('st_mult', 3.0)),
            )
            return {
                'ema_fast': _ema(closes, int(params.get('ema_fast', 20))),
                'ema_trend': _ema(closes, int(params.get('ema_trend', 200))),
                'st_band': st_band,
                'st_dir': st_dir,
            }
        if strategy == 'triple_supertrend':
            b1, d1 = _supertrend(bars, 10, 1.0)
            b2, d2 = _supertrend(bars, 11, 2.0)
            b3, d3 = _supertrend(bars, 12, 3.0)
            return {
                'ema_trend': _ema(closes, int(params.get('ema_trend', 200))),
                'st1_band': b1, 'st1_dir': d1,
                'st2_band': b2, 'st2_dir': d2,
                'st3_band': b3, 'st3_dir': d3,
            }
        if strategy == 'mean_reversion':
            mid, upper, lower, zscore = _bollinger_stats(
                closes, int(params.get('bb_period', 20)), float(params.get('bb_std', 2.0)),
            )
            return {
                'bb_mid': mid, 'bb_upper': upper, 'bb_lower': lower, 'bb_z': zscore,
                'adx': _adx(bars, 14),
                'rsi': _rsi(closes, 14),
                'atr': _atr(bars, 14),
            }
        if strategy == 'volatility_squeeze':
            period = int(params.get('bb_period', 20))
            mid, upper, lower, zscore = _bollinger_stats(
                closes, period, float(params.get('bb_std', 2.0)),
            )
            atr = _atr(bars, period)
            ema_mid = _ema(closes, period)
            kc_mult = float(params.get('kc_mult', 1.5))
            kc_up = [
                (ema_mid[k] + kc_mult * atr[k]) if (ema_mid[k] is not None and atr[k] is not None) else None
                for k in range(len(bars))
            ]
            kc_lo = [
                (ema_mid[k] - kc_mult * atr[k]) if (ema_mid[k] is not None and atr[k] is not None) else None
                for k in range(len(bars))
            ]
            return {
                'bb_mid': mid, 'bb_upper': upper, 'bb_lower': lower, 'bb_z': zscore,
                'kc_upper': kc_up, 'kc_lower': kc_lo,
                'atr': atr,
                'vol_sma': _sma([b.volume for b in bars], 20),
            }
        return {}

    @classmethod
    def _optimize(cls, bars, funding, strategy, timeframe, grid, **kwargs) -> tuple[dict, int]:
        best = None
        best_score = -math.inf
        evaluated = 0
        ind_cache: dict[tuple, dict] = {}
        for params in grid:
            evaluated += 1
            key = cls._indicator_cache_key(strategy, params)
            ind = ind_cache.get(key)
            if ind is None:
                ind = cls._build_indicators(bars, strategy, params)
                ind_cache[key] = ind
            sim = cls.simulate(
                bars, funding, dict(params), strategy=strategy, timeframe=timeframe,
                precomputed_indicators=ind, **kwargs,
            )
            metrics = sim['metrics']
            if not metrics or metrics['trades'] < 3:
                continue
            score = metrics['net_return_pct'] - 0.5 * metrics['max_drawdown_pct']
            if score > best_score:
                best_score = score
                best = params
        if best is None:
            best = grid[0]
        best = dict(best)
        best['_trials'] = evaluated
        return best, evaluated

    @classmethod
    def _insufficient(
        cls, pair, strategy, timeframe, reason, persist,
        train_days, test_days, step_days, data_start=None, data_end=None,
    ):
        """Ранний выход walk-forward: строка в базе либо словарь для аудита."""
        if persist:
            return BacktestResult.objects.create(
                pair=pair, strategy=strategy, timeframe=timeframe,
                status='INSUFFICIENT', failure_reason=reason,
                is_oos_positive=False, approved_for_live=False,
                data_start=data_start, data_end=data_end,
            )
        return {
            'pair_symbol': pair.symbol, 'strategy': strategy, 'timeframe': timeframe,
            'folds': [], 'combined_curve': [], 'combined_trades': [], 'metrics': {},
            'status': 'INSUFFICIENT', 'failure_reason': reason,
            'train_days': train_days, 'test_days': test_days, 'step_days': step_days,
        }

    @classmethod
    def run_walk_forward(
        cls,
        pair,
        strategy: str = 'funding_squeeze',
        timeframe: str = '1h',
        train_days: int = 90,
        test_days: int = 30,
        step_days: int = 30,
        initial_equity: float = 10000.0,
        risk_pct: float = 1.0,
        max_leverage: float = 3.0,
        max_position_pct: float = 100.0,
        grid: list[dict] | None = None,
        min_train_bars: int | None = None,
        min_test_bars: int = 10,
        store_curves: bool = True,
        persist: bool = True,
    ) -> BacktestResult | dict:
        if cls.MANUAL_PLAN and persist:
            raise ValueError('Ручная проверка не может записывать результаты LIVE.')
        bars, funding = cls.load_data(pair, timeframe)
        oi = cls.load_oi(pair)
        if strategy == 'studio_rules' and not grid:
            grid = cls._default_grid(strategy, has_oi=bool(oi))
            if not grid:
                return cls._insufficient(
                    pair, strategy, timeframe,
                    'Нет активной конфигурации Strategy Studio для walk-forward.',
                    persist, train_days, test_days, step_days,
                )
        min_train_bars = min_train_bars or cls._warmup_bars(
            strategy, grid[0] if grid else None,
        )
        min_bars = min_train_bars + min_test_bars
        if len(bars) < min_bars:
            return cls._insufficient(
                pair, strategy, timeframe,
                f"Недостаточно свечей: {len(bars)} < {min_bars}. "
                f"Запустите sync_history.",
                persist, train_days, test_days, step_days,
            )
        # У спота нет фандинга по определению: пустая история не должна
        # блокировать walk-forward. У деривативов требование остаётся.
        if not funding and ':' in str(pair.symbol or ''):
            return cls._insufficient(
                pair, strategy, timeframe, 'Нет истории funding.',
                persist, train_days, test_days, step_days,
            )

        grid = grid or cls._default_grid(strategy, has_oi=bool(oi))
        data_start, data_end = bars[0].ts, bars[-1].ts
        tf_delta = timedelta(minutes=TIMEFRAME_MINUTES.get(timeframe, 60))
        cursor = data_start
        folds = []

        while True:
            train_start = cursor
            train_end = train_start + timedelta(days=train_days)
            test_end = train_end + timedelta(days=test_days)
            if test_end > data_end + tf_delta:
                break
            train_bars = [b for b in bars if train_start <= b.ts < train_end]
            test_indices = [j for j, b in enumerate(bars) if train_end <= b.ts < test_end]
            if len(train_bars) >= min_train_bars and len(test_indices) >= min_test_bars:
                first_test_idx, last_test_idx = test_indices[0], test_indices[-1]
                best_params, evaluated = cls._optimize(
                    train_bars, funding, strategy, timeframe, grid,
                    initial_equity=initial_equity, risk_pct=risk_pct,
                    max_leverage=max_leverage, max_position_pct=max_position_pct,
                    oi=oi,
                )
                # Warmup: индикаторы должны быть прогреты на истории до OOS,
                # но входы разрешены только с first_test_idx.
                warmup = cls._warmup_bars(strategy, best_params)
                context_start = max(0, first_test_idx - warmup)
                context_bars = bars[context_start:last_test_idx + 1]
                trade_start_index = first_test_idx - context_start

                sim = cls.simulate(
                    context_bars, funding, best_params, strategy=strategy, timeframe=timeframe,
                    initial_equity=initial_equity, risk_pct=risk_pct,
                    max_leverage=max_leverage, max_position_pct=max_position_pct,
                    trade_start_index=trade_start_index,
                    oi=oi,
                )
                m = sim['metrics']
                gross_win, gross_loss = _gross_split(sim['trades'])
                fold_params = {k: v for k, v in best_params.items() if k != '_trials'}
                if strategy == 'studio_rules':
                    from apps.strategies.studio import config_hash as studio_config_hash

                    # Пересчитываем из рецепта, а не доверяем полю из запроса:
                    # подменённый хэш не должен открывать LIVE.
                    fold_params['config_hash'] = studio_config_hash(fold_params)
                    fold_params['studio_config_id'] = str(fold_params.get('id') or '')
                folds.append({
                    'train_start': train_start.isoformat(), 'train_end': train_end.isoformat(),
                    'test_start': train_end.isoformat(), 'test_end': test_end.isoformat(),
                    'params': fold_params,
                    'trials': evaluated,
                    'oos_net_return_pct': m.get('net_return_pct', 0),
                    'oos_max_drawdown_pct': m.get('max_drawdown_pct', 0),
                    'oos_sharpe': m.get('sharpe', 0),
                    'oos_trades': m.get('trades', 0),
                    'oos_deflated_sharpe': m.get('deflated_sharpe', 0),
                    'oos_gross_win_pct': gross_win,
                    'oos_gross_loss_pct': gross_loss,
                    'confidence': 'OOS',
                    'oos_curve': [[ts.isoformat(), value] for ts, value in sim['curve']],
                    'oos_trade_list': [_trade_json(t) for t in sim['trades']],
                })
            cursor = cursor + timedelta(days=step_days)

        if not folds:
            return cls._insufficient(
                pair, strategy, timeframe,
                f"Не удалось построить ни одного walk-forward фолда "
                f"(данных {len(bars)} свечей, train {train_days} дн., test {test_days} дн.).",
                persist, train_days, test_days, step_days,
                data_start=data_start, data_end=data_end,
            )

        # Склейка OOS-кривых: капитал переходит из фолда в фолд.
        combined_curve: list[tuple[object, float]] = []
        combined_trades: list[dict] = []
        equity = initial_equity
        for fold in folds:
            curve = fold.get('oos_curve') or []
            if not curve:
                continue
            base = float(curve[0][1])
            if base <= 0:
                continue
            scale = equity / base
            for ts, value in curve:
                combined_curve.append((ts, float(value) * scale))
            if combined_curve:
                equity = combined_curve[-1][1]
            combined_trades.extend(fold.get('oos_trade_list') or [])

        metrics = _metrics(
            combined_curve, combined_trades, initial_equity, timeframe,
            trials=max(1, len(grid)),
        )
        oos_net = metrics.get('net_return_pct', 0)
        oos_trades = metrics.get('trades', 0)
        status = 'PASSED' if oos_net > 0 and oos_trades > 0 else 'FAILED'
        fingerprint = hashlib.sha256(
            f"{len(bars)}:{data_start.isoformat()}:{data_end.isoformat()}:{len(funding)}:{strategy}:{timeframe}".encode()
        ).hexdigest()[:32]

        if not persist:
            # Прогон ради аудита: строка не создаётся и ResearchGate не
            # вызывается, поэтому набор стратегий, допущенных к LIVE,
            # не меняется от самого факта запуска отчёта.
            return {
                'pair_symbol': pair.symbol, 'strategy': strategy, 'timeframe': timeframe,
                'folds': folds,
                'combined_curve': combined_curve,
                'combined_trades': combined_trades,
                'metrics': metrics,
                'data_fingerprint': fingerprint,
                'status': status,
                'failure_reason': '',
                'train_days': train_days, 'test_days': test_days, 'step_days': step_days,
            }

        result = BacktestResult.objects.create(
            pair=pair, strategy=strategy, engine_version=cls.ENGINE_VERSION,
            timeframe=timeframe, data_start=data_start, data_end=data_end,
            folds=len(folds), params=folds[-1]['params'], metrics=metrics,
            fold_results=folds if store_curves else _compact_folds(folds), data_fingerprint=fingerprint,
            status=status,
            failure_reason='' if status == 'PASSED' else 'OOS net return не положительный.',
            oos_net_return_pct=metrics.get('net_return_pct', 0),
            oos_max_drawdown_pct=metrics.get('max_drawdown_pct', 0),
            oos_sharpe=metrics.get('sharpe', 0),
            oos_trades=oos_trades,
            deflated_sharpe=quantize_dsr(metrics.get('deflated_sharpe', 0)),
            deflated_sharpe_multiplicity=quantize_dsr(
                metrics.get('deflated_sharpe_multiplicity', 0)
            ),
            deflated_sharpe_trials=metrics.get(
                'deflated_sharpe_trials', TRIALS_MULTIPLICITY,
            ),
            is_oos_positive=oos_net > 0,
        )
        settings = SystemGlobalSettings.get_settings()
        if str(settings.strategy_mode or '').strip().upper() == 'ALL':
            # В ALL один удачный бэктест не означает, что вся шестёрка
            # стратегий допущена к LIVE: решение принимает агрегированный гейт.
            decision = ResearchGate.evaluate(
                result.pair, settings=settings, strategy='all',
            )
        else:
            decision = ResearchGate.evaluate_result(result, settings=settings)
        result.approved_for_live = decision.allowed
        result.save(update_fields=['approved_for_live'])
        logger.info(
            f"Walk-forward {pair.symbol} [{strategy}]: folds={len(folds)}, "
            f"OOS net={oos_net:.2f}%, DD={metrics.get('max_drawdown_pct', 0):.2f}%, "
            f"trades={oos_trades}, gate={'PASS' if decision.allowed else 'BLOCK: ' + decision.reason}"
        )
        return result

    @classmethod
    def run_walk_forward_v2(
        cls,
        pair,
        strategy: str = "funding_squeeze",
        timeframe: str = "1h",
        train_days: int = 90,
        initial_equity: float = 10000.0,
        risk_pct: float = 1.0,
        max_leverage: float = 3.0,
        max_position_pct: float = 100.0,
        grid: list[dict] | None = None,
        min_test_bars: int = 10,
        persist: bool = True,
    ) -> BacktestResult:
        """OOS-01/02/05 canonical P2 frozen-train contiguous OOS experiment.

        Params are optimized once on the initial pre-OOS train block and then
        tested on the contiguous OOS timeline with causal indicator warmup.
        Only strict 1h calendar-complete OOS curves are accepted; result is
        returned unsealed (caller links version via B1 and seals via
        oos_provenance.seal_backtest_result with full gate evidence).
        """
        if timeframe != "1h":
            raise ValueError("Canonical walk-forward v2 supports only timeframe='1h'")
        bars, funding = cls.load_data(pair, timeframe)
        oi = cls.load_oi(pair)
        if not bars:
            raise ValueError("Нет свечей для walk-forward v2")
        if not funding and ":" in str(pair.symbol or ""):
            raise ValueError("Нет истории funding для walk-forward v2")
        # Entire loaded 1h timeline must be a contiguous calendar grid: no
        # leading/trailing/internal gaps or duplicates anywhere (train+OOS).
        delta = timedelta(hours=1)
        all_expected = int((bars[-1].ts - bars[0].ts) / delta) + 1
        if all_expected <= 0 or [b.ts for b in bars] != [
                bars[0].ts + delta * i for i in range(all_expected)]:
            raise ValueError("OOS calendar coverage incomplete: gaps/duplicates in 1h bars")
        train_end = bars[0].ts + timedelta(days=train_days)
        train_bars = [b for b in bars if b.ts < train_end]
        oos_indices = [i for i, b in enumerate(bars) if b.ts >= train_end]
        if len(train_bars) < 50 or len(oos_indices) < min_test_bars:
            raise ValueError("Недостаточно данных для walk-forward v2")
        first_idx, last_idx = oos_indices[0], oos_indices[-1]
        first_ts = bars[first_idx].ts
        last_ts = bars[last_idx].ts
        expected_count = int((last_ts - first_ts) / delta) + 1
        expected_ts = [first_ts + delta * i for i in range(expected_count)]
        actual_ts = [bars[i].ts for i in oos_indices]
        if actual_ts != expected_ts:
            raise ValueError(
                "OOS calendar coverage incomplete: gaps/duplicates in 1h bars")
        grid = grid or cls._default_grid(strategy, has_oi=bool(oi))
        best_params, evaluated = cls._optimize(
            train_bars, funding, strategy, timeframe, grid,
            initial_equity=initial_equity, risk_pct=risk_pct,
            max_leverage=max_leverage, max_position_pct=max_position_pct,
            oi=oi,
        )
        warmup = cls._warmup_bars(strategy, best_params)
        context_start = max(0, first_idx - warmup)
        context_bars = bars[context_start:last_idx + 1]
        trade_start_index = first_idx - context_start
        sim = cls.simulate(
            context_bars, funding,
            {**best_params, "_trials": max(1, evaluated)},
            strategy=strategy, timeframe=timeframe,
            initial_equity=initial_equity, risk_pct=risk_pct,
            max_leverage=max_leverage, max_position_pct=max_position_pct,
            trade_start_index=trade_start_index, oi=oi,
        )
        curve = list(sim["curve"])
        if len(curve) != expected_count or [ts for ts, _ in curve] != expected_ts:
            raise ValueError("Simulated OOS curve does not match calendar grid")
        from apps.strategies.oos_contract import (
            CURVE_NORMALIZED_INDEX, build_canonical_oos,
        )
        fold_desc = {
            "test_start": first_ts, "test_end": last_ts + delta,
            "equity_start": initial_equity,
            "points": [(ts, eq) for ts, eq in curve],
        }
        canonical = build_canonical_oos(
            [fold_desc], initial_equity=initial_equity,
            curve_semantics=CURVE_NORMALIZED_INDEX, period="1h",
        )
        if canonical.coverage_status != "COMPLETE" or not canonical.gate_eligible:
            raise ValueError("Canonical OOS curve incomplete")
        trades = list(sim["trades"])
        metrics_curve = [(ts, float(eq)) for ts, eq in canonical.canonical_curve]
        metrics = _metrics(
            metrics_curve, trades, initial_equity, timeframe,
            trials=max(1, evaluated),
        )
        net = metrics.get("net_return_pct", 0)
        oos_trades = metrics.get("trades", 0)
        status = "PASSED" if net > 0 and oos_trades > 0 else "FAILED"
        # deterministic data manifest (candles/funding/OI hashes)
        from apps.strategies.oos_contract import (
            canonical_decimal_str, canonical_hash_v2,
        )
        def _bar_payload(b):
            return {
                "ts": b.ts, "o": canonical_decimal_str(Decimal(str(b.open))),
                "h": canonical_decimal_str(Decimal(str(b.high))),
                "l": canonical_decimal_str(Decimal(str(b.low))),
                "c": canonical_decimal_str(Decimal(str(b.close))),
                "v": canonical_decimal_str(Decimal(str(b.volume))),
            }
        candles_hash = canonical_hash_v2(
            "wf.candles.v2",
            {"pair_id": pair.pk, "timeframe": timeframe,
             "bars": [_bar_payload(b) for b in bars]},
        )
        data_manifest = {
            "schema_version": "df-v2",
            "pair_id": pair.pk, "timeframe": timeframe,
            "bars_count": len(bars),
            "data_start": bars[0].ts.isoformat(),
            "data_end": (bars[-1].ts + delta).isoformat(),
            "candles_hash": candles_hash,
            "funding_count": len(funding),
            "oi_count": len(oi),
        }
        fold = {
            "train_start": bars[0].ts.isoformat(),
            "train_end": train_end.isoformat(),
            "test_start": first_ts.isoformat(),
            "test_end": (last_ts + delta).isoformat(),
            "warmup_policy": "CAUSAL_HISTORY_WARMUP",
            "warmup_start": bars[context_start].ts.isoformat(),
            "warmup_bar_count": trade_start_index,
            "purge_embargo_bars": 0,
            "oos_curve": [[ts.isoformat(), value] for ts, value in curve],
            "params": {k: v for k, v in best_params.items() if k != "_trials"},
            "trials": evaluated,
            "oos_net_return_pct": metrics.get("net_return_pct", 0),
            "oos_max_drawdown_pct": metrics.get("max_drawdown_pct", 0),
            "oos_sharpe": metrics.get("sharpe", 0),
            "oos_trades": oos_trades,
            "oos_deflated_sharpe": metrics.get("deflated_sharpe", 0),
            "confidence": "OOS",
            "oos_curve_hash": canonical.canonical_oos_hash,
            "oos_trade_list": [_trade_json(t) for t in trades],
        }
        if not persist:
            return {
                "fold": fold, "metrics": metrics, "canonical": canonical,
                "data_manifest": data_manifest, "status": status,
                "pair_symbol": pair.symbol,
            }
        result = BacktestResult.objects.create(
            pair=pair, strategy=strategy,
            engine_version=cls.OOS_ENGINE_VERSION,
            timeframe=timeframe, data_start=bars[0].ts, data_end=last_ts + delta,
            folds=1, params=fold["params"], metrics=metrics,
            fold_results=[fold], data_fingerprint=candles_hash[:32],
            status=status,
            failure_reason="" if status == "PASSED" else "OOS net return не положительный.",
            oos_net_return_pct=metrics.get("net_return_pct", 0),
            oos_max_drawdown_pct=metrics.get("max_drawdown_pct", 0),
            oos_sharpe=metrics.get("sharpe", 0),
            oos_trades=oos_trades,
            deflated_sharpe=quantize_dsr(metrics.get("deflated_sharpe", 0)),
            deflated_sharpe_multiplicity=quantize_dsr(
                metrics.get("deflated_sharpe_multiplicity", 0)),
            deflated_sharpe_trials=metrics.get("deflated_sharpe_trials", TRIALS_MULTIPLICITY),
            is_oos_positive=net > 0,
            data_manifest=data_manifest,
        )
        return result
