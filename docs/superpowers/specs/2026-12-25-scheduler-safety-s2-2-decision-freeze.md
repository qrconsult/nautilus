# Scheduler Safety — S2.2 Decision Freeze

**Дата:** 2026-12-25  
**Статус:** S2.2 — заморозка проектных решений. Реализация не разрешена и не начата.  
**Основание:** `docs/superpowers/specs/2026-12-25-scheduler-safety-design.md` (S1), `docs/superpowers/specs/2026-12-25-scheduler-safety-s2-decisions.md` (D1–D6), `docs/superpowers/specs/2026-12-25-scheduler-safety-s2-1-design.md` (S2.1).  
**Границы:** настоящий документ фиксирует решения, значения параметров и acceptance criteria для будущих S2/S3. Исходные документы, Python-код, шаблоны, API, БД, миграции, конфигурация, зависимости и процессы не изменяются. Тесты, миграции и коммиты не выполняются.

---

## 0. Зафиксированные решения в одном месте

| ID | Решение | Зафиксированное значение | Тип проверки |
|---|---|---|---|
| D1.1 | Authority lease | PostgreSQL: session advisory lock на dedicated connection + `SchedulerLease` row/fencing. SQLite: OS lifetime file lock + `SchedulerLease` row/fencing. Deployment guard запрещает смешанные lease-домены. | Технически проверяемо в S3 |
| D1.2 | Lease row | Singleton `SchedulerLease(key='market_data_scheduler')`, статусы `RESERVED / ACTIVE / RELEASED`, `fencing_token` монотонный bigint. Row **не является** authority сама по себе. | Технически проверяемо |
| D1.3 | Crash recovery | Отсутствие authority lock при row `ACTIVE` означает orphaned row, а не живого владельца. `STOPPED` после crash — только при подтверждённых `process=DEAD`, отсутствии legacy, enrolment и успешном lease probe. | Технически проверяемо |
| D2 | Identity | `instance_id` UUID + `pid` + canonical `process_identity` (Windows FILETIME / Linux boot_id+starttime) + `host_id` + `source/owner` + `fencing_token`. | Технически проверяемо |
| D3 | Docker | Только PostgreSQL backend и одна canonical DB. `process_state=N/A`; `RUNNING` только при `FRESH` heartbeat + active lease; UI никогда не останавливает Docker. | Технически проверяемо + deployment policy |
| D4 | Enrollment | `enrollment_complete` — только явный операторский gate `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE=true`, по умолчанию false. До полного enrolment и очистки legacy `STOPPED` запрещён. | Частично технически, частично эксплуатационно |
| D5 | Fencing | DB-записи — через `FencedUnitOfWork`/CAS; внешние side effects — pre-call check + post-check; атомарно защитить уже отправленный внешний вызов/запрос нельзя. | Частично технически |
| D6 | Process probe | `ALIVE / DEAD / UNKNOWN` (+ `N/A` для Docker). Permission denied, timeout, недоступность tool, нечитаемый вывод и отсутствие identity → `UNKNOWN`, никогда `DEAD`. | Технически проверяемо mock-тестами |
| D7 | Keeper | Проверка каждые 15 с, timeout 5 с, один retry через 2 с; после двух неудач — терминальный `lease_lost` и fail-stop без auto-reacquire. | Технически проверяемо |
| D8 | Time/identity tolerance | Canonical identity token сравнивается точно (tolerance 0). `process_started_at` — UTC RFC3339 с микросекундами только для отображения. | Технически проверяемо |

---

## 1. Lease и схема данных

### 1.1. Точная схема `SchedulerLease`

Будущая Django-модель: `apps.core.models.SchedulerLease`, таблица по умолчанию `core_schedulerlease` (миграция в S2.2 не создаётся; её необходимость и имя утверждаются отдельно перед S2).

| Поле | Тип | Null | Default | Назначение / ограничение |
|---|---|---:|---|---|
| `key` | `CharField(max_length=64)` | нет | — | Первичный ключ. Единственное допустимое значение: `market_data_scheduler`. |
| `backend` | `CharField(max_length=32)` | нет | — | `postgres_advisory` или `sqlite_filelock`. |
| `status` | `CharField(max_length=16)` | нет | `RELEASED` | `RESERVED`, `ACTIVE`, `RELEASED`. |
| `owner_instance_id` | `CharField(max_length=36)` | да | `null` | UUID конкретного запуска (lowercase canonical). Для `RESERVED/ACTIVE` обязателен (проверка на уровне приложения). |
| `fencing_token` | `BigIntegerField` | нет | `0` | Монотонный номер владения. Никогда не уменьшается. |
| `source` | `CharField(max_length=16)` | да | `null` | `in_app`, `worker`, `docker` (совместимо с текущим `NAUTILUS_SCHEDULER_SOURCE`). |
| `owner_type` | `CharField(max_length=24)` | да | `null` | `local`, `managed_worker`, `external_worker`, `docker`. |
| `enrollment_version` | `CharField(max_length=32)` | да | `null` | Для новых запусков: `scheduler-safety-v1`. Отсутствие у heartbeat/lease = legacy-признак. |
| `pid` | `BigIntegerField` | да | `null` | OS PID процесса-владельца. `null` для Docker. |
| `process_identity` | `CharField(max_length=200)` | да | `null` | Canonical OS identity: `win:filetime:<int64>` или `linux:<boot_id>:<starttime_ticks>`. |
| `process_started_at` | `DateTimeField` | да | `null` | UTC-время создания процесса для отображения/диагностики (RFC3339, микросекунды). |
| `host_id` | `CharField(max_length=160)` | да | `null` | `win:<MachineGuid>` или `linux:<machine-id>`. |
| `boot_id` | `CharField(max_length=160)` | да | `null` | Linux: `/proc/sys/kernel/random/boot_id`; Windows: `win-boot:<boot_utc_seconds>` (если вычислен). |
| `instance_started_at` | `DateTimeField` | да | `null` | Время старта экземпляра (UTC). |
| `acquired_at` | `DateTimeField` | да | `null` | Время перехода в `ACTIVE`/создания `RESERVED`. |
| `reserved_until` | `DateTimeField` | да | `null` | Дедлайн managed-handshake (только `RESERVED`). |
| `launcher_pid` | `BigIntegerField` | да | `null` | PID launcher для `RESERVED` managed worker. |
| `heartbeat_at` | `DateTimeField` | да | `null` | Последнее подтверждение lease keeper (наблюдаемость; не TTL-освобождение). |
| `released_at` | `DateTimeField` | да | `null` | Время штатного `RELEASED`. |
| `release_reason` | `CharField(max_length=64)` | да | `null` | `clean`, `stopped`, `start_failed`, `reservation_expired` и т.п. |
| `updated_at` | `DateTimeField(auto_now=True)` | нет | — | Служебное. |

**Ограничения:**

- `key` — primary key; DB check constraint допускает только `market_data_scheduler` (singleton row).
- `fencing_token >= 0`; при переполнении/некорректном значении — fail-closed `UNKNOWN`.
- `status` и enum-поля валидируются приложением; в PostgreSQL желательны DB check constraints для значений enum.
- Индекс по `status` не обязателен (одна строка), но допустим.
- История владельцев в этой таблице не хранится; последний release перезаписываетrow. Аудит — через логи/heartbeat без изменения бизнес-схем.
- Строка создаётся лениво при первом acquire; до первой строки `probe` возвращает `no_row`, `fencing_token=0`, состояние не `RUNNING`.

### 1.2. Authority lock и состояние lease-строки — строгое разделение

**Фактическое владение (authority):**

