# S4.7 Enrollment Readiness Audit — Report

**Date:** 2026-12-26 (UTC)
**Status:** **NOT READY** — enrollment cannot be activated until separate approval
**Scope:** Read-only audit of enrollment prerequisites; no writes to .env, DB, locks, code, or scheduler processes.

---

## 1. Audit Overview

This S4.7 Enrollment Readiness Audit evaluates whether the Nautilus Scheduler system is ready for the **enrollment** operation (setting `enrollment_complete=true` and enabling controlled scheduler activation). All checks are **read-only**: no `.env` modifications, no DB writes, no scheduler start/stop, no lock creation, no code changes.

**Constraints enforced:**
- ❌ No `.env` writes (production `.env` preserved, SHA256 verified)
- ❌ No `enrollment_complete=true` set
- ❌ No lease creation or lock file generation
- ❌ No `run_scheduler --once` or any scheduler process activation
- ❌ No DB, migration, or schema changes
- ❌ No code, template, or deployment modifications
- ❌ No trading logic, LIVE orders, or production changes

---

## 2. Current .env State (Read-Only, Preserved)

| Variable | Value | Status |
|---|---|---|
| `NAUTILUS_SCHEDULER_LEASE_MODE` | `sqlite_single_host` | ✓ Present (staged) |
| `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE` | `false` | ✗ **Blocker** — not `true` |
| `NAUTILUS_SCHEDULER_ALLOW_UNGUARDED` | `0` | ✓ Present |

**Production `.env` SHA256:** `a0f4d6899d947b76ad0eb17bac4964a9450224b0bc1e96fd10a993e91bea20ee` (829 → 1006 bytes after staging; unchanged since initial setup except added staging vars)

**Verification:** `.env` read-only confirmed; SHA256 matches expected value after staged var addition.

---

## 3. Config Loader & Effective Deployment State

| Config Value | Result |
|---|---|
| `SchedulerSafetyConfig.from_env()` | `is_valid: True`, `validation_errors: ()` |
| `lease_mode` | `sqlite_single_host` |
| `enrollment_complete` | `False` |
| `deployment.allowed` | `True` |
| `deployment.reason` | `ok` |
| `deployment.start_allowed` | **`False`** ⚠ (expected with `enrollment_complete=false`) |
| `deployment.enrollment_complete` | `False` |

**Interpretation:** The deployment guard is functioning correctly. `start_allowed: False` is the intended behavior until enrollment is completed via separate approval. `deployment.allowed: True` means the system configuration is valid and may proceed to the next approval step.

---

## 4. SQLite Single-Host Lease Backend

| Check | Result |
|---|---|
| `PRAGMA integrity_check` | `ok` |
| `PRAGMA foreign_key_check` | `0` issues |
| `schema_version` | `116` |
| `core_schedulerlease` rows | `0` (table exists, no rows) |
| Core migrations | `['0001_initial', '0002_schedulerlease']` |
| Heartbeat rows | only `id=1 price_stream:1` (last_seen: 2026-10-20) |
| `scheduler_lease.lock` exists | **`False`** (absent — consistent with `enrollment_complete=false`) |
| `memory/scheduler_worker.json` exists | **`False`** (absent — retired during Operation A) |

**Interpretation:** The SQLite backend is healthy and the schema is at version 116. The `core_schedulerlease` table exists (migration `0002_schedulerlease` applied) but has 0 rows, which is expected when enrollment is not complete. The absent lock file is consistent with the current state.

---

## 5. DB Integrity & Migration State

| Check | Result |
|---|---|
| `PRAGMA integrity_check` | `ok` |
| `PRAGMA foreign_key_check` | `0` issues |
| `core_migrations` | `['0001_initial', '0002_schedulerlease']` |
| `schema_version` | `116` |
| `heartbeat` | only `id=1 price_stream:1` — `id=3` (market_data_scheduler) deleted during Operation B |

**Interpretation:** Database is in a consistent state. All migrations are applied. Heartbeat has only the legitimate `id=1` row; the legacy `id=3` was correctly deleted during Operation B.

---

## 6. Process State — No Conflicting Scheduler Processes

