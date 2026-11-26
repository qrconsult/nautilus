import logging
from datetime import timedelta

from django.utils import timezone

from apps.market_data.models import Candle, DerivativesMetric, FundingHistory

logger = logging.getLogger(__name__)

TIMEFRAME_MINUTES = {'15m': 15, '1h': 60, '4h': 240, '1d': 1440}


def timeframe_delta(timeframe: str) -> timedelta:
    return timedelta(minutes=TIMEFRAME_MINUTES.get(timeframe, 60))


def closed_candle_cutoff(timeframe: str, now=None):
    """Свеча с timestamp == cutoff уже закрыта; более новые — ещё формируются."""
    now = now or timezone.now()
    return now - timeframe_delta(timeframe)


class DataQualityChecker:
    """
    Проверка данных перед принятием торгового решения.

    Принцип fail-closed: если есть ERROR, стратегия обязана вернуть HOLD.
    TradingView здесь не используется — только биржевые свечи CCXT.
    """

    @classmethod
    def check_pair(cls, pair, timeframe: str = '1h', lookback: int = 300, now=None) -> dict:
        now = now or timezone.now()
        tf = timeframe_delta(timeframe)
        cutoff = now - tf
        issues = []

        def issue(code, severity, message):
            issues.append({'code': code, 'severity': severity, 'message': message})

        bars = list(
            Candle.objects.filter(
                pair=pair, timeframe=timeframe, timestamp__lte=cutoff,
            ).order_by('-timestamp')[:lookback]
        )
        bars.reverse()

        metrics = {
            'timeframe': timeframe,
            'bars': len(bars),
            'last_closed': bars[-1].timestamp.isoformat() if bars else None,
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
            return {'ok': False, 'score': 0, 'issues': issues, 'metrics': metrics}

        last = bars[-1]
        age_minutes = max(0.0, (now - (last.timestamp + tf)).total_seconds() / 60.0)
        metrics['age_minutes'] = round(age_minutes, 1)
        max_age = max(2.0 * TIMEFRAME_MINUTES.get(timeframe, 60) + 15.0, 30.0)
        if age_minutes > max_age:
            issue(
                'STALE_CANDLES', 'ERROR',
                f'Последняя закрытая свеча {age_minutes:.0f} мин назад (лимит {max_age:.0f}).',
            )

        gaps = []
        for prev, cur in zip(bars, bars[1:]):
            delta = (cur.timestamp - prev.timestamp).total_seconds() / 3600.0
            expected = tf.total_seconds() / 3600.0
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
        for bar in bars:
            o, h, l, c = float(bar.open), float(bar.high), float(bar.low), float(bar.close)
            if h < max(o, c) or l > min(o, c) or h < l or c <= 0:
                ohlc_bad += 1
            if float(bar.volume) <= 0:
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

        metric = DerivativesMetric.objects.filter(pair=pair).order_by('-timestamp').first()
        if metric and metric.mark_price and metric.timestamp >= now - timedelta(hours=2):
            deviation = abs(float(metric.mark_price) / float(last.close) - 1.0) * 100.0
            metrics['mark_deviation_pct'] = round(deviation, 4)
            if deviation > 2.0:
                issue(
                    'MARK_DEVIATION', 'ERROR',
                    f'Mark price расходится с последней свечой на {deviation:.2f}%.',
                )
            elif deviation > 0.75:
                issue('MARK_DEVIATION', 'WARN', f'Mark price расходится на {deviation:.2f}%.')
        else:
            issue('NO_METRIC', 'WARN', 'Нет свежего mark price / funding снимка.')

        funding = FundingHistory.objects.filter(pair=pair).order_by('-timestamp').first()
        if funding:
            funding_age_h = max(0.0, (now - funding.timestamp).total_seconds() / 3600.0)
            metrics['funding_age_hours'] = round(funding_age_h, 2)
            if funding_age_h > 36.0:
                issue('STALE_FUNDING', 'ERROR', f'Funding не обновлялся {funding_age_h:.1f} ч.')
            since_7d = now - timedelta(days=7)
            metrics['funding_7d'] = FundingHistory.objects.filter(
                pair=pair, timestamp__gte=since_7d,
            ).count()
            if metrics['funding_7d'] < 15:
                issue('FUNDING_GAPS', 'WARN', f'Мало funding-точек за 7 дней: {metrics["funding_7d"]} (ожидается ~21).')
        else:
            issue('NO_FUNDING', 'WARN', 'Нет истории funding — carry-фильтр недоступен.')

        errors = sum(1 for i in issues if i['severity'] == 'ERROR')
        warnings = sum(1 for i in issues if i['severity'] == 'WARN')
        score = max(0, 100 - errors * 35 - warnings * 5)
        return {
            'ok': errors == 0,
            'score': score,
            'issues': issues,
            'metrics': metrics,
        }
