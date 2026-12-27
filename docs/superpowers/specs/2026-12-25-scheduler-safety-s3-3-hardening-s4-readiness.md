# Scheduler Safety — S3.3 Hardening & S4 Readiness

**Дата:** 2026-12-25  
**Статус:** S3.3 выполнена в изолированном пакете `scheduler_safety`. Production-интеграция не выполнялась.  
**Основание:** результаты S3.1/S3.2 и независимого code review.

---

## 1. Анализ остаточных рисков lease

| # | Риск | Проверка safety-инварианта | Решение |
|---|---|---|---|
| 1 | Неатомарность `LeaseKeeper` final `released` / `mark_lost()` | Теоретическая гонка могла выставить `LOST` уже штатно освобождённому handle. Для запуска новых действий safety сохранялась (`released` проверяется guard’ами), но состояние handle становилось противоречивым. | Добавлены `state_lock` и атомарные `mark_suspected/mark_lost/mark_released`; `mark_lost` не меняет released handle; keeper использует результат `mark_lost()` и перепроверяет `released` после попыток/retry. |
| 2 | PostgreSQL `touch()` при `rowcount == 0` | При `max_attempts=1` или прямом вызове connection мог остаться открытым, а handle не помечен. Это fail-closed по CAS, но затягивало восстановление. | `touch()` при `rowcount == 0` помечает handle `LOST/FENCING_MISMATCH` и закрывает dedicated connection. Добавлен PG-тест. |
| 3 | `allow_orphaned_active=True` — доверенный публичный параметр backend | Прямой вызов backend в обход guard мог получить разрешение перезаписать orphan `ACTIVE`. Authority lock/fencing защищали от split-brain, но интерфейс был слишком широким. | Параметр удалён из `reserve()`. Добавлен явный `release_orphaned_active(expected_instance_id, expected_fencing_token)`, который требует отсутствия authority lock, проверяет owner/token и только переводит row в `RELEASED` без выдачи lease. Guard вызывает его только для `CLEAN_AFTER_CRASH`, затем обычный `reserve()`. |
| 4 | SQLite `confirm()` при исключениях не освобождал FileLock | Fail-closed сохранялся, но ресурс удерживался до `release()`. При исключении DB/IO handle оставался с authority lock без подтверждения. | При исключении SQLite `confirm()` помечает `suspected` и освобождает FileLock (`native=None`). При mismatch/lost lock — `LOST/FENCING_MISMATCH` и освобождение FileLock. Добавлены тесты. |
| 5 | `SchedulerGuard.verify_cycle()` transient false → ложный `FENCING_MISMATCH` | Backend уже различает definitive lost/mismatch и transient exception: mismatch/lock loss → `LOST/FENCING_MISMATCH`; exception/timeout → `SUSPECTED`. Guard больше не перезаписывает `suspected` на `FENCING_MISMATCH`; `require_valid()` для suspected выбрасывает `LeaseProbeFailed` (fail-closed). | Добавлен тест transient failure: handle suspected, не lost; после восстановления подтверждения guard снова валиден. |
| 6 | Watchdog: закрытие connection, гонки, capacity | `_run_with_timeout` ограничен `BoundedSemaphore(max_blocking_threads)`; timeout закрывает connection, late success отбрасывается fail-closed; callback exception/thread start освобождают слот; `max_blocking_threads<=0` нормализуется к 1. | Добавлены тесты capacity exhaustion, late success, callback exception, normal capacity; blackhole/cut/terminate покрывают connection loss. |

### Post-review hardening (S3.3 final)

Дополнительно после архитектурного/тестового review устранены:

