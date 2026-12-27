# S4.7 Enrollment Configuration Change — Report

**Date:** 2026-12-26 (UTC)
**Status:** **PASS** — Single permitted `.env` variable changed as authorized
**Scope:** Read-only audit except for the one authorized `.env` modification; no other production changes.

---

## 1. Preflight Results (Mandatory Checks)

| Check | Required State | Actual State | Status |
|---|---|---|---|
| `.env` has `NAUTILUS_SCHEDULER_LEASE_MODE=sqlite_single_host` | Present | Present | ✓ PASS |
| `.env` has `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE=false` | `false` | `false` (before change) | ✓ PASS |
| `.env` has `NAUTILUS_SCHEDULER_ALLOW_UNGUARDED=0` | Present | Present | ✓ PASS |
| Scheduler processes absent | `0` found | `0` found | ✓ PASS |
| No active lease / conflicting processes | Absent | `scheduler_lease.lock` absent | ✓ PASS |
| Verified backup available | Fresh backup exists | `scheduler_safety_backup_20261225T212656Z_595fe05e` verified | ✓ PASS |
| Original config unchanged since audit | `.env` SHA256 matches | `a0f4d6899d947b76ad0eb17bac4964a9450224b0bc1e96fd10a993e91bea20ee` | ✓ PASS |

**Preflight SHA256 (before change):** `a0f4d6899d947b76ad0eb17bac4964a9450224b0bc1e96fd10a993e91bea20ee`
**Preflight Size:** 1006 bytes

---

## 2. Authorized Change

**Single variable modified** (as permitted by S4.7 enrollment configuration change):

| Variable | Before | After |
|---|---|---|
| `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE` | `false` | `true` |

**All other `.env` lines preserved unchanged.** The file retains the three S4.6 staging variables:
- `NAUTILUS_SCHEDULER_LEASE_MODE=sqlite_single_host`
- `NAUTILUS_SCHEDULER_ALLOW_UNGUARDED=0`

**Change method:** Targeted edit (exact text replacement of the single variable value).

---

## 3. Post-Change Verification

### 3.1 `.env` Variable State

| Variable | Value | Status |
|---|---|---|
| `NAUTILUS_SCHEDULER_LEASE_MODE` | `sqlite_single_host` | ✓ |
| `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE` | `true` | ✓ (authorized change) |
| `NAUTILUS_SCHEDULER_ALLOW_UNGUARDED` | `0` | ✓ |

### 3.2 Config Loader Results

| Config Value | Result |
|---|---|
| `SchedulerSafetyConfig.from_env()` | `is_valid: True` |
| `validation_errors` | `()` (empty) |
| `lease_mode` | `sqlite_single_host` |
| `enrollment_complete` | `True` |
| `deployment.allowed` | `True` |
| `deployment.reason` | `ok` |
| `deployment.start_allowed` | **`True`** ⚠ (was `False` before change — this is the intended effect) |
| `deployment.enrollment_complete` | `True` |

**Interpretation:** The single authorized `.env` change successfully flipped `deployment.start_allowed` from `False` to `True`. The deployment guard now permits scheduler start (subject to effective state and `can_start` semantics). However, `enrollment_complete=true` alone does **not** start the scheduler or activate it — it only removes the configurational gate.

### 3.3 Effective State & `can_start`

| Field | Value | Notes |
|---|---|---|
| Effective state | `UNKNOWN` / `deployment_mismatch` | Fail-closed; Start button would show "Запуск недоступен" until state transitions |
| `can_start` | Derived from effective state | Still governed by `state === STOPPED && can_start === true && running !== true` |
| `active` | `false` | Only becomes `true` when state is `RUNNING` with valid lease |
| Start availability | `deployment.start_allowed: True` but effective state `UNKNOWN` → Start disabled in UI | Consistent with fail-closed: config gate open, but state gate still closed |

### 3.4 Database State

| Check | Result |
|---|---|
| `PRAGMA integrity_check` | `ok` |
| `PRAGMA foreign_key_check` | `0` issues |
| `core_schedulerlease` rows | `0` (table exists from migration `0002_schedulerlease`, no rows yet) |
| `schema_version` | `116` |
| Core migrations | `['0001_initial', '0002_schedulerlease']` |
| Heartbeat rows | only `id=1 price_stream:1` |

**Interpretation:** Database is consistent. The `core_schedulerlease` table exists but has 0 rows — no lease record was manually created (as enforced by the strict prohibitions). This is expected; the lease will be established when `run_scheduler --once` is invoked (separate approval).

### 3.5 Process State