- **PostgreSQL:** session-level advisory lock на выделенном долгоживущем соединении. Ключ: two-int форма `pg_try_advisory_lock(1312900436, 1)`, где namespace `1312900436 = 0x4E415554`, runtime key `1`. Launch-сериализация: `pg_advisory_xact_lock(1312900436, 2)`.
- **SQLite:** OS lifetime lock файла `memory/scheduler_lease.lock`, удерживаемый открытым файловым дескриптором: POSIX `fcntl.flock(LOCK_EX|LOCK_NB)`, Windows `LockFileEx`/`msvcrt.locking` на 1 байте. Дополнительно in-process singleton mutex для local loop.
- Authority **не** определяется значением `status`; проверка всегда идёт через `LeaseBackend.probe()`:
  - PostgreSQL: чтение `pg_locks` по `locktype='advisory'`, `database=current_database()`, `classid=1312900436`, `objid=1`, `objsubid=2`, `granted=true`. Ошибка/нет прав/таймаут → `authority_available=false` → `UNKNOWN`.
  - SQLite: неблокирующая проверка OS lock (попытка захватить отдельным fd и сразу отпустить); ошибка/неопределённость → `authority_available=false` → `UNKNOWN`.

**Состояние строки `SchedulerLease`:**

- `RESERVED` — launcher зарезервировал запуск managed worker; scheduler-цикл ещё не имеет права работать. Это **не** active scheduler; resolver отдаёт `STARTING/UNKNOWN` и запрещает Start.
- `ACTIVE` — row подтверждает, что последний acquire был успешен. Без удерживаемого authority lock строка является **orphaned**, а не доказательством живого владельца.
- `RELEASED` — штатно отпущен; authority lock должен отсутствовать.

Итоговое правило: **lock_held + row identity + heartbeat + process probe**, а не отдельное поле `status`, определяет effective state.

### 1.3. Атомарность acquire / reserve / release

#### PostgreSQL

1. **Direct acquire (local, CLI, Docker, manual):**
   1. Открыть dedicated psycopg3 connection (не Django request connection, не PgBouncer transaction pooling), connect timeout 5 с.
   2. Выполнить `SELECT pg_try_advisory_lock(1312900436, 1)`.
      - `false` → `LeaseAlreadyHeld` (без изменения row и без запуска процесса).
      - ошибка/таймаут → `LeaseProbeFailed` → Start запрещён, state `UNKNOWN`.
   3. На том же соединении в транзакции: `SELECT ... FROM core_schedulerlease WHERE key='market_data_scheduler' FOR UPDATE`.
   4. Если строка отсутствует — создать с `fencing_token=1`, `status='ACTIVE'`, identity, `acquired_at=now`.
   5. Если строка `RELEASED` или `ACTIVE` (после получения session lock это заведомо orphaned, поскольку прежний session lock уже не удерживается) — `fencing_token = old + 1`, перезаписать identity, `status='ACTIVE'`, `acquired_at=now`, `reserved_until=null`, `released_at=null`.
   6. Если строка `RESERVED` и `owner_instance_id`/`launch` не совпадают с текущим запуском — откат, `pg_advisory_unlock`, ошибка `LeaseReserved`.
   7. Commit; только после commit начинать цикл и запускать lease keeper.
   8. Любой ошибке записи row соответствует `pg_advisory_unlock` и закрытие соединения.

2. **Reserve managed worker (`spawn_worker`):**
   - В отдельной транзакции `pg_advisory_xact_lock(1312900436, 2)` сериализует всех launchers.
   - Под этой блокировкой вызывается resolver; `can_start` обязателен.
   - Строка блокируется `FOR UPDATE`; `fencing_token = old + 1`; `status='RESERVED'`, `owner_instance_id=<new UUID>`, `source='worker'`, `owner_type='managed_worker'`, `launcher_pid=os.getpid()`, `reserved_until=now+60s`, `acquired_at=now`, identity процесса пока `null`.
   - Commit. После commit launcher выполняет `Popen` с env `NAUTILUS_SCHEDULER_INSTANCE_ID`, `NAUTILUS_SCHEDULER_ENROLLMENT_VERSION`.
   - Child `run_scheduler`:
     1. Читает `instance_id`/launch-файл.
     2. Открывает dedicated connection и выполняет `pg_try_advisory_lock(1312900436, 1)`. Пока reservation активна, другая попытка запуска блокируется resolver по `RESERVED`.
     3. В транзакции `SELECT ... FOR UPDATE`: проверяет `status='RESERVED'`, совпадение `owner_instance_id`, `reserved_until > now`; фиксирует свой `pid`, `process_identity`, `process_started_at`, `host_id`, `boot_id`, `enrollment_version`, переводит `status='ACTIVE'`, `acquired_at=now`.
     4. При несовпадении/истечении reservation — `pg_advisory_unlock`, выход без выполнения цикла.
     5. Только после `ACTIVE` запускает keeper и первый цикл.
   - Если launcher упал до/после `Popen`, `RESERVED` до `reserved_until` блокирует Start; после истечения resolver отдаёт `UNKNOWN(launch_reservation_expired)`. Reconciliation допустим только через guard при доказанном отсутствии живого child/legacy и отсутствии authority lock.

3. **Release:**
   - В транзакции `SELECT ... FOR UPDATE`: проверить `owner_instance_id` и `fencing_token` handle; обновить `status='RELEASED'`, `released_at=now`, `release_reason`, `heartbeat_at=now` только при совпадении. Если 0 строк/несовпадение — не перезаписывать чужую row, выставить `lease_lost`, закрыть соединение.
   - После commit — `SELECT pg_advisory_unlock(1312900436, 1)` и закрыть dedicated connection.
   - При ошибке release соединение закрывается: PostgreSQL сам освобождает session lock; row может остаться `ACTIVE` (orphan), что не считается живым владельцем.

#### SQLite

1. **Direct acquire:**
   1. Захватить in-process mutex (для local loop) и OS lifetime lock `memory/scheduler_lease.lock` неблокирующе; неудача → `LeaseAlreadyHeld`.
   2. `BEGIN IMMEDIATE`; `SELECT ... FROM core_schedulerlease WHERE key=...`.
   3. Проверить, что нет валидного `RESERVED` чужого запуска; создать/обновить row с `fencing_token = old + 1`, `status='ACTIVE'`, identity.
   4. Commit; fd lock остаётся открытым до конца жизни экземпляра.
   5. При ошибке транзакции — отпустить OS lock и вернуть ошибку.
2. **Reserve managed worker:** `BEGIN IMMEDIATE` + проверка отсутствия authority lock (probe) и active/reserved row; создать `RESERVED` с новым токеном, `reserved_until=now+60s`. Параллельные launchers сериализуются `BEGIN IMMEDIATE` и OS probe. Child забирает reservation по тем же правилам, что PostgreSQL, после захвата OS lifetime lock.
3. **Release:** `BEGIN IMMEDIATE`, обновить row `WHERE owner_instance_id=? AND fencing_token=? AND status='ACTIVE'` на `RELEASED`, commit; затем освободить OS lock/закрыть fd и снять in-process mutex.
4. SQLite-файл и БД должны находиться на локальном ФС одного host/kernel; NFS/SMB/shared volume и Docker с SQLite запрещены deployment guard.

### 1.4. Восстановление после crash

1. **Authority lock освобождается автоматически:** PostgreSQL закрывает сессию при смерти процесса/соединения; ОС снимает file lock при закрытии fd/смерти процесса.
2. **Row может остаться `ACTIVE`.** Resolver обязан проверить authority lock; `status='ACTIVE'` без lock никогда не означает `RUNNING` и не означает «старый владелец жив».
3. **Классификация orphaned `ACTIVE`:**
   - authority lock удерживается → это реальный владелец; оцениваются heartbeat/process identity (см. S1 state matrix).
   - authority lock отсутствует, row `ACTIVE`:
     - process identity из row подтверждённо `DEAD` (нет процесса или PID reuse/identity mismatch) **и** heartbeat `STALE`/`MISSING` **и** нет legacy evidence **и** enrollment полный **и** нет другого активного владельца/`CONFLICT` **и** lease probe успешен → `STOPPED` (`reason_code=clean_after_crash`). Row является orphaned и будет перезаписана со следующим `fencing_token+1` при явном Start.
     - process `ALIVE` (потерял authority, но процесс жив) → `UNKNOWN(lease_lost_process_alive)`, не `STOPPED`/не `RUNNING`.
     - process `UNKNOWN` или probe недоступен → `UNKNOWN`.
     - heartbeat `FRESH` при отсутствии authority lock → `UNKNOWN(heartbeat_without_lease)` (противоречие).
     - есть legacy evidence или enrollment неполный → `UNKNOWN`/`STALE(legacy_no_lease)`, `STOPPED` запрещён.
   - authority lock отсутствует, row `RESERVED`:
     - `now <= reserved_until` → `UNKNOWN(starting/reserved)`;
     - истёк `reserved_until` → `UNKNOWN(launch_reservation_expired)`; автоматического `STOPPED` нет; reconciliation — только безопасным guard при подтверждённом отсутствии child/legacy.
