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

