from django.contrib import admin

from .models import KnowledgeChunk


@admin.register(KnowledgeChunk)
class KnowledgeChunkAdmin(admin.ModelAdmin):
    list_display = ('doc_id', 'chunk_index', 'category', 'source', 'published_at', 'embedding_model', 'embedding_dim')
    list_filter = ('category', 'source', 'embedding_model')
    search_fields = ('doc_id', 'title', 'text')
