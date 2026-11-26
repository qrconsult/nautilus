from django.contrib import admin
from .models import Candle, DerivativesMetric


@admin.register(Candle)
class CandleAdmin(admin.ModelAdmin):
    list_display = ('pair', 'timeframe', 'timestamp', 'open', 'high', 'low', 'close', 'volume')
    list_filter = ('timeframe', 'pair')
    date_hierarchy = 'timestamp'


@admin.register(DerivativesMetric)
class DerivativesMetricAdmin(admin.ModelAdmin):
    list_display = (
        'pair', 'timestamp', 'funding_rate', 'open_interest_usd',
        'mark_price', 'spot_price',
    )
    list_filter = ('pair',)
    date_hierarchy = 'timestamp'