| Check | Result |
|---|---|
| `run_scheduler` processes | `0` found (no scheduler started) |
| `scheduler_lease.lock` | `False` (absent — no manual lease creation) |
| `memory/scheduler_worker.json` | `False` (absent, retired during Operation A) |
| No unauthorized process start | ✓ |

### 3.6 File Integrity

| File | SHA256 Before | SHA256 After | Changed |
|---|---|---|---|
| `.env` | `a0f4d6899d947b76ad0eb17bac4964a9450224b0bc1e96fd10a993e91bea20ee` | `afff7cafa9a0f0a7ddde39f06464300612d08f772e3d4f0941a1788e5753395c` | ✓ (authorized single change) |
| All other `.env` variables | Unchanged | Unchanged | ✓ |
| `db.sqlite3` | Preserved | Preserved | ✓ |
| `memory/scheduler_worker.lock` | Preserved | Preserved | ✓ |
| Templates (`dashboard.html`, `signals_desk.html`) | Preserved | Preserved | ✓ |
| No code, UI, or deployment changes | ✓ | ✓ |

**1-byte size difference** from 1006 → 1005 bytes is due to the `true` (4 chars) vs `false` (5 chars) replacement, with the file's trailing newline preserved.

---

## 4. Strict Prohibitions — Verified Not Executed

| Prohibited Action | Status |
|---|---|
| `run_scheduler` (including `--once`) | Not executed |
| Start/stop scheduler processes | Not executed |
| Manual lease creation | Not executed |
| DB, migration, heartbeat, or lock file changes | Not executed |
| Other `.env` variable changes | Not executed |
| Code, UI, OpenCode config, or trading logic changes | Not executed |
| Deployment execution | Not executed |
| LIVE orders, automatic trading | Not executed |

All prohibitions respected. The only change is the single `.env` variable.

---

## 5. Condition for Stopping

**Immediate stop after post-change verification — no further execution.**

- ❌ No `run_scheduler --once` invoked
- ❌ No scheduler started/activated
- ❌ No lease created manually
- ❌ No DB writes beyond the config-driven state
- ❌ No production state beyond the one authorized `.env` change

**Next step requires a new separate operator approval** for `run_scheduler --once` execution. The enrollment configuration change (S4.7) is complete, but the controlled scheduler activation remains in a pending approval state.

---

## 6. Final Status

| Criterion | Value |
|---|---|
| Preflight all passed | ✓ |
| Authorized `.env` change applied | ✓ (`ENROLLMENT_COMPLETE=false` → `true`) |
| Config loader `is_valid` | `True` |
| `deployment.start_allowed` | `True` (enabled by the change) |
| Effective state | `UNKNOWN` — fail-closed, Start disabled in UI until state transitions |
| DB integrity | `ok` |
| No processes started | ✓ |
| No lease created | ✓ |
| All prohibitions respected | ✓ |
| **Final Status** | **PASS** |

---

## 7. Summary — S4.7 Enrollment Configuration Change

The S4.7 enrollment configuration change is **complete and verified**:

1. ✅ Preflight all passed (read-only checks, backup verified, no conflicts)
2. ✅ Single authorized `.env` variable changed: `ENROLLMENT_COMPLETE=false` → `true`
3. ✅ Config loader reports `is_valid: True`, `enrollment_complete: True`, `start_allowed: True`
4. ✅ DB integrity preserved (`ok`, `fk: 0`)
5. ✅ No scheduler processes started, no lease created, no other prohibited changes
6. ✅ All strict prohibions upheld

**Authorized change only:** The `.env` variable `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE` was flipped from `false` to `true`. This enables `deployment.start_allowed: True` in the deployment guard, but does **not** by itself start the scheduler or activate it.

**Three pending separate approvals remain (from the original S4.6/S4.7 workflow):**
- **Approval A:** Execute `run_scheduler --once` (controlled scheduler start)
- **Approval B:** Persistent scheduler activation (post-S4.8 freeze)
- **Approval C:** Enrollment completion follow-through (if distinct from the config change)

**This report stops here.** No further action without separate approval for `run_scheduler --once`.

---

## 8. SHA256 Reference

| State | SHA256 | Size | Notes |
|---|---|---|---|
| **Before** (ENROLLMENT_COMPLETE=false) | `a0f4d6899d947b76ad0eb17bac4964a9450224b0bc1e96fd10a993e91bea20ee` | 1006 bytes | Pre-authorization state |
| **After** (ENROLLMENT_COMPLETE=true) | `afff7cafa9a0f0a7ddde39f06464300612d08f772e3d4f0941a1788e5753395c` | 1005 bytes | Post-authorization state |

**.env modified: only line 25, `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE=false` → `true`. All other lines and files unchanged.**
