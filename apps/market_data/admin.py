from django.contrib import admin
from .models import Candle, DerivativesMetric, GeopoliticalEvent, MacroSeriesPoint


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


@admin.register(MacroSeriesPoint)
class MacroSeriesPointAdmin(admin.ModelAdmin):
    list_display = ('series_code', 'source', 'observation_date', 'published_at', 'value')
    list_filter = ('source', 'series_code')
    search_fields = ('series_code',)
    date_hierarchy = 'observation_date'


@admin.register(GeopoliticalEvent)
class GeopoliticalEventAdmin(admin.ModelAdmin):
    list_display = ('external_id', 'source', 'event_date', 'published_at', 'region', 'topic', 'severity', 'title')
    list_filter = ('source', 'region', 'topic', 'severity')
    search_fields = ('external_id', 'title', 'summary')
    date_hierarchy = 'published_at'
