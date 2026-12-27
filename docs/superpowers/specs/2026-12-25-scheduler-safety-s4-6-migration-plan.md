# S4.6 — Production Migration Plan (Read-Only Preparation & Approval Gates)

**Date:** 2026-12-25  
**Mode:** read-only planning; no production changes executed.  
**Status:** awaiting separate approvals for cleanup A/B, fresh backup, migration `0002`.

---

## 1. Fresh preflight snapshot (read-only)

**UTC:** `2026-12-25T20:10:48.012959Z` / Python `2026-12-25T20:10:49.022731Z`

| Object | Observed state |
|---|---|
| Scheduler processes | `run_scheduler_count=0`; `legacy_or_29704_count=0` |
| `memory/scheduler_worker.json` | exists, size 64, SHA256 `6f6ac3a81b86bc45621c57da3f26375e56e3177d8c282498c545e53ea73a1ae1`, mtime `2026-12-25T14:12:38.295918+03:00`; content `{"pid": 29704, "started_at": "2026-12-25T09:11:34.007708+00:00"}` (stale PID 29704) |
| `memory/scheduler_worker.lock` | exists, size 1, SHA256 `5feceb66ffc86f38d952786c6d696c79c2dbc239dd4e91b46729d73a27fb57e9`, mtime `2026-12-22T13:36:00.344519+03:00` |
| `memory/scheduler_lease.lock` | absent |
| Archive dir | `legacy_heartbeat_20261225T135808Z.json`, `scheduler_worker_legacy_20261225T135808Z.json`, `scheduler_worker_legacy_20261225T135808Z.manifest.json` |
| `.env` | SHA256 `0c8cd5a39b1626f875d563bbe6fdccfd04558009d7c990a9891d65e8a5630097`; no scheduler/lease/enrollment/allow_unguarded keys |
| DB | `integrity_check=ok`, `foreign_key_check=0`, `journal_mode=wal`, `schema_version=115`, `core_schedulerlease` absent, core migrations `['0001_initial']`, `table_count=68` |
| Heartbeat rows | `id=1 name=price_stream:1 last_seen=2026-10-20 23:28:33.683066`; `id=3 name=market_data_scheduler last_seen=2026-12-25 13:41:42.793851`, lease fields absent, raw details as archived |
| Backup | `D:\qrconsult_backup\nautilus_scheduler_backups\scheduler_safety_backup_20261225T125648Z_eea56cd8\db.sqlite3` exists, size `1,570,471,936`, manifest `verified`, manifest SHA256 `2aef36a4a9ce0c90a6afd6c60dc95f2952d19552ab3eb181182f091413cdb949`, integrity `ok`, size matches manifest |

**Discrepancies:** none against S4.5/S4.6 baseline. Scheduler/legacy processes absent; `.env`, original memory hashes, archive files, DB schema and heartbeat row unchanged; previous backup available and unchanged.

---

## 2. Consumer audit summary (already verified in S4.6 audit)

Full consumer inventory and call graph: `docs/superpowers/specs/2026-12-25-scheduler-safety-s4-6-pre-migration-audit.md`.

**Current blocking chain for guarded Start:**

1. `memory/scheduler_worker.json` exists with no `instance_id` (stale PID 29704) → `runtime.py::load_launch_file_evidence` → `detect_legacy_evidence` adds `launch_file_without_lease`. At `resolver.py:246-257` legacy evidence → `UNKNOWN/LEGACY_NO_LEASE` (`STALE/LEGACY_NO_LEASE` only if stale heartbeat + alive process; process dead/unknown here) and `can_start=false`; if lock held → `CONFLICT/CONFLICT_LEGACY` (`241-242`). Guard preflight rejects.
2. `core_systemheartbeat id=3` (`name=market_data_scheduler`) has no lease identity (`instance_id/fencing_token/enrollment_version` absent) → `detect_legacy_evidence` adds `heartbeat_without_lease` (`resolver.py:114-131`). Even if launch is removed, this still keeps `legacy_evidence` non-empty and blocks Start as `UNKNOWN/LEGACY_NO_LEASE`.
3. `external_scheduler_active()` (`runtime_manager.py:180-190`) checks only `source in ('docker','worker')` + `age_minutes <= 15` (`HEARTBEAT_FRESH_MINUTES=15`); no PID liveness or lease ownership. It is currently `False` because heartbeat is stale (>15 min), but any fresh stale heartbeat can block `start_loop`/API/LabJob/UI for up to 15 min. `scheduler_activity()` checks `pid_alive` for numeric PID; `watchdog` is age-only.
4. New effective resolver/API is fail-closed: no RUNNING without active lease (OS lock + ACTIVE row + ALIVE matching process + fresh lease heartbeat); missing table/probe error → `UNKNOWN/LEASE_PROBE_FAILED` (or `DEPLOYMENT_MISMATCH` without valid config); dead PID + fresh heartbeat → no RUNNING.

