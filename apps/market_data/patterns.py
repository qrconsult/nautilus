"""Deterministic Candlestick Patterns, Chart Figures (Triangles/Flags/H&S/Double/Diamond), and 5Y Forecast Cone."""

from __future__ import annotations

import math
from typing import Sequence

TF_SECONDS = {
    '5m': 300,
    '15m': 900,
    '1h': 3600,
    '4h': 14400,
    '12h': 43200,
    '1d': 86400,
}


def _atr14(candles: Sequence[dict]) -> list[float]:
    n = len(candles)
    if n == 0:
        return []
    trs: list[float] = []
    for i, c in enumerate(candles):
        h = float(c['high'])
        l = float(c['low'])
        if i == 0:
            trs.append(max(h - l, 1e-9))
        else:
            pc = float(candles[i - 1]['close'])
            trs.append(max(h - l, abs(h - pc), abs(l - pc), 1e-9))
    out: list[float] = []
    period = 14
    running = 0.0
    for i, tr in enumerate(trs):
        running += tr
        if i >= period:
            running -= trs[i - period]
            out.append(running / period)
        else:
            out.append(running / (i + 1))
    return out


# ---------------------------------------------------------------------------
# Layer 1: Candlestick Pattern Recognition (strictly closed candles)
# ---------------------------------------------------------------------------

def detect_candlestick_patterns(candles: Sequence[dict], max_markers: int = 8) -> list[dict]:
    """Detect deterministic candlestick patterns without lookahead."""
    n = len(candles)
    if n < 3:
        return []

    found: list[dict] = []
    for i in range(2, n):
        c0 = candles[i - 2]
        c1 = candles[i - 1]
        c2 = candles[i]

        o2, h2, l2, cl2 = float(c2['open']), float(c2['high']), float(c2['low']), float(c2['close'])
        o1, h1, l1, cl1 = float(c1['open']), float(c1['high']), float(c1['low']), float(c1['close'])
        o0, cl0 = float(c0['open']), float(c0['close'])

        rng2 = max(h2 - l2, 1e-9)
        body2 = abs(cl2 - o2)
        upper_wick2 = h2 - max(o2, cl2)
        lower_wick2 = min(o2, cl2) - l2
        body1 = abs(cl1 - o1)
        rng1 = max(h1 - l1, 1e-9)

        t2 = int(c2['time'])
        pattern = None

        # 1. Morning / Evening Star (3-bar reversal)
        body0 = abs(cl0 - o0)
        rng0 = max(float(c0['high']) - float(c0['low']), 1e-9)
        if cl0 < o0 and body0 / rng0 >= 0.45 and body1 / rng1 <= 0.30 and cl2 > o2 and cl2 >= (o0 + cl0) / 2:
            pattern = ('morning_star', 'Утренняя звезда', 'LONG', '3-свечной бычий разворот')
        elif cl0 > o0 and body0 / rng0 >= 0.45 and body1 / rng1 <= 0.30 and cl2 < o2 and cl2 <= (o0 + cl0) / 2:
            pattern = ('evening_star', 'Вечерняя звезда', 'SHORT', '3-свечной медвежий разворот')

        # 2. Bullish / Bearish Engulfing
        elif cl1 < o1 and cl2 > o2 and o2 <= cl1 and cl2 >= o1 and body2 > body1 * 1.1:
            pattern = ('bullish_engulfing', 'Бычье поглощение', 'LONG', 'Тело полностью перекрыло предыдущую медвежью свечу')
        elif cl1 > o1 and cl2 < o2 and o2 >= cl1 and cl2 <= o1 and body2 > body1 * 1.1:
            pattern = ('bearish_engulfing', 'Медвежье поглощение', 'SHORT', 'Тело полностью перекрыло предыдущую бычью свечу')

        # 3. Pin Bar (Hammer / Shooting Star)
        elif body2 / rng2 <= 0.32 and lower_wick2 >= body2 * 2.1 and upper_wick2 <= rng2 * 0.25:
            pattern = ('hammer', 'Пин-бар (Молот)', 'LONG', 'Длинная нижняя тень — откуп снизу')
        elif body2 / rng2 <= 0.32 and upper_wick2 >= body2 * 2.1 and lower_wick2 <= rng2 * 0.25:
            pattern = ('shooting_star', 'Пин-бар (Падающая звезда)', 'SHORT', 'Длинная верхняя тень — давление продавцов')

        # 4. Doji (indecision)
        elif body2 / rng2 <= 0.08 and upper_wick2 >= rng2 * 0.25 and lower_wick2 >= rng2 * 0.25:
            pattern = ('doji', 'Доджи', 'NEUTRAL', 'Неопределённость — баланс покупателей и продавцов')

        # 5. Inside Bar (compression)
        elif h2 < h1 and l2 > l1 and rng2 <= rng1 * 0.72:
            side = 'LONG' if cl2 >= o2 else 'SHORT'
            pattern = ('inside_bar', 'Inside Bar', side, 'Сжатие диапазона внутри предыдущей свечи')

        if pattern:
            name, label, side, reason = pattern
            found.append({
                'time': t2,
                'name': name,
                'label': label,
                'side': side,
                'reason': reason,
                'position': 'belowBar' if side == 'LONG' else 'aboveBar',
                'shape': 'arrowUp' if side == 'LONG' else ('arrowDown' if side == 'SHORT' else 'circle'),
                'color': '#0ecb81' if side == 'LONG' else ('#f6465d' if side == 'SHORT' else '#f0b90b'),
                'text': label.split()[0],
            })

    return found[-max_markers:]


