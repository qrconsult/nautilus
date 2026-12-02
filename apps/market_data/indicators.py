import logging
import math
from typing import Iterable

from apps.exchanges.models import TradingPair
from apps.market_data.models import Candle, DerivativesMetric
from apps.market_data.quality import average_true_range_pct, closed_candle_cutoff
from apps.market_data.services import CryptoCollector
from apps.strategies.backtest import Bar, _ema, _rsi, _supertrend, _wavetrend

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

    safe_limit = max(50, min(int(limit), 500))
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
                limit=min(safe_limit, 300),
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

        if 'patterns' in requested:
            pattern_markers = detect_candlestick_patterns(candle_rows)
        if 'figures' in requested:
            chart_patterns = detect_chart_patterns(candle_rows)
        if 'forecast_cone' in requested:
            forecast_cone = compute_forecast_cone(pair, candle_rows, timeframe=timeframe)
        if 'macro_forecast_cone' in requested:
            try:
                from apps.decision.macro_analogs import MacroAnalogService
                macro_forecast_cone = MacroAnalogService.build_scenario_cone(pair, multi_factor=True)
            except Exception:
                pass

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
        'last_bar_ts': last_ts,
    }


def _last_value(series: list[float | int | None]) -> float | int | None:
    """Последнее непустое значение ряда или None."""
    for value in reversed(series):
        if value is not None:
            return value
    return None


def indicator_snapshot(pair: TradingPair, timeframe: str = '4h', now=None) -> dict:
    """Последние значения индикаторов на закрытых свечах. now — точка отсечения."""
    cutoff = closed_candle_cutoff(timeframe, now=now)
    rows = list(
        Candle.objects.filter(
            pair=pair,
            timeframe=timeframe,
            timestamp__lte=cutoff,
        ).order_by('-timestamp')[:350]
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
