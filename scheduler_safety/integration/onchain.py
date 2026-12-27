"""Lease-bound contract for the on-chain cache refresh (prepared for S4.2)."""

from __future__ import annotations

from typing import Callable

from ..guard import SchedulerGuard
from ..observability import SafetyEventSink, SafetyEventType, emit_safety_event
from ..types import LeaseHandle, ReasonCode


class LeaseBoundOperationAborted(RuntimeError):
    """Raised when a lease-bound network/write step is attempted after lease loss."""

    def __init__(self, reason_code: ReasonCode):
        self.reason_code = reason_code
        super().__init__(f'on-chain refresh aborted: {reason_code.value}')


class LeaseBoundOnchainRefresh:
    """Prepared wrapper for onchain_dca.

    The future entrypoint integration must split network fetch from cache
    persistence and route them through this object. The wrapper checks the
    lease before each network request and immediately before the cache write
    callback (which performs the temp-file + os.replace step). After lease loss
    it aborts permanently; it never retries automatically.
    """

    def __init__(
        self,
        guard: SchedulerGuard,
        handle: LeaseHandle,
        *,
        event_sink: SafetyEventSink | None = None,
    ):
        self.guard = guard
        self.handle = handle
        self.event_sink = event_sink
        self.aborted = False
        self.abort_reason: ReasonCode | None = None
        self.network_checks = 0
        self.write_checks = 0

    def _checkpoint(self, phase: str) -> bool:
        if self.aborted:
            return False
        valid = self.guard.verify_cycle(self.handle)
        if phase == 'network':
            self.network_checks += 1
        elif phase == 'write':
            self.write_checks += 1
        if not valid:
            self._abort(phase)
            return False
        return True

    def _abort(self, phase: str) -> None:
        self.aborted = True
        self.abort_reason = self.handle.lost_reason or ReasonCode.ONCHAIN_ABORTED
        emit_safety_event(
            self.event_sink,
            SafetyEventType.ONCHAIN_ABORTED,
            reason_code=self.abort_reason,
            channel='onchain_dca',
            instance_id=self.handle.identity.instance_id,
            lease_domain_id=self.handle.identity.lease_domain_id,
            message=f'aborted before {phase}',
        )

    def before_network(self) -> bool:
        return self._checkpoint('network')

    def before_write(self) -> bool:
        return self._checkpoint('write')

    def fetch(self, network_call: Callable[[], object]) -> object:
        if not self.before_network():
            raise LeaseBoundOperationAborted(self.abort_reason or ReasonCode.ONCHAIN_ABORTED)
        return network_call()

    def write(self, payload: object, write_call: Callable[[object], None]) -> bool:
        if not self.before_write():
            return False
        try:
            write_call(payload)
        except LeaseBoundOperationAborted:
            return False
        return True

    def run_once(self, network_call: Callable[[], object], write_call: Callable[[object], None]) -> bool:
        """Execute one refresh attempt with network/write checkpoints.

        Returns True only if both checkpoints passed and the write callback was
        invoked. On lease loss the operation is permanently aborted for this
        handle; subsequent calls return False without invoking callbacks.
        """
        if self.aborted:
            return False
        if not self.before_network():
            return False
        payload = network_call()
        if not self.before_write():
            return False
        try:
            write_call(payload)
        except LeaseBoundOperationAborted:
            return False
        return True


__all__ = ['LeaseBoundOnchainRefresh', 'LeaseBoundOperationAborted']
