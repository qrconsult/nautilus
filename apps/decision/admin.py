from django.contrib import admin

from apps.accounts.models import SystemGlobalSettings

from .models import (
    AssetClaim,
    CascadeEdge,
    DivergenceSnapshot,
    EventImpact,
    KnowledgeChunk,
    KnowledgeSyncJob,
    LLMProviderProfile,
    NarrativeCluster,
    SourceCredibility,
    TimelineEvent,
)


@admin.register(LLMProviderProfile)
class LLMProviderProfileAdmin(admin.ModelAdmin):
    list_display = ('name', 'kind', 'default_model', 'base_url', 'is_active', 'updated_at')
    list_filter = ('kind', 'is_active')
    search_fields = ('name', 'default_model', 'base_url')
    exclude = ('api_key',)

    def save_model(self, request, obj, form, change):
        # Ключ одного вендора не переносится на хост другого. В админке поле
        # ключа скрыто, поэтому при смене типа сохранённый секрет стирается:
        # иначе он ушёл бы на фиксированный адрес нового провайдера.
        kind_changed = change and 'kind' in form.changed_data
        if kind_changed:
            obj.api_key = ''
        super().save_model(request, obj, form, change)
        if kind_changed:
            # Профиль без ключа не может оставаться системным: `get_config`
            # откатился бы к AdvisorCredential и отправил чужой ключ на адрес
            # этого профиля.
            settings_obj = SystemGlobalSettings.get_settings()
            if settings_obj.active_llm_profile_id == obj.pk:
                settings_obj.active_llm_profile = None
                settings_obj.save()


@admin.register(KnowledgeChunk)
class KnowledgeChunkAdmin(admin.ModelAdmin):
    list_display = ('doc_id', 'chunk_index', 'category', 'source', 'published_at', 'embedding_model', 'embedding_dim')
    list_filter = ('category', 'source', 'embedding_model')
    search_fields = ('doc_id', 'title', 'text')


@admin.register(KnowledgeSyncJob)
class KnowledgeSyncJobAdmin(admin.ModelAdmin):
    list_display = ('id', 'kind', 'source_id', 'status', 'stage', 'progress_pct', 'started_at', 'finished_at')
    list_filter = ('kind', 'status')


@admin.register(NarrativeCluster)
class NarrativeClusterAdmin(admin.ModelAdmin):
    list_display = ('cluster_key', 'topic', 'primary_asset', 'direction', 'importance', 'event_count', 'last_seen_at')
    list_filter = ('topic', 'primary_asset', 'direction')
    search_fields = ('canonical_title', 'summary')


@admin.register(TimelineEvent)
class TimelineEventAdmin(admin.ModelAdmin):
    list_display = ('external_key', 'source_kind', 'source_id', 'topic', 'sentiment', 'importance', 'extractor_mode', 'published_at')
    list_filter = ('source_kind', 'topic', 'sentiment', 'extractor_mode')
    search_fields = ('title', 'summary', 'external_key')


@admin.register(AssetClaim)
class AssetClaimAdmin(admin.ModelAdmin):
    list_display = ('source_id', 'asset', 'stance', 'claim_type', 'confidence', 'target_price_usd', 'published_at')
    list_filter = ('asset', 'stance', 'claim_type')


@admin.register(EventImpact)
class EventImpactAdmin(admin.ModelAdmin):
    list_display = ('event', 'asset', 'is_global_proxy', 'ret_4h_pct', 'ret_24h_pct', 'ret_72h_pct', 'ret_7d_pct', 'settled_mask')
    list_filter = ('asset', 'is_global_proxy', 'regime_at_event')


@admin.register(SourceCredibility)
class SourceCredibilityAdmin(admin.ModelAdmin):
    list_display = ('source_id', 'asset_scope', 'regime', 'horizon_hours', 'sample_size', 'win_rate_pct', 'skill_lift_pp', 'effective_weight', 'contrarian_flag')
    list_filter = ('asset_scope', 'regime', 'contrarian_flag')


@admin.register(DivergenceSnapshot)
class DivergenceSnapshotAdmin(admin.ModelAdmin):
    list_display = ('asset', 'pattern_code', 'divergence_index', 'narrative_score', 'derivatives_score', 'macro_score', 'computed_at')
    list_filter = ('asset', 'pattern_code')


@admin.register(CascadeEdge)
class CascadeEdgeAdmin(admin.ModelAdmin):
    list_display = ('leader_key', 'follower_asset', 'lag_hours', 'sample_size', 'beta_coef', 'hit_rate_pct', 'median_follower_move_pct')
    list_filter = ('leader_key', 'follower_asset', 'lag_hours')
