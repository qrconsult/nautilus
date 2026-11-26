from django.contrib import admin

from .models import (
    CarryFundingPayment,
    CarryPosition,
    OrchestratorDecision,
    PathConfig,
    StrategyParams,
)


@admin.register(StrategyParams)
class StrategyParamsAdmin(admin.ModelAdmin):
    list_display = (
        'pair', 'high_funding_threshold', 'low_funding_threshold',
        'stop_loss_pct', 'take_profit_pct', 'score', 'is_active', 'created_at',
    )
    list_filter = ('is_active',)
    search_fields = ('pair__symbol',)



@admin.register(PathConfig)
class PathConfigAdmin(admin.ModelAdmin):
    list_display = (
        'path', 'is_enabled', 'execution_ready', 'live_ready',
        'max_allocation_pct', 'updated_at',
    )
    list_filter = ('is_enabled', 'execution_ready', 'live_ready')
    readonly_fields = ('updated_at',)


@admin.register(CarryPosition)
class CarryPositionAdmin(admin.ModelAdmin):
    list_display = (
        'pair', 'mode', 'status', 'capital_usd', 'leverage',
        'entry_basis_pct', 'current_basis_pct', 'funding_received',
        'realized_pnl', 'unrealized_pnl', 'opened_at', 'closed_at',
    )
    list_filter = ('mode', 'status', 'pair__symbol')
    search_fields = ('pair__symbol', 'account__name')
    readonly_fields = ('opened_at', 'closed_at')


@admin.register(CarryFundingPayment)
class CarryFundingPaymentAdmin(admin.ModelAdmin):
    list_display = ('carry_position', 'timestamp', 'rate', 'notional_usd', 'amount')
    list_filter = ('timestamp',)
    search_fields = ('carry_position__pair__symbol',)
    readonly_fields = ('created_at',)


@admin.register(OrchestratorDecision)
class OrchestratorDecisionAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'account', 'pair', 'mode', 'trade_mode', 'regime', 'cash_pct')
    list_filter = ('mode', 'trade_mode', 'regime')
    search_fields = ('account__name', 'pair__symbol')
    readonly_fields = (
        'account', 'pair', 'mode', 'trade_mode', 'regime', 'cash_pct',
        'allocations', 'reasons', 'risk_snapshot', 'created_at',
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