- **Stale heartbeat recovery:** heartbeat с валидной lease identity, совпадающий с orphaned `ACTIVE`/`RELEASED` row, больше не считается legacy только из-за отсутствия authority lock; при `STALE heartbeat + orphan ACTIVE + process DEAD` explicit Start снова возможен, при `FRESH`/`ALIVE`/`UNKNOWN` остаётся fail-closed. Добавлен guard-тест.
- **C1 SQLite deadline:** SQLite backend получил клиентский watchdog (`query_timeout_sec`, bounded `max_blocking_threads`) с `interrupt()`/`close()` при timeout; `confirm/touch/release` больше не могут удерживать `operation_lock` бесконечно. Добавлен тест timeout с освобождением FileLock.
- **C2 watchdog capacity:** исчерпание слотов выделено в `LeaseWatchdogCapacityExceeded`; keeper переводит handle в `SUSPECTED`, не `LOST`, и не отравляет здоровый handle навсегда. Capacity exhaustion остаётся fail-closed и требует alert/runbook (D6); автоматического reacquire/снятия authority нет.
- **H2 stale launch-file:** matching launch-file для orphaned `ACTIVE/RELEASED` row больше не считается legacy; восстановление после crash не блокируется оставшимся launch-файлом, но при mismatch/неизвестном процессе остаётся fail-closed.
- **C4 release(native=None):** `release()` всегда выставляет `released` (в том числе если native уже освобождён после mismatch/exception), сохраняя корректный `STOPPED`/`LOST` state.
- **C5 guard reconciliation errors:** исключения `release_orphaned_active` преобразуются guard’ом в `StartRejected(LEASE_PROBE_FAILED)`, без сырых исключений наружу.
- **PG orphan reconciliation:** добавлен PG integration-тест `release_orphaned_active` (wrong token rejected, matching token → `RELEASED`, token не меняется).
- Concurrent test helpers: SQLite concurrency test использует daemon-потоки и детерминированный hook; blackhole reserve/redeem retry использует `max_blocking_threads=1` и `proxy.resume()`.

### Принятые ограничения и обоснования

- **C3:** transient exception помечает `suspected` до освобождения authority. `suspected` блокирует guard/новые действия; уже начатый внешний side effect не откатывается атомарно (см. S2.2 inventory side effects). Для S4 обязательны fencing pre-checks перед DB-записями и внешними вызовами.
- **C6:** порядок advisory locks: `acquire` берёт runtime session lock → launch xact lock; `reserve` берёт launch xact lock → читает `pg_locks` без ожидания runtime lock. Цикла ожиданий нет; порядок зафиксирован как контракт и должен сохраняться в S4.
- **C7:** `acquire()` может reclaim authority-free orphan `ACTIVE` (это подтверждённое владение session lock); `reserve()` требует явной `release_orphaned_active` через guard. Удалённый `allow_orphaned_active` больше не даёт backend-флагу расширенных прав.
- **C8:** `LeaseHandle` содержит `RLock/Lock` и не предназначен для pickle/deepcopy/передачи в дочерний процесс; дочернему процессу передаются только `instance_id`/`fencing_token`/launch-файл.
- **C9:** если backend вернул `False` без флагов, guard всё ещё fail-closed ставит lost; узкий случай оставлен как защитная перестраховка.
- **C10:** legacy `RESERVED` с `reserved_until IS NULL` трактуется как активный до ручной reconciliation (fail-closed); в S4 предусмотреть операционный cleanup.
- **C1 residual:** `conn.close()`/`interrupt()` из другого потока остаётся best-effort драйвера; bounded watchdog и fail-closed state сохраняются при неудаче разблокировки.
- **C2 residual:** слоты общие на backend (не per-handle); capacity exhaustion даёт `SUSPECTED`/fail-closed, а не тихое продолжение.

### D1–D11 (deployment/S4 readiness)