**Change/archive/keep decision:**

| Artifact | Decision |
|---|---|
| Original `memory/scheduler_worker.json` | **Retire/archive out of active path** — Operation A (requires approval); archive copy already exists |
| Original heartbeat row `core_systemheartbeat id=3` | **Delete/reconcile** — Operation B (requires approval); archive copy already exists; cannot merely update state because any heartbeat without lease identity remains `heartbeat_without_lease` legacy evidence |
| `memory/scheduler_worker.lock` | **Keep unchanged** — UI spawn mutex/legacy lock file, not lease authority or legacy evidence; not required for migration; do not delete manually |
| `memory/scheduler_lease.lock` | **Keep absent** — authority lock created/held only by SchedulerGuard/lease backend; never create/delete manually |
| `memory/archive/scheduler_safety/*` | **Keep immutable** — evidence/diagnostics; no runtime reads |
| Backup `.../scheduler_safety_backup_20261225T125648Z_eea56cd8` | **Keep immutable** — rollback evidence |
| Heartbeat row `id=1 price_stream:1` | **Keep untouched** — unrelated heartbeat |
| `external_scheduler_active` / legacy UI fields | No code change required to unblock migration after A+B; code remediation (display-only/effective state) is separate future task, not part of migration |
| Guarded channels / resolver / `S4` safety code | No code changes required for schema migration; keep guard authoritative |

---

## 3. Legacy cleanup operations (prepared, NOT executed)

### Operation A — retire original launch metadata

**Target:** `D:\qrconsult_backup\nautilus\memory\scheduler_worker.json` (only this file).

**Exact proposed diff (recommended rename, reversible):**
- Remove active path `memory/scheduler_worker.json` (64 bytes, SHA256 `6f6ac3...73a1ae1`).
- Add retired copy at unique path, e.g. `memory/archive/scheduler_safety/scheduler_worker_original_retired_<UTC>.json` with **identical bytes and SHA256** (same 64 bytes).
- No content transformation; existing archive file `scheduler_worker_legacy_20261225T135808Z.json` and manifest remain untouched; `memory/scheduler_worker.lock` unchanged; no DB write; `.env` unchanged.

**Proposed command (only after explicit approval; `<UTC>` chosen at execution and checked absent):**
```powershell
$retired = 'D:\qrconsult_backup\nautilus\memory\archive\scheduler_safety\scheduler_worker_original_retired_<UTC>.json'
if (Test-Path -LiteralPath $retired) { throw 'retired destination already exists' }
if (-not (Test-Path -LiteralPath 'D:\qrconsult_backup\nautilus\memory\scheduler_worker.json')) { throw 'origin missing' }
Move-Item -LiteralPath 'D:\qrconsult_backup\nautilus\memory\scheduler_worker.json' -Destination $retired -ErrorAction Stop
```
(Alternative deletion of original relying on verified archive copy is not recommended; rename preserves original inode/content and keeps rollback trivial.)

**Preconditions:** no `run_scheduler` processes; previous backup verified/fresh backup completed per Stage 4 if required; archive copy hash matches; no new managed worker launch metadata active; no writes to original by other actors.

**Verification after A:** original path absent; retired file exists, size 64, SHA256 equals `6f6ac3...73a1ae1`; archive copy/manifest unchanged; `memory/scheduler_worker.lock` hash/mtime unchanged; `scheduler_lease.lock` absent; DB/heartbeat unchanged; `load_launch_file_evidence` returns None for default path; guard no longer reports `launch_file_without_lease`.

**Risks:** any hidden/old process expecting launch file would lose it (process audit shows zero; guard still blocks Start via heartbeat until B); if a future guarded managed worker is started before A verified, its new launch metadata must not be overwritten (precondition check); accidental move of wrong path prevented by exact path/hash pre-check; rollback simple.
**Rollback A:** if `memory/scheduler_worker.json` is still absent and no new valid managed launch metadata exists, move retired file back to `memory/scheduler_worker.json`; verify SHA256 `6f6ac3...73a1ae1` and manifest; if a new guarded launch file exists, do NOT overwrite — stop and reconcile manually.

### Operation B — reconcile legacy heartbeat row `id=3`

