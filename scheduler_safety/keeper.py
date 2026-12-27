"""Lease keeper: periodic confirmation and fail-stop on loss of provenance."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from enum import Enum

from .config import (
    DEFAULT_KEEPER_INTERVAL_SEC,
    DEFAULT_KEEPER_MAX_ATTEMPTS_PER_TICK,
    DEFAULT_KEEPER_QUERY_TIMEOUT_SEC,
    DEFAULT_KEEPER_RETRY_DELAY_SEC,
)
from .lease import LeaseWatchdogCapacityExceeded
from .types import LeaseHandle, ReasonCode


class KeeperState(str, Enum):
    HELD = 'HELD'
    SUSPECTED = 'SUSPECTED'
    LOST = 'LOST'
    STOPPED = 'STOPPED'


@dataclass(frozen=True)
class KeeperConfig:
    interval_sec: float = DEFAULT_KEEPER_INTERVAL_SEC
    query_timeout_sec: float = DEFAULT_KEEPER_QUERY_TIMEOUT_SEC
    retry_delay_sec: float = DEFAULT_KEEPER_RETRY_DELAY_SEC
    max_attempts_per_tick: int = DEFAULT_KEEPER_MAX_ATTEMPTS_PER_TICK


class LeaseKeeper:
    """Confirms lease ownership and touches the row; never re-acquires.

    A first failed check marks the handle SUSPECTED immediately (new actions
    are forbidden), then performs one retry after ``retry_delay_sec``. If the
    retry succeeds, the handle returns to HELD. Otherwise the handle is marked
    LOST permanently for this instance.
    """

    def __init__(self, backend, handle: LeaseHandle, config: KeeperConfig | None = None, sleep_fn=None):
        self.backend = backend
        self.handle = handle
        self.config = config or KeeperConfig()
        self._sleep_fn = sleep_fn
        self._sleep = sleep_fn or self._wait_retry
        self.state = KeeperState.HELD
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def _wait_retry(self, delay: float):
        return self._stop_event.wait(max(0.0, float(delay)))

    def _attempt(self) -> bool:
        try:
            if not self.backend.confirm(self.handle):
                return False
            return bool(self.backend.touch(self.handle))
        except LeaseWatchdogCapacityExceeded:
            raise
        except Exception:
            return False

    def run_once(self) -> KeeperState:
        if self.state == KeeperState.LOST or self.handle.lease_lost:
            self.state = KeeperState.LOST
            return self.state
        if self.handle.released:
            self.state = KeeperState.STOPPED
            return self.state
        attempts = max(1, int(self.config.max_attempts_per_tick))
        for attempt in range(attempts):
            try:
                attempt_ok = self._attempt()
            except LeaseWatchdogCapacityExceeded:
                self.state = KeeperState.SUSPECTED
                self.handle.mark_suspected()
                return self.state
            if attempt_ok:
                if self.handle.released:
                    self.state = KeeperState.STOPPED
                    return self.state
                self.state = KeeperState.HELD
                with self.handle.state_lock:
                    if not self.handle.released and not self.handle.lease_lost:
                        self.handle.lease_suspected = False
                return self.state
            if self.handle.released:
                self.state = KeeperState.STOPPED
                return self.state
            if self.handle.lease_lost:
                self.state = KeeperState.LOST
                return self.state
            self.state = KeeperState.SUSPECTED
            self.handle.mark_suspected()
            if attempt < attempts - 1:
                interrupted = self._sleep(float(self.config.retry_delay_sec))
                if self.handle.released:
                    self.state = KeeperState.STOPPED
                    return self.state
                if self.handle.lease_lost:
                    self.state = KeeperState.LOST
                    return self.state
                if interrupted is True and self._stop_event.is_set():
                    return self.state
        if self.handle.mark_lost(ReasonCode.LEASE_LOST):
            self.state = KeeperState.LOST
        else:
            self.state = KeeperState.STOPPED
        return self.state

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            if self.run_once() in (KeeperState.LOST, KeeperState.STOPPED):
                break
            if self._stop_event.wait(max(0.0, float(self.config.interval_sec))):
                break

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        if self.state in (KeeperState.LOST, KeeperState.STOPPED) or self.handle.lease_lost or self.handle.released:
            return
        self._thread = threading.Thread(target=self._loop, name='scheduler-safety-keeper', daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    @property
    def is_held(self) -> bool:
        return (
            self.state == KeeperState.HELD
            and not self.handle.lease_lost
            and not self.handle.lease_suspected
            and not self.handle.released
        )

    @property
    def is_suspected(self) -> bool:
        return self.state == KeeperState.SUSPECTED and not self.handle.lease_lost and not self.handle.released

    @property
    def is_lost(self) -> bool:
        return self.state == KeeperState.LOST or self.handle.lease_lost

    @property
    def is_stopped(self) -> bool:
        return self.state == KeeperState.STOPPED or self.handle.released


__all__ = ['KeeperConfig', 'KeeperState', 'LeaseKeeper']
