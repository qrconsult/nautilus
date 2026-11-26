from django.db import models


class SystemHeartbeat(models.Model):
    """
    Watchdog-метка фоновых процессов.

    Планировщик обновляет last_seen каждый цикл; management-команда
    `watchdog` завершается с ошибкой, если метка устарела.
    """
    name = models.CharField(max_length=64, unique=True)
    last_seen = models.DateTimeField(db_index=True)
    details = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = "Heartbeat системы"
        verbose_name_plural = "Heartbeats системы"

    def __str__(self):
        return f"{self.name}: {self.last_seen}"
