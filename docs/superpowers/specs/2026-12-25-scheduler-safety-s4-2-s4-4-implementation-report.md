# Scheduler Safety — S4.2–S4.4 Implementation Report

**Дата:** 2026-12-25  
**Статус:** S4.2, S4.3, S4.4 реализованы и проверены локально. S4.5 не начат.  
**Топология:** SQLite single-host (`NAUTILUS_SCHEDULER_LEASE_MODE=sqlite_single_host`), Docker scheduler запрещён, enrollment по умолчанию `false`.

---

## 1. Итог

- Все launch-каналы планировщика переведены на общий `SchedulerGuard`/`SchedulerLease` либо явно отключены.
- `onchain_dca` привязан к lease: перед каждым сетевым запросом и перед записью кэша выполняются fencing-checkpoint'ы; после `lease_lost` нет сети, записи и авто-повтора; web-путь больше не запускает lease-unaware фоновый поток.
- Оба API (`/api/system/services/` и `/api/signals/live/`) используют один effective-state резолвер и один сериализатор; `running = state == RUNNING`, старые поля сохранены.
- Конфигурация/enrollment не включены, рабочая БД не мигрирована, активные процессы не останавливались, commit/push не выполнялся.

---

## 2. S4.2 — Wiring всех launch-каналов

### 2.1. Новые/обновлённые интеграционные модули

| Файл | Назначение |
|---|---|
| `scheduler_safety/integration/context.py` | `ActiveLease`, `active_lease_scope`, `require_lease_checkpoint`, `heartbeat_lease_fields`, `LeaseAbortedError`, process/thread-local lease context |
| `scheduler_safety/integration/runtime.py` | Django-facing runtime helpers: deployment/build_backend, session open, managed spawn/redeem, stop authorization, effective state, reservation cancel |
| `scheduler_safety/integration/channels.py` | Без изменений по смыслу; используется entrypoints через runtime |
| `scheduler_safety/integration/onchain.py` | `LeaseBoundOnchainRefresh` используется onchain-интеграцией |
| `scheduler_safety/lease.py` | Добавлен `SQLiteLeaseBackend.cancel_reservation` (отмена только `RESERVED`, `ACTIVE` не затрагивается) |
| `scheduler_safety/types.py` | Добавлен `ReasonCode.LEASE_REQUIRED` |

### 2.2. Покрытие каналов

| Канал | Файл | Что сделано | Результат без корректной конфигурации |
|---|---|---|---|
| CLI `run_scheduler` | `apps/market_data/management/commands/run_scheduler.py` | `ChannelLeaseRuntime(CLI_RUN_SCHEDULER)`; acquire до старта APScheduler; keeper; monitor lease-lost; `CommandError` при отказе/потере lease | Fail-closed `CommandError` |
| CLI `--once` | тот же | `ChannelLeaseRuntime(CLI_ONCE)`; guard acquire до `run_full_cycle(force_secondary=True)`; release в `finally`; повторный `verify_cycle` после цикла | Fail-closed; `force_secondary` не обходит lease |
| `start_dev.ps1` | `scripts/start_dev.ps1` | Скрипт не менялся: запускает тот же защищённый `manage.py run_scheduler`; поддерживается канал `START_DEV` через `NAUTILUS_SCHEDULER_CHANNEL=start_dev` | Защищён через `run_scheduler` |
| UI `spawn_worker` | `apps/core/scheduler_worker.py` | `prepare_managed_worker_launch` → `RESERVED` до запуска; reservation metadata в launch file; env `NAUTILUS_SCHEDULER_CHANNEL=ui_spawn_worker`; отмена reservation при ошибке Popen | `SchedulerWorkerError` (409), Popen не вызывается |
| UI child worker | `run_scheduler.py` | При `channel_env=ui_spawn_worker` выполняется `redeem_managed_worker_session`, затем `register_worker_pid(identity=...)`, работа под тем же handle/keeper | Fail-closed, reservation сохраняется/истекает по TTL |
| UI `stop_worker` | `apps/core/scheduler_worker.py` | `evaluate_worker_stop_request`: active/held lease + launch/lease identity + process probe; `ManagedStopGuard`; legacy launch без reservation отклоняется; `STALE+ALIVE` требует `manual_confirmed`; release orphaned ACTIVE row после подтверждённой смерти | 409, чужой/legacy PID не убивается |
| `RuntimeServiceManager.start_loop` | `apps/core/runtime_manager.py` | `_open_runtime_lease_session()` → `ChannelLeaseRuntime(RUNTIME_MANAGER)`; loop verify перед каждым циклом, ожидание прерывается при lease loss, release на stop/lease-lost; `_state` только UI | `StartRejected`, API возвращает 409 |
| `RuntimeServiceManager.ensure_scheduler_running` | `apps/core/runtime_manager.py` | Явно отключён: всегда `False`, событие `CHANNEL_DISABLED`, нитей/lease не создаёт | Disabled |
| LabJob `scheduler_once` | `apps/strategies/lab_jobs.py` | `ChannelLeaseRuntime(LABJOB_SCHEDULER_ONCE)` one-shot; verify до/после цикла; release в `finally`; сохранена проверка внешнего worker | `StartRejected`/fail-closed |
| Docker scheduler | deployment guard | `source=docker` и container detection (`/.dockerenv`) отклоняются; `NAUTILUS_SCHEDULER_SOURCE=docker` не маскируется channel policy | `DEPLOYMENT_REJECTED` |

