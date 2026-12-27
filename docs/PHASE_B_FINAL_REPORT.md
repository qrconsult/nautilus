# PHASE B — OPERATIONAL READINESS & PAPER SYSTEM ACTIVATION
## Финальный отчёт (этапы A–G)

**Дата:** 27.12.2026, 01:40–01:55 МСК
**Ветка/HEAD:** `master` @ `b18cc92` (git-операции не выполнялись)
**Итоговый статус:** **PAPER CONDITIONALLY READY**

---

## A. Инвентаризация (read-only)

| Пункт | Состояние |
|---|---|
| Git | 241 dirty/untracked строк; HEAD `b18cc92` (23.12.2026); **никаких commit/push/reset/clean/checkout не выполнялось** |
| Python/Django | `.venv` (Python 3.13), Django 6.1.2, psycopg 3.3.6 — `manage.py check` OK, `makemigrations --check --dry-run` = No changes detected |
| Production SQLite `db.sqlite3` | **повреждена**: `malformed database schema (strategies_strategy) - invalid rootpage`; mtime 26.12 23:59:26 — файл не изменялся этой сессией |
| `db.sqlite3-wal` / `-shm` | исчезли во время/после read-only forensic-проб; WAL на момент исчезновения был 0 байт → **коммиченных данных не потеряно**; главный файл не тронут (mtime прежний). Раскрывается честно здесь и в разделе B |
| Бэкапы | S4.5 (`…212656Z_595fe05e`) и S4.6 (`…125648Z_eea56cd8`): `integrity=ok`, 0 FK-нарушений, 68 таблиц, миграции strategies до 0016 |
| Цепочка миграций | `0017…0029` без `0022` (нумерационный разрыв, не разрыв зависимостей); все имеют reverse-операции |
| PostgreSQL | изначально недоступен → запущен Docker Desktop, поднят disposable `postgres:16-alpine` (`nautilus-pg-e2e`, 127.0.0.1:5433) |
| PAPER-компоненты | `portfolio_paper.py` (PAPER-1, compute-on-read, read-only), `portfolio_views.py` (`/portfolios/` read-only + allocate API), `scripts/paper_e2e_demo.py` (новый e2e) |
| PortfolioService | после B2-7: `AVAILABLE_METHODS = ('M1','M2','M3','M4','M5')` |
| Не готово / блокирует | production `db.sqlite3` повреждена (решение оператора, этап B); формальная G2-подпись; production-миграции/LIVE запрещены |
| Безопасно | весь verification выполнялся на disposable-БД; production-БД и `.env` не изменялись (mtime подтверждены) |

**B2-7 (параллельный агент, orca tab `d39ff72e`) — завершён: `B2-7 IMPLEMENTATION PASS`** (прочитано из терминала агента):
M5 интегрирован в `PortfolioService`; 222 focused-теста OK (SQLite, skip=1); `check` OK; `makemigrations --check` OK; мат.спека/B1/P13 не изменены; production DB не тронута. Агент не смог запустить PostgreSQL (Docker был недоступен) — это закрыто мной на этапе C.

---

## B. SQLite Recovery Decision Preparation (read-only, СТОП до разрешения)

**Факты (forensic-проба, `mode=ro&immutable=1`):**
- Текущий `db.sqlite3` — **malformed** (схема `strategies_strategy`, invalid rootpage) → открытие/чтение через Django невозможны.
- S4.6 и S4.5 — целые: `integrity_check=ok`, 0 нарушений FK, 68 таблиц; отличие: миграции strategies только до **0016** (нет B1/B2-таблиц `0017–0029`).
- Восстанавливаемых данных в WAL нет (0 байт на момент исчезновения).

**Подготовленные варианты для оператора (не выполнялись):**

| Вариант | Действие | Потери/риски | Проверка | Откат |
|---|---|---|---|---|
| **1 (рекомендация прошлого обзора)** | Заменить `db.sqlite3` копией S4.6, затем `migrate` `0017→0029` | Потеря изменений production-БД после 25.12 12:56 UTC (если были); B1/B2-таблицы создаются пустыми | `integrity_check`, `PRAGMA foreign_key_check`, `showmigrations`, прогон focused-тестов на копии | исходный malformed-файл сохраняется как `db.sqlite3.corrupt.<дата>` |
| 2 | То же для S4.5 | Потери до 25.12 21:26 UTC — больше, чем у S4.6 | то же | то же |
| 3 | Не восстанавливать; продолжать на disposable/PG | Production-контур PAPER нефункционален до решения | — | — |