4. **Никакого автоматического restart/reaper-запуска scheduler:** recovery только меняет классификацию/очищает orphan-запись в рамках явного Start/guard; новый цикл не стартует сам.
5. **Crash до первого heartbeat:** после `ACTIVE`/первого цикла process probe/ heartbeat `MISSING`; state `UNKNOWN(owner_unconfirmed)` до подтверждения смерти процесса и выполнения условий `STOPPED`. `reserved_until` ограничивает только managed reservation, не является TTL для живого scheduler.

### 1.5. Альтернативы и последствия D1

| Вариант | Почему не выбран / ограничение |
|---|---|
| Только lease-row с TTL без session/OS lock | Истечение TTL при network partition/зависшем процессе допускает второго владельца; row `ACTIVE` не доказывает живость. Отклонён как единственный механизм. |
| Только OS lock-файл на общем диске | Не даёт межмашинного/кросс-ОС взаимного исключения Windows host ↔ Linux Docker; NFS/SMB semantics ненадёжны. Допустим только для SQLite single-host. |
| PostgreSQL transaction-scoped lock на всю жизнь | Не удерживается между транзакциями; не подходит для долгоживущего scheduler. |
| `pg_try_advisory_lock` без dedicated connection | Django connection pool/request lifecycle может закрыть/переиспользовать сессию; lock потеряется непредсказуемо. |
| Хранить authority только в heartbeat freshness | Исходный дефект: stale heartbeat при живом процессе разрешал второй запуск. Отклонён. |

**Последствия:** появляется новая таблица/миграция (только после отдельного согласования S2); требуется dedicated DB-соединение и запрет PgBouncer transaction pooling для scheduler; SQLite deployment ограничен single-host; появляется fencing-обязанность для всех записей/действий scheduler (раздел 2).

---

## 2. Fencing: inventory записей и side effects

### 2.1. Общие правила

- `FencedUnitOfWork` (проект S2): перед критической операцией проверяет handle `instance_id + fencing_token`, статус `ACTIVE` и (для PostgreSQL) актуальность session lock; для DB-транзакции проверка токена выполняется **в той же транзакции** до записи (`SELECT ... FOR UPDATE/FOR SHARE` lease row + сравнение).
- SQLite: authority — удерживаемый fd OS lock; перед `BEGIN IMMEDIATE` проверяется валидность fd/lease handle, внутри транзакции — совпадение row token; если fd закрыт/токен изменён → fail-stop. Связь OS lock и SQLite-транзакции не является атомарной на уровне БД; при смерти процесса записи прекращаются, при обнаружении потери — немедленный fail-stop.
- Перед каждым новым циклом и каждой критической секцией вызывается `verify_cycle(handle)`. При `lease_lost`/`suspected` новые действия запрещены; уже начатые внешние вызовы не отменяются и считаются residual risk.
- Ошибка проверки fencing — `UNKNOWN/fail-stop`, не «продолжить как обычно».
- Fencing не меняет бизнес-логику, стратегии, scoring, расписание и интервалы.

### 2.2. Inventory DB-записей scheduler-контура

| # | Запись / группа | Где возникает | Точка проверки fencing | Атомарность / ограничение |
|---|---|---|---|---|
| 1 | `SchedulerLease` (acquire/touch/release) | `scheduler_safety` guard/keeper | Каждое обновление — CAS `WHERE key=... AND owner_instance_id=? AND fencing_token=? AND status='ACTIVE'`; 0 rows → `lease_lost`. | Атомарно на уровне row (PostgreSQL `FOR UPDATE`/CAS; SQLite `BEGIN IMMEDIATE`/CAS). |
| 2 | `SystemHeartbeat` (`market_data_scheduler`) | `apps/market_data/tasks.py` начало/конец цикла | Перед `update_or_create` — fenced transaction/check; в details писать `instance_id`, `fencing_token`, `process_identity`, `host_id`, `source`, `owner_type`, `enrollment_version`. | DB-запись атомарна; heartbeat — наблюдаемость, не authority. |
| 3 | `TradingPair`, `DerivativesMetric`, `Candle`, `FundingHistory`, `OpenInterestHistory` | `CryptoCollector.fetch_and_save_derivatives/save_candles/backfill_funding_for_pair` | `verify_cycle` перед циклом; fenced transaction/check перед `save_candles`, `save_*`, bulk create/update, `get_or_create`; не начинать новый batch при `lease_lost`. | Bulk/multi-row операции не атомарны вместе с внешним fetch; прерывание между batch оставляет частично записанные данные (идемпотентны при повторе). |
| 4 | `TradeProposal` (создание, EXPIRED-ротация, HYBRID proposal, outcome-поля) | `_create_manual_signal_proposal`, `rotate_stale_proposals`, HYBRID-ветка `run_market_data_scheduler`, `SignalOutcomeEvaluator` | Fenced transaction/check перед созданием/ротацией/обновлением outcome; перед `save(update_fields=...)` и `objects.create`; для `SignalOutcomeEvaluator` — перед `_apply_result`/save. | DB-запись атомарна; вычисления до записи могут быть прерваны без записи. |
| 5 | `SignalVerdict` | `SignalVerdictService.run/evaluate` | Fenced transaction/check перед `update_or_create`; после возврата от LLM-провайдера повторно проверить lease; при `lease_lost` результат не записывать. | Внешний LLM-вызов уже оплачен/выполнен; запись результата можно отменить, сам вызов — нет. |
| 6 | `Position`, `Order`, `ReconciliationEvent`, `account.balance_usdt` (PAPER/MANUAL/LIVE), trailing/reconcile | `ExecutionEngine.open_position`, `_open_*`, `update_positions_trailing`, `reconcile_live_positions`, `finalize_close` | Fenced check перед открытием/изменением/закрытием; перед каждой локальной DB-транзакцией; перед вызовом биржевого gateway — отдельный pre-call check; после ответа биржи — повторный check перед локальной записью. | Локальные DB-записи можно фенсить; биржевой ордер/исполнение — нет (см. §2.3). |
| 7 | `CarryPosition`, `CarryFundingPayment`, `ReconciliationEvent`, `account.balance_usdt` | `CarryEngine.open_paper/open_live/manage_account/reconcile_live_positions` | То же: pre-call check перед биржевыми вызовами, fenced DB-write, post-check перед сохранением результата. | Двухногая биржевая операция не атомарна; частичное исполнение возможно при потере lease между ногами — существующий риск, fencing лишь останавливает новые действия. |
| 8 | `SignalOutcome`-поля `TradeProposal` (outcome_*, simulated exit) | `SignalOutcomeEvaluator.evaluate_account/_apply_result` | Fenced check в начале batch и перед каждым save/`_apply_result`. | Batch не одна транзакция; допустима частичная обработка до fail-stop. |
| 9 | `RadarSnapshot` (refresh/update/delete; study payload) | `RadarSnapshotService.refresh_for_account`, `collect_study` | Fenced check перед `bulk_create`/`delete`/`update_or_create`/`update`; после долгого вычисления — повторный check перед записью. | Долгий расчёт не защищён; запись можно отменить. |
| 10 | `MoveEvent`, `MoveScan` | `run_moves` → `move_tracker.record` | Fenced check перед `record`; внутри — перед каждым save/update_or_create (или одна короткая транзакция на record). | Сетевой `scan` до записи не фенсится; запись отменяется при `lease_lost`. |
| 11 | `PairRanking`, `TradingPair.is_active` | `PairRotationService.rank` | Fenced check перед началом и перед каждой записью/циклом обновления; при `lease_lost` остановить цикл, не менять `is_active` дальше. | Многострочное обновление не атомарно целиком; допустимо частичное до fail-stop, повтор идемпотентен. |
| 12 | Funding history backfill | `backfill_funding` → `backfill_funding_for_pair` | Fenced check перед каждым pair/batch и перед `FundingHistory.bulk_create`. | Внешний fetch нельзя откатить; частичная запись batch возможна. |
| 13 | Knowledge domain: `TimelineEvent`, `AssetClaim`, `NarrativeCluster`, `EventImpact`, `SourceCredibility`, `DivergenceSnapshot`, `CascadeEdge`, `KnowledgeChunk`, `KnowledgeSyncJob` (если путь его использует) | `sync_rss` → `run_knowledge_post_sync_pipeline` → extraction/clustering/impact/vector store | Fenced check перед каждой фазой пайплайна и перед DB-записями; для длинных фаз — перед каждым batch/save; при `lease_lost` прервать оставшиеся фазы. | Пайплайн состоит из многих независимых записей/удалений (`delete()`+bulk); единой атомарности нет; допустима частичная обработка при fail-stop, повтор идемпотентен. |
| 14 | `Study`/баровые артефакты `collect_study`/`study_bars.reconcile` | `run_study`, `run_market_data_scheduler(include_study=True)` | Fenced check перед `reconcile(..., apply=True)`/записью баров и перед `RadarSnapshot` update/update_or_create. | Внешний fetch и несколько записей не одна транзакция. |
| 15 | Launch-файл `memory/scheduler_worker.json` | `spawn_worker`, `register_worker_pid`, child handshake | Запись/обновление только при совпадении `instance_id` и reservation/ownership; читать-проверять-писать под launch lock/транзакцией; не перезаписывать чужой launch. | Файловая запись не транзакционна с БД; используется как evidence, authority — lease/lock. |

