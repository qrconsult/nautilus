from django.contrib import admin
from django.urls import path
from django.views.generic.base import RedirectView
from apps.accounts.views import login_view, logout_view, onboarding_view, user_settings_view
from apps.execution.views import (
    dashboard_view,
    carry_radar_view,
    research_view,
    api_markets_view,
    signals_desk_view,
    api_signals_live_view,
)
from apps.execution.terminal_api import (
    root_view,
    terminal_view,
    api_terminal_bootstrap,
    api_terminal_chart,
    api_terminal_preferences,
    api_terminal_watchlist,
    api_terminal_action,
)
from apps.execution.mvp_views import (
    api_terminal_exchanges,
    api_terminal_exchange_switch,
    arbitrage_view,
    api_arbitrage_scan,
    knowledge_view,
    api_knowledge_search,
    api_knowledge_note,
    api_knowledge_sources,
    api_knowledge_jobs,
    api_knowledge_events,
    api_knowledge_youtube_preview,
    api_knowledge_youtube_files,
    api_knowledge_youtube_delete,
    api_knowledge_timeline,
    api_knowledge_intelligence,
    api_knowledge_upload,
    api_knowledge_fundamentals,
    agents_view,
    api_agents_mcp_test,
    api_system_services,
    strategies_studio_view,
    api_studio_strategies,
    api_studio_run,
    advisor_view,
    api_advisor_ask,
    api_advisor_config,
    api_advisor_profiles,
    api_advisor_profiles_models,
    api_advisor_profiles_test,
)
from apps.market_data.views import api_candles_view
from apps.strategies.lab_api import api_lab_jobs
from apps.execution.portfolio_views import (
    portfolios_view,
    api_portfolios_allocate,
    api_portfolios_paper,
)
from apps.core.views import api_system_logs_view, health_check_view
from apps.core.control_center import control_center_view
from apps.core.market_intelligence import market_intelligence_view
from apps.core.strategy_management import strategy_management_view
from apps.market_data.reliability import data_quality_view
from apps.market_data.pump_hunter import pump_hunter_view
from apps.market_data.asset_risk import asset_risk_view
from apps.core.opportunity_ranking import opportunity_ranking_view
from apps.core.config_profiles import config_profiles_view

urlpatterns = [
    path('admin/', admin.site.urls),
    path('health/', health_check_view, name='health_check'),
    path('health', health_check_view, name='health_check_no_slash'),
    path('favicon.ico', RedirectView.as_view(url='/static/favicon.svg', permanent=True)),
    path('login/', login_view, name='login'),
    path('logout/', logout_view, name='logout'),
    path('onboarding/', onboarding_view, name='onboarding'),
    path('profile/settings/', user_settings_view, name='user_settings'),
    path('api/candles/', api_candles_view, name='api_candles'),
    path('api/logs/', api_system_logs_view, name='api_system_logs'),
    path('api/markets/', api_markets_view, name='api_markets'),
    path('terminal/', terminal_view, name='terminal'),
    path('api/terminal/bootstrap/', api_terminal_bootstrap, name='api_terminal_bootstrap'),
    path('api/terminal/chart/', api_terminal_chart, name='api_terminal_chart'),
    path('api/terminal/preferences/', api_terminal_preferences, name='api_terminal_preferences'),
    path('api/terminal/watchlist/', api_terminal_watchlist, name='api_terminal_watchlist'),
    path('api/terminal/action/', api_terminal_action, name='api_terminal_action'),
    path('api/terminal/exchanges/', api_terminal_exchanges, name='api_terminal_exchanges'),
    path('api/terminal/exchange-switch/', api_terminal_exchange_switch, name='api_terminal_exchange_switch'),
    path('arbitrage/', arbitrage_view, name='arbitrage'),
    path('api/arbitrage/scan/', api_arbitrage_scan, name='api_arbitrage_scan'),
    path('knowledge/', knowledge_view, name='knowledge'),
    path('api/knowledge/search/', api_knowledge_search, name='api_knowledge_search'),
    path('api/knowledge/note/', api_knowledge_note, name='api_knowledge_note'),
    path('api/knowledge/sources/', api_knowledge_sources, name='api_knowledge_sources'),
    path('api/knowledge/jobs/', api_knowledge_jobs, name='api_knowledge_jobs'),
    path('api/knowledge/events/', api_knowledge_events, name='api_knowledge_events'),
    path('api/knowledge/youtube/preview/', api_knowledge_youtube_preview, name='api_knowledge_youtube_preview'),
    path('api/knowledge/youtube/files/', api_knowledge_youtube_files, name='api_knowledge_youtube_files'),
    path('api/knowledge/youtube/delete/', api_knowledge_youtube_delete, name='api_knowledge_youtube_delete'),
    path('api/knowledge/timeline/', api_knowledge_timeline, name='api_knowledge_timeline'),
    path('api/knowledge/intelligence/', api_knowledge_intelligence, name='api_knowledge_intelligence'),
    path('api/knowledge/upload/', api_knowledge_upload, name='api_knowledge_upload'),
    path('api/knowledge/fundamentals/', api_knowledge_fundamentals, name='api_knowledge_fundamentals'),
    path('agents/', agents_view, name='agents'),
    path('api/agents/mcp-test/', api_agents_mcp_test, name='api_agents_mcp_test'),
    path('api/system/services/', api_system_services, name='api_system_services'),
    path('strategies/', strategies_studio_view, name='strategies_studio'),
    path('api/studio/strategies/', api_studio_strategies, name='api_studio_strategies'),
    path('api/studio/run/', api_studio_run, name='api_studio_run'),
    path('api/lab/jobs/', api_lab_jobs, name='api_lab_jobs'),
    path('advisor/', advisor_view, name='advisor'),
    path('api/advisor/ask/', api_advisor_ask, name='api_advisor_ask'),
    path('api/advisor/config/', api_advisor_config, name='api_advisor_config'),
    path('api/advisor/profiles/', api_advisor_profiles, name='api_advisor_profiles'),
    path(
        'api/advisor/profiles/models/',
        api_advisor_profiles_models,
        name='api_advisor_profiles_models',
    ),
    path(
        'api/advisor/profiles/test/',
        api_advisor_profiles_test,
        name='api_advisor_profiles_test',
    ),
    path('signals/', signals_desk_view, name='signals_desk'),
    path('api/signals/live/', api_signals_live_view, name='api_signals_live'),
    path('carry/', carry_radar_view, name='carry_radar'),
    path('research/', research_view, name='research'),
    path('portfolios/', portfolios_view, name='portfolios'),
    path('api/portfolios/allocate/', api_portfolios_allocate, name='api_portfolios_allocate'),
    path('api/portfolios/<int:portfolio_id>/paper/', api_portfolios_paper, name='api_portfolios_paper'),
    path('overview/', dashboard_view, name='dashboard'),
    path('control/', control_center_view, name='control_center'),
    path('market-intelligence/', market_intelligence_view, name='market_intelligence'),
    path('data-quality/', data_quality_view, name='data_quality'),
    path('strategy-management/', strategy_management_view, name='strategy_management'),
    path('pump-hunter/', pump_hunter_view, name='pump_hunter'),
    path('asset-risk/', asset_risk_view, name='asset_risk'),
    path('opportunity-ranking/', opportunity_ranking_view, name='opportunity_ranking'),
    path('config-profiles/', config_profiles_view, name='config_profiles'),
    path('', root_view, name='home'),
]
