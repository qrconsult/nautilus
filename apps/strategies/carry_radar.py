"""Carry Radar: честный статус возможности по данным ``CarryEngine``.

Сервис только читает рыночные данные и считает статус. Он никогда не пишет
``CarrySnapshot`` и не открывает позиции: обновление снимков делается отдельной
фоновой задачей ``carry_scan``.
"""

from decimal import Decimal

from apps.exchanges.models import TradingPair
from apps.strategies.carry_execution import CarryEngine
from apps.strategies.models import CarryPosition, PathConfig


class CarryRadarService:
    """Строки радара с статусом, объяснением и возрастом котировок."""

    @staticmethod
    def _precondition_reasons(account, settings, trade_mode: str) -> list[str]:
        reasons = []
        config = PathConfig.objects.filter(path='CARRY').first()
        if config is None:
            reasons.append('Carry path не настроен в PathConfig.')
        else:
            if not config.is_enabled:
                reasons.append('Carry path отключён в PathConfig.is_enabled.')
            if not config.execution_ready:
                reasons.append('PAPER-исполнитель carry не готов (execution_ready=False).')
            if trade_mode == 'LIVE' and not config.live_ready:
                reasons.append('LIVE carry заблокирован (live_ready=False).')

        if not settings.carry_execution_enabled:
            reasons.append('Carry execution выключен в SystemGlobalSettings.')

        open_count = CarryPosition.objects.filter(
            account=account, status__in=['OPEN', 'UNHEDGED'],
        ).count()
        limit = int(settings.carry_max_positions or 0)
        if open_count >= limit:
            reasons.append(f'Лимит carry-позиций: {open_count} >= {limit}.')
        return reasons

    @classmethod
    def rows(cls, account, settings, trade_mode='PAPER') -> list[dict]:
        """Проанализировать активные пары и пометить только полностью готовые как READY."""
        if account is None:
            return []

        mode = str(trade_mode or 'PAPER').upper()
        preconditions = cls._precondition_reasons(account, settings, mode)
        rows = []
        pairs = TradingPair.objects.filter(exchange=account, is_active=True).order_by('symbol')
        for pair in pairs:
            analysis = CarryEngine.analyze_pair(account, pair, capital_pct=Decimal('100'))
            row = dict(analysis)

            reasons = []
            if row.get('error'):
                reasons.append(str(row['error']))
            elif not row.get('is_actionable'):
                engine_reason = row.get('carry_reason') or row.get('note')
                if engine_reason:
                    reasons.append(str(engine_reason))
            reasons.extend(preconditions)

            row.update({
                'display_status': 'READY' if not reasons else 'CANDIDATE',
                'reasons': reasons,
                'basis_pct': row.get('basis_pct'),
                'price_age_minutes': row.get('price_age_minutes'),
                'capital_split_pct': row.get('capital_split_pct'),
                'min_net_apr_pct': float(settings.carry_min_net_apr_pct),
                'basis_limit_pct': float(settings.carry_max_basis_pct),
                'threshold_source': (
                    'SystemGlobalSettings: carry_min_net_apr_pct / carry_max_basis_pct'
                ),
                'trade_mode': mode,
            })
            rows.append(row)
        return rows
