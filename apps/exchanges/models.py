from django.contrib.auth.models import User
from django.db import models

from apps.core.fields import EncryptedCharField


class ExchangeAccount(models.Model):
    name = models.CharField(max_length=64, help_text="Название аккаунта (например: My Binance, KuCoin Main)")
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, null=True, blank=True,
        related_name='exchange_accounts',
        help_text="Владелец аккаунта. NULL — legacy/общий аккаунт (только Paper).",
    )
    exchange_id = models.CharField(
        max_length=64,
        default='bybit',
        help_text="Идентификатор биржи CCXT (bybit, binance, okx, bitget, kucoin, gate, kraken, bingx, hyperliquid, dydx и т.д.)"
    )
    api_key = EncryptedCharField(max_length=512, blank=True)
    api_secret = EncryptedCharField(max_length=512, blank=True)
    api_password = EncryptedCharField(max_length=512, blank=True, help_text="Passphrase (для OKX, KuCoin, Bitget и др.)")
    is_testnet = models.BooleanField(default=True, help_text="Использовать Testnet / Demo")
    research_only = models.BooleanField(
        default=False,
        help_text=(
            "Исследовательский аккаунт: карточки сигналов создаются без "
            "research-гейта, исполнение всегда PAPER. LIVE для него запрещён."
        ),
    )
    is_active = models.BooleanField(default=True)
    kill_switch_active = models.BooleanField(
        default=False,
        help_text="Аварийная остановка торговли (Kill Switch): блокирует новые сделки и планировщик до явного снятия.",
    )
    balance_usdt = models.DecimalField(max_digits=16, decimal_places=4, default=0.0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Биржевой аккаунт"
        verbose_name_plural = "Биржевые аккаунты"

    def __str__(self):
        mode = "Testnet" if self.is_testnet else "LIVE"
        return f"{self.name} ({self.exchange_id.upper()} - {mode})"


class TradingPair(models.Model):
    exchange = models.ForeignKey(ExchangeAccount, on_delete=models.CASCADE, related_name='pairs', null=True, blank=True)
    symbol = models.CharField(max_length=64, help_text="Например: BTC/USDT:USDT или ETH/USDT:USDT")
    base_asset = models.CharField(max_length=32, default="BTC")
    quote_asset = models.CharField(max_length=32, default="USDT")
    is_active = models.BooleanField(default=True, help_text="Включить в активный торговый мониторинг")
    min_qty = models.DecimalField(max_digits=16, decimal_places=8, default=0.001)
    price_tick = models.DecimalField(max_digits=16, decimal_places=8, default=0.1)
    max_leverage = models.PositiveIntegerField(default=10)
    min_notional = models.DecimalField(
        max_digits=16, decimal_places=4, default=5.0,
        help_text="Минимальный размер ордера в USDT (зависит от биржи и инструмента)"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Торговая пара"
        verbose_name_plural = "Торговые пары"
        unique_together = ('exchange', 'symbol')

    def __str__(self):
        acc = f"[{self.exchange.name}] " if self.exchange else ""
        return f"{acc}{self.symbol} (Активна: {self.is_active})"