### 2.3. Inventory внешних side effects и действий, не защищаемых атомарно

| # | Side effect | Где | Что можно сделать | Почему невозможно атомарно |
|---|---|---|---|---|
| 1 | Биржевые публичные запросы (market snapshot, OHLCV, funding, OI, markets) | `CryptoCollector`, threads of `run_market_data_scheduler` | Fenced check до запуска запроса; при `lease_lost` не сохранять результат и не начинать новые запросы. | Запрос уже ушёл во внешнюю систему; отменить/откатить нельзя; расход rate-limit/трафика. |
| 2 | Биржевые приватные ордера/позиции/стопы (`LIVE`) | `ExecutionEngine._open_live`, `finalize_close`, `update_positions_trailing`, `reconcile_live_positions` (восстановление стопов), `CarryEngine` LIVE-ветки | Проверять lease **непосредственно перед** каждым вызовом gateway; после ответа повторно проверять перед локальной записью; использовать существующие idempotency/client_order_id, не создавая новых ордеров при сомнении; fail-stop и ручная reconciliation. | После отправки запроса биржа может исполнить его независимо от состояния lease; fencing-токен не передаётся бирже; компенсирующая отмена не гарантирована. |
| 3 | Telegram-сообщения (`requests.post`) | `TelegramNotifier.send_signal_alert/send_position_alert` | Pre-call check; при `lease_lost` не отправлять новые; после ошибки не повторять автоматически. | HTTP-запрос нельзя откатить; возможна доставка/дубль при сетевом сбое. |
| 4 | LLM/провайдеры (`SignalVerdictService`, extraction/impact) | `run_verdicts`, knowledge pipeline | Pre-call check; после ответа re-check перед записью; не начинать новые вызовы при `suspected/lost`. | Внешний вызов оплачивается и выполняется вне транзакции; отменить нельзя. |
| 5 | RSS/YouTube/веб-загрузки, `yt-dlp`/`subprocess` | `KnowledgeSourcesService.sync_all`/`sync_rss_source` | Pre-call check; прерывать между источниками при `lease_lost`; не писать файлы после потери lease. | Внешние запросы/подпроцессы не откатываются; возможна частичная загрузка. |
| 6 | On-chain cache: сетевые запросы и запись `memory/...json` через `os.replace` | `onchain_dca.load_cached_onchain_snapshot(trigger_async_refresh=True)` запускает daemon-thread `dca-pifagor-onchain-refresh` | **Требование S2:** фоновый поток обязан получить lease handle и проверять его перед сетевым запросом и перед `_write_disk_cache`/`os.replace`; при `lease_lost` не писать файл. Поток, не привязанный к lease, из scheduler не запускать. | Поток может пережить цикл/потерю lease; сеть и файл не транзакционны с БД. Вариант «оставить как есть» запрещён. |
| 7 | Запись файлов RSS/news/sources/архивов (`write_text`) | `KnowledgeSourcesService` | Pre-write check; писать во временный файл и `os.replace` только после проверки lease; при `lease_lost` не заменять целевой файл. | Файловая операция не входит в DB-транзакцию; частичная загрузка возможна. |
| 8 | Логи | `logger.*` по всему scheduler-контуру | Не требуют fencing; best-effort; не являются доказательством ownership. | Логирование может происходить после потери lease и не влияет на бизнес-состояние. |

**Правило fail-stop для неатомарных действий:** при `lease_suspected`/`lease_lost` запрещены новые циклы, новые DB-транзакции, новые внешние вызовы и новые записи файлов. Уже отправленный внешний запрос не отменяется; его результат не сохраняется без повторной проверки lease, а последствия фиксируются для ручной reconciliation. Автоматический повтор/компенсация запрещены.

---

## 3. Lease keeper

### 3.1. Зафиксированные параметры

| Параметр | Значение | Комментарий |
|---|---:|---|
| `LEASE_KEEPALIVE_INTERVAL_SEC` | 15 | Каждые 15 с dedicated connection подтверждает session lock и обновляет `SchedulerLease.heartbeat_at`. |
| `LEASE_QUERY_TIMEOUT_SEC` | 5 | Таймаут connect/query/update keeper. |
| `LEASE_RETRY_DELAY_SEC` | 2 | Пауза перед единственным retry. |
| `LEASE_MAX_ATTEMPTS_PER_TICK` | 2 | Первая попытка + один retry. |
| `LEASE_FAILSTOP_AFTER_FAILED_TICKS` | 1 | Если обе попытки тика неуспешны → `lease_lost`. |
| `LEASE_TCP_KEEPALIVES` (PG) | idle=30, interval=10, count=3 | Дополнительно к app-level 15-секундной проверке; не заменяет её. |
| `LEASE_RESERVATION_TTL_SEC` | 60 | Только для `RESERVED` managed handshake; не TTL живого scheduler. |
| `HEARTBEAT_FRESH_MINUTES` | 15 | Не меняется; относится к task heartbeat, не к keeper. |

`heartbeat_at` lease-row — наблюдаемость, а не TTL-освобождение. Освобождение authority происходит только при закрытии сессии/OS lock или явном release.

### 3.2. Цикл keeper

1. Каждые 15 с на dedicated connection:
   - PostgreSQL: `SELECT 1` + проверка, что session advisory lock всё ещё удерживается этим соединением (например, `SELECT pg_try_advisory_lock(...)` не вызывать повторно; проверять через `pg_locks`/`pg_backend_pid()` и успешность запроса); обновить `SchedulerLease.heartbeat_at` CAS `WHERE owner_instance_id=? AND fencing_token=? AND status='ACTIVE'`.
   - SQLite: проверить, что fd открыт и OS lock удерживается; прочитать row и сверить `owner_instance_id/fencing_token/status`; обновить `heartbeat_at` CAS.
2. **Успех:** `lease_state=HELD`, ошибок нет.
3. **Первая ошибка:** состояние `SUSPECTED` немедленно (новые действия/циклы/записи запрещены), один retry через 2 с.
4. **Retry успешен:** вернуться в `HELD`; цикл может продолжить только если он ещё не начал новую критическую секцию. Уже начатая секция проверяет lease перед следующей записью.
5. **Обе попытки неуспешны:** `lease_lost` с `reason_code` (`connection_lost`, `lock_lost`, `fencing_mismatch`, `timeout`, `row_mismatch`, `backend_unavailable`). Keeper завершает работу, scheduler main loop получает событие и прекращает новые циклы/действия. Автоматический reconnect/reacquire запрещён.

### 3.3. Реакции на потерю

