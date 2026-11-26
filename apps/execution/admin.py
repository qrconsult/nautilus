from django.contrib import admin
from .models import Position, Order, TradeProposal


@admin.register(Position)
class PositionAdmin(admin.ModelAdmin):
    list_display = ('pair', 'side', 'mode', 'status', 'entry_price', 'size', 'leverage', 'realized_pnl', 'opened_at')
    list_filter = ('mode', 'status', 'side', 'pair')
    search_fields = ('pair__symbol',)


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = ('position', 'order_type', 'side', 'status', 'price', 'amount', 'fee', 'created_at')
    list_filter = ('order_type', 'status', 'side')



@admin.register(TradeProposal)
class TradeProposalAdmin(admin.ModelAdmin):
    list_display = (
        'created_at', 'account', 'pair', 'side', 'mode', 'size_usd',
        'status', 'expires_at',
    )
    list_filter = ('status', 'mode', 'side')
    search_fields = ('account__name', 'pair__symbol')
    readonly_fields = (
        'account', 'pair', 'mode', 'side', 'size_usd', 'entry_price',
        'stop_loss_price', 'take_profit_price', 'reason', 'signal',
        'created_at', 'expires_at', 'decided_at', 'execution_error',
    )

    def has_add_permission(self, request):
        return False