# ---------------------------------------------------------------------------
# Layer 2: Chart Figures (ATR-adaptive Swing Pivots -> Geometric Classifier)
# ---------------------------------------------------------------------------

def _find_swings(candles: Sequence[dict], atr_mult: float = 1.15) -> list[dict]:
    """ATR-adaptive ZigZag pivot detector (alternating H / L swings)."""
    n = len(candles)
    if n < 20:
        return []
    atrs = _atr14(candles)
    pivots: list[dict] = []
    trend = 0  # 1 seeking high, -1 seeking low
    ext_idx = 0
    ext_price = float(candles[0]['high'])

    for i in range(1, n):
        h = float(candles[i]['high'])
        l = float(candles[i]['low'])
        thresh = max(atrs[i] * atr_mult, float(candles[i]['close']) * 0.004)

        if trend == 0:
            if h - float(candles[0]['low']) >= thresh:
                trend = 1
                ext_idx, ext_price = i, h
            elif float(candles[0]['high']) - l >= thresh:
                trend = -1
                ext_idx, ext_price = i, l
        elif trend == 1:
            if h > ext_price:
                ext_idx, ext_price = i, h
            elif ext_price - l >= thresh:
                pivots.append({'idx': ext_idx, 'time': int(candles[ext_idx]['time']), 'price': ext_price, 'kind': 'H'})
                trend = -1
                ext_idx, ext_price = i, l
        else:
            if l < ext_price:
                ext_idx, ext_price = i, l
            elif h - ext_price >= thresh:
                pivots.append({'idx': ext_idx, 'time': int(candles[ext_idx]['time']), 'price': ext_price, 'kind': 'L'})
                trend = 1
                ext_idx, ext_price = i, h

    if trend != 0:
        pivots.append({
            'idx': ext_idx,
            'time': int(candles[ext_idx]['time']),
            'price': ext_price,
            'kind': 'H' if trend == 1 else 'L',
        })
    return pivots


def _line_value_at(p1: dict, p2: dict, idx: int) -> float:
    dx = max(p2['idx'] - p1['idx'], 1)
    return p1['price'] + (p2['price'] - p1['price']) * ((idx - p1['idx']) / dx)


