# Scheduler Safety — S4.4.2 Fencing & Test Isolation Hardening Report

**Дата:** 2026-12-25  
**Вердикт:** **S4.4.2 PASS** (S4.5 не начат; production activation не выполнялась).

## 1. Onchain fencing

**Исходный дефект:** `LeaseBoundOnchainRefresh.run_once()` проверял `before_write()` только перед входом в `write_call`; `_persist_onchain_snapshot` → `_write_disk_cache` делал `tmp.write_text` и затем `os.replace` без повторной проверки lease. При потере lease во время temp-write `os.replace` и обновление `_mem_cache` всё ещё могли произойти.

**Исправление:**
- `apps/market_data/onchain_dca.py`:
  - `_write_disk_cache(snapshot, *, before_replace=None)` вызывает lease-checkpoint непосредственно перед `os.replace`; при abort/исключении удаляет временный `.json.tmp`.
  - `_persist_onchain_snapshot(..., before_replace=None)` пробрасывает `LeaseBoundOperationAborted`, не обновляет `_mem_cache` при lease abort.
  - `refresh_onchain_snapshot` передаёт `before_replace`, который вызывает `lease_refresh.before_write()` и при отказе бросает `LeaseBoundOperationAborted`.
- `scheduler_safety/integration/onchain.py`: `run_once`/`write` возвращают `False` при `LeaseBoundOperationAborted` из write callback; авто-повтор отсутствует.

**Тесты:** `OnchainFencingHardeningTests` (5 тестов) — потеря lease до записи, во время `tmp.write_text`, непосредственно перед `os.replace`, отсутствие `os.replace`/retry после `lease_lost`, неизменность `_mem_cache`.  
**Результат:** PASS.  
**Остаточный риск:** невозможна полная атомарность lease-check и `os.replace` на уровне ОС (микроокно между проверкой и replace), но проверка теперь стоит вплотную к `os.replace`, а abort очищает tmp и не обновляет память.

## 2. Checkpoint перед verdict pass

**Исходный дефект:** в `LabJob._execute_scheduler_once` и `RuntimeServiceManager._run_scheduler_once` между `run_market_data_scheduler()` и `run_verdicts()` не было fencing-checkpoint.

**Исправление:**
- `apps/strategies/lab_jobs.py`: добавлен `require_lease_checkpoint('labjob_before_verdicts')` перед `run_verdicts()`.
- `apps/core/runtime_manager.py`: добавлен `require_lease_checkpoint('runtime_manager_before_verdicts')` перед `run_verdicts()`.

**Тесты:** `VerdictCheckpointHardeningTests` (2 теста) — потеря lease после цикла tasks исключает verdict pass в LabJob и RuntimeServiceManager.  
**Результат:** PASS.  
**Остаточный риск:** нет (checkpoint обязателен; при configured safety без lease/при потере — `LeaseAbortedError`).

## 3. Observer jobs локального RuntimeServiceManager

**Исходный дефект:** `active_lease_scope(process_global=True)` открывался только вокруг одного цикла; observer jobs (`market_moves`, `btc_eth_study`) в потоках APScheduler вне цикла не видели lease и падали с `lease_required` (зависели от случайного пересечения с циклом).

**Исправление:** `RuntimeServiceManager._loop` обёрнут в `active_lease_scope(lease_session, 'runtime_manager', process_global=True, ...)` на всё время жизни loop (включая idle-интервалы); loop внутри проверяет `verify_cycle()` перед каждым циклом; при потере lease loop останавливается и освобождает lease/контекст; при остановке контекст очищается.

**Тесты:** `ObserverJobLifecycleTests` (4 теста): observer job при активном loop lease в отдельном потоке; fail-closed после потери lease; отказ без lease; отказ после `stop_loop`.  
**Результат:** PASS.  
**Остаточный риск:** observer job, уже выполняющийся в момент `stop_loop`, проверяет lease на checkpoint и падает fail-closed; admin-ированных observer-задач вне lease нет.

## 4. stop_worker TOCTOU

**Исходный дефект:** между authorization и `_terminate_pid(pid)` не было повторной проверки ownership/identity/launch/heartbeat/process; существовало окно PID reuse / смены lease.

**Исправление:** `apps/core/scheduler_worker.py`:
- `_probe_stop_target()` — patchable process identity probe.
- `_reverify_before_terminate()` непосредственно перед terminate повторно вызывает authorization, сверяет identity свежего lease (`instance_id`, `fencing_token`, `lease_domain_id`, `source`, `owner_type`, `pid`, `process_identity`, `host_id`), полное совпадение launch metadata (`read_launch()`), heartbeat source/pid/lease identity, а затем process probe: `ALIVE` + совпавший identity → разрешить; уже `DEAD/NO_SUCH_PROCESS/EXITED` → не убивать; `UNKNOWN`/`IDENTITY_MISMATCH`/смена identity → `SchedulerWorkerError`.
- `manual_confirmed` теперь корректно разрешает `STALE+ALIVE` с полным ownership/identity; без подтверждения stale по-прежнему блокируется.

**Тесты:** `StopWorkerToctouHardeningTests` (4 теста): PID reuse/identity mismatch, изменение launch metadata, смена lease ownership, изменение heartbeat metadata — terminate не вызывается, lease остаётся ACTIVE.  
**Результат:** PASS.  
**Остаточный риск:** микро-окно между финальным probe и вызовом `taskkill` сохраняется (ОС убивает по PID); окно минимизировано и защищено повторной проверкой непосредственно перед kill.

