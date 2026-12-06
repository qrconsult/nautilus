"""Автоматический отбор лучших пар по результатам walk-forward."""

from decimal import Decimal

from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import TradingPair
from apps.strategies.dsr import effective_dsr, quantize_dsr
from apps.strategies.models import BacktestResult, PairRanking

FRESH_HOURS = 7 * 24


class PairRotationService:
    """Ранжирует пары и держит в работе только лучшие."""

    @classmethod
    def rank(cls, account, now=None) -> dict:
        now = now or timezone.now()
        settings = SystemGlobalSettings.get_settings()
        top_n = max(1, int(settings.research_top_pairs or 5))
        min_dsr = (
            quantize_dsr(settings.min_deflated_sharpe)
            if settings.min_deflated_sharpe is not None
            else Decimal('0.9000')
        )
        max_dd = float(settings.max_oos_drawdown_pct or 20.0)

        candidates = []
        for pair in TradingPair.objects.filter(exchange=account):
            result = (
                BacktestResult.objects
                .filter(pair=pair, strategy='studio_rules', status='PASSED')
                .order_by('-created_at')
                .first()
            )
            if result is None:
                continue
            age_hours = (now - result.created_at).total_seconds() / 3600.0
            if age_hours > FRESH_HOURS:
                continue
            oos = float(result.oos_net_return_pct or 0)
            dd = abs(float(result.oos_max_drawdown_pct or 0))
            dsr = effective_dsr(result)
            if dsr is None or oos <= 0 or dsr < min_dsr or dd > max_dd:
                continue
            candidates.append({
                'pair': pair,
                'symbol': pair.symbol,
                'score': oos / max(dd, 1.0),
                'oos': oos,
                'dd': dd,
                'dsr': float(dsr),
            })

        candidates.sort(key=lambda row: row['score'], reverse=True)
        selected_symbols = [row['symbol'] for row in candidates[:top_n]]

        # Сбрасываем прежние оценки по парам с новыми результатами и пишем новые.
        for row in candidates:
            PairRanking.objects.update_or_create(
                account=account, pair=row['pair'],
                defaults={
                    'score': row['score'], 'oos_pct': row['oos'],
                    'dd_pct': row['dd'], 'dsr': row['dsr'],
                    'selected': row['symbol'] in selected_symbols,
                },
            )

        # Если кандидатов меньше топ-N, не выключаем прежние пары: лучше
        # оставить работающий набор, чем обнулить торговлю из-за нехватки данных.
        deactivated = []
        if len(selected_symbols) >= top_n:
            stale = PairRanking.objects.filter(
                account=account, selected=True,
            ).exclude(pair__symbol__in=selected_symbols)
            for row in stale:
                pair = row.pair
                if pair.is_active:
                    pair.is_active = False
                    pair.save(update_fields=['is_active'])
                    deactivated.append(pair.symbol)
                row.selected = False
                row.save(update_fields=['selected'])

        for row in candidates[:top_n]:
            pair = row['pair']
            if not pair.is_active:
                pair.is_active = True
                pair.save(update_fields=['is_active'])

        return {
            'ranked': candidates,
            'selected': selected_symbols,
            'deactivated': deactivated,
        }