def detect_chart_patterns(candles: Sequence[dict]) -> list[dict]:
    """Classify recent ATR swing pivots into actionable chart figures with boundary lines."""
    n = len(candles)
    if n < 30:
        return []
    pivots = _find_swings(candles)
    if len(pivots) < 4:
        return []

    last_c = candles[-1]
    last_idx = n - 1
    last_time = int(last_c['time'])
    last_close = float(last_c['close'])
    patterns: list[dict] = []

    recent = pivots[-7:]
    highs = [p for p in recent if p['kind'] == 'H']
    lows = [p for p in recent if p['kind'] == 'L']

    # 1. Head & Shoulders / Inverse H&S (3 highs or 3 lows)
    if len(highs) >= 3 and len(lows) >= 2:
        h1, h2, h3 = highs[-3], highs[-2], highs[-1]
        l1, l2 = lows[-2], lows[-1]
        shoulders_sym = abs(h1['price'] - h3['price']) / max(h2['price'], 1e-9) <= 0.035
        head_higher = h2['price'] > max(h1['price'], h3['price']) * 1.015
        if shoulders_sym and head_higher:
            neck_now = _line_value_at(l1, l2, last_idx)
            height = max(h2['price'] - neck_now, last_close * 0.01)
            status = 'breakout_down' if last_close < neck_now else 'forming'
            patterns.append({
                'name': 'head_and_shoulders',
                'label': 'Голова и плечи (H&S)',
                'side': 'SHORT',
                'status': status,
                'target_price': round(neck_now - height, 4),
                'invalidation_price': round(h3['price'], 4),
                'lines': [
                    [{'time': l1['time'], 'value': round(l1['price'], 4)}, {'time': last_time, 'value': round(neck_now, 4)}],
                    [{'time': h1['time'], 'value': round(h1['price'], 4)}, {'time': h2['time'], 'value': round(h2['price'], 4)}, {'time': h3['time'], 'value': round(h3['price'], 4)}],
                ],
            })

    if len(lows) >= 3 and len(highs) >= 2:
        l1, l2, l3 = lows[-3], lows[-2], lows[-1]
        h1, h2 = highs[-2], highs[-1]
        shoulders_sym = abs(l1['price'] - l3['price']) / max(l2['price'], 1e-9) <= 0.035
        head_lower = l2['price'] < min(l1['price'], l3['price']) * 0.985
        if shoulders_sym and head_lower:
            neck_now = _line_value_at(h1, h2, last_idx)
            height = max(neck_now - l2['price'], last_close * 0.01)
            status = 'breakout_up' if last_close > neck_now else 'forming'
            patterns.append({
                'name': 'inverse_head_and_shoulders',
                'label': 'Перевёрнутая H&S',
                'side': 'LONG',
                'status': status,
                'target_price': round(neck_now + height, 4),
                'invalidation_price': round(l3['price'], 4),
                'lines': [
                    [{'time': h1['time'], 'value': round(h1['price'], 4)}, {'time': last_time, 'value': round(neck_now, 4)}],
                    [{'time': l1['time'], 'value': round(l1['price'], 4)}, {'time': l2['time'], 'value': round(l2['price'], 4)}, {'time': l3['time'], 'value': round(l3['price'], 4)}],
                ],
            })

    # 2. Diamond (expanding range then contracting range across 6+ pivots)
    if len(highs) >= 3 and len(lows) >= 3:
        h1, h2, h3 = highs[-3], highs[-2], highs[-1]
        l1, l2, l3 = lows[-3], lows[-2], lows[-1]
        if h2['price'] > h1['price'] and h3['price'] < h2['price'] and l2['price'] < l1['price'] and l3['price'] > l2['price']:
            height = h2['price'] - l2['price']
            side = 'LONG' if last_close >= (h3['price'] + l3['price']) / 2 else 'SHORT'
            status = 'breakout_up' if last_close > h3['price'] else ('breakout_down' if last_close < l3['price'] else 'forming')
            target = (h3['price'] + height * 0.8) if side == 'LONG' else (l3['price'] - height * 0.8)
            inv = l3['price'] if side == 'LONG' else h3['price']
            patterns.append({
                'name': 'diamond',
                'label': 'Алмаз (Diamond)',
                'side': side,
                'status': status,
                'target_price': round(target, 4),
                'invalidation_price': round(inv, 4),
                'lines': [
                    [{'time': h1['time'], 'value': round(h1['price'], 4)}, {'time': h2['time'], 'value': round(h2['price'], 4)}, {'time': h3['time'], 'value': round(h3['price'], 4)}],
                    [{'time': l1['time'], 'value': round(l1['price'], 4)}, {'time': l2['time'], 'value': round(l2['price'], 4)}, {'time': l3['time'], 'value': round(l3['price'], 4)}],
                ],
            })

    # 3. Triangles / Wedges & Double Top / Bottom (2+ highs and 2+ lows)
    if len(highs) >= 2 and len(lows) >= 2:
        h1, h2 = highs[-2], highs[-1]
        l1, l2 = lows[-2], lows[-1]
        h_slope = (h2['price'] - h1['price']) / max(h1['price'], 1e-9)
        l_slope = (l2['price'] - l1['price']) / max(l1['price'], 1e-9)
        upper_now = _line_value_at(h1, h2, last_idx)
        lower_now = _line_value_at(l1, l2, last_idx)
        height = max(abs(h1['price'] - l1['price']), last_close * 0.01)

        # Double Top / Double Bottom
        if abs(h_slope) <= 0.012 and l2['price'] < h1['price'] * 0.97:
            neck = l1['price'] if l1['idx'] > h1['idx'] else l2['price']
            status = 'breakout_down' if last_close < neck else 'forming'
            patterns.append({
                'name': 'double_top',
                'label': 'Двойная вершина',
                'side': 'SHORT',
                'status': status,
                'target_price': round(neck - abs(h1['price'] - neck), 4),
                'invalidation_price': round(max(h1['price'], h2['price']), 4),
                'lines': [
                    [{'time': h1['time'], 'value': round(h1['price'], 4)}, {'time': h2['time'], 'value': round(h2['price'], 4)}],
                ],
            })
        elif abs(l_slope) <= 0.012 and h2['price'] > l1['price'] * 1.03:
            neck = h1['price'] if h1['idx'] > l1['idx'] else h2['price']
            status = 'breakout_up' if last_close > neck else 'forming'
            patterns.append({
                'name': 'double_bottom',
                'label': 'Двойное дно',
                'side': 'LONG',
                'status': status,
                'target_price': round(neck + abs(neck - l1['price']), 4),
                'invalidation_price': round(min(l1['price'], l2['price']), 4),
                'lines': [
                    [{'time': l1['time'], 'value': round(l1['price'], 4)}, {'time': l2['time'], 'value': round(l2['price'], 4)}],
                ],
            })

        # Converging Triangles (Symmetrical, Ascending, Descending)
        if h_slope < -0.005 and l_slope > 0.005 and upper_now > lower_now:
            status = 'breakout_up' if last_close > upper_now else ('breakout_down' if last_close < lower_now else 'forming')
            side = 'LONG' if status == 'breakout_up' else ('SHORT' if status == 'breakout_down' else ('LONG' if last_close >= (upper_now + lower_now) / 2 else 'SHORT'))
            patterns.append({
                'name': 'symmetrical_triangle',
                'label': 'Симметричный треугольник',
                'side': side,
                'status': status,
                'target_price': round(upper_now + height * 0.75 if side == 'LONG' else lower_now - height * 0.75, 4),
                'invalidation_price': round(lower_now if side == 'LONG' else upper_now, 4),
                'lines': [
                    [{'time': h1['time'], 'value': round(h1['price'], 4)}, {'time': last_time, 'value': round(upper_now, 4)}],
                    [{'time': l1['time'], 'value': round(l1['price'], 4)}, {'time': last_time, 'value': round(lower_now, 4)}],
                ],
            })
        elif abs(h_slope) <= 0.008 and l_slope > 0.008 and upper_now > lower_now:
            status = 'breakout_up' if last_close > upper_now else 'forming'
            patterns.append({
                'name': 'ascending_triangle',
                'label': 'Восходящий треугольник',
                'side': 'LONG',
                'status': status,
                'target_price': round(upper_now + height * 0.8, 4),
                'invalidation_price': round(lower_now, 4),
                'lines': [
                    [{'time': h1['time'], 'value': round(h1['price'], 4)}, {'time': last_time, 'value': round(upper_now, 4)}],
                    [{'time': l1['time'], 'value': round(l1['price'], 4)}, {'time': last_time, 'value': round(lower_now, 4)}],
                ],
            })
        elif h_slope < -0.008 and abs(l_slope) <= 0.008 and upper_now > lower_now:
            status = 'breakout_down' if last_close < lower_now else 'forming'
            patterns.append({
                'name': 'descending_triangle',
                'label': 'Нисходящий треугольник',
                'side': 'SHORT',
                'status': status,
                'target_price': round(lower_now - height * 0.8, 4),
                'invalidation_price': round(upper_now, 4),
                'lines': [
                    [{'time': h1['time'], 'value': round(h1['price'], 4)}, {'time': last_time, 'value': round(upper_now, 4)}],
                    [{'time': l1['time'], 'value': round(l1['price'], 4)}, {'time': last_time, 'value': round(lower_now, 4)}],
                ],
            })
        # Bull / Bear Flag (parallel counter-trend channel after strong impulse)
        elif abs(h_slope - l_slope) <= 0.015 and abs(h_slope) >= 0.006 and upper_now > lower_now:
            pole_start_idx = max(0, min(h1['idx'], l1['idx']) - 15)
            pole_move = (float(candles[min(h1['idx'], l1['idx'])]['close']) - float(candles[pole_start_idx]['close'])) / max(float(candles[pole_start_idx]['close']), 1e-9)
            if pole_move > 0.04 and h_slope < 0:
                status = 'breakout_up' if last_close > upper_now else 'forming'
                patterns.append({
                    'name': 'bull_flag',
                    'label': 'Бычий флаг',
                    'side': 'LONG',
                    'status': status,
                    'target_price': round(upper_now * (1.0 + min(abs(pole_move), 0.15)), 4),
                    'invalidation_price': round(lower_now, 4),
                    'lines': [
                        [{'time': h1['time'], 'value': round(h1['price'], 4)}, {'time': last_time, 'value': round(upper_now, 4)}],
                        [{'time': l1['time'], 'value': round(l1['price'], 4)}, {'time': last_time, 'value': round(lower_now, 4)}],
                    ],
                })
            elif pole_move < -0.04 and h_slope > 0:
                status = 'breakout_down' if last_close < lower_now else 'forming'
                patterns.append({
                    'name': 'bear_flag',
                    'label': 'Медвежий флаг',
                    'side': 'SHORT',
                    'status': status,
                    'target_price': round(lower_now * (1.0 - min(abs(pole_move), 0.15)), 4),
                    'invalidation_price': round(upper_now, 4),
                    'lines': [
                        [{'time': h1['time'], 'value': round(h1['price'], 4)}, {'time': last_time, 'value': round(upper_now, 4)}],
                        [{'time': l1['time'], 'value': round(l1['price'], 4)}, {'time': last_time, 'value': round(lower_now, 4)}],
                    ],
                })

    # Deduplicate by name and return top 2 strongest figures
    seen: set[str] = set()
    unique: list[dict] = []
    for p in patterns:
        if p['name'] not in seen:
            seen.add(p['name'])
            unique.append(p)
    return unique[:2]


