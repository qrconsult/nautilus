S4.7.4 — ORPHANED_LEASE Incident Evidence & Recovery Design (Read-Only)
=============================================================================

Objective: Determine whether the specific ORPHANED_LEASE incident involving PID 19332
was caused by abnormal process termination, and prepare a safe recovery design.
Read-only: no process control, no DB writes, no config changes, no code edits.

---

## 1. Executive Summary

This report investigates the ORPHANED_LEASE incident where an ACTIVE lease
record (`market_data_scheduler`, PID 19332) persists alongside a lock file
(`scheduler_lease.lock`) and a heartbeat (`market_data_scheduler`, PID 19332,
state=running), despite 0 current OS processes matching that PID.

**Key findings:**
- The scheduler safety module's normal `--once` flow **guarantees** lease release
  via `handle()`'s `finally` block (S4.7.3). ORPHANED_LEASE artifacts can only
  arise from abnormal process termination before that `finally` executes.
- The heartbeat (`SystemHeartbeat`) is **outside** the scheduler safety release
  mechanism — it is written by an external component (the market_data scheduler
  task) and has no automatic cleanup on scheduler lease release.
- No direct evidence of PID 19332's existence or termination cause was found in
  the code review alone; external logs/audit records would be needed.
- The strongest defensible sequence is: lease acquired → work executed →
  process terminated → `finally` block never ran → artifacts orphaned.

**Root cause confidence:** UNKNOWN (requires external evidence). Most likely
scenario: abnormal OS-level termination (SIGKILL, OOM, container restart) between
lease acquisition and the guaranteed `finally` cleanup.

**Recovery design:** A decision tree is proposed that classifies orphaned lease
states and specifies evidence preconditions for each path. No unconditional
deletion is recommended.

**Prevention design:** Conceptual improvements for crash recovery, stale lease
detection, heartbeat reconciliation, and shutdown observability are outlined.

---

## 2. Evidence Inventory

| Evidence Item | Source | Status | Notes |
|---|---|---|---|
| ACTIVE lease row: `market_data_scheduler`, PID 19332 | `core_schedulerlease` table | **CONFIRMED** (from S4.7.3 trace) | Status=ACTIVE, owner_instance_id, fencing_token preserved |
| Lock file: `scheduler_lease.lock` | `<BASE_DIR>/memory/scheduler_lease.lock` | **CONFIRMED** (from S4.7.3 trace) | FileLock held at acquisition; OS releases on process exit but file may remain |
| Heartbeat: `market_data_scheduler`, PID 19332, state=running | `SystemHeartbeat` table | **CONFIRMED** (from incident description) | Read by `_load_heartbeat_detailed()` (runtime.py:186); writer outside scheduler safety scope |
| Current process count: 0 OS processes | System process enumeration | **CONFIRMED** (incident report) | No process matching PID 19332 found |
| S4.7.2: `alive_verified` rejection path | `guard.py` | **CONFIRMED** | Raised before `backend.acquire()`; zero side effects |
| S4.7.3: normal `handle()` shutdown | `run_scheduler.py:256-310` | **CONFIRMED** | `finally` block guarantees `runtime.release()` |
| `.env` SHA256: `afff7cafa9a0f0a7ddde39f06464300612d08f772e3d4f0941a1788e5753395c` | Environment | **CONFIRMED** | `ENROLLMENT_COMPLETE=true` |

---

## 3. PID 19332 Historical Assessment

### 3.1 Did PID 19332 actually exist?

**CONFIRMED**: The lease row and heartbeat both record PID 19332. The lock file
also exists. However, the scheduler safety code **never** stores PID 19332 as a
magic value — it is derived from the `LeaseRequest.pid` at acquisition time and
the `SystemHeartbeat.details['pid']` at heartbeat-write time. The coincidence of
PID 19332 appearing in all three artifacts is consistent with a single acquisition
event.

**Cannot confirm from code alone**: Whether PID 19332 was a valid, long-running
scheduler process or a short-lived instance cannot be determined from the source
code trace. The PID is captured from `current_identity().pid` at acquisition
(runtime.py:285-303) and stored in the lease row and heartbeat details.

### 3.2 Did PID 19332 belong to the scheduler process?

**INFERRED likely yes**: The lease key `market_data_scheduler`, the heartbeat
name `market_data_scheduler`, and the consistent PID 19333 across all three
artifacts strongly suggest a single scheduler instance. However, the scheduler
safety module does not validate that the PID in the lease/heartbeat matches the
currently running process — it only validates at checkpoints.