- **D1 PgBouncer:** lease-соединение обязательно идёт **мимо transaction/statement pooling** (direct/session connection). Deployment guard проверяет стабильность `pg_backend_pid()`/session lock; при PgBouncer transaction mode запуск запрещён (`deployment_mismatch`).
- **D2 restart storm:** контейнер/сервис при `lease busy/UNKNOWN` завершается с определённым exit code/backoff, не запускает бесконечный crash-loop; `restart: unless-stopped` сочетается с controlled backoff/healthcheck.
- **D3 domain id:** `lease_domain_id` для PostgreSQL строится из `system_identifier`/database identity; fallback на hash DSN запрещён, при недоступности — fail-closed `UNKNOWN`.
- **D4 LabJob/ensure:** решение S4: `scheduler_once` и `ensure_scheduler_running` либо переводятся на общий guard/lease, либо удаляются/запрещаются; без решения S4-гейт не закрывается.
- **D5 `--once`:** `force_secondary=True` не обходит lease; `--once` обязан брать lease и release в `finally`; добавить тест.
- **D6 observability:** S4 должен публиковать holder count/lease domain/state, события `lease_lost`/`suspected`, watchdog saturation, orphan `ACTIVE`; без этого fail-stop не диагностируется.
- **D7 zombie lock:** после crash соединение может освободиться не мгновенно (TCP/keepalive); runbook должен допускать окно ожидания и запрещать автоматический второй запуск до освобождения lock.
- **D8 TTL/staleness:** единый источник правды — lease authority + resolver; keeper interval и heartbeat freshness не смешиваются; параметры фиксируются в S4 config.
- **D9 onchain:** тесты «после `lease_lost` нет `os.replace`» и «поток не переживает stop» обязательны, а не пожелание.
- **D10 CI:** S4-gate обязан запускать PostgreSQL integration-набор в CI; пропуск PG-тестов без DSN не считается полным подтверждением.
- **D11 rollback triggers:** rollback инициируется при `lease_lost`/suspected storm, watchdog saturation, CONFLICT, orphan ACTIVE без восстановления, deployment_mismatch, повторных crash/restart или расхождении effective state/API.

### Остаточные ограничения watchdog

- `conn.close()` из вызывающего потока остаётся best-effort механизмом разблокировки psycopg worker; проверено на psycopg 3.3.6 / PostgreSQL 16.16 / Windows, но не является формальной кроссплатформенной гарантией драйвера.
- После timeout worker может удерживать слот до фактического завершения; при исчерпании capacity новые операции fail-fast (`TimeoutError`), что безопасно, но снижает доступность.
- Слоты общие на backend, а не per-handle. Это ограничивает суммарные фоновые потоки и является осознанным fail-closed решением.

---

## 2. Полная таблица launch channels

