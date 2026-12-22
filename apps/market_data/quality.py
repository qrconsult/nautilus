import logging
import threading
from contextlib import contextmanager
from datetime import timedelta

from django.db.models import FloatField, OuterRef, Subquery
from django.db.models.functions import Cast
from django.utils import timezone

from apps.exchanges.models import TradingPair
from apps.market_data.models import Candle, DerivativesMetric, FundingHistory

logger = logging.getLogger(__name__)

TIMEFRAME_MINUTES = {'5m': 5, '15m': 15, '1h': 60, '4h': 240, '12h': 720, '1d': 1440}
_EVAL_LOCAL = threading.local()


def _active_cache() -> dict | None:
    stack = getattr(_EVAL_LOCAL, 'stack', None)
    return stack[-1] if stack else None


@contextmanager
def evaluation_cache():
    """Per-request/per-scan thread-local cache for candle tuples, quality checks, and metrics."""
    stack = getattr(_EVAL_LOCAL, 'stack', None)
    if stack is None:
        stack = []
        _EVAL_LOCAL.stack = stack
    cache = {
        'candles': {},
        'quality': {},
        'metrics': {},
        'funding': {},
    }
    stack.append(cache)
    try:
        yield cache
    finally:
        stack.pop()


def fetch_closed_candles_tuples(pair, timeframe: str, lookback: int = 260, cutoff=None) -> list[tuple]:
    """Return oldest-first list of (ts, open, high, low, close, volume) floats without ORM/Decimal overhead."""
    pair_id = getattr(pair, 'id', None)
    cache = _active_cache()
    is_closed = cutoff is not None
    need = int(lookback or 260)
    fetch_limit = max(need, 300) if (cache is not None and pair_id is not None) else need

    if cache is not None and pair_id is not None:
        key = (pair_id, timeframe, is_closed)
        hit = cache['candles'].get(key)
        if hit is not None and len(hit) >= need:
            return hit[-need:] if len(hit) > need else hit
        if hit is not None and cache.get('candles_exhausted', set()) and key in cache['candles_exhausted']:
            return hit

    qs = Candle.objects.filter(pair=pair, timeframe=timeframe)
    if cutoff is not None:
        qs = qs.filter(timestamp__lte=cutoff)
    rows = list(
        qs.order_by('-timestamp')
        .values_list(
            'timestamp',
            Cast('open', FloatField()),
            Cast('high', FloatField()),
            Cast('low', FloatField()),
            Cast('close', FloatField()),
            Cast('volume', FloatField()),
        )[:fetch_limit]
    )
    rows.reverse()
    out = [(ts, float(o), float(h), float(l), float(c), float(v)) for ts, o, h, l, c, v in rows]
    if cache is not None and pair_id is not None:
        key = (pair_id, timeframe, is_closed)
        cache['candles'][key] = out
        if len(out) < fetch_limit:
            cache.setdefault('candles_exhausted', set()).add(key)
    return out[-need:] if len(out) > need else out


def fetch_latest_metric(pair):
    """Fetch latest DerivativesMetric, reusing per-request cache when active."""
    pair_id = getattr(pair, 'id', None)
    cache = _active_cache()
    if cache is not None and pair_id is not None and pair_id in cache['metrics']:
        return cache['metrics'][pair_id]
    metric = DerivativesMetric.objects.filter(pair=pair).order_by('-timestamp').first()
    if cache is not None and pair_id is not None:
        cache['metrics'][pair_id] = metric
    return metric


def timeframe_delta(timeframe: str) -> timedelta:
    return timedelta(minutes=TIMEFRAME_MINUTES.get(timeframe, 60))


def closed_candle_cutoff(timeframe: str, now=None):
    """Свеча с timestamp == cutoff уже закрыта; более новые — ещё формируются."""
    now = now or timezone.now()
    return now - timeframe_delta(timeframe)


def average_true_range_pct(bars, period: int = 14) -> float | None:
    """Средний истинный диапазон в процентах от цены закрытия.

    Нужен, чтобы отличать нормальный ход цены от битых данных: на 1d между
    закрытием свечи и текущим моментом проходит до суток, и расхождение
    mark price со свечой в 2–3% — обычное дело, а не поломка.
    """
    if len(bars) < period + 1:
        return None
    ranges: list[float] = []
    for prev, cur in zip(bars[-(period + 1):-1], bars[-period:]):
        _, _open, high, low, close, _volume = cur
        prev_close = prev[4]
        if close <= 0:
            continue
        true_range = max(high - low, abs(high - prev_close), abs(low - prev_close))
        ranges.append(true_range / close * 100.0)
    if not ranges:
        return None
    return sum(ranges) / len(ranges)