| Событие | Реакция |
|---|---|
| PostgreSQL connection closed/network error/timeout | Сразу `SUSPECTED`, затем `lease_lost` после retry; не переподключаться автоматически; закрыть старый connection; scheduler fail-stop. |
| PostgreSQL backend terminated (`pg_terminate_backend`) | Query/keeper получает ошибку; `lease_lost`; authority lock освобождён PostgreSQL; state снаружи — `UNKNOWN`/`STALE` по resolver. |
| Advisory lock не удерживается/не подтверждается | Немедленный `lease_lost`; не пытаться повторно захватить в этом процессе/цикле; только новый явный Start после `STOPPED`. |
| `fencing_token`/`owner_instance_id` в row не совпадает с handle | Немедленный `lease_lost(fencing_mismatch)`; не писать heartbeat/row; закрыть соединение. |
| SQLite fd/OS lock потерян или файл заменён | Немедленный `lease_lost`; не продолжать цикл; не открывать новый lock автоматически. |
| Row update CAS вернул 0 строк | `lease_lost(row_mismatch)`; чужую row не перезаписывать. |
| DB/backend недоступен при `probe()` | `authority_available=false` → effective state `UNKNOWN`, Start запрещён. |

**Главное правило:** если keeper не может доказать владение lease, новые действия запрещены. Текущий уже начатый внешний вызов не откатывается, но его результат не сохраняется и новые вызовы не запускаются.

---

## 4. Process identity

### 4.1. Состав identity

| Поле | Формат | Обязательность |
|---|---|---|
| `instance_id` | UUID4 lowercase string (36) | Обязателен для любого нового запуска; генерируется launcher/процессом; не переиспользуется. |
| `fencing_token` | bigint | Выдаётся lease backend; обязателен. |
| `pid` | int | Обязателен для local/worker; `null` для Docker. |
| `process_identity` | `win:filetime:<int64>` или `linux:<boot_id>:<starttime_ticks>` | Обязателен для local/worker; `null` для Docker. |
| `process_started_at` | UTC RFC3339, микросекунды (`2026-12-25T01:02:03.123456+00:00`) | Обязателен для local/worker; только отображение/диагностика. |
| `host_id` | `win:<MachineGuid lowercase>` или `linux:<machine-id lowercase>` | Обязателен для local/worker; при недоступности identity → `UNKNOWN` (fallback на hostname запрещён). |
| `boot_id` | Linux: `linux-boot:<boot_id>`; Windows: `win-boot:<boot_utc_seconds>` при вычислении | Linux обязателен; Windows — дополнительный, если доступен. |
| `source` | `in_app / worker / docker` | Обязателен. |
| `owner_type` | `local / managed_worker / external_worker / docker` | Обязателен. |
| `enrollment_version` | `scheduler-safety-v1` | Обязателен для новых запусков; отсутствие = legacy. |

### 4.2. Windows

- **Получение identity процесса:** WinAPI через stdlib `ctypes`: `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)`, затем `GetProcessTimes` (creation `FILETIME`) и `GetExitCodeProcess`.
- `process_identity` = `win:filetime:<decimal int64>` — creation `FILETIME` без потери точности (100 нс от 1601 UTC). Это canonical token для сравнения.
- `process_started_at` = пересчёт FILETIME в UTC RFC3339 с микросекундами; используется только для отображения.
- `host_id` = `win:<MachineGuid>` из `HKLM\SOFTWARE\Microsoft\Cryptography\MachineGuid` (lowercase). Если ключ недоступен/не читается → `host_id=null`, process identity `UNKNOWN`; использовать hostname как замену нельзя.
- `boot_id` (если доступен) = `win-boot:<boot_time_utc>` (секунды), вычисленный из системного времени и `GetTickCount64`; не является заменой `process_identity`.

**Классификация Windows probe:**

| Условие | Результат |
|---|---|
| `OpenProcess` успешен, процесс active (`GetExitCodeProcess == STILL_ACTIVE`), creation FILETIME совпал с expected | `ALIVE` |
| `OpenProcess` успешен, creation FILETIME не совпал (PID reuse) | `DEAD/identity_mismatch`; чужой процесс не убивать |
| `OpenProcess` успешен, процесс завершён (`GetExitCodeProcess != STILL_ACTIVE`) | `DEAD/exited` |
| `OpenProcess` вернул `null` + `ERROR_INVALID_PARAMETER` (нет такого PID) | `DEAD/no_such_process` |
| `OpenProcess` `ERROR_ACCESS_DENIED` | `UNKNOWN/permission_denied` |
| `GetProcessTimes`/`GetExitCodeProcess` ошибка, timeout, любой другой OS error | `UNKNOWN` |
| `tasklist` fallback: returncode != 0, timeout, отсутствие tool, пустой/локализованный нечитаемый вывод | `UNKNOWN` (никогда не `DEAD`) |
| ожидаемый `process_identity` отсутствует/невалиден | `UNKNOWN/identity_unverified` |

### 4.3. Linux

- **Identity процесса:** `host_id` из `/etc/machine-id` (lowercase; fallback `/var/lib/dbus/machine-id` только если main отсутствует); `boot_id` из `/proc/sys/kernel/random/boot_id`; `starttime` — поле 22 `/proc/<pid>/stat` (целое число тиков после загрузки; парсить после последней `)` в строке, т.к. `comm` может содержать пробелы/скобки).
- `process_identity` = `linux:<boot_id>:<starttime_ticks>`.
- `process_started_at` = UTC RFC3339 (микросекунды) для отображения; вычисляется из boot time/starttime, но не используется как authoritative identity.
- `host_id` = `linux:<machine-id>`; если machine-id/boot_id недоступны → `UNKNOWN`.

**Классификация Linux probe:**

| Условие | Результат |
|---|---|
| `/proc/<pid>/stat` успешно прочитан, state != `Z`, starttime/boot_id совпали | `ALIVE` |
| `/proc/<pid>/stat` state `Z` (zombie) | `DEAD/zombie` (не активный scheduler; не убивать) |
| `ProcessLookupError`/`ENOENT` при проверке PID/stat | `DEAD/no_such_process` |
| starttime/boot_id не совпали (PID reuse/другая загрузка) | `DEAD/identity_mismatch` |
| `PermissionError`/`EACCES` | `UNKNOWN/permission_denied` |
| `/proc` недоступен, parse error, timeout, прочие `OSError` | `UNKNOWN` |
| отсутствие `boot_id`/`machine-id`/starttime | `UNKNOWN/identity_unverified` |

### 4.4. Формат времени, host_id и погрешность

- `process_started_at` и все lease/heartbeat timestamps — UTC RFC3339 с микросекундами (`...+00:00`); хранение в БД — aware UTC datetime.
- **Допустимая погрешность сравнения identity: 0.** Canonical `process_identity` должен совпадать точно (Windows FILETIME int64 / Linux boot_id+starttime ticks). Никакой допуск по времени не используется для решения `ALIVE`.
- `process_started_at` не участвует в решении `ALIVE`; расхождение отображаемого времени (округление/часовой пояс) не должно влиять на identity.
- `host_id` обязателен для локальной проверки процесса. Если `host_id` владельца из lease/heartbeat не совпадает с `host_id` проверяющего web-процесса (multi-host/PostgreSQL), локальный `ProcessInspector` не может подтвердить процесс: `process_state=UNKNOWN` (кроме Docker policy `N/A`). Для multi-host worker без доверенного remote-probe effective state = `UNKNOWN`, не `RUNNING`.
- Docker: `pid=null`, `process_identity=null`, `process_started_at=null`, `host_id` — identity контейнера (например, `docker:<container_id>` или container machine-id), `process_state=N/A`.

### 4.5. DEAD vs UNKNOWN

- **DEAD** — только успешная OS-проверка: процесса с данным PID нет, либо процесс завершён/zombie, либо PID существует, но canonical identity не совпадает (старый экземпляр исчез, PID переиспользован). DEAD не даёт права kill чужого процесса.
- **UNKNOWN** — проверка не дала достоверного результата: permission denied, timeout, tool/API недоступен, `/proc`/registry недоступен, parse error, отсутствует expected identity/host_id/boot_id, host mismatch, противоречивые данные, ошибка backend.
- **N/A** — Docker/контейнер по policy D3; не превращается в DEAD.
- Никакой error/timeout/permission denied никогда не сворачивается в DEAD/STOPPED.