Дополнительно:
- `run_scheduler.scheduled_job` выполняет checkpoint до и после job (покрывает observer jobs `market_moves`/`btc_eth_study`).
- `run_full_cycle` выполняет fencing-checkpoint'ы на фазах: cycle start, market data, verdicts, RSS, funding, rotation, onchain.
- Long-running CLI мониторит `handle.lease_lost/suspected/released` и останавливает APScheduler (fail-stop), после чего завершается с `CommandError`.

---

## 3. S4.3 — On-chain, fencing, observability

### 3.1. `apps/market_data/onchain_dca.py`

- Сеть и запись разделены: `_build_onchain_snapshot` (только fetch) и `_persist_onchain_snapshot` (`_write_disk_cache` + memory).
- `refresh_onchain_snapshot(force=False, lease_refresh=None)`:
  - при настроенном safety-контуре без lease → `LeaseBoundOperationAborted(LEASE_REQUIRED)`;
  - внутри активного lease автоматически использует `LeaseBoundOnchainRefresh`;
  - `LeaseBoundOnchainRefresh.run_once(network_call, write_call)` проверяет lease перед сетью и непосредственно перед `os.replace`/записью;
  - внутри сетевой фазы дополнительные gate/checkpoint перед CoinMetrics, BGeometrics (включая каждый endpoint) и mempool;
  - при `lease_lost`/`FENCING_MISMATCH`/ошибке проверки — `aborted=True`, событие `ONCHAIN_ABORTED`, `write_call` не вызывается, возвращается предыдущий снимок, авто-повтора нет.
- `load_cached_onchain_snapshot` теперь read-only: lease-unaware фоновый поток удалён; аргумент `trigger_async_refresh` сохранён для совместимости и игнорируется.
- `apps/market_data/indicators.py`: вызов переведён на `trigger_async_refresh=False`; web больше не инициирует сеть/запись on-chain.

### 3.2. `apps/market_data/tasks.py`

- В `run_market_data_scheduler` добавлены fencing-checkpoint'ы: старт цикла, начало обработки каждого аккаунта, финальная запись heartbeat.
- Heartbeat (`running` и `ok`) обогащается lease identity: `instance_id`, `fencing_token`, `enrollment_version`, `lease_domain_id`, `process_identity`, `host_id`, `source`, `owner_type`.
- Это позволяет resolver'у подтверждать `RUNNING`/`STALE` и обнаруживать legacy heartbeat без lease.

### 3.3. Observability

- `SafetyEvent`/`SafetyEventType` используются entrypoints: deployment reject, start reject, lease acquired/released/lost, ownership mismatch, onchain aborted, channel disabled.
- `scheduler_state_payload` (см. S4.4) отдаёт `state`, `reason_code`, `heartbeat_state`, `process_state`, `heartbeat_age_seconds`, owner/local/external, capabilities и deployment/enrollment поля.

---

## 4. S4.4 — Единый effective state для API

Публичные/добавленные модули:
- `scheduler_safety/integration/api.py` — единый `serialize_scheduler_state`.
- `apps/core/scheduler_observability.py` — `scheduler_state_payload` (резолвер + сериализатор + fail-closed UNKNOWN fallback).

Обновлены:
- `apps/execution/mvp_views.py` (`/api/system/services/`):
  - `services.scheduler` получает единый state payload;
  - `services.scheduler_heartbeat` дополнен `state`, `reason_code`, `heartbeat_state`, `heartbeat_age_seconds`, `enrollment_complete`, `lease_domain_id`;
  - `running` строго равен `state == RUNNING`;
  - legacy-поля отображения сохранены (heartbeat freshness/process_alive/last_status/last_run);
  - POST `start` при `StartRejected` возвращает 409; `stop_worker` принимает `manual_confirmed`/`confirm_stale`.
