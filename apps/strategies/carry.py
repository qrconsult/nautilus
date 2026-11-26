import logging
import statistics
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from apps.exchanges.models import TradingPair
from apps.market_data.models import CarrySnapshot, DerivativesMetric, FundingHistory

logger = logging.getLogger(__name__)


class CarryAnalyzer:
    """
    Carry Radar: сколько реально платит funding после комиссий и деления
    капитала между spot- и perp-ногой.

    Сканер считает carry после комиссий и деления капитала между ногами.
    Исполнение PAPER реализовано отдельно в ``carry_execution.CarryEngine``;
    сканер остаётся независимой проверкой "платит ли funding после издержек".
    """

    TAKER_FEE = 0.0005       # 0.05% на сторону
    SLIPPAGE = 0.0002        # 2 bps на сторону
    REBALANCES_PER_YEAR = 12 # консервативно: один ребаланс в месяц
    DEFAULT_CAPITAL_SPLIT = 50.0  # % капитала в perp-ноге
    MIN_SAMPLE_DAYS = 7.0

    @staticmethod
    def periods_per_year(interval_hours: int) -> float:
        return 365.0 * 24.0 / max(1, int(interval_hours or 8))

    @classmethod
    def _series(cls, pair: TradingPair, days: int = 30, now=None) -> list[dict]:
        now = now or timezone.now()
        since = now - timedelta(days=days)
        history = list(
            FundingHistory.objects.filter(pair=pair, timestamp__gte=since)
            .order_by('timestamp')
            .values('timestamp', 'rate', 'interval_hours')
        )
        if history:
            return [
                {
                    'timestamp': row['timestamp'],
                    'rate': float(row['rate']),
                    'interval_hours': int(row['interval_hours'] or 8),
                }
                for row in history
            ]

        # Fallback: 5-минутные снимки. Дедуплицируем по расчётной границе,
        # иначе один и тот же funding учитывается сотни раз.
        metrics = list(
            DerivativesMetric.objects.filter(pair=pair, timestamp__gte=since)
            .order_by('timestamp')
            .values('timestamp', 'funding_rate', 'next_funding_time')
        )
        deduped = {}
        for row in metrics:
            key = row['next_funding_time'] or row['timestamp'].replace(minute=0, second=0, microsecond=0)
            deduped[key] = row
        result = []
        previous_ts = None
        for key, row in sorted(deduped.items()):
            interval = 8
            if previous_ts is not None:
                delta_hours = (key - previous_ts).total_seconds() / 3600.0
                if 1 <= delta_hours <= 24:
                    interval = int(round(delta_hours))
            result.append({
                'timestamp': key,
                'rate': float(row['funding_rate'] or 0),
                'interval_hours': interval,
            })
            previous_ts = key
        return result

    @classmethod
    def analyze_pair(
        cls,
        pair: TradingPair,
        now=None,
        capital_split_pct: float = DEFAULT_CAPITAL_SPLIT,
        min_net_apr_pct: float = 5.0,
        days: int = 30,
    ) -> dict:
        now = now or timezone.now()
        series = cls._series(pair, days=days, now=now)
        latest_metric = DerivativesMetric.objects.filter(pair=pair).order_by('-timestamp').first()

        if series:
            latest = series[-1]
            latest_rate = latest['rate']
            interval_hours = latest['interval_hours']
            rates = [p['rate'] for p in series]
            sample_days = max(0.0, (series[-1]['timestamp'] - series[0]['timestamp']).total_seconds() / 86400.0)
            negative_share = 100.0 * sum(1 for r in rates if r < 0) / len(rates)
        elif latest_metric:
            latest_rate = float(latest_metric.funding_rate or 0)
            interval_hours = 8
            rates = [latest_rate]
            sample_days = 0.0
            negative_share = 100.0 if latest_rate < 0 else 0.0
        else:
            return {
                'pair': pair.symbol,
                'error': 'Нет данных funding. Запустите sync_history.',
                'is_actionable': False,
            }

        periods = cls.periods_per_year(interval_hours)
        current_apr = latest_rate * periods * 100.0
        average_apr = statistics.fmean(rates) * periods * 100.0
        split = max(0.0, min(100.0, float(capital_split_pct))) / 100.0

        round_trip_cost_pct = 2.0 * (cls.TAKER_FEE + cls.SLIPPAGE) * 100.0
        fee_drag_pct = round_trip_cost_pct * cls.REBALANCES_PER_YEAR
        net_apr = average_apr * split - fee_drag_pct

        breakeven_days = None
        # Only the capital allocated to the perp leg earns funding; using the
        # full balance would understate how long fees take to recover.
        gross_daily = average_apr * split / 365.0
        if gross_daily > 0:
            breakeven_days = round_trip_cost_pct / gross_daily

        actionable = (
            net_apr >= float(min_net_apr_pct)
            and average_apr > 0
            and sample_days >= cls.MIN_SAMPLE_DAYS
        )

        notes = []
        if average_apr <= 0:
            notes.append("Средний funding отрицательный — short-perp carry убыточен.")
        if sample_days < cls.MIN_SAMPLE_DAYS:
            notes.append(f"Мало истории: {sample_days:.1f} дн. (нужно >={cls.MIN_SAMPLE_DAYS:.0f}).")
        if breakeven_days is not None:
            notes.append(f"Комиссии отбиваются за ~{breakeven_days:.1f} дн.")
        if net_apr < float(min_net_apr_pct):
            notes.append(f"Net APR {net_apr:.2f}% ниже порога {float(min_net_apr_pct):.2f}%.")

        return {
            'pair': pair.symbol,
            'timestamp': now,
            'funding_rate': latest_rate,
            'interval_hours': interval_hours,
            'current_apr_pct': round(current_apr, 4),
            'gross_apr_pct': round(current_apr, 4),
            'funding_30d_apr_pct': round(average_apr, 4),
            'fee_drag_pct': round(fee_drag_pct, 4),
            'net_apr_pct': round(net_apr, 4),
            'capital_split_pct': round(split * 100.0, 2),
            'sample_days': round(sample_days, 2),
            'negative_funding_share_pct': round(negative_share, 2),
            'breakeven_days': round(breakeven_days, 2) if breakeven_days is not None else None,
            'is_actionable': actionable,
            'note': " ".join(notes),
        }

    @classmethod
    def scan(
        cls,
        account,
        symbols: list[str] | None = None,
        min_net_apr_pct: float = 5.0,
        capital_split_pct: float = DEFAULT_CAPITAL_SPLIT,
        days: int = 30,
        save: bool = True,
    ) -> list[dict]:
        pairs = TradingPair.objects.filter(exchange=account, is_active=True)
        if symbols:
            pairs = pairs.filter(symbol__in=symbols)

        results = []
        for pair in pairs.order_by('symbol'):
            try:
                result = cls.analyze_pair(
                    pair, capital_split_pct=capital_split_pct,
                    min_net_apr_pct=min_net_apr_pct, days=days,
                )
                if 'error' in result:
                    results.append(result)
                    continue
                if save:
                    CarrySnapshot.objects.update_or_create(
                        pair=pair,
                        timestamp=result['timestamp'].replace(microsecond=0),
                        defaults={
                            'funding_rate': Decimal(str(result['funding_rate'])),
                            'interval_hours': result['interval_hours'],
                            'gross_apr_pct': Decimal(str(result['gross_apr_pct'])),
                            'net_apr_pct': Decimal(str(result['net_apr_pct'])),
                            'fee_drag_pct': Decimal(str(result['fee_drag_pct'])),
                            'funding_30d_apr_pct': Decimal(str(result['funding_30d_apr_pct'])),
                            'negative_funding_share_pct': Decimal(str(result['negative_funding_share_pct'])),
                            'capital_split_pct': Decimal(str(result['capital_split_pct'])),
                            'sample_days': Decimal(str(result['sample_days'])),
                            'is_actionable': result['is_actionable'],
                            'note': result['note'][:255],
                        },
                    )
                results.append(result)
            except Exception as e:
                logger.warning(f"Carry scan {pair.symbol}: {e}")
                results.append({'pair': pair.symbol, 'error': str(e), 'is_actionable': False})

        results.sort(key=lambda r: r.get('net_apr_pct', -999), reverse=True)
        return results
