"""Django-facing runtime helpers for S4.2 entrypoint integration.

Kept in a new module so entrypoint edits are thin and S4.2 tests can inject
configuration/deployment/state. The module never creates the lease table and
never changes enrollment; if the migration is absent, probe fails closed.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path

from ..config import LeaseMode, SchedulerSafetyConfig, load_scheduler_safety_config
from ..deployment import (
    DeploymentCheckResult,
    DeploymentReason,
    PostgresDeploymentGuard,
    SQLiteDeploymentGuard,
    current_host_id as _deployment_current_host_id,
)
from ..guard import SchedulerGuard, StartRejected
from ..keeper import KeeperConfig, LeaseKeeper
from ..lease import PostgresAdvisoryLeaseBackend, SQLiteLeaseBackend
from ..observability import (
    LoggingSafetyEventSink,
    SafetyEventSink,
    SafetyEventType,
    emit_safety_event,
)
from ..process import ProcessIdentity, get_default_inspector, probe_process
from ..resolver import (
    EffectiveStateResolver,
    HeartbeatSnapshot,
    LaunchFileEvidence,
    StateInputs,
    detect_legacy_evidence,
)
from ..types import (
    LeaseHandle,
    LeaseReservation,
    OwnerType,
    ProcessProbe,
    ReasonCode,
    SchedulerIdentity,
    Source,
)
from .channels import (
    ChannelLeaseRuntime,
    PreparedManagedWorker,
    SchedulerChannel,
    build_channel_request,
    build_channel_state_inputs,
    get_channel_policy,
    prepare_managed_worker_spawn,
    redeem_managed_worker,
)

HEARTBEAT_NAME = 'market_data_scheduler'
LEASE_LOCK_RELATIVE = Path('memory') / 'scheduler_lease.lock'
LAUNCH_FILE_RELATIVE = Path('memory') / 'scheduler_worker.json'


def current_identity() -> ProcessIdentity:
    inspector = get_default_inspector()
    identity = inspector.identity_for_pid(0)
    if not identity.host_id or not identity.process_identity:
        raise StartRejected(ReasonCode.IDENTITY_UNVERIFIED)
    return identity


def get_config() -> SchedulerSafetyConfig:
    return load_scheduler_safety_config(os.environ)


def get_db_engine() -> str:
    from django.conf import settings

    engine = str(settings.DATABASES['default'].get('ENGINE') or '').lower()
    if 'sqlite' in engine:
        return 'sqlite'
    if 'postgres' in engine:
        return 'postgres'
    return engine


def get_db_path() -> Path | None:
    from django.db import connections

    try:
        connection_settings = connections['default'].settings_dict
        name = connection_settings.get('NAME') or connection_settings.get('TEST', {}).get('NAME')
    except Exception:
        from django.conf import settings
        name = settings.DATABASES['default'].get('NAME')
    if not name:
        return None
    text = str(name)
    if text == ':memory:' or 'mode=memory' in text or 'memorydb' in text:
        return None
    return Path(text)


def get_lock_path() -> Path:
    from django.conf import settings

    return Path(settings.BASE_DIR) / LEASE_LOCK_RELATIVE


def get_launch_path() -> Path:
    from django.conf import settings

    return Path(settings.BASE_DIR) / LAUNCH_FILE_RELATIVE


def _stored_domain_id() -> str | None:
    from apps.core.models import SchedulerLease

    try:
        value = (
            SchedulerLease.objects.filter(key=SchedulerLease.KEY)
            .values_list('lease_domain_id', flat=True)
            .first()
        )
    except Exception:
        return None
    return value or None


def build_deployment(
    config: SchedulerSafetyConfig | None = None,
    *,
    source: str | None = None,
    expected_domain_id: str | None | object = '__auto__',
) -> DeploymentCheckResult:
    config = config or get_config()
    try:
        identity = current_identity()
        host_id = identity.host_id
    except Exception:
        identity = None
        host_id = None
    try:
        current = _deployment_current_host_id()
    except Exception:
        current = None
    if expected_domain_id == '__auto__':
        expected_domain_id = _stored_domain_id()
    env_source = str(os.environ.get('NAUTILUS_SCHEDULER_SOURCE', '') or '').strip().lower()
    effective_source = source
    if env_source == 'docker':
        effective_source = 'docker'
    elif effective_source is None:
        effective_source = env_source
    in_container = Path('/.dockerenv').exists()
    db_engine = get_db_engine()
    if db_engine == 'postgres':
        from django.conf import settings
        db_cfg = settings.DATABASES['default']
        pg_target_key = f"{db_cfg.get('HOST', '127.0.0.1')}:{db_cfg.get('PORT', '5432')}/{db_cfg.get('NAME', '')}"
        return PostgresDeploymentGuard.check(
            config,
            db_engine=db_engine,
            pg_target_key=pg_target_key,
            host_id=host_id,
            current_host_id_value=current,
            source=effective_source,
            in_container=in_container,
            expected_domain_id=expected_domain_id if isinstance(expected_domain_id, str) else None,
        )
    return SQLiteDeploymentGuard.check(
        config,
        db_engine=db_engine,
        db_path=get_db_path(),
        lock_path=get_lock_path(),
        host_id=host_id,
        current_host_id_value=current,
        source=effective_source,
        in_container=in_container,
        expected_domain_id=expected_domain_id if isinstance(expected_domain_id, str) else None,
    )


def _postgres_dsn_from_settings() -> str:
    from django.conf import settings

    db_cfg = settings.DATABASES['default']
    parts = [
        f"dbname={db_cfg.get('NAME') or 'postgres'}",
        f"user={db_cfg.get('USER') or 'postgres'}",
        f"host={db_cfg.get('HOST') or '127.0.0.1'}",
        f"port={db_cfg.get('PORT') or '5432'}",
    ]
    if db_cfg.get('PASSWORD'):
        parts.append(f"password={db_cfg['PASSWORD']}")
    return ' '.join(parts)


def build_backend(
    deployment: DeploymentCheckResult | None = None,
    *,
    db_path: Path | str | None = None,
    lock_path: Path | str | None = None,
):
    if (
        (deployment is not None and deployment.lease_mode == LeaseMode.POSTGRES_SHARED)
        or get_db_engine() == 'postgres'
    ):
        cfg = get_config()
        return PostgresAdvisoryLeaseBackend(
            _postgres_dsn_from_settings(),
            query_timeout_sec=cfg.keeper_query_timeout_sec,
            max_blocking_threads=cfg.watchdog_max_blocking_threads,
            create_schema=False,
        )
    if deployment is not None and deployment.allowed:
        db_path = deployment.db_path or db_path
        lock_path = deployment.lock_path or lock_path
    db_path = Path(db_path) if db_path is not None else get_db_path()
    lock_path = Path(lock_path) if lock_path is not None else get_lock_path()
    if db_path is None:
        raise StartRejected(ReasonCode.DEPLOYMENT_REJECTED)
    return SQLiteLeaseBackend(db_path, lock_path, create_schema=False)


def _load_heartbeat_detailed():
    from apps.core.models import SystemHeartbeat

    hb = SystemHeartbeat.objects.filter(name=HEARTBEAT_NAME).first()
    if hb is None:
        return None, None, None, None
    details = hb.details if isinstance(hb.details, dict) else {}
    snapshot = HeartbeatSnapshot(
        last_seen=hb.last_seen,
        source=details.get('source'),
        instance_id=details.get('instance_id'),
        fencing_token=details.get('fencing_token'),
        process_identity=details.get('process_identity'),
        host_id=details.get('host_id'),
        enrollment_version=details.get('enrollment_version'),
        state=details.get('state'),
    )
    pid = details.get('pid')
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        pid = None
    return snapshot, pid, details.get('process_identity'), details.get('host_id')


def load_heartbeat_snapshot() -> HeartbeatSnapshot | None:
    snapshot, _, _, _ = _load_heartbeat_detailed()
    return snapshot


def load_launch_file_evidence(path: Path | str | None = None) -> LaunchFileEvidence | None:
    launch_path = Path(path) if path is not None else get_launch_path()
    try:
        payload = json.loads(launch_path.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    return LaunchFileEvidence(
        exists=True,
        instance_id=payload.get('instance_id'),
        launch_state=payload.get('state') or ('ACTIVE' if payload.get('pid') else None),
        pid=payload.get('pid') if isinstance(payload.get('pid'), int) and not isinstance(payload.get('pid'), bool) else None,
    )


def load_state_inputs(
    config: SchedulerSafetyConfig,
    backend: SQLiteLeaseBackend,
    *,
    heartbeat: HeartbeatSnapshot | None | object = '__auto__',
    launch_file: LaunchFileEvidence | None | object = '__auto__',
    process_probe: ProcessProbe | None | object = '__auto__',
    legacy_evidence=None,
    now=None,
) -> StateInputs:
    snapshot, pid, process_identity, host_id = _load_heartbeat_detailed()
    if heartbeat != '__auto__':
        snapshot = heartbeat
    if launch_file == '__auto__':
        launch = load_launch_file_evidence()
    else:
        launch = launch_file
    if process_probe == '__auto__':
        if pid is not None:
            probe = probe_process(pid, process_identity, host_id)
        else:
            probe = None
    else:
        probe = process_probe
    return build_channel_state_inputs(
        config,
        backend,
        heartbeat=snapshot,
        process_probe=probe,
        launch_file=launch,
        legacy_evidence=legacy_evidence,
        now=now,
    )


def open_channel_session(
    channel: SchedulerChannel | str,
    *,
    config: SchedulerSafetyConfig | None = None,
    deployment: DeploymentCheckResult | None = None,
    state_inputs: StateInputs | None = None,
    start_keeper: bool | None = None,
    event_sink: SafetyEventSink | None = None,
    instance_id: str | None = None,
    request=None,
) -> ChannelLeaseRuntime:
    channel = SchedulerChannel(channel) if isinstance(channel, str) else channel
    policy = get_channel_policy(channel)
    config = config or get_config()
    if deployment is None:
        deployment = build_deployment(
            config,
            source=policy.source.value if policy.source is not None else None,
        )
    try:
        identity = current_identity()
    except Exception:
        identity = None
    if request is None:
        if identity is None:
            emit_safety_event(
                event_sink or LoggingSafetyEventSink(),
                SafetyEventType.DEPLOYMENT_REJECTED,
                reason_code=ReasonCode.IDENTITY_UNVERIFIED,
                channel=channel.value,
                message=deployment.reason.value,
            )
            raise StartRejected(ReasonCode.IDENTITY_UNVERIFIED)
        request = build_channel_request(
            channel,
            identity=identity,
            lease_domain_id=deployment.domain_id if deployment.allowed else None,
            instance_id=instance_id or os.environ.get('NAUTILUS_SCHEDULER_INSTANCE_ID') or None,
        )
    backend = None
    if deployment.allowed:
        backend = build_backend(deployment)
    else:
        try:
            if get_db_path() is not None:
                backend = build_backend(deployment)
        except StartRejected:
            backend = None
    if state_inputs is None and deployment.allowed and config.enrollment_complete:
        state_inputs = load_state_inputs(config, backend)
    if start_keeper is None:
        start_keeper = policy.lifecycle in ('long_running', 'one_shot')
    return ChannelLeaseRuntime(
        channel,
        config=config,
        backend=backend,
        deployment=deployment,
        request=request,
        state_inputs=state_inputs,
        start_keeper=start_keeper,
        event_sink=event_sink or LoggingSafetyEventSink(),
    )


def prepare_managed_worker_launch(
    *,
    config: SchedulerSafetyConfig | None = None,
    event_sink: SafetyEventSink | None = None,
) -> tuple[PreparedManagedWorker, SQLiteLeaseBackend, DeploymentCheckResult]:
    config = config or get_config()
    identity = current_identity()
    deployment = build_deployment(config, source=Source.WORKER.value)
    backend = None
    inputs = None
    if deployment.allowed:
        backend = build_backend(deployment)
        inputs = load_state_inputs(config, backend)
    prepared = prepare_managed_worker_spawn(
        config=config,
        backend=backend,
        deployment=deployment,
        identity=identity,
        lease_domain_id=deployment.domain_id,
        state_inputs=inputs,
        launcher_pid=os.getpid(),
        event_sink=event_sink,
    )
    return prepared, backend, deployment


@dataclass
class ManagedWorkerLeaseSession:
    guard: SchedulerGuard
    handle: LeaseHandle
    backend: SQLiteLeaseBackend
    keeper: LeaseKeeper
    config: SchedulerSafetyConfig
    event_sink: SafetyEventSink | None = None

    def verify_cycle(self) -> bool:
        valid = self.guard.verify_cycle(self.handle)
        if not valid:
            emit_safety_event(
                self.event_sink,
                SafetyEventType.LEASE_LOST,
                reason_code=self.handle.lost_reason or ReasonCode.LEASE_LOST,
                channel=SchedulerChannel.UI_SPAWN_WORKER.value,
                instance_id=self.handle.identity.instance_id,
                lease_domain_id=self.handle.identity.lease_domain_id,
            )
        return valid

    def release(self) -> None:
        try:
            self.keeper.stop()
        finally:
            if self.guard is not None:
                self.guard.release(self.handle)
            emit_safety_event(
                self.event_sink,
                SafetyEventType.LEASE_LOST if self.handle.lease_lost else SafetyEventType.LEASE_RELEASED,
                reason_code=self.handle.lost_reason or ReasonCode.CLEAN,
                channel=SchedulerChannel.UI_SPAWN_WORKER.value,
                instance_id=self.handle.identity.instance_id,
                lease_domain_id=self.handle.identity.lease_domain_id,
            )

    def __enter__(self) -> LeaseHandle:
        return self.handle

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


def redeem_managed_worker_session(
    *,
    config: SchedulerSafetyConfig | None = None,
    event_sink: SafetyEventSink | None = None,
    launch_path: Path | str | None = None,
) -> ManagedWorkerLeaseSession:
    config = config or get_config()
    deployment = build_deployment(config, source=Source.WORKER.value)
    if not deployment.allowed:
        raise StartRejected(ReasonCode.DEPLOYMENT_REJECTED)
    path = Path(launch_path) if launch_path is not None else get_launch_path()
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError) as exc:
        raise StartRejected(ReasonCode.LEASE_RESERVED) from exc
    instance_id = payload.get('instance_id')
    fencing_token = payload.get('fencing_token')
    expires_raw = payload.get('expires_at')
    launch_domain = payload.get('lease_domain_id')
    if not instance_id or not isinstance(fencing_token, int) or isinstance(fencing_token, bool):
        raise StartRejected(ReasonCode.LEASE_RESERVED)
    if launch_domain and launch_domain != deployment.domain_id:
        raise StartRejected(ReasonCode.DEPLOYMENT_REJECTED)
    from django.utils.dateparse import parse_datetime

    expires_at = parse_datetime(str(expires_raw)) if expires_raw else None
    if expires_at is None:
        raise StartRejected(ReasonCode.LEASE_RESERVED)
    if expires_at.tzinfo is None:
        from django.utils import timezone as dj_timezone
        expires_at = dj_timezone.make_aware(expires_at)
    reservation = LeaseReservation(
        instance_id=instance_id,
        fencing_token=fencing_token,
        expires_at=expires_at,
        launcher_pid=payload.get('launcher_pid'),
        source=Source.WORKER,
        owner_type=OwnerType.MANAGED_WORKER,
        lease_backend='sqlite_filelock',
        lease_domain_id=deployment.domain_id,
    )
    backend = build_backend(deployment)
    identity = current_identity()
    child_request = build_channel_request(
        SchedulerChannel.UI_SPAWN_WORKER,
        identity=identity,
        lease_domain_id=deployment.domain_id,
        instance_id=instance_id,
    )
    prepared = PreparedManagedWorker(
        reservation=reservation,
        request=child_request,
        deployment=deployment,
    )
    handle = redeem_managed_worker(
        prepared,
        config=config,
        backend=backend,
        identity=identity,
        lease_domain_id=deployment.domain_id,
        event_sink=event_sink,
    )
    guard = SchedulerGuard(backend, enrollment_complete=config.enrollment_complete)
    keeper = LeaseKeeper(
        backend,
        handle,
        KeeperConfig(
            interval_sec=config.keeper_interval_sec,
            query_timeout_sec=config.keeper_query_timeout_sec,
            retry_delay_sec=config.keeper_retry_delay_sec,
            max_attempts_per_tick=config.keeper_max_attempts_per_tick,
        ),
    )
    keeper.start()
    return ManagedWorkerLeaseSession(
        guard=guard,
        handle=handle,
        backend=backend,
        keeper=keeper,
        config=config,
        event_sink=event_sink,
    )


def effective_scheduler_state(config: SchedulerSafetyConfig | None = None):
    """Resolve the current effective scheduler state from shared sources.

    Never mutates the lease or processes. Used by both scheduler APIs so
    running/active/state/reason fields have one source of truth. Heartbeat
    evidence is still read for observability when deployment validation fails.
    """
    config = config or get_config()
    deployment = build_deployment(config)
    resolver = EffectiveStateResolver(
        heartbeat_fresh_minutes=config.heartbeat_fresh_minutes,
        heartbeat_future_skew_seconds=config.heartbeat_future_skew_seconds,
    )
    if not deployment.allowed:
        snapshot, pid, process_identity, host_id = _load_heartbeat_detailed()
        probe_process_result = (
            probe_process(pid, process_identity, host_id) if pid is not None else None
        )
        return (
            resolver.resolve(
                StateInputs(
                    heartbeat=snapshot,
                    lease_probe=_empty_probe(deployment.reason.value),
                    process_probe=probe_process_result,
                    enrollment_complete=config.enrollment_complete,
                    deployment_mismatch=True,
                )
            ),
            deployment,
            config,
        )
    try:
        backend = build_backend(deployment)
        inputs = load_state_inputs(config, backend)
    except Exception:
        snapshot, pid, process_identity, host_id = _load_heartbeat_detailed()
        return (
            resolver.resolve(
                StateInputs(
                    heartbeat=snapshot,
                    lease_probe=_empty_probe('backend_error'),
                    process_probe=probe_process(pid, process_identity, host_id) if pid is not None else None,
                    enrollment_complete=config.enrollment_complete,
                )
            ),
            deployment,
            config,
        )
    return resolver.resolve(inputs), deployment, config


def lease_handle_from_row(row, backend) -> LeaseHandle | None:
    """Build a non-owning handle view from an ACTIVE lease row (for stop check)."""
    if row is None or not row.owner_instance_id or row.fencing_token is None:
        return None
    if row.source is None or row.owner_type is None:
        return None
    identity = SchedulerIdentity(
        instance_id=row.owner_instance_id,
        fencing_token=row.fencing_token,
        source=row.source,
        owner_type=row.owner_type,
        lease_backend=row.backend,
        pid=row.pid,
        process_identity=row.process_identity,
        process_started_at=row.process_started_at,
        host_id=row.host_id,
        boot_id=row.boot_id,
        enrollment_version=row.enrollment_version or 'scheduler-safety-v1',
        instance_started_at=row.instance_started_at,
        lease_domain_id=row.lease_domain_id,
    )
    return LeaseHandle(identity=identity, backend=backend, native=None)


def cancel_worker_reservation(reservation: LeaseReservation, backend: SQLiteLeaseBackend | None) -> None:
    """Release a RESERVED row when spawning the child failed; never touches ACTIVE rows."""
    if reservation is None or backend is None:
        return
    try:
        backend.cancel_reservation(reservation.instance_id, reservation.fencing_token)
    except Exception:
        pass


def evaluate_worker_stop_request(
    *,
    launch: dict,
    manual_confirmed: bool = False,
    event_sink: SafetyEventSink | None = None,
):
    """Validate managed-worker ownership/identity/process before Stop.

    Returns ``(decision, handle, backend, deployment)``. Raises StartRejected
    when deployment/lease cannot be evaluated (fail-closed).
    """
    from ..guard import LaunchIdentity
    from ..process import probe_process
    from .channels import evaluate_managed_worker_stop

    config = get_config()
    deployment = build_deployment(config, source=Source.WORKER.value)
    if not deployment.allowed:
        raise StartRejected(ReasonCode.DEPLOYMENT_REJECTED)
    backend = build_backend(deployment)
    effective, _, _ = effective_scheduler_state(config)
    probe = backend.probe()
    row = probe.row
    if not probe.authority_available or not probe.lock_held or row is None or row.owner_instance_id is None:
        from ..guard import StopDecision
        emit_safety_event(
            event_sink,
            SafetyEventType.OWNERSHIP_MISMATCH,
            reason_code=ReasonCode.OWNERSHIP_MISMATCH,
            channel='ui_stop_worker',
            message='no active lease owner',
        )
        return StopDecision(False, ReasonCode.OWNERSHIP_MISMATCH), None, backend, deployment
    handle = lease_handle_from_row(row, backend)
    if handle is None:
        from ..guard import StopDecision
        return StopDecision(False, ReasonCode.OWNERSHIP_MISMATCH), None, backend, deployment
    if (
        launch.get('instance_id') != handle.identity.instance_id
        or launch.get('fencing_token') != handle.identity.fencing_token
        or (launch.get('lease_domain_id') and launch.get('lease_domain_id') != handle.identity.lease_domain_id)
    ):
        from ..guard import StopDecision
        emit_safety_event(
            event_sink,
            SafetyEventType.OWNERSHIP_MISMATCH,
            reason_code=ReasonCode.OWNERSHIP_MISMATCH,
            channel='ui_stop_worker',
            instance_id=handle.identity.instance_id,
            lease_domain_id=handle.identity.lease_domain_id,
        )
        return StopDecision(False, ReasonCode.OWNERSHIP_MISMATCH), handle, backend, deployment
    pid = launch.get('pid')
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        pid = handle.identity.pid
    launch_identity = LaunchIdentity(
        instance_id=str(launch.get('instance_id') or ''),
        pid=pid,
        process_identity=launch.get('process_identity'),
        host_id=launch.get('host_id'),
        source=handle.identity.source,
        owner_type=handle.identity.owner_type,
    )
    process_probe = probe_process(
        launch_identity.pid,
        launch_identity.process_identity or handle.identity.process_identity,
        launch_identity.host_id or handle.identity.host_id,
    )
    decision = evaluate_managed_worker_stop(
        handle,
        launch_identity,
        process_probe,
        effective,
        manual_confirmed=manual_confirmed,
        event_sink=event_sink,
    )
    return decision, handle, backend, deployment


def _empty_probe(reason: str):
    from ..types import LeaseProbe

    return LeaseProbe(
        backend='sqlite_filelock',
        authority_available=False,
        lock_held=False,
        row=None,
        reason_code=ReasonCode.LEASE_PROBE_FAILED,
    )


__all__ = [
    'ManagedWorkerLeaseSession',
    'build_backend',
    'build_deployment',
    'cancel_worker_reservation',
    'current_identity',
    'effective_scheduler_state',
    'evaluate_worker_stop_request',
    'get_config',
    'get_db_engine',
    'get_db_path',
    'get_launch_path',
    'get_lock_path',
    'lease_handle_from_row',
    'load_heartbeat_snapshot',
    'load_launch_file_evidence',
    'load_state_inputs',
    'open_channel_session',
    'prepare_managed_worker_launch',
    'redeem_managed_worker_session',
]
