from django.db import models

from apps.core.fields import EncryptedCharField


class AdvisorCredential(models.Model):
    """Глобальный API-ключ провайдера Советника, зашифрованный в БД."""

    api_key = EncryptedCharField(max_length=512, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Ключ ИИ-провайдера'
        verbose_name_plural = 'Ключи ИИ-провайдера'

    @classmethod
    def get_key(cls) -> str:
        row = cls.objects.order_by('-updated_at').first()
        return row.api_key if row else ''

    @classmethod
    def set_key(cls, value: str) -> None:
        row = cls.objects.order_by('-updated_at').first()
        if row is None:
            row = cls()
        row.api_key = value
        row.save()


class KnowledgeChunk(models.Model):
    """Индексированный фрагмент базы знаний для гибридного RAG с защитой от look-ahead."""

    doc_id = models.CharField(max_length=255, db_index=True)
    chunk_index = models.PositiveSmallIntegerField(default=0)
    source = models.CharField(max_length=128, db_index=True)
    category = models.CharField(max_length=32, db_index=True)
    title = models.CharField(max_length=300, blank=True)
    text = models.TextField()
    url = models.CharField(max_length=500, blank=True)
    published_at = models.DateTimeField(null=True, blank=True, db_index=True)
    user_id = models.IntegerField(null=True, blank=True, db_index=True)
    content_hash = models.CharField(max_length=64, db_index=True)
    embedding_model = models.CharField(max_length=80, blank=True)
    embedding_dim = models.PositiveSmallIntegerField(default=0)
    embedding_blob = models.BinaryField(null=True, blank=True)

    class Meta:
        verbose_name = 'Фрагмент базы знаний'
        verbose_name_plural = 'Фрагменты базы знаний'
        unique_together = ('doc_id', 'chunk_index')
        indexes = [
            models.Index(fields=['category', 'published_at']),
        ]

    def __str__(self):
        return f"{self.doc_id}#{self.chunk_index} [{self.category}]"