# ---------------------------------------------------------------------------
# Layer 3: 5Y Empirical Forecast Cone (Analog Fan Chart: P10 / P25 / P50 / P75 / P90)
# ---------------------------------------------------------------------------

def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


def _load_history_closes(pair, timeframe: str, fallback_candles: Sequence[dict]) -> list[float]:
    """Load deep historical closes for the same symbol across local DB (e.g. 5Y Research BINANCE_VISION)."""
    closes: list[float] = []
    if pair is not None:
        try:
            from apps.exchanges.models import TradingPair
            from apps.market_data.models import Candle

            same_symbol_ids = list(
                TradingPair.objects.filter(symbol=pair.symbol).values_list('id', flat=True)
            )
            # Prefer pair with the richest history for this timeframe
            best_pid = pair.id
            best_cnt = 0
            for pid in same_symbol_ids:
                cnt = Candle.objects.filter(pair_id=pid, timeframe=timeframe).count()
                if cnt > best_cnt:
                    best_cnt = cnt
                    best_pid = pid
            if best_cnt >= 60:
                qs = (
                    Candle.objects.filter(pair_id=best_pid, timeframe=timeframe)
                    .order_by('-timestamp')
                    .values_list('close', flat=True)[:12000]
                )
                closes = [float(x) for x in reversed(list(qs)) if x and float(x) > 0]
        except Exception:
            closes = []

    if len(closes) < 60:
        closes = [float(c['close']) for c in fallback_candles if float(c.get('close') or 0) > 0]
    return closes


