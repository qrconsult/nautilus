# S4.6 — Read-Only Pre-Migration Consumer Audit

**Date:** 2026-12-25  
**Mode:** strictly read-only audit; report creation only.  
**Audit status:** **PASS — READY for migration preparation** (actual production migration still requires separate approvals and cleanup prerequisites; not executed).

---

## 1. Executive verdict

**READY for migration preparation.**

The codebase has a complete, traceable consumer inventory for legacy scheduler state. The new S4 effective-state resolver and guarded Start/Stop paths are fail-closed when lease state is missing, probing fails, launch metadata is legacy, or process/heartbeat evidence disagrees. However, legacy compatibility functions remain in several UI/Start-precheck paths, and `external_scheduler_active()` has a confirmed freshness-only false-positive window. These are understood and bounded below; no code or production changes were made in this audit.

**Not ready for unconditional production migration/activation yet** because the following require separate approvals: archive/rename/remove original `memory/scheduler_worker.json`, archive/clear legacy heartbeat row, apply `core.0002_schedulerlease`, stage `.env` with enrollment=false, and controlled activation. The pre-migration backup already exists and is verified (S4.5.1).

---

## 2. Complete legacy consumer inventory

Scope searched: `apps/`, `scheduler_safety/`, `templates/`, `static/`, `scripts/`, `docker-compose.yml`, tests. Docs/generated graph cache excluded from consumer inventory except references noted in tests.

### 2.1 Legacy launch metadata (`memory/scheduler_worker.json`)

| File::function (lines) | Caller / chain | Influence | Independently reports active? | PID liveness check | Lease ownership check |
|---|---|---|---|---|---|
| `apps/core/scheduler_worker.py::read_launch` (79-93) | `spawn_worker` (281), `register_worker_pid` (201), `_update_launch_file_pid` (259), `_reverify_before_terminate` (472), `stop_worker` (531), `apps/execution/views.py::_finalize_live_scan` (2686), tests | Start precheck / Stop metadata / UI display / writes | No — parses file only; stale age check in `spawn_worker` only blocks if `<60s` | No (unless caller probes PID) | No |
| `apps/core/scheduler_worker.py::spawn_worker` (274-350) | `apps/execution/mvp_views.py::api_system_services` POST `start_worker`, tests | Process management / Start eligibility / reservation | Indirect only: fresh launch age `<60s` → `already active`; does not prove scheduler active | Checks `external_scheduler_alive` (heartbeat PID) and `_heartbeat_pid`; launch PID not identity-probed | Guard via `_prepare_managed_spawn` → `prepare_managed_worker_spawn` (lease reservation) |
| `apps/core/scheduler_worker.py::stop_worker` (526-581) + `_reverify_before_terminate` (430-524) | `apps/execution/mvp_views.py::api_system_services` POST `stop_worker`, tests | Stop eligibility / process management | No; refuses without active lease/ownership | Yes via `_probe_stop_target` / `pid_alive` immediately before terminate | Yes via `_authorize_managed_stop` + `ManagedStopGuard` + fresh lease identity |
| `apps/execution/views.py::_finalize_live_scan` (2574-2700; called from `signals_desk_view` 2645) | `signals_desk_view` server context | UI status/controls (`worker_active`, `worker_managed`, `worker_pid`) | `worker_active` from `external_scheduler_active()` (heartbeat), not launch; `worker_managed` compares heartbeat PID to launch PID | `worker_active` no PID liveness; `worker_pid` from heartbeat details | No lease ownership check in UI |
| `scheduler_safety/integration/runtime.py::load_launch_file_evidence` (214-227) | `load_state_inputs` (244) → `build_channel_state_inputs` (channels 148-175) → `detect_legacy_evidence` (resolver 133-146), and via `open_channel_session` (314), `prepare_managed_worker_launch` (341), `effective_scheduler_state` (517), `evaluate_worker_stop_request` (589) | Effective status / Start eligibility / Stop authorization | No; contributes `launch_file_without_lease` legacy evidence | No (launch evidence has no process probe) | Yes — legacy evidence blocks guarded Start; matching active lease required to clear |
| `scheduler_safety/resolver.py::detect_legacy_evidence` (133-146) | `build_channel_state_inputs` (channels 160); direct tests | Effective status / Start eligibility | No; adds `launch_file_without_lease`; only non-legacy if matches active/released lease `instance_id` | No | Lease matching only (active owner or last lease), not PID ownership |
| `scheduler_safety/integration/channels.py::build_channel_state_inputs` (148-175) + `ChannelLeaseRuntime.acquire` (232-292) | All `open_channel_session`/entrypoints | Effective status / Start eligibility / fencing | No | Process probe supplied separately (`load_state_inputs`) | Yes; guard preflight + backend acquire |
| `scheduler_safety/guard.py::SchedulerGuard.preflight/acquire_start/reserve_start/redeem_start` | Channels, LabJob, managed worker, RuntimeManager, CLI | Start eligibility / process/lease ownership | No | via `EffectiveStateResolver` inputs | Yes |
| `scheduler_safety/integration/context.py::require_lease_checkpoint` (172-203) | Tasks, run_full_cycle, onchain, entrypoints | Fencing / Start/cycle execution | No | via active lease guard/handle | Yes (active lease required; `lease_config_required` fail-closed) |
| `apps/market_data/management/commands/run_scheduler.py::Command.handle` (256-310), `_open_guarded_session` (229-254), `register_worker_pid` writes | CLI/UI worker launch | Process management / Start | No | via `SchedulerGuard`/probe in state inputs | Yes (guarded channel) |
| `scheduler_safety/integration/runtime.py::get_launch_path` / `LAUNCH_FILE_RELATIVE` (62,111-114) | Safety runtime helpers | Path resolution / diagnostics | No | No | No |
| `apps/core/scheduler_worker.py::register_worker_pid` (185-232), `_update_launch_file_pid` (256-271) | Worker child / spawn | Writes launch metadata; not status authority | No | Writes actual process identity after redeem; no authority check | Indirect (via guarded worker session) |
| Tests | `tests_scheduler_worker.py`, `tests_scheduler_safety_integration.py`, `tests_scheduler_safety_s4_4_2.py`, `tests_mvp.py`, `tests_signals.py`, `tests_scheduler_isolation.py` | Test-only | — | — | — |

