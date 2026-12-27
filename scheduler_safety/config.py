"""Configuration model for the isolated Scheduler Safety rollout.

S4.1 does not wire this configuration into running launch channels. It provides
one explicit source of truth for lease mode, enrollment and safety timing
parameters, so S4.2 can consume it without reading scattered literals.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import os


class LeaseMode(str, Enum):
    SQLITE_SINGLE_HOST = 'sqlite_single_host'
    POSTGRES_SHARED = 'postgres_shared'
    UNKNOWN = 'unknown'


DEFAULT_KEEPER_INTERVAL_SEC = 15.0
DEFAULT_KEEPER_QUERY_TIMEOUT_SEC = 5.0
DEFAULT_KEEPER_RETRY_DELAY_SEC = 2.0
DEFAULT_KEEPER_MAX_ATTEMPTS_PER_TICK = 2
DEFAULT_HEARTBEAT_FRESH_MINUTES = 15.0
DEFAULT_HEARTBEAT_FUTURE_SKEW_SECONDS = 300.0
DEFAULT_SAFETY_TTL_SECONDS = 900.0
DEFAULT_RESERVATION_TTL_SECONDS = 60.0
DEFAULT_WATCHDOG_MAX_BLOCKING_THREADS = 4

LEASE_MODE_ENV = 'NAUTILUS_SCHEDULER_LEASE_MODE'
ENROLLMENT_ENV = 'NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE'
ALLOW_UNGUARDED_ENV = 'NAUTILUS_SCHEDULER_ALLOW_UNGUARDED'

_TRUE_VALUES = {'1', 'true', 'yes', 'on'}
_FALSE_VALUES = {'', '0', 'false', 'no', 'off'}


@dataclass(frozen=True)
class SchedulerSafetyConfig:
    lease_mode: LeaseMode = LeaseMode.UNKNOWN
    enrollment_complete: bool = False
    keeper_interval_sec: float = DEFAULT_KEEPER_INTERVAL_SEC
    keeper_query_timeout_sec: float = DEFAULT_KEEPER_QUERY_TIMEOUT_SEC
    keeper_retry_delay_sec: float = DEFAULT_KEEPER_RETRY_DELAY_SEC
    keeper_max_attempts_per_tick: int = DEFAULT_KEEPER_MAX_ATTEMPTS_PER_TICK
    heartbeat_fresh_minutes: float = DEFAULT_HEARTBEAT_FRESH_MINUTES
    heartbeat_future_skew_seconds: float = DEFAULT_HEARTBEAT_FUTURE_SKEW_SECONDS
    safety_ttl_seconds: float = DEFAULT_SAFETY_TTL_SECONDS
    reservation_ttl_seconds: float = DEFAULT_RESERVATION_TTL_SECONDS
    watchdog_max_blocking_threads: int = DEFAULT_WATCHDOG_MAX_BLOCKING_THREADS
    validation_errors: tuple[str, ...] = ()

    @property
    def is_sqlite_single_host(self) -> bool:
        return self.lease_mode == LeaseMode.SQLITE_SINGLE_HOST

    @property
    def heartbeat_fresh_seconds(self) -> float:
        return float(self.heartbeat_fresh_minutes) * 60.0

    def validation_errors_now(self) -> tuple[str, ...]:
        errors = list(self.validation_errors)
        if self.lease_mode == LeaseMode.UNKNOWN:
            errors.append('lease_mode_unknown')
        if self.keeper_interval_sec <= 0:
            errors.append('keeper_interval_invalid')
        if self.keeper_query_timeout_sec <= 0:
            errors.append('keeper_query_timeout_invalid')
        if self.keeper_retry_delay_sec < 0:
            errors.append('keeper_retry_delay_invalid')
        if self.keeper_max_attempts_per_tick < 1:
            errors.append('keeper_attempts_invalid')
        if self.heartbeat_fresh_minutes <= 0:
            errors.append('heartbeat_freshness_invalid')
        if self.heartbeat_future_skew_seconds < 0:
            errors.append('heartbeat_future_skew_invalid')
        if self.safety_ttl_seconds <= 0:
            errors.append('safety_ttl_invalid')
        elif abs(self.safety_ttl_seconds - self.heartbeat_fresh_seconds) > 1e-6:
            errors.append('safety_ttl_mismatch')
        if self.reservation_ttl_seconds <= 0:
            errors.append('reservation_ttl_invalid')
        if self.watchdog_max_blocking_threads < 1:
            errors.append('watchdog_threads_invalid')
        return tuple(dict.fromkeys(errors))

    @property
    def is_valid(self) -> bool:
        return not self.validation_errors_now()

    @classmethod
    def from_env(cls, environ: dict | None = None) -> 'SchedulerSafetyConfig':
        env = os.environ if environ is None else environ
        errors: list[str] = []

        raw_mode = str(env.get(LEASE_MODE_ENV, '') or '').strip().lower()
        if not raw_mode:
            mode = LeaseMode.UNKNOWN
            errors.append('lease_mode_missing')
        else:
            try:
                mode = LeaseMode(raw_mode)
            except ValueError:
                mode = LeaseMode.UNKNOWN
                errors.append('lease_mode_invalid')

        raw_enrollment = env.get(ENROLLMENT_ENV)
        if raw_enrollment is None:
            enrollment = False
        else:
            value = str(raw_enrollment).strip().lower()
            if value in _TRUE_VALUES:
                enrollment = True
            elif value in _FALSE_VALUES:
                enrollment = False
            else:
                enrollment = False
                errors.append('enrollment_invalid')

        return cls(
            lease_mode=mode,
            enrollment_complete=enrollment,
            validation_errors=tuple(dict.fromkeys(errors)),
        )


def load_scheduler_safety_config(environ: dict | None = None) -> SchedulerSafetyConfig:
    return SchedulerSafetyConfig.from_env(environ)


__all__ = [
    'ALLOW_UNGUARDED_ENV',
    'DEFAULT_HEARTBEAT_FRESH_MINUTES',
    'DEFAULT_HEARTBEAT_FUTURE_SKEW_SECONDS',
    'DEFAULT_KEEPER_INTERVAL_SEC',
    'DEFAULT_KEEPER_MAX_ATTEMPTS_PER_TICK',
    'DEFAULT_KEEPER_QUERY_TIMEOUT_SEC',
    'DEFAULT_KEEPER_RETRY_DELAY_SEC',
    'DEFAULT_RESERVATION_TTL_SECONDS',
    'DEFAULT_SAFETY_TTL_SECONDS',
    'DEFAULT_WATCHDOG_MAX_BLOCKING_THREADS',
    'ENROLLMENT_ENV',
    'LEASE_MODE_ENV',
    'LeaseMode',
    'SchedulerSafetyConfig',
    'load_scheduler_safety_config',
]
