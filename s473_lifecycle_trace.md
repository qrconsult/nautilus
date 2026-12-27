S4.7.3 — Read-Only End-to-End Runtime Lifecycle Trace
======================================================

Objective: Trace the complete `run_scheduler --once` lifecycle from CLI entrypoint
through acquisition, worker execution, shutdown, and cleanup — determining how
ORPHANED_LEASE artifacts (lease row PID 19332 + lock file + heartbeat) persist
when no owning OS process exists. Read-only: source code analysis only.

--------------------------------------------------------------------
1. CLI ENTRYPOINT: `run_scheduler.py` — `Command.handle()`
--------------------------------------------------------------------

The `handle()` method (run_scheduler.py:256) is the sole entry point.

Flow for `--once` (once=True, channel_env=cli_once):
  1. `self._open_guarded_session(once=True, channel_env=channel_env)` 
     → returns `(runtime, channel)` where `runtime` is a
     `ChannelLeaseRuntime` instance.
  2. `self.stdout.write("Запуск квантового автопилота (APScheduler)")`
  3. `with active_lease_scope(session, channel.value, process_global=False) as lease:`
     — Since `once=True`, `process_global=False` → `_PROCESS_LEASE` is NOT set
     — The context manager yields an `ActiveLease` duck-typed view.
  4. `self._run_once(session)` → `run_full_cycle(force_secondary=True)`
  5. `with` block exits → `active_lease_scope.__exit__()` resets
     `_ACTIVE_LEASE` context variable.
  6. `return` exits `handle()`
  7. `handle()`'s `finally` block (line 304) runs:
     `release = getattr(session, 'release', None)`
     `if callable(release): release()` → calls `runtime.release()`

Critical invariant: The `finally` block at line 304–310 ALWAYS runs,
even when `return` is inside the `with` block (Python guarantees this).
Thus `runtime.release()` is **always** invoked after `_run_once` completes,
regardless of success or exception.

--------------------------------------------------------------------
2. LEASE ACQUISITION: `ChannelLeaseRuntime.acquire()` → `guard.acquire_start()`
----------------------------------------------------------------------

Called from `_open_guarded_session()` (run_scheduler.py:243).

`ChannelLeaseRuntime.acquire()` (channels.py:232) performs:
  a. Policy validation (channel allowed, deployment allowed, enrollment complete)
  b. Creates `SchedulerGuard(backend, enrollment_complete=...)`
  c. `guard.acquire_start(request, inputs)` which:
      - `guard.preflight(inputs)` → `resolver.resolve(policy_inputs)` — effective
        state check (fencing, conflict resolution)
      - If pass: `self.backend.acquire(request)` — SQLite row upsert
  d. If `start_keeper=True` (policy lifecycle='one_shot'): 
     `self.keeper = LeaseKeeper(self.backend, handle, config); self.keeper.start()`
  e. Emits `SafetyEventType.LEASE_ACQUIRED` event (state='RUNNING')
  f. Returns `LeaseHandle` with `native=FileLock` (the lock file handle)

Artifacts created at acquisition:
  1. **DB row** `core_schedulerlease`: status='ACTIVE', key='market_data_scheduler',
     owner_instance_id, fencing_token (incremented from previous or 0)
     — Created by `SQLiteLeaseBackend.acquire()` (lease.py:487)
  2. **Lock file** `memory/scheduler_lease.lock`: held by `FileLock`
     — Created by `FileLock.acquire()` at lease.py:488
  3. **Scheduler safety event**: LEASE_ACQUIRED (observability, not persistent state)

--------------------------------------------------------------------
3. GUARDED WORK: `run_full_cycle()` within `active_lease_scope`
----------------------------------------------------------------------

`_run_once(session)` (run_scheduler.py:321) calls `run_full_cycle(force_secondary=True)`
(run_scheduler.py:116), which:
  a. `require_lease_checkpoint('cycle_start')` (context.py:178) — verifies
     active lease is valid; raises `LeaseAbortedError` if checkpoint fails
  b. Executes data cycles: `backfill_funding()`, `sync_rss()`, `run_verdicts()`,
     `maybe_rotate_pairs()`
  c. Onchain DCA refresh (conditional, requires active lease guard)
  d. Multiple `require_lease_checkpoint()` calls at sub-phases:
     'market_data_cycle', 'verdicts', 'rss', 'funding', 'rotation', 'onchain_start'

All checkpoints verify the lease is still ACTIVE and the identity matches.
If any checkpoint fails, `LeaseAbortedError` is raised, which is caught by
`handle()`'s `except` clause, and the `finally` block still calls
`runtime.release()`.