| Канал | Текущий механизм запуска | Lease сейчас | Риск параллельного запуска | Необходимые изменения для S4 | Способ проверки |
|---|---|---|---|---|---|
| Docker Compose `scheduler` | `docker-compose.yml:66-81`; `python manage.py run_scheduler`; `NAUTILUS_SCHEDULER_SOURCE=docker`; `restart: unless-stopped` | Нет | Высокий: host/другой контейнер может запустить второй scheduler; отдельный SQLite/PG lease-домен | `run_scheduler` должен захватывать PostgreSQL advisory lease до первого цикла; deployment guard; enrollment; identity Docker с `process_state=N/A` | Изолированный compose/host smoke; два одновременных старта; kill/crash; проверка `pg_locks` и fencing |
| `scripts/start_dev.ps1` | Запускает `manage.py run_scheduler` отдельным процессом; убивает его в `finally` | Нет | Средний/высокий: ручной/UI/второй script может запустить параллельный worker | `run_scheduler` guard; скрипт не обходит guard; явный source; понятный exit code при busy | Запуск скрипта при занятом lease; проверка одного владельца; корректное завершение child |
| CLI `manage.py run_scheduler` | Ручной запуск; source default `worker` | Нет | Высокий при запуске рядом с worker/Docker/local | Guard в `Command.handle` до APScheduler; failure exit non-zero | Занятый/STALE/UNKNOWN lease → отказ; один процесс-владелец |
| CLI `manage.py run_scheduler --once` | `run_full_cycle(force_secondary=True)` | Нет | Высокий: разовый цикл может выполняться одновременно с активным scheduler | Тот же guard на время `--once`, release в `finally`; не выполнять цикл при UNKNOWN/STALE/CONFLICT | Запуск при активном lease → отказ; нормальный acquire/release |
| UI `spawn_worker` / `stop_worker` | POST `/api/system/services/`; `scheduler_worker.py`; launch file `memory/scheduler_worker.json` | Нет (старые PID/heartbeat проверки) | Высокий: stale heartbeat/PID race; остановка без identity | Reservation → child redeem; instance_id/process identity; ownership stop; общий lease | Два параллельных spawn; kill/crash; чужой PID; stale+alive; ownership mismatch |
| `RuntimeServiceManager.start_loop('scheduler')` | Local in-process поток через API/`ensure_scheduler_running` | Нет (in-memory `_state`) | Высокий: несколько web-процессов/потоков; stale heartbeat | Shared lease/guard до старта потока; authority вне `_state`; release при stop | Два web-процесса; запуск при внешнем lease; stop только своего local |
| LabJob `scheduler_once` | `apps/strategies/lab_jobs.py:_execute_scheduler_once` → прямой `run_market_data_scheduler()` | Нет | **Высокий:** скрытый production-путь; проверяет только heartbeat, не PID/lease; может конкурировать с local in-process | Перевести на тот же guard/lease; либо удалить/запретить до enrolment; проверять external+local effective state | API/enqueue при активном/STALE/UNKNOWN lease → отказ; конкурентный запуск с local/worker |
| `ensure_scheduler_running` | `RuntimeServiceManager.ensure_scheduler_running` | Нет | Потенциальный обход; production-callers сейчас не найдены | Оставить только через guard/lease либо удалить/запретить; добавить статический тест отсутствия обходов | Поиск вызовов + тест «вызов при busy/STALE не стартует» |
| `onchain_dca` | `run_full_cycle` → `load_cached_onchain_snapshot(trigger_async_refresh=True)` → daemon-thread | Нет | Не создаёт scheduler, но side effects/сеть/запись cache могут продолжаться после потери lease | Привязать поток к lease handle (проверка перед network/write); либо запретить async из scheduler / вынести из контура | Blackhole/lease lost во время refresh → нет новых записей cache после потери; тест контекста lease |
| Внешние ОС-планировщики / старые скрипты / старые images | Windows Task Scheduler, systemd, cron, ручные команды, старые образы | Нет | Высокий: вне репозитория, не видны автотестам | Эксплуатационная инвентаризация и отключение до enrollment; deployment runbook; запрет старых версий | Операторский чек-лист; scan процессов/служб/образов; проверка отсутствия старых команд |

### `onchain_dca` — безопасная архитектура прекращения фоновой работы при потере lease

Требуемый контракт для S4:

1. **Lease-bound refresh context.** `load_cached_onchain_snapshot`/`refresh_onchain_snapshot` получают lease handle/guard (или проверяемый callback), а не глобальный безусловный флаг.
2. **Проверка перед сетевым вызовом.** Перед `fetch_coinmetrics_v4_btc`, `fetch_bgeometrics_btc`, `fetch_mempool_hash_ribbons` вызывается `guard.verify_cycle(handle)`. При `False`/`suspected` refresh немедленно прекращается.
3. **Проверка перед записью.** Перед `_write_disk_cache`/`os.replace` повторная проверка lease. При потере lease временный файл удаляется/не заменяет целевой; cache не обновляется.
4. **Fail-stop без auto-retry.** При `lease_lost` поток завершает работу; автоматический повторный refresh запрещён. Следующий refresh возможен только в новом lease-контексте.
5. **Нет lease-unaware daemon threads.** Если привязать поток нельзя, S4 должен либо сделать refresh синхронным в рамках lease-проверенного цикла, либо вынести refresh из scheduler-контура; web-вызовы `indicators.py` также не должны создавать конкурентный lease-unaware write.
6. **Тесты.** Blackhole/искусственная потеря lease во время refresh; проверка отсутствия `os.replace` после `lease_lost`; проверка, что поток не переживает остановку без проверки lease.

---

## 3. Deployment guard (проект)