## 5. Изоляция тестов

**Исходный дефект:** `LAUNCH_LOCK_FILE` не патчился в тестах (реальный `memory/scheduler_worker.lock`); утечка `NAUTILUS_SCHEDULER_SOURCE` между тестами приводила к записи реального `memory/scheduler_worker.json` через `Command.handle → register_worker_pid`.

**Исправление:**
- `SchedulerSafetyIntegrationMixin`, `tests_scheduler_worker`, `tests_mvp`: патчат `LAUNCH_LOCK_FILE` в temp-каталог.
- `scheduler_safety/tests/isolation_guard.py` + `conftest.py`: общий audit-hook guard запрещает тестовому процессу запись в production `memory/scheduler_worker.json`, `.lock`, `scheduler_lease.lock`, onchain cache, `.env`, `db.sqlite3*`, production logs; per-test hooks изолируют/восстанавливают `NAUTILUS_SCHEDULER_*` и `NAUTILUS_ONCHAIN_*` env.
- `apps/core/tests_scheduler_isolation.py`: проверка guard (без реальной записи, через `sys.audit`), чистоты env baseline и отсутствия утечки между тестами.
- `TestPathIsolationRegressionTests`: проверка temp-путей launch/lock/log/lease DB.

**Результат:** PASS; после прогонов SHA-256 `memory/scheduler_worker.json` и `.lock` не изменились, `memory/scheduler_lease.lock` отсутствует.  
**Остаточный риск:** guard действует в pytest-процессе; другие runner'ы (например `manage.py test`) требуют аналогичной изоляции.

## 6. Прямые библиотечные вызовы / lease_config_required

**Исходный дефект:** при отсутствии safety env `lease_config_required()` возвращал `False`, поэтому прямые вызовы `run_full_cycle`/`run_market_data_scheduler`/`refresh_onchain_snapshot` могли работать без lease (production bypass).

**Исправление:** `scheduler_safety/config.py` + `context.py`:
- `lease_config_required()` теперь **fail-closed по умолчанию** (`True`), если safety env не настроен.
- Явный dev/test-only opt-out: `NAUTILUS_SCHEDULER_ALLOW_UNGUARDED=1` (только когда lease mode/enrollment не включены; при наличии safety config всё равно `True`).
- `conftest.py` выставляет этот opt-out только на время pytest-тестов и восстанавливает env после каждого теста.

**Тесты:** `LeaseConfigFailClosedPolicyTests` (4 теста): default fail-closed, invalid/zero opt-out, explicit opt-out, приоритет lease/enrollment, `require_lease_checkpoint` и onchain direct refresh fail-closed.  
**Результат:** PASS.  
**Остаточный риск:** явный флаг может быть выставлен в production-окружении оператором; флаг должен оставаться `0`/отсутствовать в production (не добавлялся в `.env`).

## 7. Проверки

- `pytest scheduler_safety/tests apps/core/tests_scheduler_safety_s4_4_2.py apps/core/tests_scheduler_isolation.py apps/core/tests_scheduler_safety_integration.py apps/core/tests_scheduler_worker.py apps/core/tests_heartbeat.py apps/core/tests_config.py apps/strategies/tests_lab_jobs.py apps/market_data/tests_move_tracker.py apps/market_data/tests_pifagor.py apps/market_data/tests_indicators.py apps/market_data/tests_scheduler.py apps/market_data/tests_scheduler_rotation.py apps/execution/tests_mvp.py -q --disable-warnings` → **327 passed, 19 skipped, 19 subtests passed**.
- `pytest apps/execution/tests_signals.py apps/execution/tests_signal_review.py -q --disable-warnings` → **145 passed, 16 subtests passed**.
- `pytest apps/core/tests_scheduler_safety_s4_4_2.py apps/core/tests_scheduler_isolation.py` → **24 passed, 6 subtests passed**.
- `manage.py makemigrations --check --dry-run core` → `No changes detected in app 'core'`.
- **SKIPPED:** 18 PostgreSQL integration tests (`SCHEDULER_SAFETY_TEST_POSTGRES_DSN` не задан) + 1 POSIX-only тест на Windows (`tests_mvp`). Не маскировались.
- **FAIL:** нет.

## 8. Production state verification

- `memory/scheduler_worker.json`: SHA-256 `6F6AC3A81B86BC45621C57DA3F26375E56E3177D8C282498C545E53EA73A1AE1` до/после — без изменений.
- `memory/scheduler_worker.lock`: SHA-256 `5FECEB66FFC86F38D952786C6D696C79C2DBC239DD4E91B46729D73A27FB57E9` до/после — без изменений.
- `.env`: SHA-256 `0C8CD5A39B1626F875D563BBE6FDCCFD04558009D7C990A9891D65E8A5630097` до/после — без изменений.
- `memory/scheduler_lease.lock` отсутствует.
- Рабочая БД: `core_schedulerlease` отсутствует, применена только `core.0001_initial`; миграции не запускались.
- Процессы `26784/29300` и `24736/22620` не останавливались/не изменялись; production scheduler cycles не запускались.
- S4.5, enrollment, Docker scheduler, production activation — не выполнялись.