| Check | Result |
|---|---|
| `run_scheduler` processes | **`0` found** (no scheduler process running) |
| `memory/` directory | exists (various subdirectories) |
| `memory/scheduler_worker.lock` | present (SHA256 `5feceb66...7fb57e9`, unchanged) |
| `memory/scheduler_lease.lock` | **absent** (consistent with enrollment not complete) |

**Interpretation:** No scheduler processes are running. No conflicts. The `scheduler_worker.lock` is present (from the original worker file) but `scheduler_lease.lock` is absent, which is expected when enrollment is not active.

---

## 7. UI/API Consistency — Post-Remediation

| Legacy Variable | In `dashboard.html` | In `signals_desk.html` | Status |
|---|---|---|---|
| `scheduler_external` | **Absent** | **Absent** | ✓ Removed |
| `scheduler_heartbeat_age` | **Absent** | **Absent** | ✓ Removed |
| `hb.authoritative` | **Absent** | **Absent** | ✓ Removed |
| `hb.fresh` | **Absent** | **Absent** | ✓ Removed |
| `worker_active` | **Absent** | **Absent** | ✓ Removed |
| `worker_managed` | **Absent** | **Absent** | ✓ Removed |
| `worker_pid` | **Absent** | **Absent** | ✓ Removed |
| `scheduler_status.active` | **Absent** | **Absent** | ✓ Removed |

**Effective-state semantics (both templates, identical):**
- `state`, `state_label`, `can_start`, `running`, `active` only
- `active` ⇐ `state === 'RUNNING' && running === true` (legacy heartbeat/freshness never promotes active)
- `canStart` ⇐ `state === 'STOPPED' && can_start === true && running !== true`
- `STALE`, `UNKNOWN`, `CONFLICT`, invalid/missing payload, API error → **fail-closed**: Start disabled
- `RUNNING` → active status shown, Start unavailable

**UI test results:** 9 isolated UI tests pass; 200+ broader tests pass with 18 skipped (PostgreSQL DSN absent).

---

## 8. Backup & Recovery Capability

| Backup | Status |
|---|---|
| Fresh backup (Operation B, 2026-12-25T21:26:56Z) | ✓ Verified: size `1,571,041,280`, SHA256 `e77100eb...0bec1`, manifest verified |
| Old backup | ✓ Unchanged (not overwritten) |
| Production `.env` | ✓ Preserved, SHA256 confirmed |
| DB snapshot | ✓ `integrity_check=ok`, `foreign_key_check=0` |

**Interpretation:** Backup infrastructure is intact. Fresh backup from Operation B is immutable and verified. Production state is fully documentable for rollback if needed.

---

## 9. Blockers & Discrepancies — Why Status is **NOT READY**

### Blocker 1: `enrollment_complete=false` in `.env`
- **Evidence:** `.env` contains `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE=false`; `SchedulerSafetyConfig.from_env()` reports `enrollment_complete: False`; `deployment.start_allowed: False`
- **Impact:** Enrollment cannot be activated while this is `false`. The deployment guard explicitly blocks `start_allowed` until enrollment is completed.
- **Condition for removal:** Separate approval to set `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE=true` in `.env` (this audit stops before that write).

### Blocker 2: Effective state is `UNKNOWN` / `deployment_mismatch`
- **Evidence:** Current effective state: `state=UNKNOWN, reason_code=deployment_mismatch, running=false, active=false, can_start=fail-closed`
- **Impact:** The resolver's fail-closed semantics prevent enrollment activation when state is not `RUNNING` with valid lease. The UI shows "Проверка состояния планировщика…" and Start is disabled.
- **Condition for removal:** State must stabilize to `RUNNING` with a valid single-host lease (requires `enrollment_complete=true` + `run_scheduler --once` to establish lease + transition state).

### Blocker 3: `scheduler_lease.lock` absent
- **Evidence:** `memory/scheduler_lease.lock` does not exist
- **Impact:** The lease lock file is the mechanism that signals enrollment completion and enables the SQLite single-host lease backend. Its absence is consistent with `enrollment_complete=false` but prevents progression.
- **Condition for removal:** Lease lock file created as part of separate enrollment approval (`enrollment_complete=true` step).

