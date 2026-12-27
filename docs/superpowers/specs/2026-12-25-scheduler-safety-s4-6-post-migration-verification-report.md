# S4.6 Post-Migration Verification Report

**Date:** 2026-12-25 (UTC)  
**Status:** **CONDITIONAL PASS — BACKEND/SCHEMA/FAIL-CLOSED VERIFIED; RESIDUAL UI LEGACY GAP RECORDED**  
**Scope:** read-only production verification + isolated scheduler-safety tests after migration `core.0002_schedulerlease`; no `.env` change, enrollment, guarded Start, scheduler launch, or production DB writes.

---

## 1. Production state (read-only)

**Verification UTC:** `2026-12-25T21:36:48Z` (pre-test) / `2026-12-25T21:39:24Z` (post-test)

| Check | Observed |
|---|---|
| Scheduler processes | `run_scheduler_count=0`; legacy/29704 PID rows `0` |
| `memory/scheduler_worker.json` | absent |
| `memory/scheduler_lease.lock` | absent |
| `memory/scheduler_worker.lock` | exists, size 1, SHA256 `5feceb66...7fb57e9`, unchanged |
| `.env` | size 829, SHA256 `0c8cd5a39b1626f875d563bbe6fdccfd04558009d7c990a9891d65e8a5630097`, unchanged; no scheduler keys |
| DB integrity / FK | `integrity_check=ok`, `foreign_key_check=0` |
| Schema | `schema_version=116`, table count 69, `core_schedulerlease` exists with 0 rows |
| Core migrations | `['0001_initial', '0002_schedulerlease']` |
| Heartbeats | only `id=1 name=price_stream:1 last_seen=2026-10-20 23:28:33.683066`; legacy `id=3` absent |
| Fresh backup | `...\scheduler_safety_backup_20261225T212656Z_595fe05e\db.sqlite3`, size `1,571,041,280`, size matches manifest, manifest `verified`, mtime unchanged `2026-12-26T00:27:04.926935+03:00` |
| WSL/Docker external channels | `Ubuntu-26.04` Stopped; `docker-desktop` Stopped; not started |

Post-test production state identical to pre-test state; isolated tests did not mutate production files or DB.

---

## 2. Effective scheduler state (production, read-only)

Called `scheduler_state_payload(legacy_activity=RuntimeServiceManager.scheduler_activity())` without writes/process launch:

```json
{
  "state": "UNKNOWN",
  "reason_code": "deployment_mismatch",
  "running": false,
  "active": false,
  "local": false,
  "external": false,
  "owner": "none",
  "process_state": null,
  "heartbeat_state": "MISSING",
  "heartbeat_age_seconds": null,
  "can_start": false,
  "can_stop_local": false,
  "can_stop_managed": false,
  "lease_domain_id": null,
  "deployment_allowed": false,
  "deployment_reason": "lease_mode_unknown",
  "enrollment_complete": false,
  "state_label": "Состояние неизвестно"
}
```

- `running == (state == RUNNING)` → **true**.
- `load_launch_file_evidence()` → `None`.
- `external_scheduler_active()` → `False`.
- Legacy activity: `active=false`, `heartbeat_fresh=false`, `in_app_running=false`, `process_alive=true`. Note: `process_alive=true` is a legacy default of `scheduler_activity()` when no heartbeat row exists; it is not authority and does not affect effective `running/active/state`.
- No false `RUNNING`; fail-closed as expected for current config without lease mode.

---

## 3. API consistency verification

- Production payload uses the shared `scheduler_state_payload()` → `serialize_scheduler_state()` path used by both `/api/system/services/` and `/api/signals/live/`.
- Isolated integration tests `SchedulerApiConsistencyIntegrationTests` passed:
  - `test_stopped_state_is_consistent_between_apis`
  - `test_running_and_stale_states_are_consistent_between_apis`
  - `test_unconfigured_apis_stay_observable_with_unknown_state`
- Both endpoints returned identical effective fields for STOPPED / RUNNING / STALE / unconfigured UNKNOWN (`state`, `reason_code`, `running`, `active`, `local`, `external`, `owner`, `process_state`, `heartbeat_state`, `can_start`, `can_stop_*`, `lease_domain_id`, `deployment_*`, `enrollment_complete`).
- Production API GET/POST not invoked directly to avoid any production side effects; production check used the same shared serializer function read-only.

