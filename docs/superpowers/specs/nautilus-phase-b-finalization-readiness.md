# NAUTILUS — PHASE B FINALIZATION READINESS REVIEW

**Дата:** 2026-12-27  
**Режим:** read-only (без восстановления SQLite, без migrations, без изменений `.env`, кода M5/M1–M4/B1/P13/DSR/B2-0, production DB, scheduler, LIVE и Git-операций).  
**Итоговый статус:** **PHASE B FINALIZATION READINESS REVIEW COMPLETE — G2 NOT PASSED — OPERATOR DECISIONS PENDING.**

---

## 1. SQLite recovery recommendation

### 1.1 Текущая `db.sqlite3`

- Размер: `1,571,999,744` байт.
- SHA-256: `f3d34663f01027f9f950df25ffa2983c1309950f7402f88d68838b2fdf944bc7`.
- mtime: `2026-12-26 23:59` (локальное время). Рядом присутствуют `db.sqlite3-shm` (32768 байт) и `db.sqlite3-wal` (0 байт).
- Read-only проверка (`file:db.sqlite3?mode=ro&immutable=1`):
  - `PRAGMA integrity_check` → ошибка `malformed database schema (strategies_strategy) - invalid rootpage`;
  - `PRAGMA foreign_key_check` и чтение метаданных таблиц → та же ошибка.
- Файл не открывается на уровне схемы; содержимое для сравнения изменений недоступно.

### 1.2 Проверенные резервные копии

Корень: `D:\qrconsult_backup\nautilus_scheduler_backups` (доступ через `../nautilus_scheduler_backups`). Найдены две `verified`-копии, обе с manifest:

| Копия | Label | Размер, байт | SHA-256 (факт = manifest) | integrity_check | foreign_key_check | Таблиц |
|---|---|---:|---|---|---:|---:|
| `scheduler_safety_backup_20261225T125648Z_eea56cd8` | `s4_5_pre_migration` | 1,570,471,936 | `2aef36a4a9ce0c90a6afd6c60dc95f2952d19552ab3eb181182f091413cdb949` | ok | 0 | 67 |
| `scheduler_safety_backup_20261225T212656Z_595fe05e` | `s4_6_pre_cleanup_migration` | 1,571,041,280 | `e77100eb56c371d4e18e92f78f777c303919d81cbff06b2a95b626bfb260bec1` | ok | 0 | 67 |

Обе копии проверены read-only (`mode=ro&immutable=1`), содержат 114 записей `django_migrations`, 1 пользователя, 2 аккаунта, 1839 `BacktestResult`. Схема обеих копий: `strategies` до `0016_signalvalidation`, `core` только `0001_initial`.

Сравнение двух копий: набор таблиц одинаковый (67). Более новая `s4_6` содержит больше строк в ряде таблиц (в том числе `market_data_*`, `decision_*`, `execution_tradeproposal`), то есть является более поздним состоянием.

Дополнительно найдены более старые SQLite-снимки от 2026-12-22/23 (без manifest и без verified-статуса); они старше и не рекомендуются как основной кандидат.

### 1.3 Совместимость и риск восстановления

- Обе verified-копии созданы **до** B1/B2-миграций. В них отсутствуют таблицы B1/B2 (`StrategyVersion`, `Portfolio`, `PortfolioMembership`, `PortfolioEvent`, `StrategyReturnObservation`).
- Для работы с текущим кодом после восстановления потребуется применить 13 миграций: `strategies` `0017`–`0029` (кроме отсутствующего файла `0022`) и `core` `0002_schedulerlease`. Это отдельное решение и отдельная авторизация; миграции `0027`/`0028` имеют задокументированные ограничения на заполненных таблицах (A-1/A-2).
- Восстановление откатит БД к состоянию на `2026-12-25T21:26:56Z`. Все изменения после этого момента отсутствуют в копии; их объём определить нельзя, так как текущая БД нечитаема. Размер текущего файла больше `s4_6` на 957,464 байт.

### 1.4 Рекомендация

**Рекомендуемый кандидат — только `scheduler_safety_backup_20261225T212656Z_595fe05e` (label `s4_6_pre_cleanup_migration`)**:

- это более свежая verified-копия;
- фактический SHA-256 и размер совпадают с manifest;
- `integrity_check=ok`, `foreign_key_check=0`;
- содержит больше актуальных данных, чем `s4_5`.

**Восстановление не выполнять автоматически.** Перед любым восстановлением требуется явное решение оператора:

