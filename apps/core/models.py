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
