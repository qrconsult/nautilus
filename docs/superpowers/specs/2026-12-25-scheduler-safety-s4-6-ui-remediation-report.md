# S4.6 UI Legacy Remediation — Report

**Date:** 2026-12-25 (UTC)  
**Status:** **PASS — UI LEGACY REMEDIATION COMPLETED**  
**Scope:** display of effective Scheduler state and Start availability in `templates/dashboard.html` and `templates/signals_desk.html` only; isolated UI tests added. No backend/API/DB/migration changes.

---

## 1. Changed files

| File | Change |
|---|---|
| `templates/dashboard.html` | Removed legacy `scheduler_external` / heartbeat-freshness drivers for Scheduler active/Start. Added unified `resolveSchedulerUi()` effective-state mapping, fail-closed initial markup, effective-state painting, API-error handling, and Start/Stop action gating. |
| `templates/signals_desk.html` | Removed legacy `worker_active` / `worker_managed` / `worker_pid` / `scheduler_status.active` / `hb.authoritative` / `hb.fresh` drivers for Scheduler active/Start. Added the same unified `resolveSchedulerUi()` mapping, fail-closed initial markup, effective-state polling (10 s), API-error handling, Start gating, and effective-state-based action confirmation. |
| `apps/core/tests_scheduler_safety_ui_remediation.py` | New isolated UI contract tests: identical helper semantics in both templates, required state cases, legacy-active spoof rejection, initial fail-closed markup, absence of legacy drivers, Node execution of actual `paint`/`applySchedulerUi`/error functions, and Django template compilation. |
| `docs/superpowers/specs/2026-12-25-scheduler-safety-s4-6-ui-remediation-report.md` | This report. |

No other files were intentionally changed by this task.

---

## 2. Effective-state semantics (identical in both templates)

Both templates contain the same `resolveSchedulerUi(sched, apiError)` function:

- Uses API fields `state`, `state_label`, `can_start`, `running`, `active`.
- `running = (state === 'RUNNING' && running === true)`.
- `active = running` (API `active` is only accepted when effective state is `RUNNING`; legacy heartbeat/freshness never promotes active).
- `canStart = (state === 'STOPPED' && can_start === true && running !== true)`.
- `STALE`, `UNKNOWN`, `CONFLICT`, missing/invalid payload, and API error are fail-closed: Start disabled.
- `RUNNING` keeps active status but never allows Start.
- Optional existing Stop control is exposed only when the API explicitly reports `can_stop_local` (dashboard) or `can_stop_managed` (signals desk); Start remains governed solely by `can_start`.

Both templates' helper source is byte-identical after newline normalization (verified by test).

---

## 3. Template behavior

### `templates/dashboard.html`

- Initial server-rendered Start button is disabled with `data-scheduler-action="none"`; status shows `Проверка состояния планировщика…`.
- `paint()` now renders Scheduler status from `state_label`/effective state only; no `scheduler_external`, `scheduler_heartbeat_age`, `hb.authoritative`, or `hb.fresh`.
- Start is enabled only when `canStart === true`; otherwise disabled with `Запуск недоступен` or `Активен` for `RUNNING`.
- API transport error, non-OK response, or missing Scheduler payload calls `paintSchedulerError()`: Start disabled, warning status, fail-closed.
- Worker hint is shown only for `STOPPED`; hidden for `RUNNING`, `STALE`, `UNKNOWN`, `CONFLICT`, and API errors.
- Existing Stop action is available only when effective `can_stop_local === true`; otherwise Scheduler button remains disabled.

### `templates/signals_desk.html`

- Initial server-rendered badge is `Проверка состояния планировщика…`; Start button is disabled; one-shot refresh is disabled until effective state confirms `can_start=true`.
- Removed legacy `worker_active`, `worker_managed`, `worker_pid`, `scheduler_status.active`, `hb.authoritative`, and `hb.fresh` from Scheduler active/Start decisions.
- `applySchedulerUi()` renders:
  - `RUNNING` → active badge with effective `state_label`; Start unavailable.
  - `STOPPED` → `Авто-сканер на паузе`; Start enabled only if `can_start=true`.
  - `STALE` → warning badge with effective label; Start disabled.
  - `UNKNOWN`/`CONFLICT`/invalid/missing → warning badge; Start disabled.
- API error calls `applySchedulerFailure()`: UNKNOWN fail-closed badge, Start disabled, one-shot refresh disabled.
- Effective state is polled on load and every 10 seconds; action confirmation now waits for effective `RUNNING`/`STOPPED` state, not legacy heartbeat freshness.
- Existing managed Stop is shown only when `can_stop_managed === true`; otherwise Start/Stop remain unavailable and the button is disabled.