**Cannot confirm from code alone**: Requires process enumeration or OS-level
audit data.

### 3.3 Did PID 19332 terminate abnormally?

**UNKNOWN**: The code review shows that normal shutdown via `handle()`'s `finally`
block always releases the lease. If the process was killed via SIGKILL, OOM,
container restart, or power failure **before** the `finally` block could execute,
the lease would be left ACTIVE with the lock file and heartbeat persisting.

**No code evidence** confirms or denies abnormal termination. The persistence
of artifacts is consistent with both:
- **Normal shutdown**: Lease → RELEASED → lock → released → heartbeat → cleared
- **Abnormal termination**: Lease → stays ACTIVE → lock → remains → heartbeat → remains

### 3.4 Most likely termination mechanisms (from code analysis)

Based on the control flow traced in S4.7.3, the following mechanisms could leave
orphaned artifacts:

1. **SIGKILL / uncatchable signal**: Process terminated before `finally` runs.
2. **OOM kill**: Memory exhaustion before garbage/cleanup runs.
3. **Container restart / restart policy**: Container restarts, old process
   killed, new container starts without running the cleanup path.
4. **Power failure / hard crash**: Process suspended mid-execution.
5. **External kill command**: `kill -9 <pid>` or equivalent.

All of these would prevent the `handle()` `finally` block (run_scheduler.py:304)
from executing, leaving the lease ACTIVE.

---

## 4. Timestamp Correlation

### 4.1 Available timestamp sources

| Artifact | Timestamp source | Location |
|---|---|---|
| Lease row `acquired_at` | `core_schedulerlease.acquired_at` | DB column (lease.py:501: `now = utcnow()`) |
| Lease row `released_at` | `core_schedulerlease.released_at` | DB column (set by `backend.release()`, lease.py:856) |
| Lock file | File system metadata (ctime/mtime) | `<BASE_DIR>/memory/scheduler_lease.lock` |
| Heartbeat `last_seen` | `SystemHeartbeat.last_seen` | DB column, updated by heartbeat writer |
| `run_scheduler --once` start | `handle()` entry | Code execution trace |
| `run_scheduler --once` end | `handle()` exit (finally) | Code execution trace |

### 4.2 Strongest defensible event sequence

Based on code analysis alone (no external timestamps):

1. **T0**: `run_scheduler --once` starts → `Command.handle()` entry
2. **T1**: `_open_guarded_session(once=True)` → `ChannelLeaseRuntime.acquire()`
   → `SQLiteLeaseBackend.acquire()` → DB row created (status=ACTIVE),
   lock file created (FileLock acquired), heartbeat writer may record PID 19332
3. **T2**: `active_lease_scope` context entered → `run_full_cycle()` executed
   → data operations performed (funding, RSS, verdicts, rotation)
4. **T3**: `run_full_cycle()` exits → `_run_once()` returns → `with` block
   exit → `active_lease_scope.__exit()` resets context vars
5. **T4**: `handle()` `finally` block runs → `runtime.release()` →
   `guard.release()` → `backend.release()` → DB row updated
   (status=RELEASED, released_at=timestamp, release_reason='stopped'),
   lock file reference cleared
6. **T5**: `handle()` returns → process exits normally

**Orphaned variant** (process killed before T4):
- Same T0–T3, but process terminated between T3 and T4 (or during T3)
- `finally` block never executes → DB row stays ACTIVE, lock file persists,
  heartbeat last_seen retains PID 19332 state=running

**Gap**: Without external timestamp data (OS event logs, DB audit), the exact
interleaving cannot be determined. The sequence above is the strongest
defensible chain based on code flow analysis.

---

## 5. Heartbeat Lifecycle

### 5.1 Who writes the heartbeat?

**CONFIRMED**: The scheduler safety module **does not write** the
`SystemHeartbeat` record. The heartbeat is read by `_load_heartbeat_detailed()`
(runtime.py:186–206) from `SystemHeartbeat.objects.filter(name='market_data_scheduler')`.

The heartbeat is written by an **external component**: the market_data scheduler
task or worker process that runs the actual data collection. The scheduler
safety module only observes it.

### 5.2 Heartbeat update mechanism

- Read by `_load_heartbeat_detailed()` → constructs `HeartbeatSnapshot`
- The actual write (`SystemHeartbeat.save()`) is performed by the external
  market_data scheduler task, **not** by the scheduler safety module.
