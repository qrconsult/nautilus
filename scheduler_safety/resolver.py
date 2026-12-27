"""Effective scheduler state resolver.

The resolver is pure: it evaluates heartbeat, lease probe, process probe,
legacy evidence and deployment policy. It never starts or stops processes and
never modifies lease rows.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from .config import (
    DEFAULT_HEARTBEAT_FRESH_MINUTES,
    DEFAULT_HEARTBEAT_FUTURE_SKEW_SECONDS,
)
from .types import (
    HeartbeatState,
    LeaseProbe,
    LeaseStatus,
    OwnerType,
    ProcessProbe,
    ProcessState,
    ReasonCode,
    SchedulerState,
    Source,
)


@dataclass(frozen=True)
class HeartbeatSnapshot:
    last_seen: datetime | None = None
    source: str | Source | None = None
    instance_id: str | None = None
    fencing_token: int | None = None
    process_identity: str | None = None
    host_id: str | None = None
    enrollment_version: str | None = None
    state: str | None = None

    @property
    def has_lease_identity(self) -> bool:
        return bool(self.instance_id and self.fencing_token is not None and self.enrollment_version)


@dataclass(frozen=True)
class LaunchFileEvidence:
    exists: bool = False
    instance_id: str | None = None
    launch_state: str | None = None
    pid: int | None = None


@dataclass(frozen=True)
class StateInputs:
    heartbeat: HeartbeatSnapshot | None
    lease_probe: LeaseProbe
    process_probe: ProcessProbe | None = None
    enrollment_complete: bool = False
    deployment_mismatch: bool = False
    legacy_evidence: tuple[str, ...] = ()
    conflict: bool = False
    conflict_reason: ReasonCode | None = None
    now: datetime | None = None
    heartbeat_fresh_minutes: float = 15.0
    heartbeat_future_skew_seconds: float = 300.0


@dataclass(frozen=True)
class EffectiveState:
    state: SchedulerState
    reason_code: ReasonCode
    heartbeat_state: HeartbeatState
    process_state: ProcessState | None
    heartbeat_age_seconds: float | None
    owner_type: OwnerType | None
    local: bool
    external: bool
    can_start: bool
    can_stop_local: bool
    can_stop_managed: bool


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def detect_legacy_evidence(
    *,
    heartbeat: HeartbeatSnapshot | None,
    lease_probe: LeaseProbe,
    launch_file: LaunchFileEvidence | None = None,
    now: datetime | None = None,
) -> tuple[str, ...]:
    """Return legacy-evidence reason strings.

    Only a heartbeat/launch that matches the currently authoritative ACTIVE
    lease is considered enrolled. Any other historical or orphaned artifact is
    legacy evidence and blocks STOPPED/Start.
    """
    now = _aware(now) or datetime.now(timezone.utc)
    row = lease_probe.row
    active_owner = bool(
        lease_probe.lock_held
        and row is not None
        and row.status == LeaseStatus.ACTIVE
    )
    evidence: list[str] = []

    if heartbeat is not None:
        matches_last_lease = bool(
            row is not None
            and heartbeat.has_lease_identity
            and row.status in (LeaseStatus.ACTIVE, LeaseStatus.RELEASED)
            and heartbeat.instance_id == row.owner_instance_id
            and heartbeat.fencing_token == row.fencing_token
        )
        if not heartbeat.has_lease_identity:
            evidence.append('heartbeat_without_lease')
        elif active_owner:
            if (
                heartbeat.instance_id != row.owner_instance_id
                or heartbeat.fencing_token != row.fencing_token
            ):
                evidence.append('heartbeat_without_lease')
        elif not matches_last_lease:
            evidence.append('heartbeat_without_lease')

    if launch_file is not None and launch_file.exists:
        matches_active = bool(
            active_owner
            and launch_file.instance_id
            and launch_file.instance_id == row.owner_instance_id
        )
        matches_last_lease = bool(
            row is not None
            and row.status in (LeaseStatus.ACTIVE, LeaseStatus.RELEASED)
            and launch_file.instance_id
            and launch_file.instance_id == row.owner_instance_id
        )
        if not (matches_active or matches_last_lease):
            evidence.append('launch_file_without_lease')

    if (
        row is not None
        and row.status == LeaseStatus.RESERVED
        and row.reserved_until is not None
        and row.reserved_until <= now
    ):
        evidence.append('launch_reservation_expired')

    return tuple(dict.fromkeys(evidence))


class EffectiveStateResolver:
    def __init__(
        self,
        *,
        heartbeat_fresh_minutes: float = DEFAULT_HEARTBEAT_FRESH_MINUTES,
        heartbeat_future_skew_seconds: float = DEFAULT_HEARTBEAT_FUTURE_SKEW_SECONDS,
    ):
        self.heartbeat_fresh_minutes = float(heartbeat_fresh_minutes)
        self.heartbeat_future_skew_seconds = float(heartbeat_future_skew_seconds)

    def _heartbeat_state(
        self,
        heartbeat: HeartbeatSnapshot | None,
        now: datetime,
        fresh_minutes: float,
        future_skew_seconds: float,
    ) -> tuple[HeartbeatState, float | None, bool]:
        if heartbeat is None or heartbeat.last_seen is None:
            return HeartbeatState.MISSING, None, False
        last_seen = _aware(heartbeat.last_seen)
        age = (now - last_seen).total_seconds()
        if age < -future_skew_seconds:
            return HeartbeatState.MISSING, age, True
        if age < 0:
            age = 0.0
        if age <= fresh_minutes * 60.0:
            return HeartbeatState.FRESH, age, False
        return HeartbeatState.STALE, age, False

    def resolve(self, inputs: StateInputs) -> EffectiveState:
        now = _aware(inputs.now) or datetime.now(timezone.utc)
        heartbeat_state, age_seconds, clock_skew = self._heartbeat_state(
            inputs.heartbeat,
            now,
            inputs.heartbeat_fresh_minutes,
            inputs.heartbeat_future_skew_seconds,
        )
        probe = inputs.lease_probe
        row = probe.row
        process_probe = inputs.process_probe
        process_state = process_probe.state if process_probe is not None else None
        if process_state is None and row is not None and row.owner_type == OwnerType.DOCKER:
            process_state = ProcessState.NOT_APPLICABLE

        active_owner = row.owner_type if (probe.lock_held and row is not None and row.status == LeaseStatus.ACTIVE) else None
        local = active_owner == OwnerType.LOCAL
        external = active_owner in (OwnerType.MANAGED_WORKER, OwnerType.EXTERNAL_WORKER, OwnerType.DOCKER)

        def result(
            state: SchedulerState,
            reason: ReasonCode,
            *,
            owner_type: OwnerType | None = active_owner,
            local_flag: bool | None = None,
            external_flag: bool | None = None,
            can_start: bool = False,
            can_stop_local: bool = False,
            can_stop_managed: bool = False,
        ) -> EffectiveState:
            return EffectiveState(
                state=state,
                reason_code=reason,
                heartbeat_state=heartbeat_state,
                process_state=process_state,
                heartbeat_age_seconds=age_seconds,
                owner_type=owner_type,
                local=local if local_flag is None else local_flag,
                external=external if external_flag is None else external_flag,
                can_start=can_start,
                can_stop_local=can_stop_local,
                can_stop_managed=can_stop_managed,
            )

        if inputs.deployment_mismatch:
            return result(SchedulerState.UNKNOWN, ReasonCode.DEPLOYMENT_MISMATCH)
        if not probe.authority_available:
            return result(SchedulerState.UNKNOWN, ReasonCode.LEASE_PROBE_FAILED)
        if inputs.conflict:
            return result(
                SchedulerState.CONFLICT,
                inputs.conflict_reason or ReasonCode.CONFLICT_MULTIPLE_OWNERS,
            )
        if inputs.legacy_evidence and probe.lock_held:
            return result(SchedulerState.CONFLICT, ReasonCode.CONFLICT_LEGACY)
        if clock_skew:
            return result(SchedulerState.UNKNOWN, ReasonCode.CLOCK_SKEW)

        if inputs.legacy_evidence:
            if heartbeat_state == HeartbeatState.STALE and process_state == ProcessState.ALIVE:
                return result(
                    SchedulerState.STALE,
                    ReasonCode.LEGACY_NO_LEASE,
                    owner_type=row.owner_type if row is not None else None,
                )
            return result(
                SchedulerState.UNKNOWN,
                ReasonCode.LEGACY_NO_LEASE,
                owner_type=row.owner_type if row is not None else None,
            )
        if not inputs.enrollment_complete:
            return result(SchedulerState.UNKNOWN, ReasonCode.ENROLLMENT_INCOMPLETE)

        if probe.lock_held:
            if row is None or row.status != LeaseStatus.ACTIVE or row.owner_type is None:
                return result(SchedulerState.UNKNOWN, ReasonCode.LEASE_RECORD_MISSING)
            if row.owner_type == OwnerType.DOCKER:
                if heartbeat_state == HeartbeatState.FRESH:
                    return result(
                        SchedulerState.RUNNING,
                        ReasonCode.ALIVE_VERIFIED,
                        can_stop_local=False,
                        can_stop_managed=False,
                    )
                if heartbeat_state == HeartbeatState.STALE:
                    return result(SchedulerState.STALE, ReasonCode.HEARTBEAT_STALE)
                return result(SchedulerState.UNKNOWN, ReasonCode.OWNER_UNCONFIRMED)

            if process_state is None or process_state == ProcessState.UNKNOWN:
                return result(SchedulerState.UNKNOWN, ReasonCode.PID_UNKNOWN)
            if process_state == ProcessState.DEAD:
                if heartbeat_state == HeartbeatState.FRESH:
                    return result(SchedulerState.UNKNOWN, ReasonCode.HEARTBEAT_PROCESS_MISMATCH)
                return result(SchedulerState.UNKNOWN, ReasonCode.HEARTBEAT_PROCESS_CONTRADICTION)
            if process_state == ProcessState.ALIVE:
                if heartbeat_state == HeartbeatState.FRESH:
                    can_stop_local = row.owner_type == OwnerType.LOCAL
                    can_stop_managed = row.owner_type == OwnerType.MANAGED_WORKER
                    return result(
                        SchedulerState.RUNNING,
                        ReasonCode.ALIVE_VERIFIED,
                        can_stop_local=can_stop_local,
                        can_stop_managed=can_stop_managed,
                    )
                if heartbeat_state == HeartbeatState.STALE:
                    can_stop_local = row.owner_type == OwnerType.LOCAL
                    can_stop_managed = row.owner_type == OwnerType.MANAGED_WORKER
                    return result(
                        SchedulerState.STALE,
                        ReasonCode.HEARTBEAT_STALE,
                        can_stop_local=can_stop_local,
                        can_stop_managed=can_stop_managed,
                    )
                return result(SchedulerState.UNKNOWN, ReasonCode.HEARTBEAT_MISSING_PROCESS_ALIVE)
            return result(SchedulerState.UNKNOWN, ReasonCode.PID_UNKNOWN)

        # No authority lock held: row status alone never proves a live owner.
        if row is not None and row.status == LeaseStatus.RESERVED:
            if row.reserved_until is not None and row.reserved_until <= now:
                return result(SchedulerState.UNKNOWN, ReasonCode.LAUNCH_RESERVATION_EXPIRED, owner_type=None)
            return result(SchedulerState.UNKNOWN, ReasonCode.LAUNCH_RESERVATION_ACTIVE, owner_type=None)

        if row is not None and row.status == LeaseStatus.ACTIVE:
            # Orphaned ACTIVE row: the old lock is gone.
            if heartbeat_state == HeartbeatState.FRESH:
                return result(SchedulerState.UNKNOWN, ReasonCode.HEARTBEAT_WITHOUT_LEASE, owner_type=None)
            if row.owner_type == OwnerType.DOCKER:
                return result(SchedulerState.UNKNOWN, ReasonCode.LEASE_RECORD_ORPHANED, owner_type=None)
            if process_state == ProcessState.ALIVE:
                return result(SchedulerState.UNKNOWN, ReasonCode.LEASE_LOST_PROCESS_ALIVE, owner_type=None)
            if process_state in (ProcessState.UNKNOWN, None, ProcessState.NOT_APPLICABLE):
                return result(SchedulerState.UNKNOWN, ReasonCode.PID_UNKNOWN, owner_type=None)
            if process_state == ProcessState.DEAD:
                return result(
                    SchedulerState.STOPPED,
                    ReasonCode.CLEAN_AFTER_CRASH,
                    owner_type=None,
                    can_start=True,
                )
            return result(SchedulerState.UNKNOWN, ReasonCode.PID_UNKNOWN, owner_type=None)

        # RELEASED row or no row at all.
        if heartbeat_state == HeartbeatState.FRESH:
            return result(SchedulerState.UNKNOWN, ReasonCode.HEARTBEAT_WITHOUT_LEASE, owner_type=None)
        if heartbeat_state == HeartbeatState.STALE:
            if process_state == ProcessState.ALIVE:
                return result(SchedulerState.UNKNOWN, ReasonCode.LEASE_LOST_PROCESS_ALIVE, owner_type=None)
            if process_state == ProcessState.UNKNOWN:
                return result(SchedulerState.UNKNOWN, ReasonCode.PID_UNKNOWN, owner_type=None)
            return result(
                SchedulerState.STOPPED,
                ReasonCode.CLEAN_AFTER_CRASH,
                owner_type=None,
                can_start=True,
            )
        # MISSING heartbeat.
        if process_state == ProcessState.ALIVE:
            return result(SchedulerState.UNKNOWN, ReasonCode.LEASE_LOST_PROCESS_ALIVE, owner_type=None)
        if process_state == ProcessState.UNKNOWN:
            return result(SchedulerState.UNKNOWN, ReasonCode.PID_UNKNOWN, owner_type=None)
        return result(SchedulerState.STOPPED, ReasonCode.CLEAN, owner_type=None, can_start=True)


__all__ = [
    'EffectiveState',
    'EffectiveStateResolver',
    'HeartbeatSnapshot',
    'LaunchFileEvidence',
    'StateInputs',
    'detect_legacy_evidence',
]