---

## 4. Isolated fail-closed / guarded Start-Stop verification

Command:

```powershell
.\.venv\Scripts\python.exe -m pytest scheduler_safety/tests `
  apps/core/tests_scheduler_safety_integration.py `
  apps/core/tests_scheduler_safety_s4_4_2.py -q
```

Result: **191 passed, 18 skipped, 7 subtests passed in 23.80s**.

- All 18 skips are PostgreSQL tests in `scheduler_safety/tests/test_lease_postgres.py` with reason `SCHEDULER_SAFETY_TEST_POSTGRES_DSN is not set`; PostgreSQL paths were not executed.
- Verified in isolated temp SQLite/profile:
  - Resolver fail-closed: enrollment incomplete, deployment mismatch, probe unavailable/missing lease table, legacy heartbeat/launch without lease, fresh heartbeat + dead PID, stale/missing heartbeat + dead/alive/unknown process, conflict, orphaned active, reserved/expired reservation, future clock skew, legacy detector.
  - Start rejection: enrollment false rejects all channels; conflict/unknown/stale rejected; Docker source/container rejected; `ensure_scheduler_running` disabled; `lease_config_required()` fail-closed by default; checkpoint fail-closed after lease loss.
  - Guarded leased Start/Stop lifecycle: local loop acquires/releases lease; managed reservation → redeem → ownership stop; launch/PID/lease/heartbeat TOCTOU checks reject termination on mismatch; old fencing handles cannot write; lease loss drops lock; orphaned active reconciliation matches owner/token.
  - SQLite contention/timeouts: bounded client timeout, DB error → suspected/lost and lock drop, reservation expiry, singleton lease, simultaneous starts create only one lease, split-brain crash recovery increments fencing.
  - S4.4.2 hardening: onchain write-block after lease loss before/during tmp/before replace and no retry/cache update; verdict skip after lease loss; observer jobs fail closed; stop TOCTOU cases.

---

## 5. UI verification — residual gap (honest result)

Static inspection of templates (no production page GET/POST executed):

- `templates/dashboard.html` still derives active/disabled state from legacy `scheduler_external` (`external_scheduler_active()`), `hb.authoritative`, `hb.fresh`; it does not consume `can_start` or `state_label`.
- `templates/signals_desk.html` still derives `worker_active`, `worker_managed`, `scheduler_status.active`, and polling logic from legacy `scheduler_external` / heartbeat fields; it does not consume `can_start` or `state_label`.
- In current production state (`external_scheduler_active=False`, `scheduler_status.active=False`, no heartbeat/launch/lease), no stale active badge is shown: dashboard remains in non-active flow and signals shows `Авто-сканер на паузе`.
- However, the UI criterion **"buttons disabled per `can_start`/state"** is **not met**: buttons are visually enabled based on legacy fields rather than fail-closed `can_start` (clicking Start is still rejected by guarded backend with fail-closed response). Also legacy UI false-active risk remains if a fresh legacy `source=worker/docker` heartbeat appears.
- This is the known deferred remediation from S4.6 audit §7.B (`external_scheduler_active` / legacy UI fields not yet replaced by effective state). No code changes were made during verification.

**Consequence:** backend/schema/API/guard remain fail-closed; UI legacy wiring should be remediated (separate code-change approval) before or during S4.7 activation to avoid misleading operator display/button state. Current fail-closed `.env` staging with enrollment=false remains safe from backend side.

---

## 6. Rollback / next approvals

- No rollback needed/performed; DB/backup/cleanup state remains as after migration.
- Separate future approvals still required:
  1. `.env` staging: `NAUTILUS_SCHEDULER_LEASE_MODE=sqlite_single_host`, `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE=false`, `NAUTILUS_SCHEDULER_ALLOW_UNGUARDED=0` (and deployment identity values if required).
  2. Optional/separate UI legacy remediation (dashboard/signals consume effective `state/can_start/state_label`; legacy diagnostics display-only).
  3. Optional PostgreSQL lease test run with `SCHEDULER_SAFETY_TEST_POSTGRES_DSN`.
  4. Enrollment=true and controlled `run_scheduler --once` / persistent scheduler activation — each separate approval.

**No production mutation was performed in this verification stage.**