def compute_forecast_cone(
    pair,
    candles: Sequence[dict],
    timeframe: str = '4h',
    horizons_hours: tuple[int, ...] = (24, 48, 72),
    window_bars: int = 12,
    top_n: int = 25,
) -> dict:
    """Compute empirical probability cone (+24h/+48h/+72h) from closest non-overlapping 5Y analogs."""
    if not candles or len(candles) < window_bars + 2:
        return {'available': False, 'sample_size': 0, 'points': [], 'summary_line': ''}

    tf_sec = TF_SECONDS.get(timeframe, 14400)
    horizon_bars = [max(1, int(round((h * 3600) / tf_sec))) for h in horizons_hours]
    max_h = max(horizon_bars)

    cur_closes = [float(c['close']) for c in candles[-(window_bars + 1):] if float(c.get('close') or 0) > 0]
    if len(cur_closes) < window_bars + 1:
        return {'available': False, 'sample_size': 0, 'points': [], 'summary_line': ''}

    cur_price = cur_closes[-1]
    last_time = int(candles[-1]['time'])
    cur_vec = [math.log(cur_closes[i] / cur_closes[i - 1]) for i in range(1, len(cur_closes))]
    cur_norm = math.sqrt(sum(v * v for v in cur_vec)) or 1e-9
    cur_unit = [v / cur_norm for v in cur_vec]

    hist_closes = _load_history_closes(pair, timeframe, candles)
    total = len(hist_closes)
    # Exclude the most recent window + max_h to strictly prevent lookahead / self-match
    max_start = total - window_bars - max_h - 2
    if max_start <= window_bars:
        return {'available': False, 'sample_size': 0, 'points': [], 'summary_line': ''}

    # Precompute log returns
    rets = [math.log(hist_closes[i] / hist_closes[i - 1]) for i in range(1, total)]
    step = 2 if total > 3000 else 1

    scored: list[tuple[float, int]] = []
    for idx in range(0, max_start, step):
        seg = rets[idx : idx + window_bars]
        norm = math.sqrt(sum(v * v for v in seg))
        if norm <= 1e-9:
            continue
        # Cosine distance (1 - dot)
        dot = sum(a * (b / norm) for a, b in zip(cur_unit, seg))
        dist = 1.0 - dot
        scored.append((dist, idx + window_bars))

    scored.sort(key=lambda x: x[0])

    # Select non-overlapping independent analogs (min separation >= window_bars)
    chosen_ends: list[int] = []
    for _, end_idx in scored:
        if all(abs(end_idx - prev) >= window_bars for prev in chosen_ends):
            chosen_ends.append(end_idx)
            if len(chosen_ends) >= top_n:
                break

    if len(chosen_ends) < 5:
        return {'available': False, 'sample_size': len(chosen_ends), 'points': [], 'summary_line': ''}

    points: list[dict] = [
        {
            'time': last_time,
            'horizon_h': 0,
            'p10': round(cur_price, 4),
            'p25': round(cur_price, 4),
            'p50': round(cur_price, 4),
            'p75': round(cur_price, 4),
            'p90': round(cur_price, 4),
        }
    ]
    bull_48_hits = 0
    bull_48_total = 0

    for h_hours, h_bars in zip(horizons_hours, horizon_bars):
        fwd_returns: list[float] = []
        for end_idx in chosen_ends:
            base_p = hist_closes[end_idx]
            fut_p = hist_closes[end_idx + h_bars]
            if base_p > 0 and fut_p > 0:
                fwd_returns.append((fut_p - base_p) / base_p)
        if not fwd_returns:
            continue
        fwd_returns.sort()
        if h_hours == 48 or (48 not in horizons_hours and h_hours == horizons_hours[-1]):
            bull_48_hits = sum(1 for r in fwd_returns if r > 0)
            bull_48_total = len(fwd_returns)
        points.append({
            'time': last_time + h_hours * 3600,
            'horizon_h': h_hours,
            'p10': round(cur_price * (1.0 + _percentile(fwd_returns, 10)), 4),
            'p25': round(cur_price * (1.0 + _percentile(fwd_returns, 25)), 4),
            'p50': round(cur_price * (1.0 + _percentile(fwd_returns, 50)), 4),
            'p75': round(cur_price * (1.0 + _percentile(fwd_returns, 75)), 4),
            'p90': round(cur_price * (1.0 + _percentile(fwd_returns, 90)), 4),
        })

    bull_prob = round((bull_48_hits / bull_48_total) * 100.0, 1) if bull_48_total else 50.0
    p48 = next((p for p in points if p['horizon_h'] == 48), points[-1])
    summary = (
        f"Конус 5Y ({len(chosen_ends)} аналогов, +48ч): медиана {p48['p50']}, "
        f"коридор P25–P75 [{p48['p25']}..{p48['p75']}], рост в {bull_prob}% случаев."
    )

    return {
        'available': True,
        'sample_size': len(chosen_ends),
        'history_bars': total,
        'bull_prob_pct': bull_prob,
        'current_price': round(cur_price, 4),
        'points': points,
        'summary_line': summary,
    }