**Target row:** table `core_systemheartbeat`, PK `id=3`, `name='market_data_scheduler'`, `last_seen='2026-12-25 13:41:42.793851'`, `details='{"state": "running", "mode": "AUTO", ... "pid": 24736, ...}'` (exact raw string archived in `legacy_heartbeat_20261225T135808Z.json`, SHA256 `e9f475...e01103`; canonical row hash `6fd7a899...af3b54`). Unrelated `id=1 name='price_stream:1'` must remain untouched.

**Exact proposed diff (recommended DELETE single active row; archive copy already exists):**
- Delete exactly 1 row: `core_systemheartbeat` where `id=3 AND name='market_data_scheduler'` (expected `changes()=1`).
- All other rows (including `id=1 price_stream:1`) unchanged; schema/table structure unchanged; no new table/column; schema_version remains `115`; legacy heartbeat archive file remains unchanged; backup unchanged.
- No heartbeat replacement/UPDATE is proposed because `state=stopped` or other update without lease identity still produces `heartbeat_without_lease` legacy evidence and would still block guarded Start.

**Proposed transaction (only after explicit approval, approved maintenance window, backup verified, no scheduler running):**
```sql
BEGIN IMMEDIATE;
-- pre-check must return exactly one expected row and match archived fields/hash
SELECT id, name, last_seen, details FROM core_systemheartbeat
 WHERE id = 3 AND name = 'market_data_scheduler';
DELETE FROM core_systemheartbeat
 WHERE id = 3 AND name = 'market_data_scheduler';
-- operator/script must assert changes() == 1 before COMMIT
COMMIT;
```
Recommended implementation via a reviewed script/Django shell with read-check → transaction → `changes()==1` assertion → commit; no DDL; SQLite timeout/WAL handled; do not run while scheduler/legacy process is active.

**Preconditions:** Operation A/B approvals; fresh backup verified (Stage 4); no scheduler processes; archived heartbeat JSON valid and matches live row before delete; `id=1` preserved; no concurrent scheduler heartbeat writer; no enrollment change.

**Verification after B:** query `core_systemheartbeat` read-only: matching `name='market_data_scheduler'` count `0`; `id=1` remains; `PRAGMA integrity_check=ok`, `foreign_key_check=0`, `schema_version=115`, `core_schedulerlease` absent, core migrations `['0001_initial']`; archive file unchanged; resolver inputs show no `heartbeat_without_lease`; `external_scheduler_active()` false (no row); `scheduler_activity` inactive; API no RUNNING; UI no stale active. Note: with current env (no lease mode) effective state stays `UNKNOWN/DEPLOYMENT_MISMATCH`; with staged lease mode + missing table stays `UNKNOWN/LEASE_PROBE_FAILED`; no false RUNNING. Both A and B are needed for legacy evidence to disappear.

**Risks:** legacy heartbeat diagnostics disappear from live DB (archive copy remains; `watchdog` will report missing heartbeat and exit 1); accidental deletion of `id=1` or multiple rows prevented by exact `id=3 AND name` predicate + pre-check/changes assertion; DB write in live web window requires approved window/timeout; rollback exact row possible from archive JSON; if a new scheduler starts later and creates a fresh heartbeat row before rollback, stop it first and do not overwrite new owner state.
**Rollback B:** insert exact original row from `legacy_heartbeat_20261225T135808Z.json` (`id=3`, `name='market_data_scheduler'`, exact `last_seen` text, exact raw `details` text) only after ensuring no row with `id=3`/`name` exists; verify canonical hash equals `6fd7a899...af3b54`; or restore verified backup with all DB writers stopped by separate approval.

### Execution order & gates for A/B
1. Operator approves Operation A and/or B separately (not covered by this read-only planning).
2. Fresh production backup completed/verified (Stage 4, separate approval).
3. Execute approved A → verify; execute approved B → verify; keep archives/lock files untouched.
4. No migration/enrollment/start in the same step; each stage separate approval.

---

## 4. Stage 4 — Fresh production backup (not executed; requires separate permission)

After cleanup approvals and before cleanup/migration:
1. Confirm `run_scheduler_count=0` and four legacy PIDs absent.
2. Run new unique Online Backup (previous backup untouched):
```powershell
.\.venv\Scripts\python.exe scripts\scheduler_safety_backup.py `
  --source D:\qrconsult_backup\nautilus\db.sqlite3 `
  --backup-root D:\qrconsult_backup\nautilus_scheduler_backups `
  --label s4_6_pre_cleanup_migration --execute