### 2.2 Legacy heartbeat (`core_systemheartbeat`, `name='market_data_scheduler'`)

| File::function (lines) | Caller / chain | Influence | Independently reports active? | PID liveness check | Lease ownership check |
|---|---|---|---|---|---|
| `apps/core/runtime_manager.py::external_scheduler_active` (180-190) | `start_loop` (281), `mvp_views.api_system_services` (1060,1152), `views.dashboard_view` (819), `views._finalize_live_scan` (2674), `strategies.lab_api` (64), `strategies.lab_jobs` (402), `scheduler_worker.spawn_worker` (284), tests | Displayed status, legacy authoritative flag, Start eligibility / false block | **Yes** — source `worker`/`docker` + age ≤ 15 min returns true without PID or lease | **No** | No |
| `apps/core/runtime_manager.py::scheduler_activity` (193-231) | `mvp_views.api_system_services` (1079), `views._finalize_live_scan` (2680), `views.api_signals_live_view` (3025), tests | Displayed status (`heartbeat_fresh`, `process_alive`, `active`, `in_app_running`) | It can set `heartbeat_fresh=true` from age; checks `pid_alive` only when `pid` is a positive int; if pid missing/non-int `process_alive` stays true → fresh heartbeat without PID can be active | Conditional (only valid positive `pid`; uses `tasklist`/`os.kill` liveness, not process identity) | No |
| `apps/core/runtime_manager.py::start_loop` (273-291) | `mvp_views.api_system_services` POST start; `ensure_scheduler_running` disabled | Start eligibility (returns blocked state silently if external active); otherwise guarded session | Via `external_scheduler_active` false positive; then `_open_runtime_lease_session` guard | Legacy precheck no PID; guard uses process probe | Yes via `ChannelLeaseRuntime(RUNTIME_MANAGER)` |
| `apps/core/runtime_manager.py::_open_runtime_lease_session` (19-30) | `start_loop` | Creates/acquires guarded lease | No | guard state inputs | Yes |
| `apps/core/scheduler_worker.py::_heartbeat_pid` (149-162) | `spawn_worker` (286) | Start precheck | Only returns PID if fresh worker/docker heartbeat; stale/non-worker returns None | `pid_alive` used by caller `spawn_worker` (287) | No |
| `apps/core/scheduler_worker.py::external_scheduler_alive` (165-182) | `spawn_worker` (284) | Start precheck combined with `external_scheduler_active` | Returns `pid_alive(pid)` if PID present; returns `True` if heartbeat missing or PID absent | Yes for numeric PID; no identity verification (reuse risk) | No |
| `apps/core/scheduler_worker.py::stop_worker` (526-581) | `api_system_services` POST stop | Stop eligibility / process management | No; refuses without lease/ownership; checks source/pid/age | Yes via `_probe_stop_target`/`_reverify_before_terminate` | Yes via guard/reverify |
| `apps/core/scheduler_worker.py::_mark_stopped` (388-396) | `stop_worker` | Writes heartbeat `source=stopped` after acknowledged stop | No | n/a | n/a |
| `apps/core/scheduler_worker.py::_heartbeat_age_minutes` (143-146) | heartbeat/spawn/stop helpers | Age display / stale checks | No | No | No |
| `apps/execution/mvp_views.py::api_system_services` (1033-1200) | URLs `/api/system/services/` | GET legacy `scheduler_heartbeat`/`authoritative`/`fresh`/`process_alive` + authoritative effective payload; POST start/start_worker/stop_worker/stop | Legacy `authoritative` can be true via `external_scheduler_active`; new `state/running` from resolver cannot be RUNNING unless lease ownership. POST start precheck uses `external_scheduler_active` (potential false block) before guarded start | Legacy heartbeat block uses `scheduler_activity` (pid check); effective resolver probes PID; POST start precheck no PID | Effective resolver + guarded start/stop; legacy fields no |
| `apps/execution/views.py::dashboard_view` (322-825) | `/overview/`/dashboard template | Displayed status/button disable: `heartbeat`, `scheduler_external`, `scheduler_heartbeat_age` | `scheduler_external` via `external_scheduler_active` (can independently show external active) | No | No |
| `apps/execution/views.py::_finalize_live_scan` (2574-2700) | `signals_desk_view` (1794) | Signals desk display (`worker_active`, `worker_managed`, `worker_pid`, `data_as_of_display`, scheduler status context) | `worker_active` from `external_scheduler_active`; `worker_managed` additionally requires launch pid == heartbeat pid; no lease | No PID liveness in `worker_active`; `worker_pid` taken from heartbeat details | No |
| `apps/execution/views.py::api_signals_live_view` (2926-3047) | `/api/signals/live/` | JSON scheduler block: effective payload + legacy `scheduler_activity` and `last_heartbeat_display` | New state no independent active; legacy `active` alias may reflect `legacy_activity` (see §3) | Effective resolver probes; legacy activity `pid_alive` | New state via resolver; legacy `active` no |
| `apps/core/management/commands/watchdog.py::Command.handle` (10-35) | CLI/cronwatchdog (if any external operator; no repo scheduler launch) | Operational diagnostic/alert: missing heartbeat exit 1; age > `--max-age-minutes` (default 15) exit 1 | Yes — age-only; does not check PID/lease; fresh heartbeat with dead PID exits OK | No | No |
| `apps/strategies/lab_api.py` scheduler_once precheck (59-67) | `/api/lab/jobs/` enqueue | Start eligibility (409) | Via `external_scheduler_active` (freshness-only) | No | No |
| `apps/strategies/lab_jobs.py::_execute_scheduler_once` (382-450) | LabJob execution / run_sync | Start precheck (402), guarded one-shot lease, reads heartbeat counters after cycle (433-434) | Precheck via `external_scheduler_active`; lease guard authoritative; counters display only | `external_scheduler_active` no; guard state inputs yes | Yes via `ChannelLeaseRuntime(LABJOB_SCHEDULER_ONCE)` |
| `apps/market_data/tasks.py::run_market_data_scheduler` (370-1071) | Guarded cycle / direct test calls | Writes heartbeat; reads previous details flags (`previous_hb` 411); lease fields from active context | No; writes only (and reads previous `snapshot_*`) | Checkpoints via `require_lease_checkpoint`; process/heartbeat not authority | Yes in configured/active lease; direct unconfigured path gated by `lease_config_required` |
| `apps/execution/streaming.py::_touch_heartbeat` (404-411) | Streaming service | Generic heartbeat writer (for streaming/other heartbeat names; `price_stream:*` row observed in DB) | No | No | No |
| `scheduler_safety/integration/runtime.py::_load_heartbeat_detailed` (186-206) | `load_state_inputs` (240-244), `effective_scheduler_state` (497-525), `evaluate_worker_stop_request` (589) | Effective status / Start / Stop authorization inputs | No; builds `HeartbeatSnapshot` (source/instance/fencing/etc.) | `load_state_inputs` probes PID/identity from heartbeat details; `effective_scheduler_state` deployment-mismatch path probes PID | Lease ownership via resolver/probe; no legacy ownership claim |
| `scheduler_safety/resolver.py::EffectiveStateResolver` / `detect_legacy_evidence` (92-156,188-348) | `load_state_inputs`/guard/API | Authoritative effective state, Start eligibility, Stop capabilities | No; requires active lease + lock for RUNNING; legacy evidence → UNKNOWN/STALE/CONFLICT | Process probe passed by caller (`ALIVE/DEAD/UNKNOWN`) | Yes — active lock+row+identity match required for RUNNING |
| `scheduler_safety/integration/api.py::serialize_scheduler_state` (23-91) | `apps/core/scheduler_observability.scheduler_state_payload` | Effective API payload; `running = state == RUNNING`; legacy aliases `active`, `heartbeat_fresh`, `process_alive` from `legacy_activity` | No independent active; `running` strict; legacy `active` can inherit `legacy_activity['active']` | Uses provided resolver process state | `can_start` requires effective can_start + enrollment + deployment allowed; `can_stop_*` from resolver |
| `apps/core/scheduler_observability.py::scheduler_state_payload` (39-51) | Both API views | Single serialized effective payload; fallback UNKNOWN on exception | No | via resolver | via resolver |
| `apps/core/models.py::SystemHeartbeat`/`SchedulerLease` + migrations | ORM/schema | Storage model; `SystemHeartbeat` schema has unique `name` | No | No | `SchedulerLease` schema, key singleton |
| `apps/execution/mvp_views.py` / `views.py` templates: `templates/dashboard.html` (249-253,346-397,414-443), `templates/signals_desk.html` (262-279,2095-2124) | Browser UI | Display/disable buttons, polling baseline | Dashboard `isExt` from `scheduler_external`/`heartbeat.authoritative`/`heartbeat.fresh`; signals buttons from `worker_active`; can independently show stale active | No | No |

