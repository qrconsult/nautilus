"""Process/thread local lease context for guarded scheduler cycles (S4.2/S4.3).

Entrypoints open a lease session and activate it while the guarded work runs.
Tasks and side-effect helpers use this context to perform fencing checkpoints
and to attach lease identity to the heartbeat without knowing the entrypoint.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import logging
import os
import threading
from typing import Any

from ..config import ALLOW_UNGUARDED_ENV, ENROLLMENT_ENV, LEASE_MODE_ENV
from ..observability import SafetyEventSink, SafetyEventType, emit_safety_event
from ..types import LeaseHandle, ReasonCode

logger = logging.getLogger('scheduler_safety')

_ACTIVE_LEASE: ContextVar['ActiveLease | None'] = ContextVar(
    'scheduler_safety_active_lease', default=None,
)
_PROCESS_LEASE: 'ActiveLease | None' = None
_PROCESS_LOCK = threading.RLock()


class LeaseAbortedError(RuntimeError):
    """Raised when guarded work cannot prove a valid lease (fail-closed)."""

    def __init__(self, reason_code: ReasonCode, phase: str = ''):
        self.reason_code = reason_code
        self.phase = phase
        message = f'scheduler lease checkpoint failed: {reason_code.value}'
        if phase:
            message += f' ({phase})'
        super().__init__(message)


@dataclass
class ActiveLease:
    """Duck-typed view over ChannelLeaseRuntime / ManagedWorkerLeaseSession."""

    session: Any
    channel: str
    guard: Any = None
    handle: LeaseHandle | None = None
    event_sink: SafetyEventSink | None = None

    def verify_cycle(self) -> bool:
        verify = getattr(self.session, 'verify_cycle', None)
        if callable(verify):
            return bool(verify())
        guard = self.guard
        handle = self.handle
        if guard is None or handle is None:
            return False
        try:
            return bool(guard.verify_cycle(handle))
        except Exception:
            return False

    @property
    def lease_lost(self) -> bool:
        handle = self.handle
        return bool(handle is not None and (handle.lease_lost or handle.lease_suspected))

    @property
    def instance_id(self) -> str | None:
        if self.handle is None:
            return None
        return self.handle.identity.instance_id

    @property
    def fencing_token(self) -> int | None:
        if self.handle is None:
            return None
        return self.handle.identity.fencing_token

    @property
    def lease_domain_id(self) -> str | None:
        if self.handle is None:
            return None
        return self.handle.identity.lease_domain_id

    def heartbeat_fields(self) -> dict:
        if self.handle is None:
            return {}
        identity = self.handle.identity
        fields = {
            'instance_id': identity.instance_id,
            'fencing_token': identity.fencing_token,
            'enrollment_version': identity.enrollment_version,
            'lease_domain_id': identity.lease_domain_id,
            'process_identity': identity.process_identity,
            'host_id': identity.host_id,
            'owner_type': getattr(identity.owner_type, 'value', identity.owner_type),
            'source': getattr(identity.source, 'value', identity.source),
        }
        return {k: v for k, v in fields.items() if v is not None}

    def onchain_refresh(self):
        from .onchain import LeaseBoundOnchainRefresh

        if self.guard is None or self.handle is None:
            raise LeaseAbortedError(ReasonCode.LEASE_REQUIRED, 'onchain')
        return LeaseBoundOnchainRefresh(self.guard, self.handle, event_sink=self.event_sink)


def lease_config_required(environ: dict | None = None) -> bool:
    """Whether guarded code must have an active lease (fail-closed by default).

    Production/safety mode is enabled when lease mode or enrollment variables
    are present (even if invalid -> fail-closed). A missing safety config is
    also fail-closed unless the explicit dev/test-only opt-out
    ``NAUTILUS_SCHEDULER_ALLOW_UNGUARDED=1`` is set *without* lease mode or
    enrollment enabled. Launch channels still fail closed without an explicit
    sqlite_single_host mode and enrollment.
    """
    env = os.environ if environ is None else environ
    raw_mode = env.get(LEASE_MODE_ENV)
    if raw_mode is not None and str(raw_mode).strip() != '':
        return True
    raw_enroll = env.get(ENROLLMENT_ENV)
    if raw_enroll is not None:
        value = str(raw_enroll).strip().lower()
        if value not in ('', '0', 'false', 'no', 'off'):
            return True
    raw_allow = env.get(ALLOW_UNGUARDED_ENV)
    if raw_allow is not None:
        value = str(raw_allow).strip().lower()
        if value in ('1', 'true', 'yes', 'on'):
            return False
    return True


def get_active_lease() -> ActiveLease | None:
    lease = _ACTIVE_LEASE.get()
    if lease is not None:
        return lease
    with _PROCESS_LOCK:
        return _PROCESS_LEASE


@contextmanager
def active_lease_scope(
    session: Any,
    channel: str,
    *,
    process_global: bool = False,
    event_sink: SafetyEventSink | None = None,
):
    lease = ActiveLease(
        session=session,
        channel=channel,
        guard=getattr(session, 'guard', None),
        handle=getattr(session, 'handle', None),
        event_sink=event_sink,
    )
    token = _ACTIVE_LEASE.set(lease)
    global _PROCESS_LEASE
    if process_global:
        with _PROCESS_LOCK:
            _PROCESS_LEASE = lease
    try:
        yield lease
    finally:
        _ACTIVE_LEASE.reset(token)
        if process_global:
            with _PROCESS_LOCK:
                if _PROCESS_LEASE is lease:
                    _PROCESS_LEASE = None


def require_lease_checkpoint(phase: str = '') -> ActiveLease | None:
    """Verify the active lease at a side-effect boundary.

    - If a lease context is active, verify fencing and fail-closed on loss.
    - If safety mode is configured but no lease is active, reject.
    - In unconfigured legacy/test mode return None (compatibility only; all
      launch channels still reject without explicit configuration).
    """
    lease = get_active_lease()
    if lease is None:
        if lease_config_required():
            raise LeaseAbortedError(ReasonCode.LEASE_REQUIRED, phase)
        return None
    handle = lease.handle
    valid = lease.verify_cycle()
    if not valid:
        reason = ReasonCode.LEASE_LOST
        if handle is not None:
            reason = handle.lost_reason or (
                ReasonCode.LEASE_LOST if handle.lease_lost else ReasonCode.LEASE_PROBE_FAILED
            )
        emit_safety_event(
            lease.event_sink,
            SafetyEventType.LEASE_LOST,
            reason_code=reason,
            channel=lease.channel,
            instance_id=lease.instance_id,
            lease_domain_id=lease.lease_domain_id,
            message=f'checkpoint failed before {phase}' if phase else None,
        )
        raise LeaseAbortedError(reason, phase)
    return lease


def heartbeat_lease_fields() -> dict:
    lease = get_active_lease()
    if lease is None:
        return {}
    return lease.heartbeat_fields()


__all__ = [
    'ActiveLease',
    'LeaseAbortedError',
    'active_lease_scope',
    'get_active_lease',
    'heartbeat_lease_fields',
    'lease_config_required',
    'require_lease_checkpoint',
]