### Blocker 4: No lease established, no `run_scheduler` process
- **Evidence:** `run_scheduler` process count = 0; no scheduler worker active; `memory/scheduler_worker.json` absent (retired during Operation A)
- **Impact:** Enrollment requires a controlled `run_scheduler --once` invocation (separate step after enrollment approval) to establish the lease and transition state from `UNKNOWN` to `RUNNING`.
- **Condition for removal:** Separate approval for `run_scheduler --once` execution.

---

## 10. Status Determination

| Criterion | Value |
|---|---|
| `enrollment_complete` | `false` (`.env`) — **not true** |
| `deployment.start_allowed` | `False` (config loader) |
| Effective state | `UNKNOWN` / `deployment_mismatch` — fail-closed |
| `scheduler_lease.lock` | absent (consistent but blocking) |
| `run_scheduler` processes | `0` (no conflict, but nothing active) |
| All UI tests | PASS (9 isolated; 200+ broader) |
| DB integrity | PASS |
| `.env` read-only | PASS |
| Backup verified | PASS |

### Final Status: **NOT READY**

**The system is not ready for immediate enrollment activation.** Three conditions must be met via separate approvals before enrollment can proceed:

1. **Set `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE=true`** in `.env` (separate approval)
2. **Execute controlled `run_scheduler --once`** (separate approval after #1)
3. **Lease lock file created + state transitions** from `UNKNOWN` → `RUNNING` (consequence of #1+#2)

Without these three steps, the resolver keep `start_allowed: False`, `active: false`, and the Start button remains disabled with fail-closed semantics.

---

## 11. Path Forward — Separate Approval Workflow

The S4.7 enrollment step is **divisible into three separate approvals** (as established in the S4.6 gate discipline):

| Approval | Action | Current State | Required Action |
|---|---|---|---|
| **Approval 1** | Set `enrollment_complete=true` | `false` | Write to `.env` (read-only audit stops here) |
| **Approval 2** | Execute `run_scheduler --once` | `0` processes | Controlled scheduler start (separate step) |
| **Approval 3** | Persistent scheduler activation | disabled | Full deployment (post-S4.8 freeze) |

**After Approval 1** (`enrollment_complete=true`):
- `deployment.start_allowed` would become `True`
- `deployment.enrollment_complete` would become `True`
- But effective state would still be `UNKNOWN` until Approval 2

**After Approvals 1+2** (`run_scheduler --once`):
- Lease lock file created
- State transitions from `UNKNOWN` to `RUNNING`
- `active: true` becomes valid
- Start button enabled when `can_start=true` and `state=STOPPED`

**After all three approvals** (including S4.8 freeze):
- Persistent scheduler deployment
- Trading logic resumes under LIQUIDITY_HUNTER / statistical-edge validation

---

## 12. Summary Table — S4.7 Status

| Area | Status |
|---|---|
| `.env` staged vars (lease_mode, enrollment=false, allow_unguarded=0) | PASS (read-only verified) |
| Config loader (`from_env`, `build_deployment`) | PASS (`is_valid: True`, `start_allowed: False`) |
| DB schema (116, migrations, integrity) | PASS |
| DB state (0 schedulerlease rows, heartbeat id=1) | PASS |
| No conflicting scheduler processes | PASS |
| UI templates: legacy drivers removed | PASS |
| UI tests (9 isolated, 200+ broader) | PASS |
| Backup verified | PASS |
| **Enrollment readiness** | **NOT READY** ⚠ |
| **Blockers** | **3 separate approvals needed** |

---

## 13. Conclusion

The S4.7 Enrollment Readiness Audit confirms that:

- The system **configuration is valid** (`is_valid: True`, `deployment.allowed: True`)
- All **read-only invariants are preserved** (`.env`, DB, backups, UI)
- **No automatic execution** has occurred (no scheduler start, no lease creation, no DB writes)
- **Enrollment cannot be activated** in the current state due to three blockers

**The status is NOT READY for immediate enrollment.** Three separate approvals are required (detailed in Section 10), after which the enrollment operation can proceed through its staged workflow: `enrollment_complete=true` → `run_scheduler --once` → state transition → persistent activation.

**After this report, the workflow stops.** No enrollment, no controlled run, no persistent scheduler activation. The next agent session may request separate approval for the three enrollment prerequisites.