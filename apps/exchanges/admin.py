from django.contrib import admin
from .models import ExchangeAccount, TradingPair


@admin.register(ExchangeAccount)
class ExchangeAccountAdmin(admin.ModelAdmin):
    list_display = (
        'name', 'user', 'exchange_id', 'is_testnet', 'research_only',
        'is_active', 'balance_usdt', 'updated_at',
    )
    list_filter = ('user', 'exchange_id', 'is_testnet', 'research_only', 'is_active')
    search_fields = ('name', 'user__username')


@admin.register(TradingPair)
class TradingPairAdmin(admin.ModelAdmin):
    list_display = ('symbol', 'base_asset', 'quote_asset', 'is_active', 'max_leverage')
    list_filter = ('is_active',)
    search_fields = ('symbol', 'base_asset')