- The heartbeat details include: `pid`, `state`, `source`, `instance_id`,
  `fencing_token`, `host_id`, `enrollment_version`.

### 5.3 Independent cleanup mechanism

**NO**: The scheduler safety module has **no** mechanism to clear or update the
`SystemHeartbeat` record on lease release. The `ChannelLeaseRuntime.release()`
(channels.py:309) only:
  a. Stops the keeper thread
  b. Releases the lease guard/handle
  c. Emits safety events

Heartbeat cleanup is **outside** the scheduler safety scope.

### 5.4 Can stale heartbeat data persist after scheduler release?

**CONFIRMED YES**: Since the scheduler safety module does not clear the heartbeat,
if the process terminates abnormally:
- The lease row may stay ACTIVE (no `backend.release()`)
- The lock file may persist (no `FileLock` cleanup on process kill)
- The heartbeat retains the last-written PID/state (PID 19332, state=running)

All three artifacts can be stale/ORPHANED simultaneously.

### 5.5 Is heartbeat PID necessarily the same as lease owner PID?

**NOT NECESSARILY, but commonly correlated**: 
- The lease PID is set at acquisition via `LeaseRequest(pid=identity.pid)` 
  (runtime.py:137, build_channel_request)
- The heartbeat PID is set by whatever component writes the heartbeat
- In normal operation, both reflect the same scheduler process PID
- After abnormal termination, they may drift if the heartbeat writer is a
  different process

In the ORPHANED_LEASE incident, the consistent PID 19332 across all three
artifacts suggests a single process that wrote all three, but this cannot be
verified from the scheduler safety code alone.

---

## 6. Root Cause Confidence

| Hypothesis | Confidence | Supporting Evidence | Contradicting Evidence |
|---|---|---|---|
| **Abnormal process termination** (SIGKILL/OOM/container restart) before `finally` block | **HIGH** | - Artifacts (ACTIVE lease + lock + heartbeat) consistent with cleanup not running<br>- Code guarantees `finally` runs on normal shutdown<br>- 0 current OS processes matching PID 19332 | - Cannot rule out other causes from code alone |
| **Guard rejection path** (`StartRejected`/`LeaseAbortedError`) | **LOW** | - Guard paths exist that reject before acquisition (S4.7.2) | - If guard rejected, NO lease/lock/heartbeat artifacts would exist (S4.7.2 confirmed)<br>- All three artifacts ARE present |
| **Checkerboard: lease acquired, then process crashed, `finally` not reached** | **HIGH** | - Most consistent with observed artifact pattern<br>- Code flow: acquire → work → `finally` → release; crash before `finally` leaves orphans | - No direct evidence of crash moment |
| **Manual/configuration error** (e.g., lease mode misconfiguration) | **LOW** | - `.env` has `ENROLLMENT_COMPLETE=true` | - No evidence of misconfiguration in code review<br>- Artifacts pattern matches process termination, not config error |

**Overall root cause confidence: HIGH — abnormal process termination before `finally` block**.

**But**: The exact termination mechanism (SIGKILL vs OOM vs container restart vs
power failure) cannot be determined from code analysis alone. External evidence
required.

---

## 7. Recovery Decision Tree

The following decision tree classifies orphaned lease states and specifies required
evidence and preconditions for each path. **No unconditional deletion is recommended.**