- `apps/execution/views.py` (`/api/signals/live/`):
  - `scheduler` формируется тем же `scheduler_state_payload`;
  - сохранены `interval_min`, `last_heartbeat_display`, `snapshots_age_minutes`, `snapshots_stale`.

Поля единого блока: `state`, `reason_code`, `running`, `active`, `local`, `external`, `owner`, `process_state`, `heartbeat_state`, `heartbeat_age_seconds`, `can_start`, `can_stop_local`, `can_stop_managed`, `lease_domain_id`, `deployment_allowed`, `deployment_reason`, `enrollment_complete`, `state_label`, legacy-алиасы `heartbeat_fresh`, `process_alive`.

---

## 5. Тесты

### PASS
- `pytest scheduler_safety/tests apps/core/tests_scheduler_safety_integration.py apps/core/tests_scheduler_worker.py apps/core/tests_heartbeat.py apps/core/tests_config.py apps/strategies/tests_lab_jobs.py apps/market_data/tests_move_tracker.py apps/market_data/tests_pifagor.py apps/market_data/tests_indicators.py apps/market_data/tests_scheduler.py apps/market_data/tests_scheduler_rotation.py apps/execution/tests_mvp.py -q --disable-warnings` → **303 passed, 19 skipped, 13 subtests passed**
- `pytest apps/execution/tests_signals.py apps/execution/tests_signal_review.py -q --disable-warnings` → **145 passed, 16 subtests passed**
- `pytest scheduler_safety/tests -q --disable-warnings` → **142 passed, 18 skipped, 7 subtests passed**
- Новый файл `apps/core/tests_scheduler_safety_integration.py` → **22 passed**:
  - CLI `--once`: fail-closed без config; acquire/release lease; busy lease даже при `force_secondary`; Docker source reject; long-running acquire/release и reject при held lease;
  - LabJob `scheduler_once`: fail-closed, guard+release, отказ при чужом lease;
  - UI managed worker: fail-closed spawn, reservation→redeem, stop ownership/identity/process, PID/identity mismatch reject, legacy launch reject;
  - RuntimeServiceManager: `ensure_scheduler_running` disabled, fail-closed start, real guard lease + release на stop;
  - onchain: требование lease, отсутствие network/write и авто-повтора после `lease_lost`, отсутствие фонового web-потока;
  - `scheduled_job`/checkpoint fail-stop после lease loss;
  - API consistency: STOPPED / RUNNING / STALE / UNCONFIGURED — одинаковые state-поля в обоих API, `running == (state == RUNNING)`.
- `python manage.py makemigrations --check --dry-run core` → `No changes detected in app 'core'`.

### SKIPPED (не маскируются)
- **18 skipped** в `scheduler_safety/tests/test_lease_postgres.py` — `SCHEDULER_SAFETY_TEST_POSTGRES_DSN is not set`; локальный PostgreSQL integration job не запускался (отдельный CI job `scheduler-safety-postgres` сохранён).
- **1 skipped** в `apps/execution/tests_mvp.py` — POSIX-only тест на Windows (`@skipIf(os.name == 'nt', ...)`).

### FAIL
- Нет в итоговом прогоне.

---

## 6. Границы и подтверждения

- **Рабочая БД не изменялась:** read-only проверка показала отсутствие `core_schedulerlease`; в `django_migrations` для `core` только `0001_initial`.
- **`.env` не изменялся:** строк с `SCHEDULER`/`LEASE`/`ENROLLMENT` нет; `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE` не включён; `NAUTILUS_SCHEDULER_LEASE_MODE` не прописан.
- **ENV/launch каналы не активированы:** production worker/loop не запускались; Docker scheduler не запускался.
- **Процессы:** legacy worker PID 26784 (wrapper 29300) и наблюдаемый worker PID 24736 (wrapper 22620) не останавливались и не изменялись вручную; web runserver процессы не останавливались (Django dev autoreload мог перезапускать дочерний процесс при изменении entrypoint-файлов).
- **`memory/scheduler_worker.json`:** во время тестового прогона был ошибочно затронут из-за утечки env между тестами; утечка исправлена (env изолируется в тестах), файл восстановлен к исходному содержимому `{"pid": 29704, "started_at": "2026-12-25T09:11:34.007708+00:00"}`, повторный прогон подтвердил неизменность файла.
- **`memory/scheduler_lease.lock`:** отсутствует (production lease не создавался).
- **S4.5 не начат:** controlled enrollment, остановка legacy, миграция рабочей БД, production activation и commit/push не выполнялись.
