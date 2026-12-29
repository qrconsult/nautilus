from django.conf import settings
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


class SchedulerLease(models.Model):
    """Singleton row describing the scheduler lease and fencing state.

    Authority is owned by the external OS file lock / PostgreSQL session
    advisory lock; this row is identity, fencing and observability. The table
    is additive and has no foreign keys to existing tables.
    """

    KEY = 'market_data_scheduler'

    key = models.CharField(max_length=64, primary_key=True, default=KEY)
    backend = models.CharField(max_length=32)
    status = models.CharField(max_length=16, default='RELEASED')
    owner_instance_id = models.CharField(max_length=36, null=True, blank=True)
    fencing_token = models.BigIntegerField(default=0)
    lease_domain_id = models.CharField(max_length=255, null=True, blank=True)
    source = models.CharField(max_length=16, null=True, blank=True)
    owner_type = models.CharField(max_length=24, null=True, blank=True)
    enrollment_version = models.CharField(max_length=32, null=True, blank=True)
    pid = models.BigIntegerField(null=True, blank=True)
    process_identity = models.CharField(max_length=200, null=True, blank=True)
    process_started_at = models.DateTimeField(null=True, blank=True)
    host_id = models.CharField(max_length=160, null=True, blank=True)
    boot_id = models.CharField(max_length=160, null=True, blank=True)
    instance_started_at = models.DateTimeField(null=True, blank=True)
    acquired_at = models.DateTimeField(null=True, blank=True)
    reserved_until = models.DateTimeField(null=True, blank=True)
    launcher_pid = models.BigIntegerField(null=True, blank=True)
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    released_at = models.DateTimeField(null=True, blank=True)
    release_reason = models.CharField(max_length=64, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'core_schedulerlease'
        verbose_name = 'Lease планировщика'
        verbose_name_plural = 'Lease планировщика'
        constraints = [
            models.CheckConstraint(
                condition=models.Q(key='market_data_scheduler'),
                name='core_schedulerlease_singleton_key',
            ),
            models.CheckConstraint(
                condition=models.Q(fencing_token__gte=0),
                name='core_schedulerlease_fencing_nonnegative',
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=['RESERVED', 'ACTIVE', 'RELEASED']),
                name='core_schedulerlease_status_valid',
            ),
        ]

    def __str__(self):
        return f"{self.key}: {self.status} token={self.fencing_token}"


class ResearchConfigProfile(models.Model):
    """Versioned research configuration profile (non-execution, non-gate).

    Scope is intentionally restricted to research presentation settings
    (currently Opportunity Ranking weights). It cannot change ResearchGate,
    DSR/P13, B1/B2, Scheduler Safety, execution or SystemGlobalSettings.
    Every version is immutable content-addressed; activation is audited.
    """

    KEY_RANKING_WEIGHTS = 'ranking_weights'
    KEY_CHOICES = (
        (KEY_RANKING_WEIGHTS, 'Веса Opportunity Ranking (research preview)'),
    )

    key = models.CharField(max_length=64, choices=KEY_CHOICES,
                           default=KEY_RANKING_WEIGHTS, db_index=True)
    version = models.PositiveIntegerField(default=1)
    config = models.JSONField(default=dict)
    config_hash = models.CharField(max_length=64, db_index=True)
    is_active = models.BooleanField(default=False, db_index=True)
    note = models.CharField(max_length=255, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Конфигурационный профиль (research)'
        verbose_name_plural = 'Конфигурационные профили (research)'
        ordering = ('-created_at', '-version')
        constraints = [
            models.UniqueConstraint(fields=['key', 'version'],
                                    name='core_researchconfig_unique_key_version'),
            models.UniqueConstraint(
                fields=['key'], condition=models.Q(is_active=True),
                name='core_researchconfig_one_active_per_key'),
        ]

    def __str__(self):
        return f"{self.key} v{self.version} ({self.config_hash[:8]})"


class ResearchConfigAudit(models.Model):
    """Append-only audit trail for research configuration profiles."""

    ACTION_CHOICES = (
        ('CREATE', 'CREATE'),
        ('ACTIVATE', 'ACTIVATE'),
        ('DEACTIVATE', 'DEACTIVATE'),
    )

    profile = models.ForeignKey(
        ResearchConfigProfile, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='audit_events',
    )
    key = models.CharField(max_length=64, db_index=True)
    version = models.PositiveIntegerField(default=0)
    action = models.CharField(max_length=16, choices=ACTION_CHOICES)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+',
    )
    config_hash = models.CharField(max_length=64, blank=True)
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = 'Аудит конфигурационного профиля'
        verbose_name_plural = 'Аудит конфигурационных профилей'
        ordering = ('-created_at', '-id')

    def __str__(self):
        return f"{self.key} v{self.version} {self.action}"