### 2.3 Legacy helper function callers summary

- `external_scheduler_active()`: `apps/core/runtime_manager.py:281`; `apps/execution/mvp_views.py:1060,1152`; `apps/execution/views.py:819,2674`; `apps/strategies/lab_api.py:64`; `apps/strategies/lab_jobs.py:402`; `apps/core/scheduler_worker.py:284`; tests.
- `read_launch()`: `apps/core/scheduler_worker.py:201,281,472,531`; `apps/execution/views.py:2686`; tests.
- `load_launch_file_evidence()`: `scheduler_safety/integration/runtime.py:244` via `load_state_inputs`; indirect entrypoints/API/guard.
- `detect_legacy_evidence()`: `scheduler_safety/integration/channels.py:160` via `build_channel_state_inputs`; direct tests in `scheduler_safety/tests/test_resolver.py`, `test_guard_keeper.py`, `test_concurrency.py`, `test_lease_postgres.py`.
- Effective resolver: `scheduler_safety/resolver.py::EffectiveStateResolver.resolve` called by `SchedulerGuard.preflight`, `SchedulerGuard` callers, `runtime.effective_scheduler_state`, and `runtime.evaluate_worker_stop_request`.
- Guarded Start/Stop paths:
  - CLI `run_scheduler` / `--once` / `start_dev.ps1` → `ChannelLeaseRuntime(CLI_RUN_SCHEDULER|CLI_ONCE|START_DEV)` → `SchedulerGuard.acquire_start`;
  - UI `spawn_worker` → `prepare_managed_worker_launch` → `prepare_managed_worker_spawn` (reservation) → child `redeem_managed_worker_session`/`redeem_managed_worker` → `SchedulerGuard.redeem_start`;
  - `RuntimeServiceManager.start_loop` → `_open_runtime_lease_session` → `ChannelLeaseRuntime(RUNTIME_MANAGER)` → `SchedulerGuard.acquire_start`;
  - LabJob `_execute_scheduler_once` → `open_channel_session(LABJOB_SCHEDULER_ONCE)` → `SchedulerGuard.acquire_start`;
  - `ensure_scheduler_running` disabled (`False`, `CHANNEL_DISABLED` event, no lease/thread);
  - Docker source/container rejected by `SQLiteDeploymentGuard`;
  - Stop: `stop_worker` → `evaluate_worker_stop_request` → backend probe + active lock/row + launch/lease identity + process probe + `ManagedStopGuard`; then `_reverify_before_terminate` repeats guard/identity/launch/heartbeat/process probe immediately before targeted terminate.

---

## 3. Call graph and status-source matrix

### 3.1 Primary call chains

