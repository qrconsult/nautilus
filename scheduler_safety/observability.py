"""Structured safety observability events and reason-code snapshots."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import logging
from typing import Protocol

from .resolver import EffectiveState
from .types import HeartbeatState, OwnerType, ProcessState, ReasonCode, SchedulerState


class SafetyEventType(str, Enum):
    DEPLOYMENT_REJECTED = 'deployment_rejected'
    START_REJECTED = 'start_rejected'
    LEASE_ACQUIRED = 'lease_acquired'
    LEASE_RELEASED = 'lease_released'
    LEASE_SUSPECTED = 'lease_suspected'
    LEASE_LOST = 'lease_lost'
    OWNERSHIP_MISMATCH = 'ownership_mismatch'
    ONCHAIN_ABORTED = 'onchain_aborted'
    CHANNEL_DISABLED = 'channel_disabled'
    WATCHDOG_CAPACITY = 'watchdog_capacity'
    STATE_SNAPSHOT = 'state_snapshot'


@dataclass(frozen=True)
class SafetyEvent:
    event_type: SafetyEventType
    reason_code: str | None = None
    state: str | None = None
    channel: str | None = None
    instance_id: str | None = None
    lease_domain_id: str | None = None
    message: str | None = None
    timestamp: datetime = None  # type: ignore[assignment]

    def __post_init__(self):
        if self.timestamp is None:
            object.__setattr__(self, 'timestamp', datetime.now(timezone.utc))


class SafetyEventSink(Protocol):
    def emit(self, event: SafetyEvent) -> None: ...


class InMemorySafetyEventSink:
    def __init__(self):
        self.events: list[SafetyEvent] = []

    def emit(self, event: SafetyEvent) -> None:
        self.events.append(event)


class LoggingSafetyEventSink:
    def __init__(self, logger: logging.Logger | None = None):
        self.logger = logger or logging.getLogger('scheduler_safety')

    def emit(self, event: SafetyEvent) -> None:
        self.logger.warning(
            'scheduler_safety event=%s state=%s reason=%s channel=%s instance=%s domain=%s message=%s',
            event.event_type.value,
            event.state,
            event.reason_code,
            event.channel,
            event.instance_id,
            event.lease_domain_id,
            event.message,
        )


@dataclass(frozen=True)
class SafetyStateSnapshot:
    state: SchedulerState
    reason_code: str | None
    heartbeat_state: HeartbeatState
    process_state: ProcessState | None
    owner_type: OwnerType | None
    local: bool
    external: bool
    can_start: bool
    can_stop_local: bool
    can_stop_managed: bool
    channel: str | None = None
    lease_domain_id: str | None = None

    @classmethod
    def from_effective_state(
        cls,
        effective: EffectiveState,
        *,
        channel: str | None = None,
        lease_domain_id: str | None = None,
    ) -> 'SafetyStateSnapshot':
        return cls(
            state=effective.state,
            reason_code=effective.reason_code.value if isinstance(effective.reason_code, ReasonCode) else effective.reason_code,
            heartbeat_state=effective.heartbeat_state,
            process_state=effective.process_state,
            owner_type=effective.owner_type,
            local=effective.local,
            external=effective.external,
            can_start=effective.can_start,
            can_stop_local=effective.can_stop_local,
            can_stop_managed=effective.can_stop_managed,
            channel=channel,
            lease_domain_id=lease_domain_id,
        )


def emit_safety_event(
    sink: SafetyEventSink | None,
    event_type: SafetyEventType,
    *,
    reason_code: str | ReasonCode | None = None,
    state: str | SchedulerState | None = None,
    channel: str | None = None,
    instance_id: str | None = None,
    lease_domain_id: str | None = None,
    message: str | None = None,
) -> SafetyEvent | None:
    if sink is None:
        return None
    event = SafetyEvent(
        event_type=event_type,
        reason_code=reason_code.value if isinstance(reason_code, ReasonCode) else reason_code,
        state=state.value if isinstance(state, SchedulerState) else state,
        channel=channel,
        instance_id=instance_id,
        lease_domain_id=lease_domain_id,
        message=message,
    )
    sink.emit(event)
    return event


__all__ = [
    'InMemorySafetyEventSink',
    'LoggingSafetyEventSink',
    'SafetyEvent',
    'SafetyEventSink',
    'SafetyEventType',
    'SafetyStateSnapshot',
    'emit_safety_event',
]