---

## 4. Mandatory state checks

| Required case | Dashboard | Signals desk | Result |
|---|---|---|---|
| `UNKNOWN` / `deployment_mismatch` | Start disabled, action `none`, warning status | Start disabled, action `none`, warning badge | **PASS** |
| `STOPPED` + `can_start=false` | Start disabled, action `none` | Start disabled, action `none` | **PASS** |
| `RUNNING` | Active status shown; Start disabled (`Активен`), or only effective Stop if `can_stop_local` | Active badge shown; Start unavailable; Stop only if `can_stop_managed` | **PASS** |
| `STALE` | Warning status; Start disabled | Warning badge with stale label; Start disabled | **PASS** |
| API error / non-OK / missing payload | `paintSchedulerError` → Start disabled | `applySchedulerFailure` → Start disabled | **PASS** |
| Both templates use identical effective semantics | Same `resolveSchedulerUi` source | Same `resolveSchedulerUi` source | **PASS** |

Additional negative checks:
- `active=true` with `state=UNKNOWN` or `STALE` does **not** produce active UI.
- Unknown/invalid state with `can_start=true` fails closed to `UNKNOWN`, Start disabled.
- Missing Scheduler payload fails closed to `UNKNOWN`, Start disabled.

---

## 5. Tests and verification

### Isolated UI tests

```powershell
.\.venv\Scripts\python.exe -m pytest apps/core/tests_scheduler_safety_ui_remediation.py -q
```

Result: **9 passed in 2.17s**.

Coverage includes:
- identical helper source in both templates;
- UNKNOWN/deployment mismatch, STOPPED can_start=false, STOPPED can_start=true, RUNNING, STALE, API error, missing payload;
- legacy `active=true` spoof rejection for UNKNOWN and STALE;
- invalid state fail-closed;
- actual DOM-level execution of `paint`/`paintSchedulerError` and `applySchedulerUi`/`applySchedulerFailure` with Node mocks for every required state;
- initial fail-closed markup;
- absence of forbidden legacy Scheduler drivers;
- Django template compilation for both templates.

### Broader isolated regression suite

```powershell
.\.venv\Scripts\python.exe -m pytest apps/core/tests_scheduler_safety_ui_remediation.py `
  apps/core/tests_scheduler_safety_integration.py `
  apps/core/tests_scheduler_safety_s4_4_2.py `
  scheduler_safety/tests -q
```

Result: **200 passed, 18 skipped, 7 subtests passed in 24.23s**.

- 18 skips are PostgreSQL lease tests requiring `SCHEDULER_SAFETY_TEST_POSTGRES_DSN`; not executed.
- Includes resolver, integration, guard, SQLite lease/concurrency, S4.4.2 hardening, and new UI tests.

### JS syntax check

All inline `<script>` blocks were extracted, Django expressions neutralized, and checked with `node --check`:

- `dashboard.html`: 1 block — exit `0`.
- `signals_desk.html`: 3 blocks — exit `0` each.

Result: **JS_SYNTAX_CHECK_PASS**.

---

## 6. Production-impact confirmation

Final read-only production check at `2026-12-25T22:02:53.794812Z`:

| Object | State |
|---|---|
| `memory/scheduler_worker.json` | absent |
| `memory/scheduler_worker.lock` | SHA256 `5feceb66...7fb57e9`, unchanged |
| `memory/scheduler_lease.lock` | absent |
| `.env` | SHA256 `0c8cd5a3...5630097`, unchanged |
| DB | `integrity_check=ok`, `foreign_key_check=0`, `schema_version=116` |
| `core_schedulerlease` | 0 rows |
| Core migrations | `['0001_initial', '0002_schedulerlease']` |
| Heartbeat rows | only `id=1 price_stream:1` |
| Fresh backup | size `1,571,041,280`, mtime unchanged |
| Scheduler processes | `run_scheduler_count=0`; legacy/29704 PID rows `0` |

No production DB, `.env`, locks, backup, migration, enrollment, lease mode, scheduler process, trading logic, or deployment was changed. No scheduler was started/stopped/activated.

---

## 7. Remaining notes / next approvals

- UI now follows effective state and fail-closed Start semantics in both templates.
- Backend/API contracts were not modified; API still exposes the effective fields consumed here.
- Further stages still require separate approval: staged `.env`, enrollment, guarded `run_scheduler --once`, persistent scheduler activation, deployment.
- This task stopped after UI remediation and isolated verification.
