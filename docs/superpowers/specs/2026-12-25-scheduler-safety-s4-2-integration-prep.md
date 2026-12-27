# Scheduler Safety — S4.2 Integration Preparation (not activated)

**Дата:** 2026-12-25  
**Статус:** изолированная подготовка S4.2. Production launch-каналы не активированы, entrypoint-файлы не изменялись.  
**Основание:** S4.1 (SQLite single-host foundation) и S4.0 topology decision.

---

## 1. Что подготовлено

Новые изолированные модули (не импортируются работающими entrypoints):

- `scheduler_safety/integration/channels.py` — адаптеры каналов, политики каналов, `ChannelLeaseRuntime`, managed-worker reservation/redeem/stop helpers.
- `scheduler_safety/integration/onchain.py` — `LeaseBoundOnchainRefresh`: проверки lease перед network и write, запрет `os.replace` после `lease_lost`, отсутствие авто-повтора.
- `scheduler_safety/observability.py` — структурированные safety-события, `SafetyStateSnapshot`, in-memory/logging sinks.
- `scheduler_safety/tests/test_s4_2_integration.py` — тесты всех каналов, конкуренции, stale/UNKNOWN/CONFLICT, lease_lost, ownership, onchain contract.
- `.github/workflows/ci.yml` — отдельный job `scheduler-safety-postgres` с PostgreSQL service (существующий job `test` не менялся).

Дополнены reason codes в `scheduler_safety/types.py`: `CHANNEL_DISABLED`, `DEPLOYMENT_REJECTED`, `OWNERSHIP_MISMATCH`, `ONCHAIN_ABORTED`, `WATCHDOG_CAPACITY_EXHAUSTED`.

---

## 2. Таблица покрытия launch-каналов

| Канал | Текущий entrypoint | Подготовленный адаптер / защита | Статус wiring | Запланированная точка подключения (safe window) |
|---|---|---|---|---|
| CLI `run_scheduler` | `apps/market_data/management/commands/run_scheduler.py` | `ChannelLeaseRuntime(CLI_RUN_SCHEDULER)`: deployment, enrollment, guard preflight, acquire/release, keeper, events | **Не подключён** | Обернуть `Command.handle`/`run_full_cycle`; release в `finally`; учитывать `--once` отдельно |
| CLI `--once` | `run_scheduler.py` (`run_full_cycle(force_secondary=True)`) | `ChannelLeaseRuntime(CLI_ONCE)` one-shot; release при исключении | **Не подключён** | Guard/acquire до `run_full_cycle`; `force_secondary` не обходит lease |
| `scripts/start_dev.ps1` | `scripts/start_dev.ps1` → `manage.py run_scheduler` | `ChannelLeaseRuntime(START_DEV)` same policy/guard; скрипт не обходит `run_scheduler` | **Не подключён** (скрипт не изменялся) | После интеграции `run_scheduler` проверить exit code/поведение; отдельный edit script не требуется, кроме диагностики |
| UI `spawn_worker` | `apps/core/scheduler_worker.py:spawn_worker` / API | `prepare_managed_worker_spawn` → reservation; `redeem_managed_worker` → child handle; `evaluate_managed_worker_stop` | **Не подключён** | `spawn_worker` создаёт `RESERVED`, child redeem; launch-file/identity handshake; stop через ownership guard |
| UI `stop_worker` | `scheduler_worker.py:stop_worker` / API | `evaluate_managed_worker_stop` + `ManagedStopGuard` / `LaunchIdentity` | **Не подключён** | Заменить старую PID/heartbeat-проверку на ownership/identity/process probe; чужой процесс не убивать |
| `RuntimeServiceManager` | `apps/core/runtime_manager.py` | `ChannelLeaseRuntime(RUNTIME_MANAGER)` (local source/owner) | **Не подключён** | `start_loop` local через guard/lease; `_state` только UI; stop своего local loop |
| LabJob `scheduler_once` | `apps/strategies/lab_jobs.py:_execute_scheduler_once` | `ChannelLeaseRuntime(LABJOB_SCHEDULER_ONCE)` one-shot | **Не подключён** | Guard/acquire до `run_market_data_scheduler`; release в `finally`; убрать прямой вызов |
| `ensure_scheduler_running` | `apps/core/runtime_manager.py:ensure_scheduler_running` | **Explicitly disabled** policy (`allowed_sqlite=False`, lifecycle=`disabled`) → `CHANNEL_DISABLED` | **Не подключён** | Удалить/заглушить auto-start; не вызывать из HTTP/новых путей |
| `onchain_dca` | `apps/market_data/onchain_dca.py`, `run_scheduler.py`, `indicators.py` | `LeaseBoundOnchainRefresh` contract; проверки перед network/write; abort без retry | **Не подключён** | Разделить fetch/write в `onchain_dca`; web `indicators.py` не запускает lease-unaware async; refresh только внутри lease |
| Docker Compose `scheduler` | `docker-compose.yml` | **Explicitly forbidden** SQLite policy/deployment guard (`allowed_sqlite=False`, source=docker) | **Запрещён** | Не включать в SQLite single-host; отдельный PostgreSQL профиль/решение |

**Правило покрытия:** во время safe window каждый прямой production-путь к `run_market_data_scheduler`/`run_full_cycle`/local loop/worker spawn должен вызывать адаптер/guard либо быть явно удалён/запрещён; прямых обходов оставаться не должно.

---

## 3. Контракт `onchain_dca`

