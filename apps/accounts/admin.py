from django.contrib import admin
from .models import SystemGlobalSettings, UserTradingProfile


@admin.register(SystemGlobalSettings)
class SystemGlobalSettingsAdmin(admin.ModelAdmin):
    list_display = ('default_llm_provider', 'default_model_name', 'allow_live_trading', 'updated_at')

    def has_add_permission(self, request):
        # Только одна запись настроек
        return not SystemGlobalSettings.objects.exists()


@admin.register(UserTradingProfile)
class UserTradingProfileAdmin(admin.ModelAdmin):
    list_display = ('user', 'trading_mode', 'has_completed_onboarding', 'override_global_ai', 'updated_at')
    list_filter = ('trading_mode', 'has_completed_onboarding', 'override_global_ai')
    search_fields = ('user__username', 'user__email')