```
Guarded Start (all channels)
  CLI/run_scheduler | RuntimeManager | LabJob | managed spawn/redeem
    -> open_channel_session / redeem_managed_worker_session
       -> build_deployment (SQLiteDeploymentGuard)
       -> build_backend (SQLiteLeaseBackend)
       -> load_state_inputs
          -> _load_heartbeat_detailed (SystemHeartbeat → HeartbeatSnapshot)
          -> probe_process (PID/identity/host)
          -> load_launch_file_evidence (memory/scheduler_worker.json)
          -> build_channel_state_inputs
             -> backend.probe (OS lock + lease row)
             -> detect_legacy_evidence (heartbeat/launch/reservation)
       -> ChannelLeaseRuntime.acquire
          -> SchedulerGuard.preflight -> EffectiveStateResolver.resolve
          -> backend.acquire/reserve/redeem (SchedulerLease + OS lock)
          -> keeper/verify_cycle

API effective status
  /api/system/services/ + /api/signals/live/
    -> scheduler_state_payload
       -> effective_scheduler_state
          -> build_deployment -> load_state_inputs -> resolver
       -> serialize_scheduler_state (running = state == RUNNING)
  legacy fields additionally:
    -> RuntimeServiceManager.scheduler_activity (heartbeat + pid_alive)
    -> RuntimeServiceManager.external_scheduler_active (source + age ONLY)
    -> read_launch / heartbeat details for UI display

Stop
  api_system_services -> stop_worker
    -> _authorize_managed_stop -> evaluate_worker_stop_request
       -> deployment/backend/effective_scheduler_state/probe/lease_handle_from_row
       -> ManagedStopGuard (ownership/identity/process)
    -> heartbeat source/pid/age checks
    -> _reverify_before_terminate (repeat authorization, lease identity, launch equality, heartbeat, process identity)
    -> targeted terminate only after ALIVE+verified identity
```

### 3.2 Status-source matrix

| Source | Direct authority | PID liveness | Lease ownership | UI display | Start eligibility | Stop eligibility | False-active risk |
|---|---|---|---|---|---|---|---|
| Effective resolver (`EffectiveStateResolver` via `effective_scheduler_state`) | **Yes** — authoritative `state`/`reason_code`/capabilities | Yes (caller `probe_process`) | Yes (lock+row+fencing+identity) | New `state` fields | Yes (guard preflight) | Yes (`ManagedStopGuard`/reverify) | No RUNNING without active lease+ALIVE+fresh; legacy evidence → UNKNOWN/STALE/CONFLICT |
| `external_scheduler_active()` (legacy) | No (compatibility helper) | **No** | **No** | Yes (legacy `authoritative`, dashboard, signals `worker_active`) | Yes as precheck in local start/API/LabJob/spawn | No | **Yes** — fresh source worker/docker + dead PID can be true for 15m |
| `scheduler_activity()` (legacy) | No | Conditional (`pid_alive` only valid positive pid; missing pid → `process_alive=True`) | No | Yes (legacy active/fresh/process_alive) | No (display only) | No | Moderate — fresh heartbeat without pid can be active; dead numeric pid → false |
| `read_launch()` (legacy file) | No | No | No | `worker_managed` compare with heartbeat pid | `spawn_worker` fresh-age `<60s` `already active` check | Stop metadata/identity input | Low directly; stale file is legacy evidence in guard; can confuse UI metadata |
| `watchdog` CLI | No (diagnostic) | No | No | CLI output | No | No | Yes diagnostic false OK for fresh dead heartbeat |
| UI templates (`dashboard`, `signals_desk`) | Display only | No | No | Yes (buttons/badges) | No backend authority (POST guarded) | No | Yes while `scheduler_external`/`worker_active` legacy fields true |
| `SchedulerGuard`/`ChannelLeaseRuntime` | **Yes for Start/Stop/fencing** | Via resolver/probe | Yes | Effective payload only | Yes | Yes | No bypass without valid lease + enrollment + deployment |

---

## 4. `external_scheduler_active()` false-positive analysis

Exact implementation (`apps/core/runtime_manager.py:178-190`):

- Freshness threshold: `RuntimeServiceManager.HEARTBEAT_FRESH_MINUTES = 15` (`runtime_manager.py:38`).
- Reads `SystemHeartbeat.objects.filter(name='market_data_scheduler').first()`.
- Returns `False` if no row.
- Computes `age_minutes = (timezone.now() - hb.last_seen).total_seconds() / 60.0`.
- Returns `source in ('docker', 'worker') and age_minutes <= 15`.
- **Does not check PID liveness, process identity, `state` field, or SchedulerLease ownership.** `state=running/stopped` is irrelevant; a missing/null PID still returns `True` while source is worker/docker and age ≤15; a future timestamp also yields negative age ≤15 (true). Only source `in_app`/`stopped`/other returns `False`.

Every caller and effect:

| Caller | Effect of false positive (fresh legacy heartbeat, dead PID) |
|---|---|
| `RuntimeServiceManager.start_loop('scheduler')` (`runtime_manager.py:281-284`) | Silently returns state with `last_status='Заблокирован внешним планировщиком'`; local guarded start is blocked for up to 15 minutes though no scheduler runs. |
| `api_system_services` GET (`mvp_views.py:1060`) | Legacy `scheduler_heartbeat.authoritative=true`; UI may show external scheduler active while new `state` is `UNKNOWN/LEGACY_NO_LEASE` and `running=false` (status-source disagreement). |
| `api_system_services` POST `start` (`mvp_views.py:1152-1156`) | Returns HTTP 409 "внешний процесс" although no process/lease exists; Start blocked. |
| `views.dashboard_view` (`views.py:819`, template `dashboard.html:249-253,346`) | Dashboard `scheduler_external=true`, disables scheduler button, shows "Управляется внешним процессом" and hides worker hint. |
| `views._finalize_live_scan` / signals desk (`views.py:2674,2690`) | `worker_active=true`, signals UI badge/disabled refresh button; `worker_managed` requires launch pid equal heartbeat pid, so stale launch pid `29704` vs heartbeat pid `24736` yields `worker_managed=false` but `worker_active=true`. |
| `strategies.lab_api` scheduler_once enqueue (`lab_api.py:64-67`) | Returns HTTP 409 "Внешний планировщик активен" and blocks one-shot job. |
| `strategies.lab_jobs._execute_scheduler_once` (`lab_jobs.py:402-405`) | Raises RuntimeError before guarded lease start. |
| `scheduler_worker.spawn_worker` (`scheduler_worker.py:284-285`) | Combined with `external_scheduler_alive()`: if heartbeat PID is dead, `external_scheduler_alive` returns false, so this pair does not block; if heartbeat has no numeric PID, `external_scheduler_alive` returns true → spawn rejected 409. Guard reservation also independently rejects legacy evidence/active state. |
| Tests | `tests_heartbeat.py` asserts fresh `source=worker`/`docker` is authoritative; no test asserts false for dead PID in `external_scheduler_active`. |

