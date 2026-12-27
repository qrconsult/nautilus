"""Shared scheduler effective-state payload for API endpoints (S4.4)."""

from __future__ import annotations

from scheduler_safety.config import SchedulerSafetyConfig
from scheduler_safety.deployment import DeploymentCheckResult, DeploymentReason
from scheduler_safety.integration.api import serialize_scheduler_state
from scheduler_safety.integration.runtime import effective_scheduler_state
from scheduler_safety.resolver import EffectiveState
from scheduler_safety.types import (
    HeartbeatState,
    OwnerType,
    ReasonCode,
    SchedulerState,
)


def _fallback_payload(legacy_activity: dict | None = None) -> dict:
    effective = EffectiveState(
        state=SchedulerState.UNKNOWN,
        reason_code=ReasonCode.LEASE_PROBE_FAILED,
        heartbeat_state=HeartbeatState.MISSING,
        process_state=None,
        heartbeat_age_seconds=None,
        owner_type=OwnerType.NONE,
        local=False,
        external=False,
        can_start=False,
        can_stop_local=False,
        can_stop_managed=False,
    )
    deployment = DeploymentCheckResult(False, DeploymentReason.LEASE_MODE_UNKNOWN)
    return serialize_scheduler_state(
        effective, deployment, SchedulerSafetyConfig(),
        legacy_activity=legacy_activity,
    )


def scheduler_state_payload(*, legacy_activity: dict | None = None) -> dict:
    """Resolve effective state through the shared safety resolver and serialize it.

    Never starts/stops processes or mutates lease rows. Any probe/build error
    falls back to fail-closed UNKNOWN so both APIs stay available and honest.
    """
    try:
        effective, deployment, config = effective_scheduler_state()
        return serialize_scheduler_state(
            effective, deployment, config, legacy_activity=legacy_activity,
        )
    except Exception:
        return _fallback_payload(legacy_activity=legacy_activity)


__all__ = ['scheduler_state_payload']
