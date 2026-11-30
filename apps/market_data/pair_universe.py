"""Каталог всех торгуемых пар биржи: спот и бессрочные фьючерсы."""

from decimal import Decimal, InvalidOperation

from apps.exchanges.models import TradingPair
from apps.market_data.services import CryptoCollector


class PairUniverseService:
    """Синхронизирует TradingPair с реальным каталогом биржи.

    Тип инструмента выводится из символа: ``':' in symbol`` — фьючерс,
    иначе спот. Отдельного поля в модели нет, а существующие символы
    уже используют это соглашение.
    """

    @classmethod
    def sync(cls, account, markets: list[dict] | None = None) -> dict:
        if markets is None:
            markets = CryptoCollector(account.exchange_id, account).fetch_markets(
                quote='USDT', limit=1000,
            )

        created = 0
        updated = 0
        skipped = 0
        for row in markets or []:
            symbol = str(row.get('symbol') or '').strip()
            if not symbol or not row.get('active', True):
                skipped += 1
                continue
            quote = str(row.get('quote') or '').upper()
            if quote != 'USDT':
                skipped += 1
                continue
            base = str(row.get('base') or symbol.split('/')[0]).upper()
            min_notional = cls._decimal(row.get('min_notional'), Decimal('5.0'))
            _, was_created = TradingPair.objects.get_or_create(
                exchange=account,
                symbol=symbol,
                defaults={
                    'base_asset': base[:32],
                    'quote_asset': quote,
                    'is_active': True,
                    'min_notional': min_notional,
                },
            )
            if was_created:
                created += 1
            else:
                updated += 1
        return {'created': created, 'updated': updated, 'skipped': skipped}

    @staticmethod
    def _decimal(value, default: Decimal) -> Decimal:
        try:
            number = Decimal(str(value))
            return number if number > 0 else default
        except (TypeError, ValueError, InvalidOperation):
            return default
