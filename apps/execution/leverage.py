"""Рекомендация допустимого плеча для фьючерсов."""

from decimal import Decimal, ROUND_FLOOR, InvalidOperation

from apps.accounts.models import SystemGlobalSettings
from apps.risk.services import RiskManager


class LeverageService:
    """Возвращает плечо и причину, почему выбран именно он."""

    @staticmethod
    def apply_to_gateway(gateway, pair, leverage: int) -> bool:
        """Выставить плечо на бирже. Спот не поддерживает плечо."""
        if ':' not in str(getattr(pair, 'symbol', '') or ''):
            return False
        setter = getattr(gateway, 'set_leverage', None)
        if not callable(setter):
            return False
        return bool(setter(pair.symbol, int(leverage)))

    @classmethod
    def recommend(cls, pair, stop_pct: float | Decimal | None, settings=None) -> dict:
        settings = settings or SystemGlobalSettings.get_settings()
        if ':' not in str(getattr(pair, 'symbol', '') or ''):
            return {'leverage': 1, 'reason': 'Спот: плечо не используется.'}

        policy = RiskManager.get_active_policy()
        hard_cap = max(1, int(getattr(policy, 'max_leverage', 1) or 1))
        mode = str(getattr(settings, 'futures_leverage_mode', 'AUTO') or 'AUTO').upper()

        if mode == 'FIXED':
            configured = max(1, int(getattr(settings, 'futures_leverage', 1) or 1))
            value = min(configured, hard_cap)
            return {
                'leverage': value,
                'reason': f'FIXED: задано {configured}x, потолок риск-менеджера {hard_cap}x.',
            }

        risk_pct = Decimal(str(getattr(policy, 'max_risk_per_trade_pct', 1) or 1))
        try:
            stop = Decimal(str(stop_pct))
        except (TypeError, ValueError, InvalidOperation):
            stop = Decimal('0')
        if stop <= 0:
            return {'leverage': 1, 'reason': 'Некорректный стоп: плечо 1x.'}

        raw = risk_pct / stop
        value = int(raw.to_integral_value(rounding=ROUND_FLOOR))
        value = max(1, min(hard_cap, value))
        return {
            'leverage': value,
            'reason': (
                f'AUTO: риск {risk_pct}% / стоп {stop}% = {raw:.2f}x, '
                f'ограничено {hard_cap}x риск-менеджера.'
            ),
        }
