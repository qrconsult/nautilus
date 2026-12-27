"""Shared types for the isolated scheduler safety package."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import threading


class ProcessState(str, Enum):
    ALIVE = 'ALIVE'
    DEAD = 'DEAD'
    UNKNOWN = 'UNKNOWN'
    NOT_APPLICABLE = 'N/A'


class SchedulerState(str, Enum):
    RUNNING = 'RUNNING'
    STOPPED = 'STOPPED'
    STALE = 'STALE'
    UNKNOWN = 'UNKNOWN'
    CONFLICT = 'CONFLICT'


class HeartbeatState(str, Enum):
    FRESH = 'FRESH'
    STALE = 'STALE'
    MISSING = 'MISSING'


class LeaseStatus(str, Enum):
    RESERVED = 'RESERVED'
    ACTIVE = 'ACTIVE'
    RELEASED = 'RELEASED'


class Source(str, Enum):
    IN_APP = 'in_app'
    WORKER = 'worker'
    DOCKER = 'docker'


class OwnerType(str, Enum):
    LOCAL = 'local'
    MANAGED_WORKER = 'managed_worker'
    EXTERNAL_WORKER = 'external_worker'
    DOCKER = 'docker'
    NONE = 'none'


class ReasonCode(str, Enum):
    ALIVE_VERIFIED = 'alive_verified'
    IDENTITY_MISMATCH = 'identity_mismatch'
    NO_SUCH_PROCESS = 'no_such_process'
    PERMISSION_DENIED = 'permission_denied'
    EXITED = 'exited'
    OS_ERROR = 'os_error'
    TIMEOUT = 'timeout'
    IDENTITY_UNVERIFIED = 'identity_unverified'
    HOST_MISMATCH = 'host_mismatch'
    ZOMBIE = 'zombie'
    NOT_OBSERVABLE = 'not_observable'

    CLEAN = 'clean'
    CLEAN_AFTER_CRASH = 'clean_after_crash'
    LEGACY_NO_LEASE = 'legacy_no_lease'
    ENROLLMENT_INCOMPLETE = 'enrollment_incomplete'
    LEASE_PROBE_FAILED = 'lease_probe_failed'
    HEARTBEAT_STALE = 'heartbeat_stale'
    PID_UNKNOWN = 'pid_unknown'
    HEARTBEAT_PROCESS_MISMATCH = 'heartbeat_process_mismatch'
    HEARTBEAT_PROCESS_CONTRADICTION = 'heartbeat_process_contradiction'
    HEARTBEAT_MISSING_PROCESS_ALIVE = 'heartbeat_missing_process_alive'
    HEARTBEAT_WITHOUT_LEASE = 'heartbeat_without_lease'
    LEASE_LOST_PROCESS_ALIVE = 'lease_lost_process_alive'
    LEASE_RECORD_ORPHANED = 'lease_record_orphaned'
    LEASE_RECORD_MISSING = 'lease_record_missing'
    LAUNCH_RESERVATION_ACTIVE = 'launch_reservation_active'
    LAUNCH_RESERVATION_EXPIRED = 'launch_reservation_expired'
    OWNER_UNCONFIRMED = 'owner_unconfirmed'
    CONFLICT_LOCAL_EXTERNAL = 'conflict_local_external'
    CONFLICT_MULTIPLE_OWNERS = 'conflict_multiple_owners'
    CONFLICT_LEGACY = 'conflict_legacy'
    DEPLOYMENT_MISMATCH = 'deployment_mismatch'
    DOCKER_UNOBSERVABLE = 'docker_unobservable'
    CLOCK_SKEW = 'clock_skew'
    LEASE_ALREADY_HELD = 'lease_already_held'
    LEASE_RESERVED = 'lease_reserved'
    RESERVATION_EXPIRED = 'reservation_expired'
    FENCING_MISMATCH = 'fencing_mismatch'
    LEASE_LOST = 'lease_lost'
    LEASE_REQUIRED = 'lease_required'
    RELEASED = 'released'
    START_REJECTED = 'start_rejected'
    CHANNEL_DISABLED = 'channel_disabled'
    DEPLOYMENT_REJECTED = 'deployment_rejected'
    OWNERSHIP_MISMATCH = 'ownership_mismatch'
    ONCHAIN_ABORTED = 'onchain_aborted'
    WATCHDOG_CAPACITY_EXHAUSTED = 'watchdog_capacity_exhausted'


@dataclass(frozen=True)
class ProcessProbe:
    state: ProcessState
    reason_code: ReasonCode
    observed_pid: int | None = None
    observed_identity: str | None = None
    observed_started_at: datetime | None = None
    probe_ms: int = 0


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int | None
    host_id: str | None
    boot_id: str | None
    process_identity: str | None
    process_started_at: datetime | None = None


@dataclass(frozen=True)
class SchedulerIdentity:
    instance_id: str
    fencing_token: int
    source: Source
    owner_type: OwnerType
    lease_backend: str
    pid: int | None = None
    process_identity: str | None = None
    process_started_at: datetime | None = None
    host_id: str | None = None
    boot_id: str | None = None
    enrollment_version: str = 'scheduler-safety-v1'
    instance_started_at: datetime | None = None
    lease_domain_id: str | None = None


@dataclass(frozen=True)
class LeaseRequest:
    instance_id: str
    source: Source
    owner_type: OwnerType
    pid: int | None = None
    process_identity: str | None = None
    process_started_at: datetime | None = None
    host_id: str | None = None
    boot_id: str | None = None
    enrollment_version: str = 'scheduler-safety-v1'
    instance_started_at: datetime | None = None
    lease_domain_id: str | None = None


@dataclass(frozen=True)
class SchedulerLeaseRecord:
    key: str
    backend: str
    status: LeaseStatus
    owner_instance_id: str | None
    fencing_token: int
    source: Source | None
    owner_type: OwnerType | None
    enrollment_version: str | None
    pid: int | None
    process_identity: str | None
    process_started_at: datetime | None
    host_id: str | None
    boot_id: str | None
    instance_started_at: datetime | None
    acquired_at: datetime | None
    reserved_until: datetime | None
    launcher_pid: int | None
    heartbeat_at: datetime | None
    released_at: datetime | None
    release_reason: str | None
    updated_at: datetime | None
    lease_domain_id: str | None = None


@dataclass(frozen=True)
class LeaseProbe:
    backend: str
    authority_available: bool
    lock_held: bool
    row: SchedulerLeaseRecord | None = None
    reason_code: ReasonCode | None = None


@dataclass(frozen=True)
class LeaseReservation:
    instance_id: str
    fencing_token: int
    expires_at: datetime
    launcher_pid: int | None
    source: Source
    owner_type: OwnerType
    lease_backend: str
    lease_domain_id: str | None = None


@dataclass
class LeaseHandle:
    identity: SchedulerIdentity
    backend: object = field(repr=False, compare=False)
    native: object = field(default=None, repr=False, compare=False)
    lease_suspected: bool = False
    lease_lost: bool = False
    released: bool = False
    lost_reason: ReasonCode | None = None
    reservation_expires_at: datetime | None = None
    operation_lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)
    state_lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def mark_suspected(self) -> bool:
        with self.state_lock:
            if self.released or self.lease_lost:
                return False
            self.lease_suspected = True
            return True

    def mark_lost(self, reason: ReasonCode = ReasonCode.LEASE_LOST) -> bool:
        with self.state_lock:
            if self.released:
                return False
            if not self.lease_lost:
                self.lease_lost = True
                self.lost_reason = reason
            self.lease_suspected = False
            return True

    def mark_released(self) -> None:
        with self.state_lock:
            self.released = True


if __name__ == '__main__':
    # Allow importing this module directly only for diagnostics.
    raise SystemExit(0)
