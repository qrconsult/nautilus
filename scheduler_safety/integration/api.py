"""Consistent effective scheduler state serializer for API endpoints (S4.4)."""

from __future__ import annotations

from ..config import SchedulerSafetyConfig
from ..deployment import DeploymentCheckResult
from ..resolver import EffectiveState
from ..types import HeartbeatState, OwnerType, ProcessState, SchedulerState


def _state_label(state: SchedulerState) -> str:
    if state == SchedulerState.RUNNING:
        return 'Работает (подтверждено lease)'
    if state == SchedulerState.STOPPED:
        return 'Остановлен'
    if state == SchedulerState.STALE:
        return 'Heartbeat устарел; состояние не подтверждено'
    if state == SchedulerState.CONFLICT:
        return 'Конфликт владельцев scheduler'
    return 'Состояние неизвестно'


def serialize_scheduler_state(
    effective: EffectiveState,
    deployment: DeploymentCheckResult,
    config: SchedulerSafetyConfig,
    *,
    legacy_activity: dict | None = None,
) -> dict:
    """Common scheduler state block shared by both APIs.

    ``state`` is authoritative. ``running`` is strictly ``state == RUNNING``.
    Legacy display keys (``active``, ``heartbeat_fresh``, ``process_alive``) are
    preserved when ``legacy_activity`` is supplied, but new state fields are
    produced by one resolver for both endpoints.
    """
    state = effective.state if isinstance(effective.state, SchedulerState) else SchedulerState(str(effective.state))
    reason = (
        effective.reason_code.value
        if hasattr(effective.reason_code, 'value')
        else str(effective.reason_code)
    )
    process = (
        effective.process_state.value
        if isinstance(effective.process_state, ProcessState)
        else (str(effective.process_state) if effective.process_state is not None else None)
    )
    heartbeat = (
        effective.heartbeat_state.value
        if isinstance(effective.heartbeat_state, HeartbeatState)
        else str(effective.heartbeat_state)
    )
    owner = (
        effective.owner_type.value
        if isinstance(effective.owner_type, OwnerType)
        else (effective.owner_type or OwnerType.NONE.value)
    )
    running = state == SchedulerState.RUNNING
    if legacy_activity is not None:
        legacy_active = bool(legacy_activity.get('active'))
        heartbeat_fresh = bool(legacy_activity.get('heartbeat_fresh'))
        process_alive = bool(legacy_activity.get('process_alive'))
    else:
        legacy_active = state in (SchedulerState.STALE, SchedulerState.CONFLICT)
        heartbeat_fresh = effective.heartbeat_state == HeartbeatState.FRESH
        process_alive = effective.process_state == ProcessState.ALIVE
    active = bool(running or legacy_active)

    return {
        'state': state.value,
        'reason_code': reason if reason != 'None' else None,
        'running': running,
        'active': active,
        'local': bool(effective.local),
        'external': bool(effective.external),
        'owner': owner,
        'process_state': process,
        'heartbeat_state': heartbeat,
        'heartbeat_age_seconds': effective.heartbeat_age_seconds,
        'can_start': bool(effective.can_start and config.enrollment_complete and deployment.allowed),
        'can_stop_local': bool(effective.can_stop_local),
        'can_stop_managed': bool(effective.can_stop_managed),
        'lease_domain_id': deployment.domain_id,
        'deployment_allowed': bool(deployment.allowed),
        'deployment_reason': deployment.reason.value,
        'enrollment_complete': bool(config.enrollment_complete),
        'state_label': _state_label(state),
        # Legacy aliases kept for backward compatibility during S4 rollout.
        'heartbeat_fresh': heartbeat_fresh,
        'process_alive': process_alive,
    }


__all__ = ['serialize_scheduler_state']