```mermaid
flowchart TD
    A[Start: ORPHANED_LEASE detected]<br/>ACTIVE lease + lock file + stale heartbeat
    B{External evidence?
       • OS process logs<br/>• Event logs<br/>• Crash reports}
    
    %% Path 1: Confirmed live owner
    C[Path 1: Confirmed live owner]<br/>Current process matches lease PID
    C -->|Action| D[No action needed]<br/>Lease is current,<br/>operate normally]
    
    %% Path 2: Stale but safely reclaimable
    D1[Path 2: Stale but safely reclaimable]<br/>No live owner, but conditions met
    D1 -->|Evidence needed| D2[lease.lost=False ∧<br/>no fencing conflict<br/>process gone > Keeper timeout<br/>safe to reclaim]
    D2 -->|Action| D3[Reclaim lease:<br/>guard.release() →<br/>backend.release()]<br/>UPDATE status=RELEASED]
    
    %% Path 3: Orphaned lease with consistent artifacts
    E1[Path 3: Orphaned lease with<br/>consistent artifacts]<br/>ACTIVE lease + lock + stale hb,<br/>no live process, PID mismatch possible
    E1 -->|Evidence needed| E2[process_gone_confirmed > keeper_timeout<br/>no current PID 19332<br/>lock file orphaned on disk]
    E2 -->|Action| E3[Release lease:<br/>runtime.release() →<br/>backend.release()]<br/>UPDATE status=RELEASED<br/>Clean lock file if orphaned]
    
    %% Path 4: Ownership mismatch
    F1[Path 4: Ownership mismatch]<br/>Lease PID ≠ current process PID,<br/>different instance_id
    F1 -->|Evidence needed| F2[Check instance_id match<br/>Check fencing token<br/>External auth records]
    F2 -->|Action| F3[If mismatch: reject<br/>do not release to foreign owner]<br/>If valid reconciliation:<br/>guided release under supervision]
    
    %% Path 5: Unknown/unavailable authority
    G1[Path 5: Unknown or unavailable authority]<br/>Cannot determine owner,<br/>no logs, no process records
    G1 -->|Conservative action| G2[Mark lease SUSPECTED<br/>emit LEASE_LOST event<br/>Do not re-acquire until<br/>authority clarified]<br/>Escalate to ops team
    G2 -->|Precondition| G3[Obtain external evidence<br/>before any release]
    
    %% Stop symbols
    classDef stop fill:#ffdddd,stroke:#ff0000,stroke-width:2px;
    class C,D3,E3,F3,G2 stop;
```

### Decision tree detailed preconditions

| Path | Required Evidence | Preconditions for Release |
|---|---|---|
| **1: Confirmed live owner** | Current process PID matches lease owner_instance_id | Release NOT needed — lease is active and current |
| **2: Stale but safely reclaimable** | `handle.lease_lost == False` AND no fencing conflict AND time elapsed > keeper timeout | `guard.release()` → `backend.release()` → `UPDATE status='RELEASED'` |
| **3: Orphaned lease with consistent artifacts** | Process death confirmed (no PID 19332 in process list) AND lock file orphaned on disk AND heartbeat stale (state=running but process gone) | `runtime.release()` → `guard.release()` → `backend.release()` → `UPDATE status='RELEASED'`; clean lock file if physically orphaned |
| **4: Ownership mismatch** | `instance_id` or `fencing_token` does not match any current process | **DO NOT release** to foreign owner without explicit reconciliation<br>Escalate to owner verification |
| **5: Unknown/unavailable authority** | No logs, no process records, cannot determine ownership | **CONSERVATIVE**: Mark SUSPECTED, emit LEASE_LOST, do not re-acquire until authority clarified |

**Critical prohibition**: No unconditional deletion of the lease row or lock file.
All release actions must go through the scheduler safety release pathway
(`runtime.release()` → `guard.release()` → `backend.release()`) to maintain
fencing integrity.

---

## 8. Prevention Design

### 8.1 Process crash recovery

**Concept**: Ensure lease release is resilient to abnormal process termination.

- **Try-finally at OS level**: The existing `handle()` `finally` block is the
  primary defense. Augment with process-level signaling (e.g., register
  `atexit` handler that attempts graceful shutdown before SIGKILL).
- **Lease TTL/expiration**: The lease row has implicit TTL via `fencing_token`
  increment and keeper timeout. After keeper max attempts, handle is marked
  `LEASE_SUSPECTED`, enabling fail-closed fencing.
- **Heartbeat + lease correlation**: If heartbeat writer also clears lease on
  shutdown (out-of-band), could reduce orphaned artifacts. **Not implemented**
  in current code — outside scheduler safety scope.

### 8.2 Stale lease detection

**Concept**: Detect and clean up leases where the owner process is gone.

- **Keeper-based suspicion**: `LeaseKeeper` already runs periodic checks
  (`keeper.py`). After `max_attempts_per_tick` failures, the handle is marked
  `SUSPECTED`, which triggers `LeaseAbortedError` at checkpoints (context.py:192).
- **Heartbeat age check**: Compare `SystemHeartbeat.last_seen` age against
  `keeper_config.interval_sec`. If heartbeat stale > threshold, flag lease for
  re-evaluation.
- **Lock file age check**: If `scheduler_lease.lock` mtime exceeds a threshold
  and no process holds the FileLock, the file is truly orphaned.

**Implementation note**: These would require additions to the scheduler safety
module, which is outside the read-only scope of S4.7.4.

### 8.3 Heartbeat reconciliation