### 4.6. Защита от PID reuse

1. `instance_id` различает запуски; новый запуск всегда получает новый UUID.
2. `process_identity` сверяет конкретный экземпляр процесса, а не только PID.
3. При PID reuse (тот же PID, другой FILETIME/starttime/boot_id) старый экземпляр считается `DEAD/identity_mismatch`; новый чужой процесс не получает ownership и никогда не убивается.
4. `stop_worker`/managed stop разрешён только при совпадении `instance_id`, PID, `process_identity`, `source/owner` и reservation/launch/lease; иначе отказ без kill.
5. `fencing_token` дополнительно запрещает старому экземпляру писать после потери authority.

### 4.7. Альтернативы и последствия D2/D6

| Альтернатива | Решение |
|---|---|
| Сравнивать только PID | Отклонено: PID reuse, ложный ALIVE, риск kill чужого процесса. |
| Использовать Python `started_at` как identity | Отклонено: wall clock, не creation time процесса; после рестарта/смены часов возможно ложное совпадение. |
| Сравнивать `process_started_at` с допуском ±1–2 с как identity | Отклонено для решения; допуск 0 по canonical token. Timestamp только для отображения. |
| Парсить `tasklist` как основной механизм | Отклонено: локализация, ошибки/пустой вывод, нет надёжного различения timeout/DEAD. Допустим только fallback с `UNKNOWN` при любой неопределённости. |
| Считать hostname достаточным `host_id` | Отклонено: коллизии/переименования; при недоступности MachineGuid/machine-id — `UNKNOWN`. |

**Последствия:** для Windows нужен ctypes/WinAPI (без обязательной новой зависимости); для Linux — `/proc` и `/etc/machine-id`; в multi-host без remote-probe process state `UNKNOWN`; Docker требует отдельной policy D3.

---

## 5. Enrollment и legacy

### 5.1. Проверяемый критерий enrollment для каждого launch-канала

Канал считается enrolled только если одновременно выполнены: (a) код канала проходит через `SchedulerGuard.acquire_start`/`acquire_or_redeem` до первого scheduler-действия; (b) удерживает authority до конца жизни; (c) записывает `enrollment_version`/identity; (d) проверен в S3; (e) развёрнутая версия содержит этот код.

| Канал | Критерий enrollment | Что должно быть доказано в S3 |
|---|---|---|
| Local in-process (`RuntimeServiceManager.start_loop`) | До старта потока — guard checkpoint + singleton mutex + shared authority; `release` при stop/exit. | Второй local loop при активном lease получает отказ; lease освобождается при stop; `_state` не является authority. |
| UI managed worker (`spawn_worker`/`run_scheduler`) | Launcher создаёт `RESERVED` с `instance_id` через launch lock; child захватывает authority и переводит row в `ACTIVE` до первого цикла; heartbeat/launch содержат identity. | Два параллельных spawn → одна reservation/один launch; child без lease не выполняет цикл; stale heartbeat не пропускает второй spawn. |
| `scripts/start_dev.ps1` | Скрипт запускает только `manage.py run_scheduler`; сам не обходит guard; ошибка acquire видна как non-zero/сообщение. | Запуск при занятом lease не создаёт второй scheduler; скрипт не трогает чужой процесс. |
| Manual CLI (`manage.py run_scheduler`) | `run_scheduler` и `--once` вызывают guard до любого job/цикла; `finally` release; при отказе exit non-zero. | Ручной запуск при active/stale/unknown lease отклоняется; `--once` не выполняет цикл без lease. |
| Docker scheduler | Только `DB_ENGINE=postgres`, `NAUTILUS_SCHEDULER_SOURCE=docker`, `PostgresAdvisoryLease`; guard до APScheduler; `process_state=N/A`. | Docker+SQLite отклонён; host+Docker с одной PG — один владелец; UI stop не вызывает kill. |
| Legacy `ensure_scheduler_running` | Если сохраняется — только через тот же guard/lease; прямых обходов нет. | Тест: вызов не стартует при busy/stale/unknown lease. |
| Любой иной production-path | Должен быть найден инвентаризацией S2 и либо переведён на guard, либо признан не-scheduler; иначе enrollment неполный. | Статический тест/инвентаризация: нет production-запуска scheduler в обход guard. |

**Важно:** `run_market_data_scheduler` — внутренняя функция цикла; lease захватывается внешним enrolled entrypoint. Прямой production-вызов в обход guard считается un-enrolled и блокирует включение `enrollment_complete`.

### 5.2. `enrollment_complete`: кто, когда, на основании чего

- **Кто включает:** только оператор/администратор развёртывания, изменяя deployment-конфигурацию/окружение; не пользователь UI, не API, не автоматический таймер.
- **Параметр:** `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE` (будущая настройка; в S2.2 не добавляется). Допустимые истинные значения: `1`/`true` (case-insensitive); отсутствие/пустое/`0`/`false` → `false`. Значение по умолчанию — `false`.
- **Факты для включения (все обязательны):**
  1. Развёрнутый build содержит lease-aware guard во всех каналах §5.1 и `enrollment_version=scheduler-safety-v1`.
  2. Все legacy scheduler-процессы остановлены штатным способом; подтверждено отсутствие процессов и старых скриптов/образов, способных запускать scheduler без lease.
  3. `SystemHeartbeat` не содержит свежего/устаревшего heartbeat от legacy-процесса без identity/lease; старые heartbeat/launch очищены или переведены в stopped/архив оператором.
  4. Shared lease backend доступен; `probe()` успешен; authority lock свободен; нет `RESERVED`/orphaned active owner, требующего reconciliation.
  5. Deployment topology соответствует policy: SQLite — только single-host, без Docker; PostgreSQL — один canonical DB/lease-домен, нет независимого второго deployment с scheduler; PgBouncer transaction pooling исключён.
  6. Оператор зафиксировал результат проверки в runbook/логе rollout (вне приложения).
- **Автоматическая проверка кода** может проверить п.1/4/5 частично и всегда обязана дополнительно обнаруживать legacy evidence. Она **не может** доказать отсутствие старого скрипта/образа/процесса вне репозитория — это эксплуатационное предположение.
- Если флаг `false` или отсутствует: resolver **никогда** не возвращает `STOPPED` по отсутствию lease; состояние `UNKNOWN(enrollment_incomplete)` (или `STALE/UNKNOWN(legacy_no_lease)` при legacy evidence); Start запрещён.

### 5.3. Legacy evidence detector

Legacy evidence = любой из фактов (независимо от возраста heartbeat):

1. `SystemHeartbeat(name='market_data_scheduler')` существует и не содержит валидных `enrollment_version`, `instance_id`, `fencing_token`, `source`/`owner_type`, соответствующих текущей `SchedulerLease`/authority; либо его `lease_backend` не совпадает с текущим backend.
2. `memory/scheduler_worker.json` существует и не соответствует активной lease/launch reservation по `instance_id`/PID/identity; включает stale/corrupt/просроченный launch-файл.
3. PID из heartbeat/launch-файла/lease row при `ProcessProbe` = `ALIVE` или `UNKNOWN`, но не подтверждён действующей authority/identity (legacy worker или неопределённость).
4. `SchedulerLease.status='RESERVED'` с истёкшим `reserved_until` или launch-файл в состоянии `STARTING` без подтверждённого child.
5. Любой старый worker/local/docker, пишущий heartbeat без lease-полей (включая `source='docker'`, `in_app`, `worker`).

Правила:
- любой legacy evidence → `UNKNOWN`/`STALE` (`reason_code=legacy_no_lease`), `can_start=false`; **никогда** не `STOPPED` и не `RUNNING`;
- legacy-процесс не убивается через новый UI/`stop_worker` (нет доказанной identity/ownership);
- legacy evidence снимается только подтверждённой остановкой/очисткой оператором + успешным `probe()` + отсутствием процесса; после этого и при `enrollment_complete=true` возможен `STOPPED`.

### 5.4. Migration sequence