### 3.1. Цель

Исключить одновременную работу двух scheduler в независимых lease-доменах:

- SQLite на host → локальный OS file lock;
- PostgreSQL/Docker → session advisory lock в canonical DB;
- смешанная топология host-SQLite + Docker-PostgreSQL или два разных PostgreSQL DSN не должны давать два независимых владельца.

### 3.2. Domain identity

Ввести вычисляемый `lease_domain_id`:

- **PostgreSQL:** `postgres:<system_identifier>:<database_oid>:<namespace>:<runtime_key>`; получать из `SELECT system_identifier FROM pg_control_system()` или canonical DSN/database OID (если права недоступны — fail-closed `UNKNOWN`).
- **SQLite:** `sqlite:<host_id>:<resolved_db_path_hash>:<lock_path_hash>`; допустим только один host/kernel без Docker/NFS/SMB.

`lease_domain_id` записывается в lease row/heartbeat/identity и сверяется resolver’ом. Несовпадение/отсутствие → `UNKNOWN(deployment_mismatch)`, Start запрещён.

### 3.3. Deployment mode / startup guard

Новая конфигурация (не добавлять в S3.3; только проект):

- `NAUTILUS_SCHEDULER_LEASE_MODE` ∈ `sqlite_single_host`, `postgres_shared` (default — запрещён/unknown, не auto).
- `NAUTILUS_SCHEDULER_SOURCE` ∈ `in_app`, `worker`, `docker`.
- `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE` default false.

Правила запуска до первого цикла:

1. `DB_ENGINE=sqlite` + `source=docker` → отказ (`deployment_mismatch`).
2. `NAUTILUS_SCHEDULER_LEASE_MODE=sqlite_single_host` допускает только local/worker на одном host/kernel; `start_dev.ps1`/CLI на том же host допустимы только с тем же OS lock path.
3. `postgres_shared` допускает host/worker/docker только если совпадает `lease_domain_id` canonical PostgreSQL DB; все scheduler-процессы должны использовать общий PG advisory lock.
4. Несколько web-процессов: только shared lease; in-memory `_state` не является authority.
5. `onchain_dca`/LabJob/внешние каналы не запускаются, пока deployment guard не подтвердил domain.
6. Если конфигурация не задана/неизвестна/DSN недоступен → fail-closed `UNKNOWN`, не STOPPED.

### 3.4. Обнаружение смешанной топологии

- В heartbeat/lease хранить `lease_domain_id`, `lease_backend`.
- Deployment guard при старте и resolver при чтении heartbeat проверяют `domain_id == current_domain_id`; иначе `UNKNOWN/STALE(deployment_mismatch)` и запрет Start.
- Для хостов с SQLite рядом с Docker PostgreSQL: разные domain_id; при попытке второго запуска — либо deployment guard отказывает по mode, либо lease probe не видит чужой lease; эксплуатационный runbook обязан запретить одновременную работу.
- В Docker нельзя использовать SQLite-файл как shared lease между host/container.

### 3.5. Проверки deployment guard (S4/S3 tests)

- SQLite + Docker → отказ/UNKNOWN.
- PostgreSQL host + Docker с одной DB → один `pg_try_advisory_lock` winner; второй отказ.
- PostgreSQL host + Docker с разными DB → оба domain различаются; deployment guard/environment policy должна отклонять запуск, не полагаться только на DB lock.
- `lease_domain_id` mismatch в heartbeat → resolver `UNKNOWN/deployment_mismatch`, START запрещён.
- `lease_mode` unknown/отсутствует → fail-closed.

---

## 4. План S4 (после отдельного разрешения пользователя)

### 4.1. Последовательность внедрения

1. **S4.0 — операционная готовность и freeze**
   - Подтвердить топологию (host/Docker/PG DSN/PgBouncer), отсутствие внешних launch-каналов, старых образов/скриптов.
   - Остановить/заморозить legacy scheduler только по согласованному runbook; сделать backup; не запускать новые.
   - Утвердить миграцию `SchedulerLease` и deployment config отдельным решением.