1. Остановить всех возможных писателей БД.
2. Сохранить повреждённую `db.sqlite3` и sidecar-файлы как объект forensic-расследования; не удалять и не перезаписывать их.
3. Зафиксировать допустимость потери данных после `2026-12-25T21:26:56Z` (либо сначала рассмотреть отдельный forensic-план извлечения более новых данных).
4. Восстанавливать проверенную копию только по утверждённой процедуре; после восстановления — read-only `integrity_check`, затем отдельно решить вопрос применения ожидающих миграций `0017`–`0029` и `core.0002` с предварительными проверками A-1/A-2.

---

## 2. PostgreSQL verification results

Проверка доступности инфраструктуры:

- Docker CLI: `29.5.2` установлен, но daemon недоступен: `failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine`.
- PostgreSQL tools: `psql`, `pg_isready`, `initdb`, `postgres` не найдены.
- `POSTGRES_*` / `SCHEDULER_SAFETY_TEST_POSTGRES_DSN` в окружении отсутствуют.
- Запуск/изменение существующих контейнеров (включая SpannerCG) не выполнялись.

**Результат: NOT RUN / NOT VERIFIED** для всех PostgreSQL-проверок:

- M5-2B tests — **NOT RUN**;
- B2-0 … B2-6 regressions — **NOT RUN**;
- B1 / DSR / P13 regressions — **NOT RUN**;
- PAPER-1 — **NOT RUN**;
- Portfolio UI tests — **NOT RUN**;
- migration consistency checks — **NOT RUN**.

SQLite/изолированные проверки (для справки, не заменяют PostgreSQL):

- `python manage.py check` на изолированной временной БД: `System check identified no issues (0 silenced).`
- `python manage.py makemigrations --check --dry-run` на изолированной временной БД: `No changes detected.`

---

## 3. G2 status matrix (read-only audit)