1. **Подготовка:** зафиксировать runbook; убедиться, что известны все каналы запуска; остановить legacy scheduler во всех средах (включая Docker/manual/start_dev/UI-managed worker) штатными средствами вне приложения; не запускать новый scheduler, пока идёт очистка.
2. **Очистка legacy:** подтвердить отсутствие процессов; очистить/архивировать legacy heartbeat и `memory/scheduler_worker.json` (только после подтверждения остановки); проверить отсутствие `RESERVED`/orphan-записей. Факт очистки — операционный лог.
3. **Развёртывание lease-aware кода:** все каналы одновременно получают guard/identity/process probe; `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE=false`. Во время окна Start запрещён; старые скрипты/образы должны быть заменены/недоступны.
4. **Проверка enrolment:** выполнить S3-приёмочные тесты на изолированной среде и deployment check: каждый канал упирается в guard; lease backend доступен; probe свободен; legacy detector чист; topology policy соблюдена.
5. **Включение:** оператор выставляет `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE=true` только после фактов §5.2. С этого момента отсутствие authority lock + все safety-предикаты впервые может дать достоверный `STOPPED`. Первый явный Start создаёт `ACTIVE` с новым `fencing_token` и только затем цикл.
6. **Rollback:** если нужно вернуться на старый код — сначала остановить новый scheduler и убедиться в освобождении lease/процессов; выключить флаг; только затем разворачивать старый код. Одновременный запуск старого и нового scheduler запрещён. Старые lease-записи/row очищаются/маркируются оператором; resolver при любом legacy evidence — fail-closed.

### 5.5. Когда STOPPED впервые считается достоверным

`STOPPED` допустим только при одновременном выполнении всех условий:

1. `enrollment_complete=true` и все каналы §5.1 enrolled в один lease-домен;
2. `probe.authority_available=true` и `probe.lock_held=false`;
3. нет `RESERVED` с валидным/истёкшим reservation без reconciliation;
4. нет legacy evidence;
5. heartbeat `MISSING` или `STALE` (не `FRESH`); если heartbeat есть — его identity согласуется с row/прошлым владельцем или отсутствует;
6. process state для последнего owner (если он известен) — `DEAD` подтверждённо, либо owner отсутствует; `UNKNOWN`/`ALIVE` запрещают STOPPED;
7. нет local/external active owner и нет `CONFLICT`;
8. deployment policy не mismatch; backend доступен.

Во всех остальных случаях — `UNKNOWN`, `STALE` или `CONFLICT`; `STALE/UNKNOWN` никогда не превращаются в `STOPPED` по таймауту.

### 5.6. Альтернативы и последствия D4

| Альтернатива | Решение |
|---|---|
| Автоматически включать `enrollment_complete` после деплоя | Отклонено: нельзя технически доказать отсутствие старых скриптов/образов/процессов; ложный STOPPED опасен. |
| Считать STOPPED сразу при отсутствии lease-строки/свежего heartbeat | Отклонено: это исходный дефект; до enrolment и при legacy — только UNKNOWN/STALE. |
| Убивать legacy-процесс при обнаружении | Отклонено: нет identity/ownership; риск PID reuse и чужого процесса. |
| Разрешить старый канал параллельно с новым | Запрещено: нарушает single-scheduler invariant. |

---

## 6. Решения, риски и acceptance criteria

### 6.1. Реестр решений: выбранное значение, альтернативы, последствия

| Параметр | Выбрано | Альтернативы | Последствия |
|---|---|---|---|
| DB authority PostgreSQL | Session advisory lock `(1312900436, 1)` на dedicated connection | Transaction-scoped lock; TTL row; PgBouncer pooling | Нужен dedicated connection, запрет transaction pooling; lock автоматически освобождается при смерти сессии. |
| DB authority SQLite | OS lifetime lock `memory/scheduler_lease.lock` + in-process mutex | Только DB row/TTL; только SQLite transaction | Только local single-host/kernel; NFS/Docker запрещены; fd должен удерживаться всё время. |
| Lease row | Singleton `SchedulerLease`, статусы `RESERVED/ACTIVE/RELEASED`, `fencing_token` bigint | Без row (только lock); history table; TTL-only | Нужна миграция; row — наблюдаемость/identity/fencing, не authority. |
| Launch serialization | PostgreSQL `pg_advisory_xact_lock(..., 2)`; SQLite `BEGIN IMMEDIATE`+OS probe | Текущий file launch lock только | Требует общего cross-process механизма; reservation TTL 60 с. |
| Crash classification | Orphaned ACTIVE + DEAD + no legacy + enrolled → STOPPED; иначе UNKNOWN | Всегда UNKNOWN до ручного cleanup | После crash возможен STOPPED без ручного reaper, но только при строгих доказательствах; auto-restart всё равно запрещён. |
| Keeper | 15 с tick, 5 с timeout, 1 retry ×2 с, fail-stop после неуспешного tick | Бесконечный retry; reconnect; 60 с tick | Быстрый fail-stop, но выше чувствительность к кратким сбоям; `SUSPECTED` блокирует новые действия. |
| Windows identity | WinAPI ctypes + FILETIME `win:filetime:<int64>` | `tasklist`, Python `started_at`, timestamp tolerance | Нет парсинга локализованного вывода; нужен ctypes; fallback только UNKNOWN. |
| Linux identity | `/proc/<pid>/stat` starttime + boot_id + machine-id | только PID; только `os.kill`; только timestamp | Точная identity без PID reuse; `/proc` обязателен; permission error → UNKNOWN. |
| Time/tolerance | UTC RFC3339 µs для отображения; identity exact (0 tolerance) | ±1–2 с для timestamp | Исключает ложный ALIVE; timestamp нельзя использовать как identity. |
| Docker policy | PG canonical DB, `process_state=N/A`, `RUNNING=FRESH+active lease`, UI stop запрещён | Docker с SQLite; file lock между host/container | Требует PostgreSQL и deployment guard; host+Docker только через one canonical DB. |
| Enrollment | Явный операторский env-флаг, default false + legacy detector | Авто-включение; отсутствие флага | Контролируемый rollout; требует runbook; старые каналы должны быть реально остановлены. |
| API meaning | `running=state==RUNNING`; `active` для RUNNING/STALE/CONFLICT; additive fields | Оставить local-only `running` | Меняет семантику legacy `running` в services; клиенты обновляются в S4/S5, старые ключи сохраняются. |
| Fencing DB | `FencedUnitOfWork` в одной транзакции с проверкой token (PG); SQLite row-CAS + fd check | Только pre-call check | Для multi-statement/внешних действий остаётся окно; см. §2.3. |

### 6.2. Технически проверяемые решения vs эксплуатационные предположения

**Технически проверяемо в S3 (mocked/isolated):**

- атомарность acquire/reserve/release, singleton row, монотонность `fencing_token`;
- отсутствие второго владельца при параллельных acquire (PostgreSQL multi-process/SQLite same-host);
- освобождение authority при смерти процесса/сессии/OS lock;
- orphaned `ACTIVE` не даёт RUNNING; классификация STOPPED/UNKNOWN по таблице;
- keeper timeout/connection loss/backend termination/fencing mismatch → `SUSPECTED`/`lease_lost` и отсутствие новых циклов;
- Windows/Linux process probe во всех ветках ALIVE/DEAD/UNKNOWN/N/A, permission denied, timeout, tool unavailable, zombie, PID reuse;
- fencing token rejection при stale write/row CAS; отсутствие записи после `lease_lost`;
- enrollment false / legacy evidence блокируют STOPPED и Start;
- server/API contract (S4) и отсутствие изменений констант расписания/бизнес-цикла.

**Эксплуатационные предположения (не доказываются только тестами кода):**

- в production нет старых скриптов/образов/ручных процессов, способных запускать scheduler без lease;
- оператор действительно остановил legacy-процессы и очистил heartbeat/launch;
- все хосты/контейнеры используют одну canonical PostgreSQL DB (или разрешённый single-host SQLite профиль);
- PgBouncer transaction pooling не используется для dedicated scheduler connection;
- у процесса достаточно прав для чтения registry/MachineGuid, `/proc`, machine-id, `pg_locks`; при недостатке прав система уходит в UNKNOWN (fail-closed), а не деградирует до DEAD;
- deployment guard для запрета смешанных топологий применён и поддержан в эксплуатации;
- сетевые/биржевые/LLM-побочные эффекты после отправки запроса не могут быть атомарно отменены; оператор принимает остаточный риск и процедуру reconciliation.

