import logging
import math
from typing import Iterable

from apps.exchanges.models import TradingPair
from apps.market_data.models import Candle, DerivativesMetric
from apps.market_data.quality import average_true_range_pct, closed_candle_cutoff
from apps.market_data.services import CryptoCollector
from apps.strategies.backtest import Bar, _ema, _rsi, _sma, _supertrend, _vwma, _wavetrend

logger = logging.getLogger(__name__)

ALLOWED_INDICATORS = (
    'ema20',
    'ema50',
    'ema200',
    'triple_supertrend',
    'bollinger',
    'donchian',
    'volume',
    'rsi14',
    'wavetrend',
    'patterns',
    'figures',
    'forecast_cone',
    'macro_forecast_cone',
    'alts_strategy',
    'safety_trade',
    'trader_01',
    'dca_pifagor',
)
ALLOWED_TIMEFRAMES = ('15m', '1h', '4h', '12h', '1d')

BULL_COLOR = '#26a69a'
BEAR_COLOR = '#ef5350'
VOL_BULL_COLOR = '#26a69a66'
VOL_BEAR_COLOR = '#ef535066'


def _bollinger(
    closes: list[float],
    period: int = 20,
    std_mult: float = 2.0,
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    """Bollinger Bands (population standard deviation) with zero lookahead."""
    n = len(closes)
    upper: list[float | None] = [None] * n
    mid: list[float | None] = [None] * n
    lower: list[float | None] = [None] * n
    if period <= 0 or n < period:
        return upper, mid, lower

    for i in range(period - 1, n):
        window = closes[i - period + 1 : i + 1]
        mean = sum(window) / period
        variance = sum((x - mean) ** 2 for x in window) / period
        stdev = math.sqrt(variance)
        mid[i] = mean
        upper[i] = mean + std_mult * stdev
        lower[i] = mean - std_mult * stdev

    return upper, mid, lower


def _donchian(
    bars: list[Bar],
    period: int = 20,
) -> tuple[list[float | None], list[float | None]]:
    """Donchian Channels (rolling high/low inclusive of bar i)."""
    n = len(bars)
    upper: list[float | None] = [None] * n
    lower: list[float | None] = [None] * n
    if period <= 0 or n < period:
        return upper, lower

    for i in range(period - 1, n):
        window = bars[i - period + 1 : i + 1]
        upper[i] = max(b.high for b in window)
        lower[i] = min(b.low for b in window)

    return upper, lower


DCA_PIFAGOR_METRICS: tuple[tuple[str, str, str], ...] = (
    ('sopr', 'SOPR', 'onchain'),
    ('puell_multiple', 'Puell Multiple', 'onchain'),
    ('mvrv_z', 'MVRV Z-Score', 'onchain'),
    ('nupl', 'NUPL', 'onchain'),
    ('reserve_risk', 'Reserve Risk', 'onchain'),
    ('rhodl_ratio', 'RHODL Ratio', 'onchain'),
    ('thermocap_multiple', 'Thermocap Multiple', 'onchain'),
    ('lth_sopr', 'LTH-SOPR', 'onchain'),
    ('exchange_netflow', 'Exchange Netflow', 'onchain'),
    ('hash_ribbons', 'Hash Ribbons', 'onchain'),
    ('rsi_14', 'RSI 14', 'price'),
    ('macd', 'MACD', 'price'),
    ('ma_200w_multiple', '200W MA Multiple', 'price'),
    ('pi_cycle_bottom', 'Pi Cycle Bottom', 'price'),
    ('mayer_multiple', 'Mayer Multiple', 'price'),
)


def _alts_strategy_bands(
    bars: list[Bar],
    period: int = 89,
    upper_discount_pct: float = 50.0,
    fib_ratio: float = 1.618,
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    """ALTS Strategy (Pifagor): 89 VWMA, upper=-50%, lower=upper*(1 - 1/1.618)."""
    base = _vwma(bars, period)
    upper_mult = max(0.01, 1.0 - float(upper_discount_pct) / 100.0)
    safe_fib = max(1.05, float(fib_ratio))
    lower_factor = max(0.05, 1.0 - (1.0 / safe_fib))
    upper: list[float | None] = [
        None if v is None else v * upper_mult for v in base
    ]
    lower: list[float | None] = [
        None if u is None else u * lower_factor for u in upper
    ]
    return base, upper, lower


def _safety_trade_bands(
    closes: list[float],
    period: int = 12,
    short_1_pct: float = 13.0,
    short_2_pct: float = 27.0,
    long_1_pct: float = 9.0,
    long_2_pct: float = 19.0,
) -> dict[str, list[float | None]]:
    """Safety Trade (Pifagor): 12 SMA with +13%/+27% short and -9%/-19% buy bands."""
    mid = _sma(closes, period)
    s1 = 1.0 + float(short_1_pct) / 100.0
    s2 = 1.0 + float(short_2_pct) / 100.0
    l1 = max(0.01, 1.0 - float(long_1_pct) / 100.0)
    l2 = max(0.01, 1.0 - float(long_2_pct) / 100.0)
    return {
        'mid': mid,
        'short_1': [None if v is None else v * s1 for v in mid],
        'short_2': [None if v is None else v * s2 for v in mid],
        'long_1': [None if v is None else v * l1 for v in mid],
        'long_2': [None if v is None else v * l2 for v in mid],
    }


def _trader_01_bands(
    bars: list[Bar],
    period: int = 40,
    upper_1_mult: float = 1.414,
    upper_2_mult: float = 1.886,
) -> dict[str, list[float | None]]:
    """Trader 01 (Pifagor): 40 VWMA with *1.414/*1.886 upper and /1.414,/1.886 lower."""
    mid = _vwma(bars, period)
    u1 = max(1.01, float(upper_1_mult))
    u2 = max(u1 + 0.01, float(upper_2_mult))
    l1 = 1.0 / u1
    l2 = 1.0 / u2
    return {
        'mid': mid,
        'upper_1': [None if v is None else v * u1 for v in mid],
        'upper_2': [None if v is None else v * u2 for v in mid],
        'lower_1': [None if v is None else v * l1 for v in mid],
        'lower_2': [None if v is None else v * l2 for v in mid],
    }


_DCA_METRIC_THRESHOLDS: dict[str, tuple[str, float | None, str]] = {
    'sopr': ('lt', 1.0, '< 1.0'),
    'puell_multiple': ('lte', 0.50, '≤ 0.50'),
    'mvrv_z': ('lte', 0.10, '≤ 0.10'),
    'nupl': ('lte', 0.0, '≤ 0.0'),
    'reserve_risk': ('lte', 0.002, '≤ 0.002'),
    'rhodl_ratio': ('lte', 350.0, '≤ 350'),
    'thermocap_multiple': ('lte', 4.0, '≤ 4.0'),
    'lth_sopr': ('lt', 1.0, '< 1.0'),
    'exchange_netflow': ('lt', 0.0, '< 0 (отток с бирж)'),
    'hash_ribbons': ('flag', None, 'SMA30≤SMA60 / кросс'),
    'rsi_14': ('lte', 30.0, '≤ 30'),
    'macd': ('custom', 0.0, '< 0 и разворот/перепрод.'),
    'ma_200w_multiple': ('lte', 1.05, '≤ 1.05'),
    'pi_cycle_bottom': ('lte', 1.0, 'EMA150 ≤ 0.745×SMA471'),
    'mayer_multiple': ('lte', 0.80, '≤ 0.80'),
}


def compute_dca_pifagor_stub(bars: list[Bar] | None = None) -> dict:
    """Stub skeleton for 15-metric DCA Pifagor bottom detector (signal at >=10/15)."""
    metrics = [
        {
            'key': key,
            'label': label,
            'source': source,
            'available': False,
            'triggered': False,
            'value': None,
        }
        for key, label, source in DCA_PIFAGOR_METRICS
    ]
    return {
        'score': 0,
        'threshold': 10,
        'total': len(metrics),
        'triggered': False,
        'ready': False,
        'status': 'STUB_AWAITING_ONCHAIN',
        'bars_count': len(bars) if bars else 0,
        'available_metrics': 0,
        'pending_onchain_metrics': [m['label'] for m in metrics if m['source'] == 'onchain'],
        'metrics': metrics,
    }


def _check_threshold(op: str, value: float | None, cutoff: float | None) -> bool:
    if value is None or not math.isfinite(value) or cutoff is None:
        return False
    if op == 'lt':
        return value < cutoff
    if op == 'lte':
        return value <= cutoff
    return False


def _load_deep_btc_daily_bars(now=None, limit: int = 1600) -> list[Bar]:
    """Загружает наиболее глубокую 1d-историю BTC из локальной БД для 200W MA и Pi Cycle."""
    from django.db.models import Count

    btc_pair = (
        TradingPair.objects.filter(base_asset__iexact='BTC', symbol='BTC/USDT:USDT', candles__timeframe='1d')
        .annotate(c_cnt=Count('candles'))
        .order_by('-c_cnt')
        .first()
    )
    if btc_pair is None:
        btc_pair = (
            TradingPair.objects.filter(base_asset__iexact='BTC', candles__timeframe='1d')
            .annotate(c_cnt=Count('candles'))
            .order_by('-c_cnt')
            .first()
        )
    if btc_pair is None:
        return []
    return _load_closed_bars(btc_pair, '1d', limit=limit, now=now)


def _compute_dca_price_metrics(
    pair_daily: list[Bar],
    macro_daily: list[Bar] | None = None,
) -> dict[str, dict]:
    """Считает 5 дневных ценовых метрик для DCA Pifagor без lookahead."""
    results: dict[str, dict] = {}
    closes_p = [b.close for b in pair_daily]
    as_of_p = pair_daily[-1].ts.strftime('%Y-%m-%d') if pair_daily else None

    if len(closes_p) >= 15:
        rsi_val = _last_value(_rsi(closes_p, 14))
        if rsi_val is not None and math.isfinite(rsi_val):
            results['rsi_14'] = {
                'value': round(float(rsi_val), 2),
                'triggered': float(rsi_val) <= 30.0,
                'as_of': as_of_p,
                'provider': 'DB 1d',
            }

    if len(closes_p) >= 35:
        ema12 = _ema(closes_p, 12)
        ema26 = _ema(closes_p, 26)
        macd_line = [
            (a - b) if (a is not None and b is not None) else None
            for a, b in zip(ema12, ema26)
        ]
        # Сигнальная EMA(9) по непустым значениям MACD
        valid_pairs = [(idx, v) for idx, v in enumerate(macd_line) if v is not None]
        if len(valid_pairs) >= 10:
            sig_vals = _ema([v for _, v in valid_pairs], 9)
            cur_macd = valid_pairs[-1][1]
            cur_sig = sig_vals[-1]
            prev_macd = valid_pairs[-2][1]
            prev_sig = sig_vals[-2]
            last_close = closes_p[-1]
            if (
                cur_sig is not None
                and prev_sig is not None
                and last_close > 0
                and math.isfinite(cur_macd)
            ):
                hist = cur_macd - cur_sig
                prev_hist = prev_macd - prev_sig
                trig = bool(cur_macd < 0 and (hist >= prev_hist or (cur_macd / last_close) <= -0.05))
                results['macd'] = {
                    'value': round(float(cur_macd), 4),
                    'triggered': trig,
                    'as_of': as_of_p,
                    'provider': 'DB 1d',
                }

    def _pick_series(min_bars: int) -> tuple[list[float], str | None, str]:
        if len(closes_p) >= min_bars:
            return closes_p, as_of_p, 'DB 1d'
        if macro_daily and len(macro_daily) >= min_bars:
            return (
                [b.close for b in macro_daily],
                macro_daily[-1].ts.strftime('%Y-%m-%d'),
                'DB BTC 1d',
            )
        return [], None, ''

    c200, asof200, prov200 = _pick_series(200)
    if c200:
        sma200 = _last_value(_sma(c200, 200))
        if sma200 and sma200 > 0:
            mayer = c200[-1] / sma200
            results['mayer_multiple'] = {
                'value': round(float(mayer), 4),
                'triggered': mayer <= 0.80,
                'as_of': asof200,
                'provider': prov200,
            }

    c_pi, asof_pi, prov_pi = _pick_series(471)
    if c_pi:
        ema150 = _last_value(_ema(c_pi, 150))
        sma471 = _last_value(_sma(c_pi, 471))
        if ema150 is not None and sma471 and sma471 > 0:
            ratio = ema150 / (sma471 * 0.745)
            results['pi_cycle_bottom'] = {
                'value': round(float(ratio), 4),
                'triggered': ratio <= 1.0,
                'as_of': asof_pi,
                'provider': prov_pi,
            }

    c200w, asof200w, prov200w = _pick_series(1400)
    if c200w:
        sma1400 = _last_value(_sma(c200w, 1400))
        if sma1400 and sma1400 > 0:
            mult_200w = c200w[-1] / sma1400
            results['ma_200w_multiple'] = {
                'value': round(float(mult_200w), 4),
                'triggered': mult_200w <= 1.05,
                'as_of': asof200w,
                'provider': prov200w,
            }

    return results


def compute_dca_pifagor(
    bars: list[Bar] | None = None,
    *,
    daily_bars: list[Bar] | None = None,
    macro_btc_daily_bars: list[Bar] | None = None,
    onchain_snapshot: dict | None = None,
) -> dict:
    """Считает 15-метричный детектор дна DCA Pifagor (5 ценовых + 10 BTC on-chain)."""
    p_bars = daily_bars if daily_bars is not None else (bars or [])
    price_map = _compute_dca_price_metrics(p_bars, macro_daily=macro_btc_daily_bars)
    onchain_raw = (onchain_snapshot or {}).get('metrics') if isinstance(onchain_snapshot, dict) else {}
    if not isinstance(onchain_raw, dict):
        onchain_raw = {}

    metrics: list[dict] = []
    for key, label, source in DCA_PIFAGOR_METRICS:
        op, cutoff, thr_label = _DCA_METRIC_THRESHOLDS[key]
        if source == 'price':
            item = price_map.get(key)
            if item:
                metrics.append({
                    'key': key,
                    'label': label,
                    'source': source,
                    'available': True,
                    'triggered': bool(item['triggered']),
                    'value': item['value'],
                    'threshold_label': thr_label,
                    'as_of': item.get('as_of'),
                    'delayed': False,
                    'provider': item.get('provider') or 'DB 1d',
                })
                continue
        else:
            raw_m = onchain_raw.get(key)
            if isinstance(raw_m, dict) and raw_m.get('value') is not None:
                val = float(raw_m['value'])
                trig = bool(raw_m['triggered']) if op == 'flag' and 'triggered' in raw_m else _check_threshold(op, val, cutoff)
                metrics.append({
                    'key': key,
                    'label': label,
                    'source': source,
                    'available': True,
                    'triggered': trig,
                    'value': val,
                    'threshold_label': thr_label,
                    'as_of': raw_m.get('as_of'),
                    'delayed': bool(raw_m.get('delayed', False)),
                    'provider': raw_m.get('source') or 'on-chain',
                })
                continue

        metrics.append({
            'key': key,
            'label': label,
            'source': source,
            'available': False,
            'triggered': False,
            'value': None,
            'threshold_label': thr_label,
            'as_of': None,
            'delayed': False,
            'provider': None,
        })

    available_count = sum(1 for m in metrics if m['available'])
    score = sum(1 for m in metrics if m['triggered'])
    triggered = score >= 10
    status = (
        'LIVE' if available_count >= 10
        else ('PARTIAL' if available_count > 0 else 'STUB_AWAITING_ONCHAIN')
    )
    return {
        'score': score,
        'threshold': 10,
        'total': len(metrics),
        'triggered': triggered,
        'ready': available_count >= 10,
        'status': status,
        'bars_count': len(p_bars),
        'available_metrics': available_count,
        'updated_at': (onchain_snapshot or {}).get('updated_at') if isinstance(onchain_snapshot, dict) else None,
        'delayed_metrics': [m['label'] for m in metrics if m['delayed']],
        'pending_onchain_metrics': [m['label'] for m in metrics if m['source'] == 'onchain' and not m['available']],
        'triggered_metrics': [m['label'] for m in metrics if m['triggered']],
        'metrics': metrics,
    }


def _series_points(timestamps: list[int], values: list[float | None]) -> list[dict]:
    points = []
    for ts, val in zip(timestamps, values):
        if val is not None and math.isfinite(val):
            points.append({'time': ts, 'value': round(float(val), 6)})
    return points


def _supertrend_points(
    timestamps: list[int],
    band: list[float | None],
    direction: list[int | None],
) -> list[dict]:
    points = []
    for ts, val, d in zip(timestamps, band, direction):
        if val is not None and d is not None and math.isfinite(val):
            points.append({
                'time': ts,
                'value': round(float(val), 6),
                'color': BULL_COLOR if d == 1 else BEAR_COLOR,
            })
    return points


def compute_chart_payload(
    pair: TradingPair,
    timeframe: str = '4h',
    indicator_keys: Iterable[str] = ('ema200', 'triple_supertrend', 'volume'),
    limit: int = 350,
    fetch_if_missing: bool = True,
    now=None,
) -> dict:
    """
    Single source of truth for chart bars & server-computed indicators.
    Uses closed-candle cutoff identical to BacktestEngine / TripleSuperTrendStrategy
    so chart lines never repaint on forming candles or drift from strategy signals.
    """
    if timeframe not in ALLOWED_TIMEFRAMES:
        raise ValueError(
            f"Неподдерживаемый таймфрейм '{timeframe}'. Допустимые: {', '.join(ALLOWED_TIMEFRAMES)}"
        )

    safe_limit = max(50, min(int(limit), 5000))
    requested = []
    seen_keys = set()
    for key in indicator_keys or ():
        if isinstance(key, str) and key in ALLOWED_INDICATORS and key not in seen_keys:
            seen_keys.add(key)
            requested.append(key)

    cutoff = closed_candle_cutoff(timeframe, now=now)

    def _query_closed():
        rows = list(
            Candle.objects.filter(
                pair=pair,
                timeframe=timeframe,
                timestamp__lte=cutoff,
            )
            .order_by('-timestamp')[:safe_limit]
        )
        rows.reverse()
        return rows

    candles = _query_closed()
    if len(candles) < 220 and fetch_if_missing and pair.exchange is not None:
        try:
            collector = CryptoCollector(pair.exchange.exchange_id, pair.exchange)
            collector.fetch_and_save_candles(
                pair.symbol,
                timeframe=timeframe,
                limit=min(safe_limit, 1000),
                account=pair.exchange,
            )
            candles = _query_closed()
        except Exception as exc:
            logger.warning("Не удалось догрузить свечи %s (%s): %s", pair.symbol, timeframe, exc)

    # Strictly ascending deduplicated Unix timestamps (Lightweight Charts v4 requirement)
    bars: list[Bar] = []
    timestamps: list[int] = []
    candle_rows: list[dict] = []
    last_ts: int | None = None

    for c in candles:
        ts = int(c.timestamp.timestamp())
        if last_ts is not None and ts <= last_ts:
            continue
        o = float(c.open)
        h = float(c.high)
        l = float(c.low)
        cl = float(c.close)
        v = float(c.volume)
        bars.append(Bar(c.timestamp, o, h, l, cl, v))
        timestamps.append(ts)
        candle_rows.append({
            'time': ts,
            'open': o,
            'high': h,
            'low': l,
            'close': cl,
            'volume': v,
        })
        last_ts = ts

    closes = [b.close for b in bars]
    overlays: dict[str, list[dict]] = {}
    subpanes: dict[str, list[dict]] = {}

    if 'ema20' in seen_keys:
        overlays['ema20'] = _series_points(timestamps, _ema(closes, 20))
    if 'ema50' in seen_keys:
        overlays['ema50'] = _series_points(timestamps, _ema(closes, 50))
    if 'ema200' in seen_keys:
        overlays['ema200'] = _series_points(timestamps, _ema(closes, 200))

    if 'triple_supertrend' in seen_keys:
        b1, d1 = _supertrend(bars, 10, 1.0)
        b2, d2 = _supertrend(bars, 11, 2.0)
        b3, d3 = _supertrend(bars, 12, 3.0)
        overlays['st_1'] = _supertrend_points(timestamps, b1, d1)
        overlays['st_2'] = _supertrend_points(timestamps, b2, d2)
        overlays['st_3'] = _supertrend_points(timestamps, b3, d3)

    if 'bollinger' in seen_keys:
        bb_u, bb_m, bb_l = _bollinger(closes, period=20, std_mult=2.0)
        overlays['bb_upper'] = _series_points(timestamps, bb_u)
        overlays['bb_mid'] = _series_points(timestamps, bb_m)
        overlays['bb_lower'] = _series_points(timestamps, bb_l)

    if 'donchian' in seen_keys:
        dc_u, dc_l = _donchian(bars, period=20)
        overlays['dc_upper'] = _series_points(timestamps, dc_u)
        overlays['dc_lower'] = _series_points(timestamps, dc_l)

    if 'alts_strategy' in seen_keys:
        alts_base, alts_upper, alts_lower = _alts_strategy_bands(bars)
        overlays['alts_vwma'] = _series_points(timestamps, alts_base)
        overlays['alts_upper'] = _series_points(timestamps, alts_upper)
        overlays['alts_lower'] = _series_points(timestamps, alts_lower)

    if 'safety_trade' in seen_keys:
        st_bands = _safety_trade_bands(closes)
        overlays['st_sma12'] = _series_points(timestamps, st_bands['mid'])
        overlays['st_short1'] = _series_points(timestamps, st_bands['short_1'])
        overlays['st_short2'] = _series_points(timestamps, st_bands['short_2'])
        overlays['st_long1'] = _series_points(timestamps, st_bands['long_1'])
        overlays['st_long2'] = _series_points(timestamps, st_bands['long_2'])

    if 'trader_01' in seen_keys:
        t01_bands = _trader_01_bands(bars)
        overlays['t01_vwma'] = _series_points(timestamps, t01_bands['mid'])
        overlays['t01_u1'] = _series_points(timestamps, t01_bands['upper_1'])
        overlays['t01_u2'] = _series_points(timestamps, t01_bands['upper_2'])
        overlays['t01_l1'] = _series_points(timestamps, t01_bands['lower_1'])
        overlays['t01_l2'] = _series_points(timestamps, t01_bands['lower_2'])

    if 'rsi14' in seen_keys:
        subpanes['rsi14'] = _series_points(timestamps, _rsi(closes, 14))

    if 'wavetrend' in seen_keys:
        wt1, wt2 = _wavetrend(bars, n1=10, n2=21)
        subpanes['wt1'] = _series_points(timestamps, wt1)
        subpanes['wt2'] = _series_points(timestamps, wt2)

    if 'volume' in seen_keys:
        subpanes['volume'] = [
            {
                'time': ts,
                'value': round(b.volume, 4),
                'color': VOL_BULL_COLOR if b.close >= b.open else VOL_BEAR_COLOR,
            }
            for ts, b in zip(timestamps, bars)
        ]

    metric = DerivativesMetric.objects.filter(pair=pair).order_by('-timestamp').first()
    mark_price = float(metric.mark_price) if metric and metric.mark_price is not None else None

    pattern_markers: list[dict] = []
    chart_patterns: list[dict] = []
    forecast_cone: dict = {'available': False, 'sample_size': 0, 'points': [], 'summary_line': ''}
    macro_forecast_cone: dict = {'available': False, 'sample_size': 0, 'points': [], 'quantiles': {}, 'summary_line': ''}
    if candle_rows:
        from apps.market_data.patterns import (
            compute_forecast_cone,
            detect_candlestick_patterns,
            detect_chart_patterns,
        )

        recent_rows = candle_rows[-350:]
        if 'patterns' in requested:
            pattern_markers = detect_candlestick_patterns(recent_rows)
        if 'figures' in requested:
            chart_patterns = detect_chart_patterns(recent_rows)
        if 'forecast_cone' in requested:
            forecast_cone = compute_forecast_cone(pair, recent_rows, timeframe=timeframe)
        if 'macro_forecast_cone' in requested:
            try:
                from apps.decision.macro_analogs import MacroAnalogService
                macro_forecast_cone = MacroAnalogService.build_scenario_cone(pair, multi_factor=True)
            except Exception:
                pass

    dca_pifagor = None
    if 'dca_pifagor' in seen_keys:
        from apps.market_data.onchain_dca import load_cached_onchain_snapshot

        daily_bars = bars if timeframe == '1d' and len(bars) >= 1400 else _load_closed_bars(pair, '1d', limit=1600, now=now)
        macro_btc = None if len(daily_bars) >= 1400 else _load_deep_btc_daily_bars(now=now, limit=1600)
        dca_pifagor = compute_dca_pifagor(
            bars,
            daily_bars=daily_bars,
            macro_btc_daily_bars=macro_btc,
            onchain_snapshot=load_cached_onchain_snapshot(trigger_async_refresh=False),
        )

    return {
        'symbol': pair.symbol,
        'exchange': pair.exchange.exchange_id if pair.exchange else '',
        'timeframe': timeframe,
        'mark_price': mark_price,
        'candles': candle_rows,
        'overlays': overlays,
        'subpanes': subpanes,
        'price_lines': [],
        'markers': [],
        'pattern_markers': pattern_markers,
        'chart_patterns': chart_patterns,
        'forecast_cone': forecast_cone,
        'macro_forecast_cone': macro_forecast_cone,
        'dca_pifagor': dca_pifagor,
        'last_bar_ts': last_ts,
    }


def _last_value(series: list[float | int | None]) -> float | int | None:
    """Последнее непустое значение ряда или None."""
    for value in reversed(series):
        if value is not None:
            return value
    return None


def _load_closed_bars(
    pair: TradingPair,
    timeframe: str,
    limit: int = 350,
    now=None,
) -> list[Bar]:
    """Load ascending deduplicated closed candles strictly <= closed_candle_cutoff."""
    cutoff = closed_candle_cutoff(timeframe, now=now)
    rows = list(
        Candle.objects.filter(
            pair=pair,
            timeframe=timeframe,
            timestamp__lte=cutoff,
        ).order_by('-timestamp')[:limit]
    )
    rows.reverse()

    bars: list[Bar] = []
    last_ts: int | None = None
    for c in rows:
        ts = int(c.timestamp.timestamp())
        if last_ts is not None and ts <= last_ts:
            continue
        bars.append(Bar(
            c.timestamp,
            float(c.open),
            float(c.high),
            float(c.low),
            float(c.close),
            float(c.volume),
        ))
        last_ts = ts
    return bars


def indicator_snapshot(pair: TradingPair, timeframe: str = '4h', now=None) -> dict:
    """Последние значения индикаторов на закрытых свечах. now — точка отсечения."""
    bars = _load_closed_bars(pair, timeframe, limit=350, now=now)

    if not bars:
        return {
            'close': None,
            'ema200': None,
            'ema50': None,
            'rsi14': None,
            'supertrend': [None, None, None],
            'atr_pct': None,
            'bars': 0,
            'last_candle_at': None,
        }

    closes = [b.close for b in bars]
    # average_true_range_pct принимает кортежи (ts, open, high, low, close, volume),
    # а не Bar: она распаковывает бар и обращается к prev[4].
    bar_tuples = [(b.ts, b.open, b.high, b.low, b.close, b.volume) for b in bars]

    supertrend = []
    for period, multiplier in ((10, 1.0), (11, 2.0), (12, 3.0)):
        _band, direction = _supertrend(bars, period, multiplier)
        supertrend.append(_last_value(direction))

    atr_pct = average_true_range_pct(bar_tuples)

    return {
        'close': closes[-1],
        'ema200': _last_value(_ema(closes, 200)),
        'ema50': _last_value(_ema(closes, 50)),
        'rsi14': _last_value(_rsi(closes, 14)),
        'supertrend': supertrend,
        'atr_pct': round(atr_pct, 3) if atr_pct is not None else None,
        'bars': len(bars),
        'last_candle_at': bars[-1].ts.isoformat(),
    }


def _round_opt(val: float | None) -> float | None:
    return round(float(val), 6) if val is not None and math.isfinite(val) else None


def compute_pifagor_snapshot(pair: TradingPair, timeframe: str = '1d', now=None) -> dict:
    """Precomputed closed-candle snapshot of all 4 Pifagor indicators for RadarSnapshot."""
    from apps.market_data.onchain_dca import load_cached_onchain_snapshot

    bars = _load_closed_bars(pair, timeframe, limit=150, now=now)
    daily_bars = _load_closed_bars(pair, '1d', limit=1600, now=now)
    macro_btc = None if len(daily_bars) >= 1400 else _load_deep_btc_daily_bars(now=now, limit=1600)
    dca_data = compute_dca_pifagor(
        bars,
        daily_bars=daily_bars,
        macro_btc_daily_bars=macro_btc,
        onchain_snapshot=load_cached_onchain_snapshot(trigger_async_refresh=False),
    )
    if not bars:
        return {
            'timeframe': timeframe,
            'bars': 0,
            'last_candle_at': None,
            'alts_strategy': {'signal': False, 'vwma89': None, 'upper': None, 'lower': None},
            'safety_trade': {'zone': 'NONE', 'sma12': None, 'short_1': None, 'short_2': None, 'long_1': None, 'long_2': None},
            'trader_01': {'zone': 'NONE', 'vwma40': None, 'upper_1': None, 'upper_2': None, 'lower_1': None, 'lower_2': None},
            'dca_pifagor': {
                'score': dca_data['score'],
                'threshold': dca_data['threshold'],
                'total': dca_data['total'],
                'available_metrics': dca_data['available_metrics'],
                'triggered': dca_data['triggered'],
                'triggered_metrics': dca_data['triggered_metrics'],
                'status': dca_data['status'],
            },
        }

    closes = [b.close for b in bars]
    last_close = closes[-1]

    alts_base, alts_upper, alts_lower = _alts_strategy_bands(bars)
    alts_u_val = _last_value(alts_upper)
    alts_signal = bool(alts_u_val is not None and last_close < alts_u_val)

    st = _safety_trade_bands(closes)
    st_mid = _last_value(st['mid'])
    st_s1 = _last_value(st['short_1'])
    st_s2 = _last_value(st['short_2'])
    st_l1 = _last_value(st['long_1'])
    st_l2 = _last_value(st['long_2'])
    st_zone = 'NEUTRAL'
    if st_s2 is not None and last_close >= st_s2:
        st_zone = 'SHORT_2'
    elif st_s1 is not None and last_close >= st_s1:
        st_zone = 'SHORT_1'
    elif st_l2 is not None and last_close <= st_l2:
        st_zone = 'BUY_2'
    elif st_l1 is not None and last_close <= st_l1:
        st_zone = 'BUY_1'

    t01 = _trader_01_bands(bars)
    t01_mid = _last_value(t01['mid'])
    t01_u1 = _last_value(t01['upper_1'])
    t01_u2 = _last_value(t01['upper_2'])
    t01_l1 = _last_value(t01['lower_1'])
    t01_l2 = _last_value(t01['lower_2'])
    t01_zone = 'NEUTRAL'
    if t01_u2 is not None and last_close >= t01_u2:
        t01_zone = 'OVERBOUGHT'
    elif t01_u1 is not None and last_close >= t01_u1:
        t01_zone = 'TAKE_PROFIT'
    elif t01_l2 is not None and last_close <= t01_l2:
        t01_zone = 'ACCUMULATE_EXTREME'
    elif t01_l1 is not None and last_close <= t01_l1:
        t01_zone = 'ACCUMULATE'

    return {
        'timeframe': timeframe,
        'bars': len(bars),
        'last_candle_at': bars[-1].ts.isoformat(),
        'close': _round_opt(last_close),
        'alts_strategy': {
            'signal': alts_signal,
            'vwma89': _round_opt(_last_value(alts_base)),
            'upper': _round_opt(alts_u_val),
            'lower': _round_opt(_last_value(alts_lower)),
        },
        'safety_trade': {
            'zone': st_zone,
            'sma12': _round_opt(st_mid),
            'short_1': _round_opt(st_s1),
            'short_2': _round_opt(st_s2),
            'long_1': _round_opt(st_l1),
            'long_2': _round_opt(st_l2),
        },
        'trader_01': {
            'zone': t01_zone,
            'vwma40': _round_opt(t01_mid),
            'upper_1': _round_opt(t01_u1),
            'upper_2': _round_opt(t01_u2),
            'lower_1': _round_opt(t01_l1),
            'lower_2': _round_opt(t01_l2),
        },
        'dca_pifagor': {
            'score': dca_data['score'],
            'threshold': dca_data['threshold'],
            'total': dca_data['total'],
            'available_metrics': dca_data['available_metrics'],
            'triggered': dca_data['triggered'],
            'triggered_metrics': dca_data['triggered_metrics'],
            'status': dca_data['status'],
        },
    }