**СТОП:** восстановление/замена `db.sqlite3` **не выполнялось** и требует отдельного явного разрешения оператора.

---

## C. PostgreSQL Verification (disposable) — RUN

Окружение: `postgres:16-alpine` в Docker, `127.0.0.1:5433`, БД `nautilus_e2e` (disposable). Только `DB_ENGINE/POSTGRES_*` env; `.env` не изменялся.

| Проверка | Результат |
|---|---|
| `manage.py check` / `makemigrations --check` | OK / No changes detected |
| Миграции forward (все, вкл. `0027`/`0028` A-1/A-2 лимиты, `0029` триггеры) | OK |
| **Полный reverse `0029→0016` и forward `0017→0029` на populated disposable-БД** | **OK** (обе стороны, EXIT=0) |
| Focused-набор (B1 lifecycle, B2-0/2/3/4/5/6, B2-7, M5-2B, PAPER-1, portfolios, DSR, math): 179 тестов | **OK (skipped=1)** — skip = SQLite-специфичная проверка триггеров B1 (по дизайну) |
| `tests_b2_6` отдельно, включая **`test_concurrent_allocate_one_wins`** | **20 OK** — конкурентный тест проходит на PG (row-level locking) |
| Полный прогон `apps.strategies` + `apps.execution` (867 тестов) | 866 OK, **1 failure: `test_radar_fragment`** (см. ниже) |
| Append-only / constraints probe (сырой SQL + ORM), после полного цикла reverse/forward | **11/11 PASS** |

**О failure `test_radar_fragment` (не связан с Phase B):** панель «Резкие движения» (`market_data.move_tracker.panel`) по дизайну требует `account.pk == 1`. На PG sequence не откатывается транзакциями TestCase → к моменту теста pk > 1; в изоляции тест проходит; на SQLite полный набор 867/867 OK (rowid переиспользуется). Это pre-existing особенность PG-прогона legacy-фикстуры, к PAPER/B2 отношения не имеет; в изоляции на PG — OK.

**Append-only, как реально устроено (проверено на PG):**
- БД-триггеры (оба бэкенда): `PortfolioEvent` UPDATE/DELETE → отклонены; `StrategyLifecycleEvent` UPDATE/DELETE → отклонены.
- ORM-уровень (документировано миграцией `0023`): `PortfolioMembership` и `StrategyReturnObservation` update/delete/bulk_update → `ImmutableVersionError`; строка после заблокированных попыток сохраняется.
- CHECK-ограничения B2 в `pg_catalog`: 39, включая `portfolio_const_weight_range`, `portfolio_max_strategies_ge_min`, `portfolio_total_allocated_pct`.

**Итог Этапа C: PostgreSQL verification RUN — PASS** (с оговоркой о pre-existing `test_radar_fragment`).

---

## D. Матрица G2.1–G2.10

| # | Критерий | Статус | Основание (этот run) |
|---|---|---|---|
| G2.1 | Миграционная цепочка; B1/P13 diff пуст | **PASS** | Цепочка `0017–0029` (нет `0022`), forward+reverse проверены на PG; `git status` по `dsr.py`/`gate.py`/`math_audit.py` — без изменений |
| G2.2 | Uniqueness + PROTECT | **PASS** | `unique_portfolio_strategy_version`, FK PROTECT, `ck_membership_weight_range`; `tests_b2_portfolio` + `tests_b2_6` OK на обоих бэкендах |
| G2.3 | ResearchGate/DSR через `_evaluate_linked_evidence` | **PASS** | API без `settings`/`expected_trials`; C-08/C-09 тесты OK; e2e-отказ DSR 0.9000 < 0.9500 подтверждён |
| G2.4 | M1–M5 доступны | **PASS** (было PARTIAL) | B2-7 закрыт: `AVAILABLE_METHODS=('M1','M2','M3','M4','M5')`; e2e: все 5 методов распределяют ровно 100.00; 222 теста B2-7 OK |
| G2.5 | Ограничения C-01…C-07, без clipping | **PASS** | `ConstraintViolationError` вместо clipping; e2e fail-closed (C-04: N=3, max=0.40) |
| G2.6 | Корреляции и окна наблюдений | **PASS** | 720 баров, ≥30 общих, fail-closed на 0/10 наблюдений — подтверждено e2e и тестами на обоих бэкендах |
| G2.7 | P13/DSR-инварианты | **PASS** | `TRIALS_MULTIPLICITY=776`, порог 0.9500; `tests_dsr` 14 OK, `tests_math_audit` 29 OK |
| G2.8 | LIVE/execution/scheduler-границы | **PASS** | Нет вызовов order/execution/scheduler в PAPER/B2-коде; e2e: execution-таблицы 0→0 |
| G2.9 | Обратимость миграций | **PASS** (было PARTIAL) | Полный цикл reverse `0029→0016` + forward `0017→0029` на populated disposable PG — OK; задокументированные ограничения A-1/A-2 на экстремальных данных остаются примечанием |
| G2.10 | Регрессии и приёмка оператором | **PARTIAL** | Регрессии выполнены: SQLite 867/867 OK; PG 867 (1 pre-existing failure, см. C); focused-наборы OK на обоих. **Формальной операторской подписи G2 нет** |