### 6.3. Acceptance criteria для S3

**Группа A — Lease/schema/authority:**

- A1. Два параллельных direct acquire (PostgreSQL threads/processes; SQLite same-host) → ровно один `ACTIVE`/один владелец; второй получает отказ до создания процесса.
- A2. `SchedulerLease` singleton; `fencing_token` строго растёт на каждом новом acquire/reservation; не уменьшается; старый token отвергается.
- A3. `RESERVED` блокирует второй acquire; child takeover переводит только matching reservation в `ACTIVE`; чужой/просроченный reservation отклоняется без запуска цикла.
- A4. Kill/close dedicated connection/OS lock → authority освобождается; row `ACTIVE` классифицируется как orphaned, не RUNNING.
- A5. Orphan + process DEAD + heartbeat STALE/MISSING + no legacy + enrolled + probe ok → STOPPED; любой из отрицательных факторов (ALIVE/UNKNOWN/FRESH/legacy/enrollment incomplete/probe error) → UNKNOWN/STALE.
- A6. Release CAS не перезаписывает чужую row; 0 rows → `lease_lost`; при ошибке release authority освобождается закрытием соединения, row не становится доказательством жизни.
- A7. SQLite NFS/SMB/Docker mode и PostgreSQL mismatch → deployment guard отказ/UNKNOWN; PG host+Docker с одной DB → один победитель.

**Группа B — Fencing/keeper:**

- B1. Каждая DB-запись из inventory §2.2 при `lease_lost`/stale token не выполняется; проверка токена выполняется в транзакции (PG) / по fd+row (SQLite).
- B2. Keeper: успешные 15-секундные циклы; первая ошибка → SUSPECTED (новые действия запрещены), retry через 2 с; повторная ошибка → `lease_lost`, без auto-reconnect/reacquire.
- B3. `pg_terminate_backend`/network drop/lock loss/fencing mismatch → fail-stop, новые циклы/внешние вызовы не стартуют, результаты in-flight не сохраняются.
- B4. `SystemHeartbeat` не пишется при `lease_lost`; heartbeat не используется как authority.
- B5. On-chain daemon thread / любые background threads scheduler-контура проверяют lease до сетевого вызова/записи файла; без lease не пишут; тест на поток, переживший конец цикла.
- B6. Inventory внешних эффектов подтверждает pre-call/post-check; для LIVE-ордеров/Telegram/LLM/RSS тесты подтверждают отсутствие новых вызовов после `lease_lost` и документируют неотменяемость уже начатых.

**Группа C — Process identity:**

- C1. Windows mock: ALIVE с совпавшим FILETIME; DEAD/no_such_process; DEAD/exited; PID reuse → DEAD/identity_mismatch; `ERROR_ACCESS_DENIED` → UNKNOWN; `GetProcessTimes`/`GetExitCodeProcess` error/timeout → UNKNOWN; `tasklist` fallback non-zero/empty/localized/timeout/tool missing → UNKNOWN; отсутствие expected identity → UNKNOWN.
- C2. Linux mock: ALIVE; zombie → DEAD; ENOENT → DEAD; EACCES → UNKNOWN; parse error/missing /proc → UNKNOWN; starttime mismatch/boot_id mismatch → DEAD/identity_mismatch; missing machine-id/boot_id → UNKNOWN.
- C3. Canonical token сравнение exact (0 tolerance); timestamp не влияет на ALIVE; host mismatch → UNKNOWN (кроме Docker N/A).
- C4. `stop_worker`/managed stop не вызывает kill при UNKNOWN, DEAD, PID reuse, host mismatch, несовпадении instance/pid/identity; при STALE+ALIVE+полном ownership+confirm разрешён только managed stop.
- C5. Managed handshake: launcher reservation → child identity/lease ACTIVE; разрыв до handshake не даёт RUNNING; повторный spawn не создаёт второй worker.

**Группа D — Enrollment/legacy/API/regression:**

- D1. `enrollment_complete=false` → STOPPED запрещён даже при пустом heartbeat/свободном lease; state UNKNOWN(enrollment_incomplete).
- D2. Любой legacy evidence (heartbeat без полей, launch-файл, живой/UNKNOWN legacy PID, expired RESERVED) → UNKNOWN/STALE `legacy_no_lease`; Start запрещён; UI не убивает legacy.
- D3. После подтверждённой очистки legacy и `enrollment_complete=true` + все предикаты §5.5 → впервые STOPPED; явный Start разрешён и создаёт новый fencing token.
- D4. Все launch-каналы §5.1 при занятом/неопределённом lease не создают второй scheduler; `--once` без lease не выполняет цикл.
- D5. Docker: PG+shared lease → `process_state=N/A`; только FRESH+active lease даёт RUNNING; SQLite/Docker mismatch отклонён; UI stop невозможен; host+Docker one winner.
- D6. API (S4): старые ключи сохранены; `state/running/active/local/external/owner/process_state/heartbeat_state/reason_code/can_*` согласованы в обоих endpoint; `running == (state == RUNNING)`; тесты всех 5 состояний.
- D7. Regression: 15-минутный heartbeat-порог, интервалы/расписания APScheduler, бизнес-задачи scheduler, стратегии, scoring, торговые/сигнальные правила и БД-схемы вне согласованной lease-миграции не изменены.

### 6.4. Оставшиеся неизвестные / открытые для S2

1. Утверждение факта и параметров миграции `SchedulerLease` (Django-версия/синтаксис check constraints, имя таблицы/приложения) — только отдельным решением перед S2.
2. Фактическая deployment-топология: один ли хост у web/worker; используется ли PgBouncer transaction pooling; кто имеет права на `pg_locks`; доступны ли MachineGuid/machine-id/boot_id в production-контейнерах/службах.
3. Наличие remote/multi-host worker без локального process probe: по текущему контракту такой worker не может быть RUNNING (будет UNKNOWN) без отдельного доверенного probe-компонента; нужно подтвердить, что это приемлемо или согласовать remote probe.
4. Полный перечень production-вызовов `run_market_data_scheduler`/`start_loop`/`spawn_worker` вне известного inventory (включая внешние скрипты и старые образы) — эксплуатационная проверка перед enrollment.
5. Судьба фонового on-chain daemon thread: в S2 нужно либо привязать его к lease handle, либо запретить запуск из scheduler отдельным согласованным изменением; иначе требование fail-stop неполно.
6. Точный перечень DB-транзакций/методов, где `FencedUnitOfWork` применяется в S2, и допустимость частичной записи multi-row batch при fail-stop; бизнес-владелец должен подтвердить, что остановка цикла посреди batch безопасна и идемпотентна.
7. Остаточные неатомарные side effects (LIVE-ордера, двухногие carry-операции, Telegram, LLM, RSS/YouTube) — процедура reconciliation и допустимый уровень риска должны быть утверждены до S2.
8. Точное имя/место `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE` и способ его аудита в deployment (env/секрет/конфиг); в S2.2 настройка не добавляется.
9. Поведение при исчерпании/переполнении `fencing_token` (bigint) и политика хранения/очистки завершённых `RELEASED`/orphaned row — предлагается fail-closed и отсутствие авто-очистки истории.
10. Необходимость и формат отдельного аудита lease-событий (логи/таблица) — вне обязательного минимума S2.

---

## 7. Явно вне S2.2

- Никаких изменений исходных Safety Design/Decisions/S2.1.
- Никаких изменений Python-кода, шаблонов, API, БД, миграций, конфигурации, зависимостей и существующих незакоммиченных изменений.
- Никаких запусков/остановок scheduler или других процессов.
- Никаких тестов/миграций, меняющих рабочее окружение; коммит не создаётся.
- S2 implementation, S3–S5, Task 10.1, задачи 11–12, Carry-оптимизация, LIQUIDITY_HUNTER, Capacity Hardening и торговая логика не начинаются.