No new persistent artifacts are created during the work cycle beyond what the
data operations themselves may touch (outside scheduler safety scope).

--------------------------------------------------------------------
4. LEASE RELEASE: `ChannelLeaseRuntime.release()` → `guard.release()` → `backend.release()`
----------------------------------------------------------------------

 triggered by `handle()`'s `finally` block (run_scheduler.py:304–310).

`ChannelLeaseRuntime.release()` (channels.py:309) performs:
  a. `self.keeper.stop()` — stops the keeper thread/periodic check
  b. `self.guard.release(self.handle)` → `self.backend.release(handle)`
  c. Emits `SafetyEventType.LEASE_RELEASED` (or `LEASE_LOST` if `lease_lost`)
  d. Sets `self.handle = None; self.keeper = None; self.guard = None`

`SchedulerGuard.release()` (guard.py:166) → `self.backend.release(handle)`
(lease.py:843) performs:
  a. Acquires `handle.operation_lock`
  b. If `handle.native` is None: `handle.mark_released()` (sets `handle.released=True`)
  c. If `native` is held (FileLock): 
     - `conn = self._connect(); BEGIN IMMEDIATE`
     - `UPDATE core_schedulerlease SET status='RELEASED', released_at=?, 
       release_reason='stopped', updated_at=? 
       WHERE key=? AND owner_instance_id=? AND fencing_token=? AND status='ACTIVE'`
     - If UPDATE affects 0 rows (status already not ACTIVE): no-op
  d. `handle.mark_released()` (sets `handle.released=True`)
  e. `handle.native = None` (releases the FileLock reference)

`handle.mark_released()` (types.py:231) sets `self.released = True` under `state_lock`.

Artifacts released at shutdown:
  1. **DB row**: `status` changed from 'ACTIVE' to 'RELEASED', 
     `released_at` timestamp, `release_reason='stopped'`
     — Released by `SQLiteLeaseBackend.release()` (lease.py:843)
  2. **Lock file**: `FileLock` reference cleared, `handle.native = None`
     — The actual OS file lock is released by the OS when the process exits,
     or explicitly by `native.release()` if called
  3. **Scheduler safety event**: LEASE_RELEASED (observability)

--------------------------------------------------------------------
5. ORPHANED_LEASE SCENARIO: How artifacts persist without an OS process
--------------------------------------------------------------------

The task describes ORPHANED_LEASE (B): ACTIVE lease (key=`market_data_scheduler`,
pid=`19332`) + `scheduler_lease.lock` exists + `market_data_scheduler` heartbeat
(PID=19332, state=running), but 0 OS processes.

Based on the read-only trace, the following paths can cause artifact persistence:

----- Known -----
- **Normal `--once` flow**: Lease is ALWAYS released. The `handle()` `finally`
  block guarantees `runtime.release()` → `backend.release()` → DB row updated
  to RELEASED, lock file cleanup. No ORPHANED_LEASE possible in normal execution.
- **`StartRejected` in guard**: If guard rejects at acquisition time (identity
  unverified, deployment rejected, enrollment incomplete), NO lease/lock/heartbeat
  artifacts are created. The `StartRejected` path raises before `backend.acquire()`.
- **`LeaseAbortedError` during cycle**: If a lease checkpoint fails during
  `run_full_cycle()`, the exception propagates to `handle()`'s `except` clause,
  and the `finally` block still calls `runtime.release()`. Cleanup is guaranteed.

----- Unknown -----
- **How the heartbeat (`SystemHeartbeat` record) is created/cleared**: The
  heartbeat is read from `SystemHeartbeat.objects.filter(name='market_data_scheduler')`
  by `_load_heartbeat_detailed()` (runtime.py:186). The scheduler safety module
  **observes** but does **not create or delete** heartbeat records. The heartbeat
  is managed by an external system (the market_data scheduler/task). How it is
  cleared when the process exits is outside the scope of this trace.
- **Whether the lock file `scheduler_lease.lock` persists on disk after process
  death**: The file is created at `<BASE_DIR>/memory/scheduler_lease.lock`. When
  the process exits normally, `FileLock` is released and the DB row is updated
  to RELEASED. If the process is killed (SIGKILL, container restart, power
  failure), the OS releases the file lock, but the physical file may remain on
  disk while the DB row stays ACTIVE (no cleanup ran).