Related legacy discrepancy:
- `scheduler_activity()` (`runtime_manager.py:193-231`) does call `pid_alive(pid)` when a positive integer PID exists, so for fresh heartbeat + dead PID it reports `heartbeat_fresh=false`, `process_alive=false`, `active=false` — opposite of `external_scheduler_active()`.
- `watchdog` (`apps/core/management/commands/watchdog.py:18-35`) checks age only, so fresh heartbeat + dead PID exits 0 ("OK"); stale/missing exits 1.
- `scheduler_worker.external_scheduler_alive()` (`scheduler_worker.py:165-182`) does check `pid_alive` for numeric PID, but has no identity/lease check and treats missing heartbeat/PID as alive.
- Current production state: legacy heartbeat `last_seen=2026-12-25 13:41:42.793851 UTC`; at/after S4.6 audit it is older than 15 minutes, so `external_scheduler_active()` currently returns `False`. The false-positive window existed during the first 15 minutes after shutdown; it would recur with any fresh stale legacy heartbeat (e.g. failed/aborted stop or old code) until cleared or aged out.

---

## 5. Fail-closed behavior matrix (code inspection + existing tests)

No production Start/Stop was executed.

| Condition | Probe / resolver behavior | Start eligibility | API effective state | Stop behavior | Existing test coverage |
|---|---|---|---|---|---|
| `core_schedulerlease` absent | `SQLiteLeaseBackend.probe()` catches missing table → `authority_available=False`, `LEASE_PROBE_FAILED` (`lease.py:715-753`); resolver `UNKNOWN/LEASE_PROBE_FAILED` (`resolver.py:234-235`); with config absent deployment mismatch takes precedence → `UNKNOWN/DEPLOYMENT_MISMATCH`; API fallback on exception `UNKNOWN/LEASE_PROBE_FAILED` | Guard preflight rejects (`StartRejected`); deployment guard may reject earlier if config invalid | `UNKNOWN`, `running=false`, `can_start=false`; not RUNNING | `evaluate_worker_stop_request` probe/no active owner → ownership mismatch / denied | `test_lease_sqlite.py::test_probe_missing_table_is_not_authoritative`, `test_resolver.py::test_probe_unavailable_is_unknown`, `test_s4_1_config_deployment.py`, `test_s4_5_enrollment_prep.py` (partial); **gap:** API staged-config + missing table integration |
| Lease probing fails / DB error / lock probe error | `probe()` catches lock/DB exceptions → `authority_available=False, LEASE_PROBE_FAILED`; `confirm/touch` DB errors mark handle `suspected` and drop native lock (fail-closed); watchdog capacity raises bounded error | Guard preflight rejects; active cycle checkpoints fail closed | `UNKNOWN/LEASE_PROBE_FAILED` (or fallback UNKNOWN on exception); no RUNNING | Stop authorization denied / lease lost/suspected denies | `test_lease_sqlite.py::test_confirm_db_error_marks_suspected_and_drops_lock`, `test_touch_db_error...`, `test_confirm_client_timeout...`, `test_lease_watchdog.py`, `test_resolver.py::test_probe_unavailable_is_unknown`; **gap:** API/UI failure-path integration |
| Launch metadata exists without lease | `load_launch_file_evidence` → `detect_legacy_evidence` adds `launch_file_without_lease` (`resolver.py:133-146`); if lock held → `CONFLICT/CONFLICT_LEGACY` (`241-242`); otherwise legacy evidence → `UNKNOWN/LEGACY_NO_LEASE` (or `STALE/LEGACY_NO_LEASE` if heartbeat stale + process alive) | Guard preflight rejects (`LEGACY_NO_LEASE`/`CONFLICT`); all channels blocked | `UNKNOWN` (or `STALE`), running=false, can_start=false; no RUNNING | Stop requires active lease identity; stale launch rejected without lease | `test_resolver.py::test_launch_file_without_matching_lease_is_legacy`, `test_launch_file_matching_active_lease_is_not_legacy`, `test_guard_keeper.py::test_legacy_evidence_blocks_start`, `test_s4_2_integration.py`; **gap:** full guarded Start channel matrix with legacy launch file |
| Fresh heartbeat + dead PID | Resolver gets process probe `DEAD`; if no lease identity → `legacy_evidence` → `UNKNOWN/LEGACY_NO_LEASE`; if active lease lock+row+FRESH+DEAD → `UNKNOWN/HEARTBEAT_PROCESS_MISMATCH` (`resolver.py:278-281`); never RUNNING | Guard rejects UNKNOWN; launch/heartbeat legacy also blocks; `external_scheduler_active` legacy precheck can falsely block (see §4) | Effective `UNKNOWN`, running=false, heartbeat_state=FRESH, process_state=DEAD; legacy `authoritative`/`active` may disagree | `ManagedStopGuard` requires ALIVE; dead process denies stop | `test_resolver.py::test_fresh_with_dead_process_is_unknown_not_running`, `test_heartbeat_without_lease_identity_is_legacy`, `tests_heartbeat.py::test_scheduler_with_dead_process_pid_is_not_active` (legacy API fields); **gap:** explicit `external_scheduler_active` fresh dead PID policy test and disagreement assertion |
| PID exists but lease absent | `lease_probe` lock_held=false/row none; if heartbeat has no lease identity → `heartbeat_without_lease` legacy; if heartbeat has lease identity but no lock → legacy (`resolver.py:114-131`); resolver legacy branch → `UNKNOWN` (or `STALE` if heartbeat stale+process alive), `can_start=false`; process ALIVE alone does not grant RUNNING | Guard rejects legacy evidence / UNKNOWN; `spawn_worker`/LabJob legacy prechecks may block | Effective `UNKNOWN` (or `STALE`), running=false; legacy `external_scheduler_active` may true if fresh; `scheduler_activity` may active if fresh/PID alive | Stop requires active lease identity; denied | `test_resolver.py::test_missing_with_alive_process_is_unknown`, `test_stale_heartbeat_with_identity_but_no_lock_is_legacy`, `test_heartbeat_without_lease_identity_is_legacy`, `test_guard_keeper.py::test_legacy_evidence_blocks_start`; **gap:** API/UI disagreement test |
| State sources disagree | Resolver priority: deployment mismatch → probe unavailable → conflict → legacy evidence + lock held (`CONFLICT_LEGACY`) → clock skew → legacy evidence (UNKNOWN/STALE) → enrollment incomplete → lock/row/process/heartbeat checks (`resolver.py:232-348`). API serializer preserves legacy `active` from `legacy_activity` even when effective state UNKNOWN/running=false (`api.py:59-67`); `external_scheduler_active` can be true while resolver/effective says UNKNOWN; `scheduler_activity` can disagree with external; `watchdog` can disagree | Guard uses resolver only; legacy prechecks in `start_loop`/API/LabJob/spawn may separately block | New fields consistent across both APIs (`SchedulerApiConsistencyIntegrationTests`); legacy fields can disagree | Stop uses resolver state + guard/identity; legacy heartbeat checks can independently deny | `test_resolver.py` conflict/legacy/deployment tests; `test_s4_2_integration.py` conflict/unknown/stale; `test_scheduler_safety_integration.py::SchedulerApiConsistencyIntegrationTests`; **gap:** explicit source-disagreement/legacy-fresh-dead matrix incl. UI |