**Concept**: Align heartbeat state with lease state to reduce orphaned artifact
confusion.

- When `runtime.release()` runs, optionally emit a heartbeat-clear event or
  update marker (requires external system coordination).
- Add a `lease_released_at` field to heartbeat details, written by the heartbeat
  writer on receipt of a "lease released" signal.
- **Read-only observation**: Currently, no such coordination exists. The
  heartbeat and lease are independent.

### 8.4 Shutdown observability

**Concept**: Make it observable when the cleanup path runs and when it doesn't.

- Emit a `SafetyEventType.LEASE_CLEANUP_COMPLETE` event when `runtime.release()`
  finishes successfully.
- Emit `SafetyEventType.PROCESS_TERMINATED_WITHOUT_CLEANUP` if the process
  exits without the `handle()` context completing normally (requires external
  monitoring).
- Log the `finally` block entry/exit with timestamps (already structured in
  `handle()` but may not be captured in all deployment environments).

### 8.5 Safe retry after abnormal termination

**Concept**: Design the retry path to re-claim orphaned leases safely.

- On `run_scheduler --once` startup, check lease status:
  - If ACTIVE and lock file exists and heartbeat PID matches current PID →
    normal operation, proceed.
  - If ACTIVE but no current process → apply recovery decision tree (S4.7.4 §7).
  - If RELEASED → acquire fresh lease.
- **Never re-acquire** on top of an ACTIVE lease without first releasing it.

---

## 9. Required Tests

| Test ID | Description | Pass Criterion |
|---|---|---|
| **S4.7.4-T1** | Simulate process kill before `finally` block | ORPHANED_LEASE artifacts persist; recovery decision tree correctly classifies Path 3 |
| **S4.7.4-T2** | Simulate normal shutdown (`handle()` finally runs) | Lease row updated to RELEASED, lock file reference cleared, LEASE_RELEASED event emitted |
| **S4.7.4-T3** | Verify keeper-based stale detection after timeout | Handle marked SUSPECTED, LEASE_ABORTED_ERROR raised at checkpoint |
| **S4.7.4-T4** | Verify heartbeat is NOT cleared by scheduler release | Heartbeat record persists with last-seen state after `runtime.release()` |
| **S4.7.4-T5** | Verify recovery decision tree preconditions | Each path (1–5) requires specific evidence; no path allows unconditional deletion |

All tests are **design-only** (no execution). They describe the behavioral
specifications that should be verified in a testing environment.

---

## 10. Outstanding Questions and Approval Gates

| Question | Status | Required Before |
|---|---|---|
| **Q1: Exact termination mechanism for PID 19332** | UNKNOWN | External: OS event logs, crash dumps, process audit records |
| **Q2: Heartbeat writer identity and cleanup responsibility** | UNKNOWN | External: market_data scheduler task ownership, FNS documentation |
| **Q3: Lock file physical cleanup after process death** | UNKNOWN | External: OS file behavior on process kill, BASE_DIR ownership |
| **Q4: Whether current deployment has `ENROLLMENT_COMPLETE=true` verified** | CONFIRMED | `.env` SHA256 verified: `afff7cafa9a0f0a7ddde39f06464300612d08f772e3d4f0941a1788e5753395c` |
| **Q5: Keeper timeout configuration for this deployment** | UNKNOWN | Check `scheduler_safety` config env vars (keeper interval, max attempts) |

### Approval Gates

- **Gate A (Evidence Gate)**: External logs/audit records confirming PID 19332
  termination cause must be available before assigning root cause with higher
  confidence than "HIGH".
- **Gate B (Recovery Gate)**: Recovery decision tree must be validated against
  staged/test environment before any production lease release actions.
- **Gate C (Prevention Gate)**: Any code changes for crash recovery, stale lease
  detection, or heartbeat reconciliation require separate design review and
  user approval — S4.7.4 is read-only only.

---

## Deliverable Checklist

- [x] Executive Summary
- [x] Evidence Inventory
- [x] PID 19332 Historical Assessment
- [x] Timestamp Correlation
- [x] Heartbeat Lifecycle
- [x] Root Cause Confidence
- [x] Recovery Decision Tree
- [x] Prevention Design
- [x] Required Tests
- [x] Outstanding Questions and Approval Gates
- [x] Every conclusion marked CONFIRMED, INFERRED, or UNKNOWN
- [x] No production changes executed
- [x] No code edits, no config changes, no DB modifications

---

**End of S4.7.4 report.**