----- Gap -----
- **Process-kill scenario**: If the OS process is terminated without running
  the normal cleanup path (e.g., SIGKILL, OOM kill, container restart), the
  following artifacts can persist:
  1. **DB row** `core_schedulerlease`: status='ACTIVE' remains, because
     `SQLiteLeaseBackend.release()` was never called. The fencing token and
     owner_instance_id are preserved from acquisition.
  2. **Lock file** `scheduler_lease.lock`: Physical file remains on disk at
     `<BASE_DIR>/memory/scheduler_lease.lock`. The OS releases the file lock
     (so a new process can acquire it), but the file's existence may confuse
     tools or scripts that scan for it.
  3. **Heartbeat** `SystemHeartbeat`: The last-recorded heartbeat (PID=19332,
     state=running) remains in the DB, since no code in the scheduler safety
     module clears it on process exit. This is managed externally.

- **The `active_lease_scope` context manager** resets the `_ACTIVE_LEASE`
  and `_PROCESS_LEASE` context variables on exit, but **does not release the
  lease**. This is by design — the release obligation is delegated to the
  `handle()` `finally` block. However, if the process dies before the
  `handle()` `finally` runs (which is the case for SIGKILL/crashes), neither
  the context manager exit nor the `finally` block executes.

--------------------------------------------------------------------
6. SUMMARY: Artifact Creation → Release Obligation → Failure Mode
--------------------------------------------------------------------

| Artifact                      | Created By                      | Release Obligation                          | Failure Mode (process kill) |
|------------------------------|--------------------------------|--------------------------------------------|-----------------------------|
| DB row `core_schedulerlease` | `SQLiteLeaseBackend.acquire()`  | `runtime.release()` → `guard.release()` →  | Persists as ACTIVE; no     |
|                              | (lease.py:487)                   | `backend.release()` (lease.py:843)          | `UPDATE … SET status='RELEASED'` |
| Lock file `scheduler_lease.lock` | `FileLock.acquire()` (lease.py:488) | `runtime.release()` → `guard.release()` →  | File remains on disk; OS   |
|                              |                                 | `backend.release()` releases FileLock ref    | releases the lock; file    |
|                              |                                 |                                              | remains as orphaned file   |
| Heartbeat `SystemHeartbeat`  | External system (not scheduler   | Unknown — outside scheduler safety scope   | Persists with last-seen  |
|                              | safety)                         |                                              | PID and state              |
| Safety events (LEASE_ACQUIRED, | `emit_safety_event()` calls     | Always emitted at appropriate points         | Not applicable (in-memory) |
| LEASE_RELEASED, LEASE_LOST)  | (channels.py, context.py)       |                                              |                              |

--------------------------------------------------------------------
7. CONCLUSION
--------------------------------------------------------------------

- The **normal `--once` lifecycle** correctly acquires and releases the lease.
  Every acquisition has a matching release obligation triggered by the
  `handle()` method's `finally` block. ORPHANED_LEASE artifacts do NOT persist
  in normal execution.

- ORPHANED_LEASE can only occur if the **OS process is terminated** (SIGKILL,
  container restart, power failure) between lease acquisition and the guaranteed
  `runtime.release()` call. In that case:
  - The DB row stays ACTIVE
  - The lock file remains on disk
  - The heartbeat record stays with last-seen state

- The scheduler safety module is **fail-closed**: it guarantees cleanup when the
  process exits normally, but cannot control process termination events. The
  module's design ensures that a clean shutdown always releases artifacts; only
  violent process death can leave them orphaned.

- **No code edits, no config changes, no DB modifications** were performed for
  this trace. All evidence comes from read-only source code analysis.

--------------------------------------------------------------------
Appendix: File Map
--------------------------------------------------------------------

| File                                                    | Purpose                                    |
|--------------------------------------------------------|--------------------------------------------|
| `run_scheduler.py`                                       | CLI entrypoint, `Command.handle()`, once flow |
| `channels.py`                                            | `ChannelLeaseRuntime` — acquire/release API |
| `context.py`                                             | `active_lease_scope` — thread-local lease context |
| `guard.py`                                               | `SchedulerGuard` — preflight + acquire/release |
| `lease.py`                                               | `SQLiteLeaseBackend` — DB row acquire/release |
| `keeper.py`                                              | `LeaseKeeper` — periodic confirmation/heartbeat |
| `resolver.py`                                            | `EffectiveStateResolver` — fencing/state decision |
| `types.py`                                               | `LeaseHandle`, `LeaseStatus`, `ReasonCode` |

--------------------------------------------------------------------
End of S4.7.3 report.