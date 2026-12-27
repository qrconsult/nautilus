"""Prepared channel adapters for S4.2 (not wired into production entrypoints yet).

Each adapter centralizes deployment validation, effective-state preflight,
lease acquisition/release and keeper ownership. Active entrypoint files are
deliberately untouched until a separate safe integration window.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import uuid

from ..config import SchedulerSafetyConfig
from ..deployment import DeploymentCheckResult, DeploymentReason
from ..guard import (
    LaunchIdentity,
    ManagedStopGuard,
    SchedulerGuard,
    StartRejected,
    StopDecision,
)
from ..keeper import KeeperConfig, LeaseKeeper
from ..lease import LeaseAlreadyHeld, LeaseError, LeaseReserved, SQLiteLeaseBackend
from ..observability import (
    SafetyEventSink,
    SafetyEventType,
    emit_safety_event,
)
from ..process import ProcessIdentity
from ..resolver import (
    EffectiveStateResolver,
    StateInputs,
    detect_legacy_evidence,
)
from ..types import (
    LeaseHandle,
    LeaseRequest,
    LeaseReservation,
    OwnerType,
    ProcessProbe,
    ReasonCode,
    Source,
)


class SchedulerChannel(str, Enum):
    CLI_RUN_SCHEDULER = 'cli_run_scheduler'
    CLI_ONCE = 'cli_once'
    START_DEV = 'start_dev'
    UI_SPAWN_WORKER = 'ui_spawn_worker'
    UI_STOP_WORKER = 'ui_stop_worker'
    RUNTIME_MANAGER = 'runtime_manager'
    LABJOB_SCHEDULER_ONCE = 'labjob_scheduler_once'
    ENSURE_SCHEDULER_RUNNING = 'ensure_scheduler_running'
    ONCHAIN_DCA = 'onchain_dca'
    DOCKER = 'docker'


@dataclass(frozen=True)
class ChannelPolicy:
    channel: SchedulerChannel
    source: Source | None
    owner_type: OwnerType | None
    lifecycle: str
    allowed_sqlite: bool
    description: str


CHANNEL_POLICIES: dict[SchedulerChannel, ChannelPolicy] = {
    SchedulerChannel.CLI_RUN_SCHEDULER: ChannelPolicy(
        SchedulerChannel.CLI_RUN_SCHEDULER, Source.WORKER, OwnerType.EXTERNAL_WORKER,
        'long_running', True, 'CLI run_scheduler acquires shared lease before loop',
    ),
    SchedulerChannel.CLI_ONCE: ChannelPolicy(
        SchedulerChannel.CLI_ONCE, Source.WORKER, OwnerType.EXTERNAL_WORKER,
        'one_shot', True, 'CLI run_scheduler --once acquires and releases around one cycle',
    ),
    SchedulerChannel.START_DEV: ChannelPolicy(
        SchedulerChannel.START_DEV, Source.WORKER, OwnerType.EXTERNAL_WORKER,
        'long_running', True, 'start_dev.ps1 delegates to guarded run_scheduler',
    ),
    SchedulerChannel.UI_SPAWN_WORKER: ChannelPolicy(
        SchedulerChannel.UI_SPAWN_WORKER, Source.WORKER, OwnerType.MANAGED_WORKER,
        'reservation', True, 'UI spawn_worker uses reservation -> redeem and identity handshake',
    ),
    SchedulerChannel.UI_STOP_WORKER: ChannelPolicy(
        SchedulerChannel.UI_STOP_WORKER, None, OwnerType.MANAGED_WORKER,
        'stop_guard', True, 'UI stop_worker uses ownership/identity guard; never kills foreign process',
    ),
    SchedulerChannel.RUNTIME_MANAGER: ChannelPolicy(
        SchedulerChannel.RUNTIME_MANAGER, Source.IN_APP, OwnerType.LOCAL,
        'long_running', True, 'RuntimeServiceManager local loop uses shared lease/guard',
    ),
    SchedulerChannel.LABJOB_SCHEDULER_ONCE: ChannelPolicy(
        SchedulerChannel.LABJOB_SCHEDULER_ONCE, Source.IN_APP, OwnerType.LOCAL,
        'one_shot', True, 'LabJob scheduler_once uses one-shot guarded lease',
    ),
    SchedulerChannel.ENSURE_SCHEDULER_RUNNING: ChannelPolicy(
        SchedulerChannel.ENSURE_SCHEDULER_RUNNING, Source.IN_APP, OwnerType.LOCAL,
        'disabled', False, 'legacy auto-start is explicitly disabled/fail-closed in SQLite profile',
    ),
    SchedulerChannel.ONCHAIN_DCA: ChannelPolicy(
        SchedulerChannel.ONCHAIN_DCA, None, None,
        'lease_bound', True, 'onchain refresh must run inside an existing lease/guard checkpoint',
    ),
    SchedulerChannel.DOCKER: ChannelPolicy(
        SchedulerChannel.DOCKER, Source.DOCKER, OwnerType.DOCKER,
        'disabled', False, 'Docker scheduler is forbidden in SQLite single-host profile',
    ),
}


def get_channel_policy(channel: SchedulerChannel | str) -> ChannelPolicy:
    if isinstance(channel, str):
        channel = SchedulerChannel(channel)
    return CHANNEL_POLICIES[channel]


def build_channel_request(
    channel: SchedulerChannel | str,
    *,
    identity: ProcessIdentity,
    lease_domain_id: str | None,
    instance_id: str | None = None,
    enrollment_version: str = 'scheduler-safety-v1',
) -> LeaseRequest:
    policy = get_channel_policy(channel)
    if not policy.allowed_sqlite or policy.lifecycle in ('disabled', 'lease_bound', 'stop_guard'):
        raise StartRejected(ReasonCode.CHANNEL_DISABLED)
    if policy.source is None or policy.owner_type is None:
        raise StartRejected(ReasonCode.CHANNEL_DISABLED)
    return LeaseRequest(
        instance_id=instance_id or str(uuid.uuid4()),
        source=policy.source,
        owner_type=policy.owner_type,
        pid=identity.pid,
        process_identity=identity.process_identity,
        process_started_at=identity.process_started_at,
        host_id=identity.host_id,
        boot_id=identity.boot_id,
        enrollment_version=enrollment_version,
        instance_started_at=identity.process_started_at,
        lease_domain_id=lease_domain_id,
    )


def build_channel_state_inputs(
    config: SchedulerSafetyConfig,
    backend: SQLiteLeaseBackend,
    *,
    heartbeat=None,
    process_probe: ProcessProbe | None = None,
    launch_file=None,
    legacy_evidence=None,
    now=None,
) -> StateInputs:
    probe = backend.probe()
    if legacy_evidence is None:
        legacy_evidence = detect_legacy_evidence(
            heartbeat=heartbeat,
            lease_probe=probe,
            launch_file=launch_file,
            now=now,
        )
    return StateInputs(
        heartbeat=heartbeat,
        lease_probe=probe,
        process_probe=process_probe,
        enrollment_complete=config.enrollment_complete,
        legacy_evidence=tuple(legacy_evidence),
        now=now,
        heartbeat_fresh_minutes=config.heartbeat_fresh_minutes,
        heartbeat_future_skew_seconds=config.heartbeat_future_skew_seconds,
    )


class ChannelLeaseRuntime:
    """Guard session for a single launch channel.

    This is a prepared adapter: active production entrypoints do not import it
    yet. It enforces deployment, enrollment, effective-state preflight and
    releases the lease on context exit (including exceptions).
    """

    def __init__(
        self,
        channel: SchedulerChannel | str,
        *,
        config: SchedulerSafetyConfig,
        backend: SQLiteLeaseBackend,
        deployment: DeploymentCheckResult,
        request: LeaseRequest | None,
        state_inputs: StateInputs | None = None,
        resolver: EffectiveStateResolver | None = None,
        keeper_config: KeeperConfig | None = None,
        start_keeper: bool = True,
        event_sink: SafetyEventSink | None = None,
    ):
        self.channel = SchedulerChannel(channel) if isinstance(channel, str) else channel
        self.policy = get_channel_policy(self.channel)
        self.config = config
        self.backend = backend
        self.deployment = deployment
        self.request = request
        self.state_inputs = state_inputs
        self.resolver = resolver
        self.keeper_config = keeper_config or KeeperConfig(
            interval_sec=config.keeper_interval_sec,
            query_timeout_sec=config.keeper_query_timeout_sec,
            retry_delay_sec=config.keeper_retry_delay_sec,
            max_attempts_per_tick=config.keeper_max_attempts_per_tick,
        )
        self.start_keeper = start_keeper
        self.event_sink = event_sink
        self.guard: SchedulerGuard | None = None
        self.handle: LeaseHandle | None = None
        self.keeper: LeaseKeeper | None = None

    def _reject(self, reason: ReasonCode, *, event: SafetyEventType = SafetyEventType.START_REJECTED, message: str = ''):
        emit_safety_event(
            self.event_sink,
            event,
            reason_code=reason,
            channel=self.channel.value,
            lease_domain_id=self.deployment.domain_id,
            instance_id=self.request.instance_id if self.request else None,
            message=message or None,
        )
        raise StartRejected(reason)

    def acquire(self, state_inputs: StateInputs | None = None) -> LeaseHandle:
        if (
            not self.policy.allowed_sqlite
            or self.policy.lifecycle in ('disabled', 'lease_bound', 'stop_guard', 'reservation')
        ):
            self._reject(ReasonCode.CHANNEL_DISABLED, event=SafetyEventType.CHANNEL_DISABLED)
        if not self.deployment.allowed:
            self._reject(
                ReasonCode.DEPLOYMENT_REJECTED,
                event=SafetyEventType.DEPLOYMENT_REJECTED,
                message=self.deployment.reason.value,
            )
        if not self.config.enrollment_complete:
            self._reject(
                ReasonCode.ENROLLMENT_INCOMPLETE,
                event=SafetyEventType.START_REJECTED,
                message='enrollment_complete is false',
            )
        if self.request is None:
            self._reject(ReasonCode.START_REJECTED, message='lease request is missing')
        inputs = state_inputs or self.state_inputs
        if inputs is None:
            self._reject(ReasonCode.START_REJECTED, message='state inputs are missing')
        guard = SchedulerGuard(
            self.backend,
            enrollment_complete=self.config.enrollment_complete,
            resolver=self.resolver,
        )
        self.guard = guard
        try:
            handle = guard.acquire_start(self.request, inputs)
        except StartRejected as exc:
            emit_safety_event(
                self.event_sink,
                SafetyEventType.START_REJECTED,
                reason_code=exc.reason_code,
                channel=self.channel.value,
                lease_domain_id=self.deployment.domain_id,
                instance_id=self.request.instance_id,
            )
            raise
        except LeaseAlreadyHeld as exc:
            self._reject(ReasonCode.LEASE_ALREADY_HELD, message=str(exc))
        except LeaseReserved as exc:
            self._reject(ReasonCode.LEASE_RESERVED, message=str(exc))
        except LeaseError as exc:
            self._reject(ReasonCode.START_REJECTED, message=str(exc))
        self.handle = handle
        if self.start_keeper:
            self.keeper = LeaseKeeper(self.backend, handle, self.keeper_config)
            self.keeper.start()
        emit_safety_event(
            self.event_sink,
            SafetyEventType.LEASE_ACQUIRED,
            reason_code=ReasonCode.CLEAN,
            state='RUNNING',
            channel=self.channel.value,
            instance_id=handle.identity.instance_id,
            lease_domain_id=handle.identity.lease_domain_id,
        )
        return handle

    def verify_cycle(self) -> bool:
        if self.guard is None or self.handle is None:
            return False
        valid = self.guard.verify_cycle(self.handle)
        if not valid:
            emit_safety_event(
                self.event_sink,
                SafetyEventType.LEASE_LOST,
                reason_code=self.handle.lost_reason or ReasonCode.LEASE_LOST,
                channel=self.channel.value,
                instance_id=self.handle.identity.instance_id,
                lease_domain_id=self.handle.identity.lease_domain_id,
            )
        return valid

    def release(self) -> None:
        if self.handle is None:
            return
        if self.keeper is not None:
            self.keeper.stop()
        if self.guard is not None:
            self.guard.release(self.handle)
        event_type = SafetyEventType.LEASE_LOST if self.handle.lease_lost else SafetyEventType.LEASE_RELEASED
        reason = self.handle.lost_reason or ReasonCode.CLEAN
        emit_safety_event(
            self.event_sink,
            event_type,
            reason_code=reason,
            channel=self.channel.value,
            instance_id=self.handle.identity.instance_id,
            lease_domain_id=self.handle.identity.lease_domain_id,
        )
        self.handle = None
        self.keeper = None
        self.guard = None

    def __enter__(self) -> LeaseHandle:
        return self.acquire()

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


@dataclass(frozen=True)
class PreparedManagedWorker:
    reservation: LeaseReservation
    request: LeaseRequest
    deployment: DeploymentCheckResult


def prepare_managed_worker_spawn(
    *,
    config: SchedulerSafetyConfig,
    backend: SQLiteLeaseBackend,
    deployment: DeploymentCheckResult,
    identity: ProcessIdentity,
    lease_domain_id: str | None,
    state_inputs: StateInputs,
    launcher_pid: int | None,
    event_sink: SafetyEventSink | None = None,
) -> PreparedManagedWorker:
    channel = SchedulerChannel.UI_SPAWN_WORKER
    if not deployment.allowed:
        emit_safety_event(
            event_sink, SafetyEventType.DEPLOYMENT_REJECTED,
            reason_code=ReasonCode.DEPLOYMENT_REJECTED, channel=channel.value,
            lease_domain_id=deployment.domain_id, message=deployment.reason.value,
        )
        raise StartRejected(ReasonCode.DEPLOYMENT_REJECTED)
    if not config.enrollment_complete:
        emit_safety_event(
            event_sink, SafetyEventType.START_REJECTED,
            reason_code=ReasonCode.ENROLLMENT_INCOMPLETE, channel=channel.value,
            lease_domain_id=deployment.domain_id,
        )
        raise StartRejected(ReasonCode.ENROLLMENT_INCOMPLETE)
    request = build_channel_request(
        channel, identity=identity, lease_domain_id=lease_domain_id,
    )
    guard = SchedulerGuard(backend, enrollment_complete=config.enrollment_complete)
    try:
        reservation = guard.reserve_start(
            request,
            state_inputs,
            launcher_pid=launcher_pid,
            ttl_sec=config.reservation_ttl_seconds,
        )
    except StartRejected as exc:
        emit_safety_event(
            event_sink, SafetyEventType.START_REJECTED,
            reason_code=exc.reason_code, channel=channel.value,
            lease_domain_id=deployment.domain_id, instance_id=request.instance_id,
        )
        raise
    except LeaseReserved as exc:
        emit_safety_event(
            event_sink, SafetyEventType.START_REJECTED,
            reason_code=ReasonCode.LEASE_RESERVED, channel=channel.value,
            lease_domain_id=deployment.domain_id, instance_id=request.instance_id,
            message=str(exc),
        )
        raise StartRejected(ReasonCode.LEASE_RESERVED) from exc
    except LeaseError as exc:
        emit_safety_event(
            event_sink, SafetyEventType.START_REJECTED,
            reason_code=ReasonCode.START_REJECTED, channel=channel.value,
            lease_domain_id=deployment.domain_id, instance_id=request.instance_id,
            message=str(exc),
        )
        raise StartRejected(ReasonCode.START_REJECTED) from exc
    emit_safety_event(
        event_sink, SafetyEventType.STATE_SNAPSHOT,
        reason_code=ReasonCode.LAUNCH_RESERVATION_ACTIVE, state='STARTING',
        channel=channel.value, instance_id=reservation.instance_id,
        lease_domain_id=lease_domain_id,
    )
    return PreparedManagedWorker(
        reservation=reservation,
        request=request,
        deployment=deployment,
    )


def redeem_managed_worker(
    prepared: PreparedManagedWorker,
    *,
    config: SchedulerSafetyConfig,
    backend: SQLiteLeaseBackend,
    identity: ProcessIdentity,
    lease_domain_id: str | None,
    event_sink: SafetyEventSink | None = None,
) -> LeaseHandle:
    channel = SchedulerChannel.UI_SPAWN_WORKER
    if not prepared.deployment.allowed or not config.enrollment_complete:
        raise StartRejected(ReasonCode.ENROLLMENT_INCOMPLETE if not config.enrollment_complete else ReasonCode.DEPLOYMENT_REJECTED)
    child_request = build_channel_request(
        channel,
        identity=identity,
        lease_domain_id=lease_domain_id,
        instance_id=prepared.reservation.instance_id,
    )
    guard = SchedulerGuard(backend, enrollment_complete=config.enrollment_complete)
    try:
        handle = guard.redeem_start(prepared.reservation, child_request)
    except LeaseError as exc:
        emit_safety_event(
            event_sink, SafetyEventType.START_REJECTED,
            reason_code=ReasonCode.START_REJECTED, channel=channel.value,
            instance_id=prepared.reservation.instance_id,
            lease_domain_id=lease_domain_id, message=str(exc),
        )
        raise StartRejected(ReasonCode.START_REJECTED) from exc
    emit_safety_event(
        event_sink, SafetyEventType.LEASE_ACQUIRED,
        reason_code=ReasonCode.CLEAN, state='RUNNING', channel=channel.value,
        instance_id=handle.identity.instance_id,
        lease_domain_id=handle.identity.lease_domain_id,
    )
    return handle


def evaluate_managed_worker_stop(
    handle: LeaseHandle,
    launch_identity: LaunchIdentity | None,
    process_probe: ProcessProbe | None,
    effective_state,
    *,
    manual_confirmed: bool = False,
    event_sink: SafetyEventSink | None = None,
) -> StopDecision:
    if launch_identity is None:
        emit_safety_event(
            event_sink, SafetyEventType.OWNERSHIP_MISMATCH,
            reason_code=ReasonCode.OWNERSHIP_MISMATCH, channel=SchedulerChannel.UI_STOP_WORKER.value,
            instance_id=handle.identity.instance_id,
            lease_domain_id=handle.identity.lease_domain_id,
        )
        return StopDecision(False, ReasonCode.OWNERSHIP_MISMATCH)
    decision = ManagedStopGuard.check(
        handle,
        launch_identity,
        process_probe,
        effective_state,
        manual_confirmed=manual_confirmed,
    )
    if not decision.allowed and decision.reason_code in (
        ReasonCode.IDENTITY_MISMATCH,
        ReasonCode.OWNERSHIP_MISMATCH,
    ):
        emit_safety_event(
            event_sink, SafetyEventType.OWNERSHIP_MISMATCH,
            reason_code=decision.reason_code, channel=SchedulerChannel.UI_STOP_WORKER.value,
            instance_id=handle.identity.instance_id,
            lease_domain_id=handle.identity.lease_domain_id,
        )
    return decision


__all__ = [
    'CHANNEL_POLICIES',
    'ChannelLeaseRuntime',
    'ChannelPolicy',
    'PreparedManagedWorker',
    'SchedulerChannel',
    'build_channel_request',
    'build_channel_state_inputs',
    'evaluate_managed_worker_stop',
    'get_channel_policy',
    'prepare_managed_worker_spawn',
    'redeem_managed_worker',
]
