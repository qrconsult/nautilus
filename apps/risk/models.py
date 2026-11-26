from django.db import models


class RiskSettings(models.Model):
    name = models.CharField(max_length=64, default="Default Risk Policy")
    is_active = models.BooleanField(default=True)
    
    # Жесткие ограничения депозита
    max_daily_drawdown_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=3.0,
        help_text="Максимальная дневная просадка в % (при достижении — блокировка новых сделок)"
    )
    max_total_drawdown_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=10.0,
        help_text="Максимальная общая просадка в % (Kill Switch активация)"
    )
    max_risk_per_trade_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=1.0,
        help_text="Риск на одну сделку от баланса в % (через размер Stop-Loss)"
    )
    max_open_positions = models.PositiveIntegerField(
        default=3,
        help_text="Максимальное количество одновременно открытых позиций"
    )
    max_leverage = models.PositiveIntegerField(
        default=3,
        help_text="Максимально допустимое кредитное плечо"
    )
    max_position_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=100.0,
        help_text="Максимальный notional одной позиции в % от баланса (100 = без дополнительного ограничения)"
    )
    
    # Защитный тайм-аут
    max_gross_exposure_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=100.0,
        help_text="Maximum total open notional across the account, percent of balance. 100 = no leverage."
    )
    max_correlated_exposure_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=70.0,
        help_text="Maximum notional in one correlated same-side cluster, percent of balance. 100 disables the extra guard."
    )
    correlation_threshold = models.DecimalField(
        max_digits=4, decimal_places=2, default=0.70,
        help_text="Return correlation at or above which two positions are treated as one risk cluster."
    )
    cooldown_after_loss_minutes = models.PositiveIntegerField(
        default=60,
        help_text="Пауза после серии убыточных сделок (в минутах)"
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Настройки риск-менеджмента"
        verbose_name_plural = "Настройки риск-менеджмента"

    def __str__(self):
        return f"{self.name} (Risk/trade: {self.max_risk_per_trade_pct}%, MaxDD: {self.max_daily_drawdown_pct}%)"
