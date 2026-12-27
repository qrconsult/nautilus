"""Start/cycle/stop guards for the isolated scheduler safety package."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone

from .config import DEFAULT_RESERVATION_TTL_SECONDS
from .lease import FencingMismatch, LeaseProbeFailed
from .resolver import EffectiveState, EffectiveStateResolver, StateInputs
from .types import (
    LeaseHandle,
    LeaseReservation,
    LeaseRequest,
    LeaseStatus,
    OwnerType,
    ProcessProbe,
    ProcessState,
    ReasonCode,
    SchedulerState,
    Source,
)


class StartRejected(RuntimeError):
    """Start/reserve was rejected by the effective-state guard."""

    def __init__(self, reason_code: ReasonCode):
        self.reason_code = reason_code
        super().__init__(f'scheduler start rejected: {reason_code.value}')


@dataclass(frozen=True)
class LaunchIdentity:
    instance_id: str
    pid: int | None
    process_identity: str | None
    host_id: str | None
    source: Source
    owner_type: OwnerType


@dataclass(frozen=True)
class StopDecision:
    allowed: bool
    reason_code: ReasonCode


class SchedulerGuard:
    """Guards start/reserve/redeem and validates ownership before each cycle."""

    def __init__(
        self,
        backend,
        *,
        enrollment_complete: bool = False,
        resolver: EffectiveStateResolver | None = None,
    ):
        self.backend = backend
        self.enrollment_complete = bool(enrollment_complete)
        self.resolver = resolver or EffectiveStateResolver()

    def _policy_inputs(self, inputs: StateInputs) -> StateInputs:
        return replace(
            inputs,
            enrollment_complete=bool(inputs.enrollment_complete and self.enrollment_complete),
        )

    @staticmethod
    def _expired_reservation_reclaimable(inputs: StateInputs) -> bool:
        """Only an expired RESERVED row with otherwise clean state may be reclaimed.

        The resolver still reports such a row as UNKNOWN/legacy; this explicit
        guard path lets a subsequent explicit Start reclaim it after the
        reservation TTL has elapsed. Backend acquire/reserve rotate the fencing
        token, so the old child can no longer redeem.
        """
        if not inputs.enrollment_complete or inputs.deployment_mismatch or inputs.conflict:
            return False
        probe = inputs.lease_probe
        row = probe.row
        if not probe.authority_available or probe.lock_held or row is None:
            return False
        if row.status != LeaseStatus.RESERVED or row.reserved_until is None:
            return False
        now = inputs.now
        if now is None:
            now = datetime.now(timezone.utc)
        elif now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        if row.reserved_until > now:
            return False
        other_legacy = set(inputs.legacy_evidence) - {'launch_reservation_expired'}
        if other_legacy:
            return False
        if inputs.heartbeat is not None:
            return False
        if inputs.process_probe is not None and inputs.process_probe.state not in (
            ProcessState.DEAD,
            ProcessState.NOT_APPLICABLE,
        ):
            return False
        return True

    def preflight(self, inputs: StateInputs) -> EffectiveState:
        policy_inputs = self._policy_inputs(inputs)
        state = self.resolver.resolve(policy_inputs)
        if state.can_start:
            return state
        if self._expired_reservation_reclaimable(policy_inputs):
            return state
        raise StartRejected(state.reason_code)

    def acquire_start(self, request: LeaseRequest, inputs: StateInputs) -> LeaseHandle:
        self.preflight(inputs)
        return self.backend.acquire(request)

    def reserve_start(
        self,
        request: LeaseRequest,
        inputs: StateInputs,
        *,
        launcher_pid: int | None,
        ttl_sec: float = DEFAULT_RESERVATION_TTL_SECONDS,
    ) -> LeaseReservation:
        state = self.preflight(inputs)
        if state.reason_code == ReasonCode.CLEAN_AFTER_CRASH:
            row = inputs.lease_probe.row
            if row is not None and row.status == LeaseStatus.ACTIVE:
                try:
                    reconciled = self.backend.release_orphaned_active(
                        expected_instance_id=row.owner_instance_id,
                        expected_fencing_token=row.fencing_token,
                    )
                except Exception:
                    raise StartRejected(ReasonCode.LEASE_PROBE_FAILED)
                if not reconciled:
                    raise StartRejected(ReasonCode.LEASE_PROBE_FAILED)
        return self.backend.reserve(request, launcher_pid=launcher_pid, ttl_sec=ttl_sec)

    def redeem_start(self, reservation: LeaseReservation, request: LeaseRequest) -> LeaseHandle:
        return self.backend.redeem(reservation, request)

    def verify_cycle(self, handle: LeaseHandle) -> bool:
        if handle.released or handle.lease_lost or handle.lease_suspected:
            return False
        try:
            valid = bool(self.backend.confirm(handle))
        except Exception:
            handle.mark_suspected()
            return False
        if not valid:
            if not handle.lease_lost and not handle.lease_suspected:
                handle.mark_lost(ReasonCode.FENCING_MISMATCH)
            return False
        return True

    def require_valid(self, handle: LeaseHandle) -> None:
        if not self.verify_cycle(handle):
            if handle.lease_lost:
                raise FencingMismatch(handle.lost_reason or ReasonCode.FENCING_MISMATCH)
            if handle.lease_suspected:
                raise LeaseProbeFailed('lease validation uncertain; fail-closed')
            raise FencingMismatch(ReasonCode.FENCING_MISMATCH)

    def release(self, handle: LeaseHandle) -> None:
        self.backend.release(handle)


class ManagedStopGuard:
    """Checks whether the UI may stop a managed worker.

    This guard only returns a decision; it never sends a signal or kills a
    process. Identity must match launch/lease/heartbeat and the process probe
    must confirm ALIVE. STALE+ALIVE requires explicit manual confirmation.
    """

    @staticmethod
    def check(
        handle: LeaseHandle,
        launch_identity: LaunchIdentity,
        process_probe: ProcessProbe | None,
        effective_state: EffectiveState,
        *,
        manual_confirmed: bool = False,
    ) -> StopDecision:
        if handle.released:
            return StopDecision(False, ReasonCode.RELEASED)
        if handle.lease_lost or handle.lease_suspected:
            return StopDecision(False, handle.lost_reason or ReasonCode.LEASE_LOST)
        if effective_state.state not in (SchedulerState.RUNNING, SchedulerState.STALE):
            return StopDecision(False, effective_state.reason_code)
        if process_probe is None or process_probe.state != ProcessState.ALIVE:
            reason = process_probe.reason_code if process_probe is not None else ReasonCode.PID_UNKNOWN
            return StopDecision(False, reason)
        identity = handle.identity
        matches = (
            launch_identity.instance_id == identity.instance_id
            and launch_identity.pid == identity.pid
            and launch_identity.process_identity == identity.process_identity
            and launch_identity.host_id == identity.host_id
            and launch_identity.source == identity.source
            and launch_identity.owner_type == identity.owner_type
        )
        if not matches:
            return StopDecision(False, ReasonCode.IDENTITY_MISMATCH)
        if effective_state.state == SchedulerState.STALE and not manual_confirmed:
            return StopDecision(False, ReasonCode.HEARTBEAT_STALE)
        return StopDecision(True, ReasonCode.ALIVE_VERIFIED)


__all__ = [
    'LaunchIdentity',
    'ManagedStopGuard',
    'SchedulerGuard',
    'StartRejected',
    'StopDecision',
]