Other fail-closed observations:
- `lease_config_required()` in `scheduler_safety/integration/context.py:113-136` is fail-closed by default; only explicit dev/test opt-out `NAUTILUS_SCHEDULER_ALLOW_UNGUARDED=1` when no lease mode/enrollment allows unguarded direct calls; launch channels still require explicit sqlite mode + enrollment. Env currently has no such variables.
- `ensure_scheduler_running` (`runtime_manager.py:232-253`) is disabled, no lease/thread; `Docker` source rejected by deployment guard; `start_dev.ps1` delegates to guarded `run_scheduler`.
- `external_scheduler_active` is the one confirmed legacy false-positive function; it must not be treated as authoritative.

---

## 6. Migration dependency sequence

### 6.1 Explicit separation of change types

| Step | Type | Dependency / prerequisite | Action / verification | Rollback |
|---|---|---|---|---|
| 0 | Verification | Backup `D:\qrconsult_backup\nautilus_scheduler_backups\scheduler_safety_backup_20261225T125648Z_eea56cd8\db.sqlite3` verified; SHA256 `2aef36...db949`; `integrity_check=ok`, `foreign_key_check=0`; no scheduler processes (`remaining_run_scheduler_count=0`); archive copies exist in `memory/archive/scheduler_safety/` | Read-only re-check backup manifest and no legacy processes | n/a |
| 1 | Production data change (requires separate approval) | Verified backup; no scheduler processes; stale launch archive already created; heartbeat archive already created | Archive/rename/remove **original** `memory/scheduler_worker.json` after approval (original currently still present and is legacy evidence). Archive/clear legacy heartbeat row `core_systemheartbeat` `id=3` (`market_data_scheduler`) after approval. Verify no launch file / no legacy heartbeat row; no DB writers; preserve archives/diagnostics. Do not touch `scheduler_lease.lock` (absent) or manually delete lock files. | Restore original files/row only from verified backup/archive by separate approval, with all writers stopped |
| 2 | Code changes | None required for migration schema itself; guarded S4 code and migration already present | No code changes in this step. Optional remediation (see §7) is separate and not implemented. Ensure `core.0002_schedulerlease` migration dependency is `core.0001_initial` (currently applied); only `CreateModel` + 3 CHECK constraints; no existing table change; SQL reviewed; reversible `DeleteModel`; no other app migration dependency. `makemigrations --check --dry-run core` clean. | No code rollback needed for schema step; code remediation would require separate rollback |
| 3 | Schema migration (requires separate approval) | Backup verified; legacy workers stopped; external channels checked (Windows/WSL/Docker audit PASS; WSL `Ubuntu-26.04` audited; no production scheduler); original legacy state cleanup approved/completed as chosen; no active lease/lock | Exact command after approval: `.venv\Scripts\python.exe manage.py migrate core 0002_schedulerlease --verbosity 2`. Only core migration target, dependency `0001_initial`. Do not auto-enable enrollment. | If needed, explicit approved `migrate core 0001_initial` (reversible `DeleteModel`) while no scheduler uses lease; or restore verified backup with all DB writers stopped; never restore over running process. |
| 4 | Environment change (requires separate approval) | Migration applied and verified; backup verified; cleanup decisions approved | Stage `.env`: `NAUTILUS_SCHEDULER_LEASE_MODE=sqlite_single_host`, `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE=false`, `NAUTILUS_SCHEDULER_ALLOW_UNGUARDED=0`; apply to new processes; do not set enrollment true automatically. Verify deployment guard `allowed=True`, `start_allowed=False`; all launch channels reject `ENROLLMENT_INCOMPLETE`; API never reports RUNNING from legacy heartbeat; missing lease → STOPPED/CLEAN only when enrollment true, currently UNKNOWN/ENROLLMENT_INCOMPLETE; legacy evidence absent/recognized. | Revert `.env` to prior contents (SHA256 `0c8cd5a39b1626f875d563bbe6fdccfd04558009d7c990a9891d65e8a5630097`) by separate approval; restart handled processes only by approval. |
| 5 | Post-migration verification (read-only) | After step 3/4 | `PRAGMA integrity_check=ok`, `PRAGMA foreign_key_check=0`, `schema_version` reflects expected post-DDL value (not fixed 115), `core_schedulerlease` exists with 22 columns + 3 CHECK constraints, `django_migrations` core has `0002_schedulerlease` + `0001_initial`, lease table empty (0 rows), no ACTIVE lease / no `memory/scheduler_lease.lock`, no legacy launch/heartbeat evidence, staged channels fail closed, API effective state consistent across both endpoints and not RUNNING without lease, `makemigrations --check --dry-run core`. | Diagnose read-only; no ad-hoc DB repair |
| 6 | Enrollment/process activation (each requires separate approval) | Steps 1-5 verified; staged fail-closed checks green; backup manifest; no conflicts; single controlled launch plan | Only after separate approval: enrollment=true; controlled single `run_scheduler --once` smoke, verify lease acquisition/ownership/heartbeat lease metadata/checkpoints/release/no duplicates; persistent single owner only after separate approval. Never launch second scheduler for testing. | Stop new scheduler per ownership-safe channel; enrollment=false; config revert; lease/row/lock reconciliation only after proof no owner; backup restore only separate approval |