| # | Критерий | Статус | Доказательства |
|---|---|---|---|
| G2.1 | Migration chain; 4 B2-таблицы; B1/P13 diff пуст | **PASS** (note) | Миграции `0021` (`StrategyReturnObservation`), `0024` (`Portfolio`, `PortfolioMembership`, `PortfolioEvent`), `0025`–`0029` (drift/constraints/triggers) образуют валидную линейную цепочку: `0021 → 0023 → 0024 → 0025 → 0026 → 0027 → 0028 → 0029`; `0023` зависит от `0021`. Файла `0022` нет — это нумерационный разрыв, не разрыв зависимостей; создание тестовой БД из миграций проходит. `git diff` для `apps/strategies/dsr.py`, `gate.py`, `math_audit.py` против HEAD пуст. |
| G2.2 | Uniqueness + PROTECT | **PASS** (service-level C-10 per D-G2-1) | В `PortfolioMembership`: `unique_portfolio_strategy_version` на `(portfolio, strategy_version)`, FK `portfolio` и `strategy_version` — `PROTECT`, `ck_membership_weight_range` (`0 < weight_pct <= 100`). Сервисное правило C-10 (`_check_uniqueness`) запрещает две версии одной `Strategy` в одном портфеле; `PortfolioService.allocate` использует его. `tests_b2_portfolio`: 24 OK; `tests_b2_6`: 20 OK (skipped=1 PostgreSQL-only concurrency). Ограничение D-G2-1 (нет DB `uq_portfolio_strategy`, raw SQL вне scope) принято оператором. |
| G2.3 | ResearchGate / DSR: P13 через `_evaluate_linked_evidence`, без `settings`/`expected_trials` в API | **PASS** | `PortfolioService.allocate(portfolio, versions, method, *, actor=None)` не принимает `settings`/`expected_trials`; для каждого участника вызывает `StrategyLifecycleService._evaluate_linked_evidence(version)`; lifecycle использует `SystemGlobalSettings.get_settings()` и `effective_dsr()` по умолчанию. C-08/C-09 тесты в `tests_b2_6` (low DSR, wrong trials, 0.9499 reject / 0.9500 pass) — OK. |
| G2.4 | M1–M5 availability | **PARTIAL** | M1–M4 доступны через `PortfolioService.AVAILABLE_METHODS = ('M1','M2','M3','M4')`; `tests_b2_3` (M1): 26 OK, `tests_b2_4` (M2): 15 OK, `tests_b2_5` (M3+M4): 12 OK. M5-2B standalone реализован в `apps/strategies/portfolio_m5.py` (`m5_weights_from_versions`, `M5Result`), `tests_m5_2b`: 32 OK. Но `PortfolioService` явно отклоняет M5; интеграция/reoptimization не авторизованы, B2-7 не начат. Пятиметодный движок не operational end-to-end. |
| G2.5 | Composition constraints C-01…C-07, без clipping | **PASS** | `portfolio_alloc.py`: `CONST_WEIGHT_MIN=0.05`, `CORRELATION_THRESHOLD=0.70`, `LOOKBACK_BARS=720`, `MIN_COMMON_OBSERVATIONS=30`; валидаторы `validate_weight_bounds`, `validate_weight_sum`, `validate_participant_count`, `validate_versions_correlation`, `ensure_correlation_allowed`; нарушения бросают `ConstraintViolationError`, clipping не применяется. Покрытие: `tests_b2_3` 26 OK, `tests_b2_4` 15 OK, `tests_b2_5` 12 OK; M5 отдельно проверяет неуменьшение/неклиппинг границ (32 OK). |
| G2.6 | Correlation and observation windows | **PASS** (M5 standalone) | B2-0 `StrategyReturnObservation` с provenance и append-only; окно последних 720 наблюдений, inner join по точному UTC timestamp, минимум 30 общих наблюдений; fail-closed на `<30`, NaN/inf, нулевой дисперсии, дубликатах timestamp, singular covariance (M5). Покрытие: `tests_b2_3` (C-06/C-07, границы r), `tests_m5_2b` (721-строка/tie/duplicate/pairs, 32 OK), `tests_b2_6` (service correlation). M5 проверен только standalone; сервисная доступность M5 относится к G2.4. |
| G2.7 | P13/DSR invariants | **PASS** | `TRIALS_MULTIPLICITY = 776` (`apps/strategies/dsr.py:15`); `dsr_gate_threshold` в `apps` и `templates` не найден; `min_deflated_sharpe` остаётся в `SystemGlobalSettings` (порог 0.9500). `git diff` `dsr.py`/`gate.py`/`math_audit.py` против HEAD пуст. `tests_dsr`: 14 OK; `tests_math_audit`: 29 OK. |
| G2.8 | LIVE/execution/scheduler boundaries | **PASS** | В `portfolio_service.py`, `portfolio_alloc.py`, `portfolio_m5.py`, `portfolio_paper.py`, `portfolio_views.py` нет вызовов execution/order/scheduler/LIVE (только комментарии ограничений). `/portfolios/` — read-only страница; `POST /api/portfolios/allocate/` требует login + `strategies.add_portfolio` + `confirm=true`; PAPER API read-only без persistence и ордеров. `tests_paper_1`: 5 OK; `tests_portfolios`: 11 OK. В рабочем дереве есть несвязанные незакоммиченные scheduler-safety изменения — они не входят в B2 и не менялись в этом обзоре. |
| G2.9 | Migration reversibility | **PARTIAL** | Миграции имеют обратные операции (включая явные reverse-триггеры `0029`); `0021`/`0023` содержат no-op RunPython. Но зафиксированы ограничения: A-1 — reverse `0027` ограничен на заполненных таблицах; A-2 — перед `0028` на заполненной БД нужна предварительная проверка. Полная цепочка forward/reverse `0021`–`0029` в этом run не проверялась; PostgreSQL verification — NOT RUN. Историческая запись подтверждает проверку `0027`–`0029` на disposable PostgreSQL 16 ранее, но это не текущая проверка. |
| G2.10 | Regression and operator acceptance | **PARTIAL** | Регрессии на SQLite (тестовая БД): `apps.strategies` 427 OK (skipped=1); `apps.execution` 440 OK (skipped=1); focused per-suite: `tests_b2_portfolio` 24 OK, `tests_b2_3` 26 OK, `tests_b2_4` 15 OK, `tests_b2_5` 12 OK, `tests_b2_6` 20 OK (skipped=1), `tests_b1_lifecycle` 34 OK, `tests_dsr` 14 OK, `tests_math_audit` 29 OK, `tests_m5_2b` 32 OK, `tests_paper_1` 5 OK, `tests_portfolios` 11 OK. Формальная операторская приёмка G2 / подпись отсутствует; B2-7 не начат. PostgreSQL regression — NOT RUN. |

**Общий вывод по G2: NOT PASSED.** Причина — G2.4 (M5 не интегрирован в `PortfolioService`, пятиметодный движок не operational end-to-end) и незакрытые G2.9/G2.10 (частичная проверка обратимости, отсутствие формальной подписи, PostgreSQL-проверка не выполнена).

---

## 4. Оставшиеся технические блокеры