**Общий вывод по G2: технически закрыт (9 PASS + 1 PARTIAL на приёмке); формально NOT PASSED до подписи оператора.**

---

## E. PAPER Operational Readiness (главный приоритет)

Сценарий: `scripts/paper_e2e_demo.py` на чистой disposable-БД (`paper_e2e_disposable.sqlite3`), полный прогон: **RESULT: 22/22 checks passed, EXIT=0**.

| # | Критерий PAPER | Результат e2e |
|---|---|---|
| 1 | Создание Portfolio (DRAFT) в допустимых пределах | PASS (6 портфелей созданы, constraints соблюдены) |
| 2 | Выбор StrategyVersion с B1/ResearchGate/DSR-доказательством | PASS (все участники PASSED + evidence; DRAFT отклонён) |
| 3 | Аллокация через PortfolioService | PASS (M1–M5, по 3 стратегии, итог 100.00) |
| 4 | Корректное применение M1–M5 | PASS (по одному append-only `PortfolioEvent` на метод: `['M1','M2','M3','M4','M5']`) |
| 5 | Чтение исторических данных (1h closed bars) | PASS (40 общих наблюдений, periods=40, curve=41 точка) |
| 6 | Виртуальная equity-кривая | PASS (для каждого метода; изоляция портфелей доказана разными кривыми) |
| 7 | P&L, drawdown, volatility | PASS (pnl=-26.39881 / -0.264%, maxDD=2.219596%, vol_ann=109.45% — волатильность посчитана из кривой PAPER-1 без изменения принятого движка) |
| 8 | Обработка отсутствующих/недостаточных данных | PASS ×4: пустой портфель, 0 наблюдений, 10 < 30 → fail-closed; неудачные снапшоты ничего не пишут (24→24) |
| 9 | Отказ при нарушении DSR/ResearchGate | PASS ×3: DSR 0.9000 отклонён, rollback без memberships/событий; DRAFT отклонён |
| 10 | Ноль реальных ордеров/execution | PASS: execution-таблицы rows 0→0; memberships неизменны после снапшотов |

**HTTP-смоук (запущенный `runserver` на disposable-DB, остановлен после проверки):**
- `GET /portfolios/` → 200 (57 813 байт, PAPER-разделы на месте);
- `/api/portfolios/<id>/paper/` → 200 с метриками для 6 «рабочих» портфелей; **5 портфелей с заведомо плохими данными → 400 с текстом fail-closed** («no memberships», «only 0 common observations < 30», «only 10 common observations < 30») — ровно ожидаемое поведение;
- KPI-агрегация: `paper_errors` корректно отражает непригодные портфели, страница не падает;
- после остановки слушатель 8099 свободен.

---

## F. PAPER Launch Procedure

Описание: **`docs/PAPER_LAUNCH_PROCEDURE.md`** — настройки (fail-closed: только disposable `DATABASE_PATH`), команды запуска (check → migrate → runserver → `/portfolios/`), self-test (`scripts/paper_e2e_demo.py` → 22/22), проверка состояния, остановка, проверка отсутствия execution, таблица ошибок/действий, список запрещённых без отдельного разрешения действий.

---

## G. Финальный отчёт