2. **S4.1 — schema/migration**
   - Добавить модель/миграцию `SchedulerLease` (или согласованный эквивалент) в отдельном изменении; миграция только на тестовой БД сначала.
   - Проверить singleton/constraints/fencing token на SQLite/PG.
3. **S4.2 — backend wiring**
   - Подключить `scheduler_safety` к `run_scheduler`/CLI/`--once`/`start_dev`/Docker.
   - Подключить `spawn_worker` reservation/redeem + ownership stop; `RuntimeServiceManager` local guard; LabJob `scheduler_once`; убрать/закрыть `ensure_scheduler_running`.
   - Deployment guard и `lease_domain_id`; enrollment default false.
4. **S4.3 — onchain_dca и side effects**
   - Реализовать lease-bound refresh (проверки перед network/write, no auto-retry) либо согласованное вынесение/отключение async.
   - Добавить fencing pre-checks для DB-записей/side effects по S2.2 inventory.
5. **S4.4 — API consistency (если входит в S4)**
   - Единый effective state serializer для `/api/system/services/` и `/api/signals/live/`; сохранить legacy-поля; `running = state == RUNNING`.
6. **S4.5 — controlled enrollment**
   - Развернуть все каналы с `enrollment_complete=false`; проверить, что каждый канал упирается в guard (включая LabJob, --once, Docker, start_dev).
   - Очистить legacy heartbeat/launch; подтвердить отсутствие процессов; включить enrollment только оператором после checklist.
   - Запустить один контролируемый цикл; проверить RUNNING/STOPPED/fencing/crash/fail-stop.
7. **S5 — UI integration** — показывать состояния/capabilities; рабочие процессы не трогать без разрешения.

### 4.2. Rollback

1. Остановить новый scheduler штатным способом; убедиться, что lease освобождён (`probe.lock_held=false`), процессы не остались.
2. Выключить `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE` (default false); не запускать новые циклы.
3. Откатить код всех каналов одновременно; старые и новые scheduler не должны работать одновременно.
4. Очистить/пометить `SchedulerLease` row/launch-файлы только после подтверждения отсутствия процессов; миграционную таблицу не удалять без backup/утверждения (аддитивная таблица совместима со старым кодом).
5. При откате до миграции — восстановить backup по согласованному плану; проверить отсутствие старых скриптов/образов.
6. После rollback — verification: один scheduler максимум, heartbeat/process evidence, no legacy; при сомнении — UNKNOWN и ручное вмешательство.

### 4.3. Критерии выхода S4

- Все launch-каналы используют один guard/lease; LabJob/`--once`/onchain закрыты.
- Deployment guard исключает независимые lease-домены; enrollment controlled.
- Все acceptance criteria S1–S3.3 и тесты зелёные; независимый review GO.
- Нет production-интеграции без отдельного явного разрешения пользователя.

---

## 5. Тестирование S3.3

- Unit/concurrency: watchdog capacity, late success, callback exception, SQLite/PG serialization, keeper/release race, mark_lost after released, guard transient failure, managed stop/released handle.
- PostgreSQL integration (disposable PostgreSQL 16.16, localhost, test DB): concurrent processes, crash/kill, advisory lock release, pg_terminate_backend, TCP cut, network blackhole, expired reservation, orphan ACTIVE reconciliation, fencing mismatch, reserve/redeem.
- Без PostgreSQL integration-тесты пропускаются; production DB не используется.

**Результат:** 130 passed с disposable PostgreSQL; 112 passed, 18 skipped без него; `compileall OK`.

---

## 6. Явно вне S3.3

- Production-интеграция `scheduler_safety` в `run_scheduler`, API, UI, `RuntimeServiceManager`, `spawn_worker`.
- Миграции рабочей БД и включение `enrollment_complete`.
- Изменение deployment-конфигурации/секретов.
- Запуск/остановка рабочего scheduler, LIVE/Advisor/торговые действия.
- Коммит/push.