class DataQualityChecker:
    """
    Проверка данных перед принятием торгового решения.

    Принцип fail-closed: если есть ERROR, стратегия обязана вернуть HOLD.
    TradingView здесь не используется — только биржевые свечи CCXT.
    """

    @classmethod
    def check_pair(cls, pair, timeframe: str = '1h', lookback: int = 300, now=None) -> dict:
        pair_id = getattr(pair, 'id', None)
        cache = _active_cache() if now is None else None
        if cache is not None and pair_id is not None:
            q_hit = cache['quality'].get((pair_id, timeframe, int(lookback)))
            if q_hit is not None:
                return q_hit

        now = now or timezone.now()
        tf = timeframe_delta(timeframe)
        cutoff = now - tf
        issues = []

        def issue(code, severity, message):
            issues.append({'code': code, 'severity': severity, 'message': message})

        bars = fetch_closed_candles_tuples(pair, timeframe, lookback=lookback, cutoff=cutoff)

        metrics = {
            'timeframe': timeframe,
            'bars': len(bars),
            'last_closed': bars[-1][0].isoformat() if bars else None,
            'age_minutes': None,
            'gaps': 0,
            'max_gap_hours': 0.0,
            'ohlc_violations': 0,
            'zero_volume_pct': 0.0,
            'max_abs_return_pct': 0.0,
            'mark_deviation_pct': None,
            'funding_age_hours': None,
            'funding_7d': 0,
        }

        if not bars:
            issue('NO_CANDLES', 'ERROR', f'Нет закрытых свечей {timeframe}.')
            res = {'ok': False, 'score': 0, 'issues': issues, 'metrics': metrics}
            if cache is not None and pair_id is not None:
                cache['quality'][(pair_id, timeframe, int(lookback))] = res
            return res

        last_ts, _, _, _, last_close, _ = bars[-1]
        age_minutes = max(0.0, (now - (last_ts + tf)).total_seconds() / 60.0)
        metrics['age_minutes'] = round(age_minutes, 1)
        max_age = max(2.0 * TIMEFRAME_MINUTES.get(timeframe, 60) + 15.0, 30.0)
        if age_minutes > max_age:
            issue(
                'STALE_CANDLES', 'ERROR',
                f'Последняя закрытая свеча {age_minutes:.0f} мин назад (лимит {max_age:.0f}).',
            )

        gaps = []
        expected = tf.total_seconds() / 3600.0
        for prev, cur in zip(bars, bars[1:]):
            delta = (cur[0] - prev[0]).total_seconds() / 3600.0
            if delta > expected * 1.5:
                gaps.append(delta)
        metrics['gaps'] = len(gaps)
        metrics['max_gap_hours'] = round(max(gaps), 2) if gaps else 0.0
        if gaps:
            severity = 'ERROR' if len(gaps) > 1 or max(gaps) > expected * 6 else 'WARN'
            issue(
                'GAPS', severity,
                f'Пропуски в свечах: {len(gaps)}, максимальный {max(gaps):.1f} ч.',
            )

        ohlc_bad = 0
        zero_volume = 0
        max_abs_return = 0.0
        for _, o, h, l, c, v in bars:
            if h < max(o, c) or l > min(o, c) or h < l or c <= 0:
                ohlc_bad += 1
            if v <= 0:
                zero_volume += 1
            if o > 0:
                max_abs_return = max(max_abs_return, abs(c / o - 1.0) * 100.0)
        metrics['ohlc_violations'] = ohlc_bad
        metrics['zero_volume_pct'] = round(zero_volume / len(bars) * 100.0, 2)
        metrics['max_abs_return_pct'] = round(max_abs_return, 2)
        if ohlc_bad:
            issue('BAD_OHLC', 'ERROR', f'Некорректные OHLC в {ohlc_bad} свечах.')
        if metrics['zero_volume_pct'] > 10.0:
            issue('ZERO_VOLUME', 'WARN', f'Нулевой объём в {metrics["zero_volume_pct"]:.0f}% свечей.')
        if max_abs_return > 20.0:
            issue('EXTREME_RETURN', 'WARN', f'Аномальный бар: {max_abs_return:.1f}% за {timeframe}.')

        metric = fetch_latest_metric(pair)
        atr_pct = average_true_range_pct(bars)
        metrics['atr_pct'] = round(atr_pct, 3) if atr_pct is not None else None
        # Порог расхождения mark price с последней закрытой свечой зависит от
        # волатильности инструмента. Фиксированные 2% годятся для 1h, где между
        # закрытием свечи и текущим моментом проходит около часа. На 1d и 12h
        # этот разрыв — до суток, и нормальный тренд легко даёт 2–3%: проверка
        # блокировала стратегию на ровном месте. На 1h ATR обычно ~1%, поэтому
        # порог остаётся прежним.
        deviation_limit = 2.0
        if atr_pct is not None:
            deviation_limit = min(15.0, max(2.0, 1.5 * atr_pct))
        warn_limit = max(0.75, deviation_limit / 2.5)
        metrics['mark_deviation_limit_pct'] = round(deviation_limit, 2)
        if metric and metric.mark_price and metric.timestamp >= now - timedelta(hours=2) and last_close > 0:
            deviation = abs(float(metric.mark_price) / last_close - 1.0) * 100.0
            metrics['mark_deviation_pct'] = round(deviation, 4)
            if deviation > deviation_limit:
                issue(
                    'MARK_DEVIATION', 'ERROR',
                    f'Mark price расходится с последней свечой на {deviation:.2f}% '
                    f'(допустимо {deviation_limit:.2f}%).',
                )
            elif deviation > warn_limit:
                issue(
                    'MARK_DEVIATION', 'WARN',
                    f'Mark price расходится на {deviation:.2f}% '
                    f'(допустимо {deviation_limit:.2f}%).',
                )
        else:
            issue('NO_METRIC', 'WARN', 'Нет свежего mark price / funding снимка.')

        funding_info = None
        if cache is not None and pair_id is not None and pair_id in cache['funding']:
            funding_info = cache['funding'][pair_id]
        else:
            funding = FundingHistory.objects.filter(pair=pair).order_by('-timestamp').values_list('timestamp', flat=True).first()
            if funding is not None:
                since_7d = now - timedelta(days=7)
                cnt_7d = FundingHistory.objects.filter(pair=pair, timestamp__gte=since_7d).count()
                funding_info = (funding, cnt_7d)
            if cache is not None and pair_id is not None:
                cache['funding'][pair_id] = funding_info

        if funding_info is not None:
            funding_ts, cnt_7d = funding_info
            funding_age_h = max(0.0, (now - funding_ts).total_seconds() / 3600.0)
            metrics['funding_age_hours'] = round(funding_age_h, 2)
            if funding_age_h > 36.0:
                issue('STALE_FUNDING', 'ERROR', f'Funding не обновлялся {funding_age_h:.1f} ч.')
            metrics['funding_7d'] = cnt_7d
            if metrics['funding_7d'] < 15:
                issue('FUNDING_GAPS', 'WARN', f'Мало funding-точек за 7 дней: {metrics["funding_7d"]} (ожидается ~21).')
        else:
            issue('NO_FUNDING', 'WARN', 'Нет истории funding — carry-фильтр недоступен.')

        errors = sum(1 for i in issues if i['severity'] == 'ERROR')
        warnings = sum(1 for i in issues if i['severity'] == 'WARN')
        score = max(0, 100 - errors * 35 - warnings * 5)
        res = {
            'ok': errors == 0,
            'score': score,
            'issues': issues,
            'metrics': metrics,
        }
        if cache is not None and pair_id is not None:
            cache['quality'][(pair_id, timeframe, int(lookback))] = res
        return res


def fetch_latest_metrics_for_pairs(pairs) -> dict[int, DerivativesMetric]:
    """Batch-fetch the latest DerivativesMetric per pair in <= 2 portable SQL queries."""
    pair_ids = list({
        pid for pid in (getattr(p, 'id', p) for p in pairs)
        if pid is not None
    })
    if not pair_ids:
        return {}
    latest_subq = Subquery(
        DerivativesMetric.objects.filter(pair_id=OuterRef('pk'))
        .order_by('-timestamp', '-id')
        .values('id')[:1]
    )
    metric_ids = [
        mid
        for mid in (
            TradingPair.objects.filter(id__in=pair_ids)
            .annotate(latest_metric_id=latest_subq)
            .values_list('latest_metric_id', flat=True)
        )
        if mid is not None
    ]
    if not metric_ids:
        return {}
    return {
        metric.pair_id: metric
        for metric in DerivativesMetric.objects.filter(id__in=metric_ids)
    }