### SHA256 ключевых файлов

```
52313620ECE806A4DA1B8875C4304574C9326E555F5A9CB1917ACC7FF2DBB2DC  scripts/paper_e2e_demo.py
492EAE330ECD485921E57156BDA65FE7D1654B0100073E4DE233CEC05CC414BD  docs/PAPER_LAUNCH_PROCEDURE.md
E4C18C6C07390F88C8967BEE3429212F66BBBC01A443B6CF01DCD2BAFA3F7E49  tasks/phase_b_operational_readiness.md
044EA9A669C8DC6A5DDDC6615FDE2E1C84C6E2C60ED6E49BB3E31BD84D425F61  apps/strategies/portfolio_service.py        (B2-7)
009ACE7B6C0322BA4C5369B7701F39709D4E728F5B03086AF8EEA0C3E6EBC149  apps/strategies/tests_b2_6.py               (B2-7)
5DDF979AD36D7325686CCCF2EA6C16BD476CC38924BFC3AB75B08DDF7836DD71  apps/execution/portfolio_views.py
59DD9BE94F77040A13480E77F727D4C6888B0D9D8EC8494C306390EF06102C73  apps/execution/tests_portfolios.py
0407A9029AD4A4FAE47D3FDE07402EE6EDA3BAC85D1E2B242AC9BD9D2E3D66EC  apps/strategies/portfolio_paper.py          (PAPER-1, не изменялся)
125CF1405909AEEAB59459E3B6BC79E1A8D6BF380634E21C8A305975858BE879  apps/strategies/portfolio_m5.py             (не изменялся)
```

### Соблюдение запретов

| Запрещено без отдельного разрешения | Статус |
|---|---|
| LIVE / реальные ордера / execution | **не выполнялись** (execution-таблицы 0→0 подтверждено) |
| Активация Advisor | не выполнялась |
| Production-миграции | не выполнялись (только disposable-БД) |
| Восстановление/замена production SQLite | **не выполнялось** — подготовлено и остановлено (этап B, СТОП) |
| Изменение production-БД / `.env` | не изменялись (mtime: `db.sqlite3` 26.12 23:59, `.env` 26.12 01:41) |
| Scheduler / heartbeat / lease | не изменялись |
| P13/DSR-пороги | не изменялись |
| Мат-спека / B1 | не изменялись (`git status` по `dsr.py`/`gate.py`/`math_audit.py` пуст) |
| Принятые решения | не изменялись |
| Git commit/push/reset/clean/checkout | **не выполнялись** |
| Удаление/перезапись пользовательских изменений | не выполнялись |

### Допуски и наблюдения (раскрыто честно)

1. `db.sqlite3-wal`/`-shm` исчезли во время forensic-чтения production-БД; WAL был 0 байт, mtime главного файла не изменился — данных не потеряно; файлы не воссоздавались.
2. Запущен Docker Desktop (для этапа C) и контейнер `spannercg-omni` поднялся вместе с ним; disposable-контейнер `nautilus-pg-e2e` будет остановлен и удалён; Docker Desktop оставлен работающим, т.к. на нём зависит SpannerCG (сообщается оператору).
3. `test_radar_fragment` — pre-existing PG-порядковая особенность (п. C), не связана с Phase B.
4. Production-данных B2-0 (`StrategyReturnObservation`) нет ни в одной verified-копии (из прошлого обзора) — data-level проверка G2.6 выполнена на синтетических данных.

### Условия (почему статус CONDITIONALLY, а не безусловный READY)

1. **Решение оператора по восстановлению `db.sqlite3`** (этап B, варианты 1/2/3 подготовлены) — без него production-контур PAPER неработоспособен; весь верификационный объём выполнен на disposable-БД.
2. **Формальная подпись G2 / приёмка B2-7 оператором** (G2.10 PARTIAL).
3. Production-миграции, scheduler и LIVE остаются запрещёнными до отдельных решений.

### Статус готовности

# **PAPER CONDITIONALLY READY**

Техническая часть выполнена полностью: e2e-сценарий 10/10 критериев — 22/22 проверок PASS на disposable SQLite; PostgreSQL-верификация RUN и PASS (179 focused + 867 полных, конкурентность, append-only 11/11, полный цикл reverse/forward миграций); процедура запуска задокументирована. Три условия выше остаются за оператором.