1. **Повреждённая локальная `db.sqlite3`** — схема не читается; требуется решение оператора о восстановлении из verified-копии (с потерей данных после `2026-12-25T21:26:56Z`) либо иной forensic-процедуре. Текущая БД также блокирует проверку миграций/данных на локальном SQLite.
2. **PostgreSQL verification не выполнена** — нет доступного disposable instance; все PostgreSQL-проверки (M5-2B, B2-0…B2-6, B1/DSR/P13, PAPER-1, Portfolio UI, migration consistency) имеют статус NOT RUN / NOT VERIFIED.
3. **M5 не интегрирован в `PortfolioService`** — standalone-модуль и тесты готовы, но сервис отклоняет M5; B2-7 и G2.4 не закрыты.
4. **Обратимость миграций не подтверждена полностью** — ограничения A-1/A-2 для `0027`/`0028`, полная цепочка reverse `0021`–`0029` не проверялась; нет текущей проверки на PostgreSQL.
5. **Нет производственного/проверенного набора B2-0 наблюдений** — обе доступные verified-копии созданы до B1/B2 и не содержат таблиц B1/B2; эквивалентная production-данные для `StrategyReturnObservation` в копиях отсутствуют. Это ограничивает data-level проверку G2.6 на реальных данных (Python/SQLite тесты проходят).
6. **Формальная операторская приёмка (G2 sign-off) отсутствует** — G2 остаётся NOT PASSED; B2-7 не начат.

---

## 5. Необходимые операторские решения

1. **SQLite recovery:** выбрать путь — восстановление из `s4_6_pre_cleanup_migration` (с принятой потерей записей после 2026-12-25T21:26:56Z) или отдельный forensic-план; утвердить процедуру сохранения повреждённого файла/sidecars и последующего восстановления. Восстановление само по себе не выполняется этим обзором.
2. **Миграции после восстановления:** отдельно решить вопрос применения ожидающих миграций `strategies 0017–0029` и `core.0002` к восстановленной БД (с учётом A-1/A-2 и предварительных проверок).
3. **PostgreSQL:** предоставить безопасный disposable PostgreSQL instance либо официально принять ограничение «PostgreSQL NOT VERIFIED» для Phase B.
4. **M5 / G2.4:** принять решение по интеграции M5-2B в `PortfolioService` (включая reoptimization/сервисный API и тесты) либо официально пересмотреть критерий G2.4; до этого G2.4 остаётся PARTIAL, G2 не может быть PASSED.
5. **G2.9:** принять задокументированные ограничения обратимости `0027`/`0028` либо потребовать полную проверку forward/reverse на disposable PostgreSQL.
6. **G2.10 / B2-7:** после закрытия технических пунктов — формально рассмотреть и подписать B2-7 / G2 acceptance.
7. **Границы:** подтвердить сохранение запретов на production DB/migrations, LIVE, реальные ордера, scheduler-активацию и PortfolioService integration без отдельной авторизации.

---

## 6. Рекомендуемая последовательность закрытия Phase B

1. **Зафиксировать решение по SQLite.** Остановить писателей, сохранить повреждённую БД и sidecars для диагностики, восстановить approved verified-копию `s4_6` по утверждённой процедуре (или выполнить отдельный forensic-план). После восстановления — read-only `integrity_check`.
2. **Проверить схему восстановленной БД** и отдельно авторизовать применение ожидающих миграций `0017`–`0029` + `core.0002` с предпроверками A-1/A-2 и пост-проверкой. Только после этого переходить к data-level проверкам.
3. **Поднять disposable PostgreSQL** и выполнить полный требуемый набор: M5-2B, B2-0…B2-6, B1/DSR/P13, PAPER-1, Portfolio UI, migration consistency; отдельно — forward/reverse проверку миграций. Зафиксировать per-suite результаты.
4. **Закрыть G2.4 отдельным решением:** либо интегрировать M5 в `PortfolioService` в согласованном объёме и с тестами, либо изменить критерий G2.4 официальным решением оператора. Без этого G2 остаётся NOT PASSED.
5. **Повторить регрессии** на SQLite и PostgreSQL после всех изменений; проверить `manage.py check` и `makemigrations --check --dry-run`.
6. **Подготовить B2-7 G2 evidence** и получить формальную операторскую приёмку/подпись. G2 объявлять PASSED только после фактического закрытия всех критериев.
7. **Production deployment / migrations / scheduler / LIVE** — только отдельными решениями после G2 PASSED; в рамках Phase B finalization они не разрешены.

---

**PHASE B FINALIZATION READINESS REVIEW COMPLETE — G2 NOT PASSED — OPERATOR DECISIONS PENDING.**