### 6.2 Exact schema dependency facts
- `core.0002_schedulerlease` dependencies: `[('core', '0001_initial')]`; `0001_initial` is applied in production.
- Operation: only `CreateModel(SchedulerLease)` → `CREATE TABLE core_schedulerlease` (22 columns, PK `key`, 3 check constraints: singleton key, nonnegative fencing_token, status in RESERVED/ACTIVE/RELEASED); no alteration of `core_systemheartbeat` or existing tables.
- Reverse: `DeleteModel` (verified on disposable SQLite in S4.5); prevents retention of lease data on reverse; requires separate approval.
- Production DB currently has no pending unexpected schema changes in `core` (`makemigrations --check --dry-run core` clean, only `0001_initial` applied); `schema_version=115` before DDL; after 0002 schema_version will change and should be verified against expected migration, not old 115.
- `.env` enrollment requirements: lease mode `sqlite_single_host` required; enrollment initially `false`; `ALLOW_UNGUARDED=0`; no domain/DB/lock mismatch; host_id/domain from deployment guard must match; no Docker source/container.
- Rollback requirements: before migration backup verified; stop/disable scheduler before rollback; reverse migration/restore only with explicit approval; preserve diagnostics; never delete ACTIVE lease/lock without proving no owner; don't restore over running process; no automatic retry/launch.

---

## 7. Minimal remediation proposal (not implemented)

### A. Operational minimal remediation (no code change; recommended with next approval)
1. After separate approval and verified archive copies, remove/rename original `memory/scheduler_worker.json` (archive already at `memory/archive/scheduler_safety/scheduler_worker_legacy_20261225T135808Z.json`) and clear/archive legacy heartbeat row `core_systemheartbeat id=3` (archive already at `memory/archive/scheduler_safety/legacy_heartbeat_20261225T135808Z.json`). This eliminates all current legacy evidence (`launch_file_without_lease`, `heartbeat_without_lease`) and removes the legacy false-active window without code changes. Keep archived copies, manifests, logs; never delete `memory/scheduler_lease.lock` manually (authority path).
2. Proceed with `0002` migration and staged `.env` (`enrollment=false`) under separate approvals; verify all fail-closed checks before any enrollment. No changes to trading/business logic.

### B. Minimal code hardening recommendation (separate task/approval; do not implement in S4.6)
1. **Remove legacy `external_scheduler_active()` from authority/decision paths**: make Start eligibility in `RuntimeServiceManager.start_loop`, `api_system_services` POST start, `lab_api.lab_api`/`lab_jobs` prechecks, and `spawn_worker` rely on effective resolver/`SchedulerGuard` (or at minimum make `external_scheduler_active()` require fresh heartbeat + live PID via `probe_process`/`pid_alive` and never allow it to override a valid lease state). Keep it named/clearly marked legacy display-only if retained.
2. **Avoid conflicting status sources**: API/UI should read `state/running/owner/can_start/can_stop_*` from `scheduler_state_payload` for decisions; mark legacy `scheduler_heartbeat`/`authoritative`/`heartbeat_fresh`/`worker_active` as diagnostic-only or derive `active` strictly from effective state (`active = state in RUNNING/...`), not from `legacy_activity` (currently `api.py:59-67` lets legacy `active=true` alongside `state=UNKNOWN/running=false`). Dashboard/signals templates should decide button enablement from `state/owner/can_*` rather than `scheduler_external`/`worker_active`.
3. **`watchdog`**: either check effective state/lease authority or label age-only heartbeat as legacy diagnostic; keep read-only command available for diagnostics.
4. **Guarded Start enforcement**: keep `SchedulerGuard` as the single authority for every launch channel; keep `ensure_scheduler_running` disabled, Docker forbidden, `lease_config_required()` fail-closed; do not add new legacy shortcuts. Preserve read-only diagnostics (`reason_code`, `heartbeat_state`, `process_state`, archived artifacts, logs) without adding new writes to legacy state.
5. **No expansion of scope**: no changes to trading/strategies/Advisor/LIVE/execution; no production data mutation from code changes.

---

## 8. Test coverage gaps (existing vs proposed)

Existing relevant coverage inspected:
- `scheduler_safety/tests/test_resolver.py`: fresh heartbeat + dead process → UNKNOWN/HEARTBEAT_PROCESS_MISMATCH; missing heartbeat + alive process; stale dead with lock; legacy heartbeat/launch evidence; probe unavailable; conflict/deployment.
- `scheduler_safety/tests/test_lease_sqlite.py`: missing table probe not authoritative; confirm/touch DB errors → suspected/drop lock; fencing/lost; reservation/reclaim; singleton.
- `scheduler_safety/tests/test_guard_keeper.py`: enrollment false, legacy evidence blocks start, lease fencing/keeper/stop rules, stale manual confirmation, PID reuse/dead/unknown stop rejection.
- `scheduler_safety/tests/test_s4_2_integration.py`: channel policies, enrollment false, disabled channels, conflict/unknown/stale, managed worker reservation/redeem/stop, onchain fencing, safety snapshot.
- `apps/core/tests_scheduler_safety_integration.py`: CLI/LabJob guard, managed worker lifecycle/stop ownership, RuntimeManager/observer/onchain, API consistency `SchedulerApiConsistencyIntegrationTests` (STOPPED/RUNNING/STALE/unconfigured).
- `apps/core/tests_heartbeat.py`: legacy external heartbeat overrides/block start, in_app not external, dead PID legacy API fields, stale/no heartbeat legacy fields, worker heartbeat authoritative, snapshot staleness.
- `apps/core/tests_scheduler_worker.py`: PID registration, external liveness, spawn allowed/blocked.
- `apps/core/tests_scheduler_safety_s4_4_2.py`: onchain fencing, verdict checkpoints, observer lifecycle, stop TOCTOU, lease config fail-closed policy, path isolation.
- `scheduler_safety/tests/test_s4_5_backup.py`, `test_s4_5_enrollment_prep.py`: backup procedure and staged enrollment fail-closed.

Proposed focused tests (not implemented/run in this read-only audit):