```
3. Verify new backup: `PRAGMA integrity_check=ok`, `PRAGMA foreign_key_check=0`, `schema_version=115` (before migration), `core_schedulerlease` absent, core migrations `['0001_initial']`, SHA256/manifest/size match; keep previous backup and all archives.
4. Do not use production DB as test DB; do not overwrite/delete old backup.

---

## 5. Stage 5–7 future execution plan (not executed now)

### Stage 5 — Legacy reconciliation
- Execute only approved A/B; verify archives still exist and match; verify resolver no longer receives `launch_file_without_lease`/`heartbeat_without_lease`; no guarded Start yet; enrollment remains false; locks untouched.
- Expected state before migration: current config (no lease mode) → `UNKNOWN/DEPLOYMENT_MISMATCH`; if later staged lease mode set while table absent → `UNKNOWN/LEASE_PROBE_FAILED`; never RUNNING.

### Stage 6 — Migration `0002` (requires separate approval)
- Pre-check: new backup verified; legacy cleanup verified; no scheduler processes; no active lease/lock; DB read-only integrity/fk/schema; migration file dependencies `core.0001_initial` only; operation only `CreateModel core_schedulerlease` (22 columns, PK `key`, 3 CHECK constraints; no existing table changes; reversible `DeleteModel`).
- Command: `.venv\Scripts\python.exe manage.py migrate core 0002_schedulerlease --verbosity 2`.
- Post-check: table exists with expected columns/indexes/constraints; `django_migrations` core includes `0002_schedulerlease` + `0001_initial`; `PRAGMA integrity_check=ok`, `foreign_key_check=0`; schema_version reflects post-DDL state (expected change from 115); `core_schedulerlease` empty (0 rows); no `memory/scheduler_lease.lock`; no legacy evidence; `makemigrations --check --dry-run core` clean.
- Rollback plan: before any scheduler use, if migration rollback needed and approved, reverse migration with `.venv\Scripts\python.exe manage.py migrate core 0001_initial` (drops only new table; verify) or restore verified backup with all DB writers stopped; never restore over running process; preserve diagnostics; do not delete ACTIVE lease/lock with owner.

### Stage 7 — Post-migration verification (read-only/isolated; no scheduler start, enrollment false)
- Resolver: table present; no legacy evidence; staged config lease mode + enrollment=false → `UNKNOWN/ENROLLMENT_INCOMPLETE`, `can_start=false`, `running=false`; current config absent lease mode → `UNKNOWN/DEPLOYMENT_MISMATCH`; no false RUNNING.
- API `/api/system/services/` and `/api/signals/live/`: consistent effective fields (`state/reason_code/running/active/owner/can_start/can_stop/heartbeat_state/process_state`); `running == (state == RUNNING)`; both endpoints agree; legacy fields do not claim active with no heartbeat/launch/lease.
- UI status: dashboard/signals render stopped/unknown/fail-closed; no stale active badge; buttons disabled per `can_start`/state; legacy diagnostics preserved.
- Fail-closed checks (isolated tests/temp DB; no production Start/Stop): dead PID, stale heartbeat, legacy launch/heartbeat evidence, missing lease table/probe failure, conflicting lease, PID alive without lease, UNKNOWN/CONFLICT/STALE; all reject Start and never report RUNNING.
- Guarded Start/Stop and DB contention: isolated temp SQLite/PG test checks (SQLite single-host; PG skipped without DSN); lease acquisition/release, busy/contention, repeated Start/Stop, managed reservation/redeem, stop ownership/TOCTOU; no production scheduler launch or enrollment.
- Keep enrollment false until separate S4.7 approval.

---

## 6. Current approvals / next action

**Allowed now (completed):** read-only preflight and planning; no production changes.  
**Required separate approvals before any next action:**
1. Operation A — retire original `memory/scheduler_worker.json` (rename/move).
2. Operation B — delete/reconcile production heartbeat row `core_systemheartbeat id=3` (with archive/rollback).
3. Stage 4 fresh production backup (`scripts/scheduler_safety_backup.py --execute`).
4. Stage 6 migration `core.0002_schedulerlease`.
5. Stage 5/6 windows ordering and any production data/maintenance operation.
6. Later: staged `.env` (`LEASE_MODE=sqlite_single_host`, `ENROLLMENT_COMPLETE=false`, `ALLOW_UNGUARDED=0`), enrollment=true, controlled `run_scheduler --once`, persistent scheduler; each separate.
7. Restore/cleanup/rollback actions only separate approval.

**No production action is taken. Stop and await approval.**
