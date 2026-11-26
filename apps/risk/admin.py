from django.contrib import admin
from .models import RiskSettings


@admin.register(RiskSettings)
class RiskSettingsAdmin(admin.ModelAdmin):
    list_display = (
        'name', 'is_active', 'max_risk_per_trade_pct', 'max_daily_drawdown_pct',
        'max_open_positions', 'max_leverage', 'max_gross_exposure_pct',
        'max_correlated_exposure_pct', 'correlation_threshold',
    )
    list_editable = ('is_active', 'max_risk_per_trade_pct', 'max_daily_drawdown_pct')