1. **Fresh heartbeat + dead PID (legacy false-positive)**: create fresh `source=worker`/`docker` heartbeat with numeric dead PID; assert current desired policy for `external_scheduler_active` (should be false/legacy-only) and assert explicit disagreement with `scheduler_activity`/`effective_scheduler_state` is not treated as active; API `authoritative` must not be true solely from dead PID. Existing tests cover `scheduler_activity`/legacy API fields but not `external_scheduler_active` dead-PID behavior.
2. **Stale heartbeat + dead PID**: stale worker/docker heartbeat + dead PID → `external_scheduler_active` false, `scheduler_activity` false, effective resolver UNKNOWN/not RUNNING, API no RUNNING; also test future clock skew.
3. **Legacy launch file without lease through all guarded Start paths**: with isolated temp DB/config and temp launch file (never production `memory/`), exercise CLI `--once`, long-running `run_scheduler` handle, `RuntimeServiceManager.start_loop`, `LabJob._execute_scheduler_once`, `spawn_worker`, API POST start; all must reject `LEGACY_NO_LEASE`/`LAUNCH_FILE_WITHOUT_LEASE`/`CONFLICT_LEGACY` and leave no lease/process.
4. **Missing lease table through API/effective state**: configured staged `lease_mode=sqlite_single_host` + temp DB with schema created but `core_schedulerlease` absent → `effective_scheduler_state` / both API serializers return `UNKNOWN/LEASE_PROBE_FAILED` (or deployment mismatch when config missing), `running=false`, `can_start=false`; guard rejects.
5. **Lease probe failure / DB error / lock probe exception**: inject probe failure and confirm/API fallback UNKNOWN/LEASE_PROBE_FAILED, guard fails closed, no RUNNING, no auto-start; existing unit coverage should be complemented by API serialization/effective-state integration.
6. **API/UI/resolver disagreement matrix**: legacy fresh dead heartbeat + legacy launch file, active lease + dead process, heartbeat with identity but no lock, conflict/local+external; assert new `state/running` same across `/api/system/services/` and `/api/signals/live/`, legacy fields do not drive `running`; add template/JS server-context assertions that dashboard button/signals `worker_active` follow effective state/owner/can_start (currently `dashboard_view`/`_finalize_live_scan` use legacy `external_scheduler_active`/heartbeat/launch).
7. **Guarded Start under every unsafe condition**: enrollment incomplete, deployment mismatch/Docker source, missing table, probe failure, legacy launch/heartbeat, fresh dead PID, PID alive but lease absent, UNKNOWN/CONFLICT/STALE, existing active lease/reservation; verify every allowed channel (`CLI_RUN_SCHEDULER`, `CLI_ONCE`, `START_DEV`, `RUNTIME_MANAGER`, `LABJOB_SCHEDULER_ONCE`, managed spawn) rejects and never acquires/leaks lock; verify `ensure_scheduler_running` disabled and no process spawn.
8. **Post-migration staged-state tests on disposable DB**: apply `0002` on temp DB, verify legacy artifacts → UNKNOWN/LEGACY_NO_LEASE; after simulated cleanup → with enrollment false `UNKNOWN/ENROLLMENT_INCOMPLETE`, with enrollment true and no lease `STOPPED/CLEAN` but not RUNNING; verify lease table empty/persistence/rollback.

---

## 9. Production operations still requiring separate approval

None performed in S4.6. Future approvals still required:

1. Removing, renaming or moving original `memory/scheduler_worker.json` (archival copy already exists; original remains).
2. Deleting/updating/clearing legacy heartbeat row in production DB (`core_systemheartbeat id=3`, `name=market_data_scheduler`); no UPDATE/DELETE/INSERT without approval.
3. Applying schema migration `core.0002_schedulerlease` to production DB.
4. Modifying production `.env` (staged `NAUTILUS_SCHEDULER_LEASE_MODE=sqlite_single_host`, `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE=false`, `NAUTILUS_SCHEDULER_ALLOW_UNGUARDED=0`).
5. Enabling `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE=true` (must not be automatic).
6. Restarting web/other processes to pick up env/config changes.
7. Controlled `run_scheduler --once` (production cycle) / any scheduler launch through any channel.
8. Starting persistent single scheduler owner.
9. Backup restore/cleanup/deletion; any lease row/lock reconciliation/cleanup; rollback operations.
10. Implementing code remediation proposal (separate development approval; not in this read-only audit).
11. Any Docker/WSL/Windows Services/Task Scheduler change, LIQUIDITY_HUNTER/Capacity Hardening/trading/Advisor/LIVE action.

---

## 10. Final confirmation

- **No production state was changed in S4.6.** No DB writes/DDL/migrations, no `.env` change, no memory/lock/heartbeat/launch modification, no process start/stop/restart, no backup modification/deletion, no code changes.
- Read-only state verification at `2026-12-25T14:11:32.987360Z`: `memory/scheduler_worker.json` SHA256 `6f6ac3a81b86bc45621c57da3f26375e56e3177d8c282498c545e53ea73a1ae1` (match), `memory/scheduler_worker.lock` SHA256 `5feceb66ffc86f38d952786c6d696c79c2dbc239dd4e91b46729d73a27fb57e9` (match), `.env` SHA256 `0c8cd5a39b1626f875d563bbe6fdccfd04558009d7c990a9891d65e8a5630097` (match), `memory/scheduler_lease.lock` absent; archive files are the three S4.5 archives; DB `integrity_check=ok`, `foreign_key_check=0`, `schema_version=115`, `core_schedulerlease` absent, core migrations `['0001_initial']`, heartbeat rows unchanged (`id=1 price_stream:1`, `id=3 market_data_scheduler last_seen 2026-12-25 13:41:42.793851`); backup SHA256 `2aef36a4a9ce0c90a6afd6c60dc95f2952d19552ab3eb181182f091413cdb949`; `rem_run_scheduler=0`, `legacy_pid_rows=0`.
- Only the required audit report document was created: `docs/superpowers/specs/2026-12-25-scheduler-safety-s4-6-pre-migration-audit.md`.
- No tests were executed in this read-only audit; test coverage was inspected statically and gaps proposed above.

**Audit PASS. Stop here; no fixes, migration or activation were started.**