`LeaseBoundOnchainRefresh`:

- `before_network()` проверяет `guard.verify_cycle(handle)` непосредственно перед сетевым вызовом;
- `before_write()` проверяет lease непосредственно перед `_write_disk_cache`/`os.replace`;
- `run_once(network_call, write_call)` выполняет один проход; при `lease_lost`/`suspected`/ошибке проверки:
  - `fetch` не вызывается (если потеря до сети);
  - `write_call` не вызывается (если потеря после сети);
  - `aborted=True`, событие `ONCHAIN_ABORTED`, повторные `run_once` возвращают `False`;
- автоматического retry/повторного запуска нет;
- интеграция в S4.2 safe window должна разделить network fetch и cache save в `onchain_dca.py`; web `indicators.py` не должен запускать lease-unaware background refresh.

Тесты подтверждают: отсутствие `os.replace` после `lease_lost`, неизменность cache-файла, отсутствие повторного network-вызова.

---

## 4. Deployment guard / observability

- `SQLiteDeploymentGuard` из S4.1 используется адаптерами через `DeploymentCheckResult`; адаптер отклоняет deployment при `allowed=False`, enrollment=false и disabled-каналах.
- Reason codes добавлены для observability: `CHANNEL_DISABLED`, `DEPLOYMENT_REJECTED`, `OWNERSHIP_MISMATCH`, `ONCHAIN_ABORTED`, `WATCHDOG_CAPACITY_EXHAUSTED`.
- `SafetyEventType`: `DEPLOYMENT_REJECTED`, `START_REJECTED`, `LEASE_ACQUIRED`, `LEASE_RELEASED`, `LEASE_LOST`, `OWNERSHIP_MISMATCH`, `ONCHAIN_ABORTED`, `CHANNEL_DISABLED`, `WATCHDOG_CAPACITY`, `STATE_SNAPSHOT`.
- `SafetyStateSnapshot` сериализует effective state/reason/capabilities/channel/domain для будущего S4.4 API.

---

## 5. PostgreSQL CI contour

`.github/workflows/ci.yml`:

- существующий job `test` не изменён;
- добавлен отдельный job `scheduler-safety-postgres`:
  - `postgres:16-alpine` service на `127.0.0.1:5432` с отдельной тестовой БД/пользователем;
  - `SCHEDULER_SAFETY_TEST_POSTGRES_DSN` только для job;
  - запускает `uv run python -m pytest scheduler_safety/tests -q --disable-warnings`;
  - не использует production DB/секреты; не меняет рабочую конфигурацию.

YAML проверен локально (`yaml.safe_load`), jobs: `test`, `scheduler-safety-postgres`. Сам GitHub Actions job локально не запускался (нет production deployment); PostgreSQL integration tests в локальном прогоне пропущены без DSN.

---

## 6. Безопасное окно интеграции (план, не выполнять сейчас)

Изменение работающих entrypoint-файлов не выполнялось. Для будущего safe window:

1. **До окна:** отдельное разрешение пользователя; backup SQLite; enrollment=false; зафиксировать все живые legacy `run_scheduler`/web процессы (включая PID 26784); выбрать controlled stop window; убедиться, что web не работает с autoreload во время правок launch-логики.
2. **Остановка:** штатно остановить legacy worker(s) и web/автоперезагрузку только по разрешению; подтвердить отсутствие процессов scheduler и свежих записей.
3. **Изменения entrypoints (после разрешения):**
   - `apps/market_data/management/commands/run_scheduler.py` — CLI/`--once` → `ChannelLeaseRuntime` (CLI и CLI_ONCE);
   - `apps/core/scheduler_worker.py` — managed reservation/redeem/ownership stop;
   - `apps/core/runtime_manager.py` — local loop через guard; `ensure_scheduler_running` удалить/заглушить;
   - `apps/strategies/lab_jobs.py` — one-shot LabJob adapter;
   - `apps/market_data/onchain_dca.py` и `apps/market_data/indicators.py` — `LeaseBoundOnchainRefresh` / запрет lease-unaware async;
   - `apps/market_data/tasks.py` — heartbeat identity/domain/lease fields и fencing checkpoints;
   - UI/API wiring (S4.4) и S5 — отдельно.
4. **Проверки:** все unit/concurrency/SQLite/PG tests, deployment guard, enrollment=false отказ, stale/UNKNOWN/CONFLICT/lease_lost/ownership, `--once`, LabJob, onchain, spawn/stop; один контролируемый цикл после controlled enrollment; rollback drill.
5. **Запуск:** не активировать production enrollment/launch до отдельного разрешения.
6. **Rollback:** остановить новые scheduler-каналы, enrollment=false, вернуть entrypoint-файлы одновременно, очистить lease/launch только после подтверждения отсутствия процессов, восстановить backup при необходимости; старые и новые worker одновременно не запускать.

---

## 7. Подтверждение границ

- Production entrypoint-файлы (`run_scheduler.py`, `runtime_manager.py`, `scheduler_worker.py`, `lab_jobs.py`, `onchain_dca.py`, `indicators.py`, `tasks.py`, `start_dev.ps1`, `mvp_views.py`, `config/settings.py`, `.env`, Docker/Compose) **не изменялись**.
- Активные процессы не останавливались и не изменялись; PID 26784 не затрагивался.
- Enrollment не включён; migration к рабочей БД не применялась; production deployment не выполнялся; commit/push не создавались.
- Новые адаптеры не импортируются production-кодом и не активированы.
