# PHASE B / B2-7 / PAPER — FINAL OPERATOR ACCEPTANCE PACKAGE

**Дата:** 2026-12-27 10:37 МСК | **Режим:** read-only проверка (никаких изменений кода, миграций, `.env`, БД, Git, инфраструктуры; Docker/контейнеры не трогались)
**Статус пакета:** **DECISIONS RECORDED** — решения оператора от 27.12.2026 записаны дословно в `docs/superpowers/specs/nautilus-phase-b-final-operator-decisions-record.md`: **G2 ACCEPT, B2-7 ACCEPT, SQLite DEFERRED, production migrations NOT AUTHORIZED.** Поля даты/подписи в листах ниже заполняет оператор.
**Подпись:** листы ниже не подписаны — подпись ставит оператор.

---

## 1. Подтверждение согласованности отчётов

Проверено в этой сессии по первоисточникам (не по summaries):

| Утверждение | Источник (первоисточник) | Согласованность |
|---|---|---|
| `B2-7 IMPLEMENTATION PASS` | Терминал агента: orca `term_310798c8-939e-455a-b4b6-d1eb761e6583`, tab `d39ff72e-b4d2-4514-89f7-e20641f87e9c` — отчёт перечитан полностью в этой сессии | ✓ Цитируется в `PHASE_B_FINAL_REPORT.md` §A без искажений |
| M5 интегрирован в `PortfolioService` | Код, прочитан read-only в этой сессии: `apps/strategies/portfolio_service.py:43` → `AVAILABLE_METHODS = ('M1', 'M2', 'M3', 'M4', 'M5')`; импорт `m5_weights_from_versions` (стр. 41), вызов (стр. 171); SHA256 = `044EA9A6…` совпадает с отчётом | ✓ |
| 222 B2-7 tests (SQLite) | Команда отчёта B2-7: 11 suites (`tests_m5_2b, b2_3, b2_4, b2_5, b2_portfolio, paper_1, tests_portfolios, b2_6, b1_lifecycle, dsr, math_audit`) → `Ran 222 tests — OK (skipped=1)` | ✓ Арифметика сходится с per-suite счётчиками decisions record §10.3/§11.5/§12.2: 26+15+12+24+20+34+14+29+32+5+11 = **222** |
| PG focused 179 tests | Мой прогон (27.12, §C отчёта): 9 suites → `Ran 179 — OK (skipped=1)` | ✓ 179 = 222 − dsr(14) − math_audit(29): разница только в наборе меток, не в результатах. Skip разный **по дизайну**: на SQLite пропускается PG-only конкурентный тест, на PG — SQLite-специфичный триггерный тест B1 |
| PostgreSQL verification RUN | `PHASE_B_FINAL_REPORT.md` §C (27.12, 01:08–01:35): 179 focused OK; `tests_b2_6` 20 OK **вкл. конкурентный**; полный 867: 866 OK + 1 failure; append-only probe 11/11; полный reverse `0029→0016` + forward `0017→0029` OK | ✓ Хронологически **заменяет** «NOT RUN» в `nautilus-phase-b-finalization-readiness.md` §2 (00:42, до запуска PG) — это смена состояния, а не противоречие |
| 867 full tests + 1 pre-existing failure | §C: SQLite `867 — OK`; PG `867: 866 OK, FAIL test_radar_fragment` | ✓ Failure объяснён (panel требует `account.pk == 1`, PG sequence): в изоляции на PG тест проходит; на SQLite полный набор зелёный. Историческая оговорка decisions record §13/§14 (14 failures в `apps.execution` на 26.12) **текущим прогоном не воспроизводится** — на SQLite всё зелёное |
| G2.1–G2.10 | Три документа в хронологии: decisions record §12.3 (26.12) → finalization-readiness §3 (27.12 00:42) → финальный отчёт §D (01:55) | ✓ Прогрессия без противоречий: G2.4 NOT MET → PARTIAL → **PASS**; G2.9 PARTIAL → **PASS** (добавлен полный reverse/forward); G2.10 PENDING → **PARTIAL** (регрессии сделаны, подпись нет); остальные PASS стабильны |
| 22/22 PAPER E2E | `PHASE_B_FINAL_REPORT.md` §E; сырой вывод прогона (`RESULT: 22/22 checks passed`, `EXIT=0`, чистая disposable-БД) — из этой же сессии | ✓ |
| HTTP smoke | §E: `/portfolios/` 200; 6×200 с метриками; 5×400 с fail-closed текстом; после остановки порт 8099 свободен | ✓ |
| Migration reverse/forward | §C: обе стороны EXIT=0, включая `0027`/`0028`/`0029`; probe 11/11 после цикла | ✓ |
| execution 0→0 | §E критерий 10: `rows before=0, after=0` | ✓ |
| SHA256 изменённых файлов | Пересчитаны read-only в этой сессии: все **9 хэшей совпадают** с §G финального отчёта | ✓ |

**Вывод: отчёты согласованы.** Единственные хронологические замены (не противоречия): PG «NOT RUN» → RUN; G2.4/G2.9 PARTIAL → PASS; исторические 14 failures `apps.execution` больше не воспроизводятся.

**Документационный пробел (раскрыт, не скрыт):** в `nautilus-phase-b-b2-operator-decisions-record.md` последняя запись — «M5 implementation is not authorized; B2-7 has not been started» (M5-2B раздел). Письменной записи авторизации/запуска B2-7 и авторизации реализации M5-2B в документах **нет** — доказательства существуют только в коде, тестах и терминальном отчёте B2-7. Decision A ниже призван стать письменной фиксацией этого факта.

---

## 2. Decision A — G2 Acceptance Sheet (лист приёмки G2)

**Критерий G2:** «B2 Complete: Portfolio construction engine operational (5 allocation methods, constraint validation)». Критерии не менялись задним числом.

| # | Критерий | Статус | Доказательство (источник) |
|---|---|---|---|
| G2.1 | Миграционная цепочка `0021–0029`; 4 B2-таблицы; diff B1/P13 пуст | **PASS** | Цепочка без `0022` применена и **обратима** на disposable PG (forward+reverse, §C); `git status` по `dsr.py`/`gate.py`/`math_audit.py` пуст (§D) |
| G2.2 | Uniqueness + PROTECT | **PASS** (C-10 — сервисный уровень per D-G2-1) | `unique_portfolio_strategy_version`, FK PROTECT, `ck_membership_weight_range`; `tests_b2_portfolio` 24 OK + `tests_b2_6` 20 OK на обоих бэкендах |
| G2.3 | P13 через `_evaluate_linked_evidence`, без `settings`/`expected_trials` в API | **PASS** | Сигнатура `allocate(..., actor=None)`; C-08/C-09 OK; e2e-отказ DSR 0.9000 < 0.9500 (§E) |
| G2.4 | M1–M5 operational end-to-end | **PASS** | `AVAILABLE_METHODS` с M5 (код, стр. 43); e2e: все 5 методов → 100.00; 222 теста B2-7 OK; векторы M1–M5 в `tests_b2_3/4/5`, `tests_m5_2b` (32 OK) |
| G2.5 | Ограничения C-01…C-07, без clipping | **PASS** | `ConstraintViolationError` вместо clipping; fail-closed C-04 в e2e; focused-тесты OK |
| G2.6 | B2-0 prerequisite; fail-closed при нехватке данных | **PASS** | e2e: 0 наблюдений → «only 0 common observations < 30»; 10 < 30 → отклонено; ничего не записано (§E критерий 8) |
| G2.7 | Нет `dsr_gate_threshold`; P13-константы неизменны | **PASS** | `TRIALS_MULTIPLICITY=776`, порог 0.9500; `tests_dsr` 14 OK, `tests_math_audit` 29 OK; diff пуст |
| G2.8 | Нет LIVE/orders/scheduler | **PASS** | Нет вызовов execution/scheduler в B2/PAPER-коде; execution-таблицы 0→0 (§E) |
| G2.9 | Migrations forward/reverse без потери данных | **PASS** | Полный цикл `0029→0016` и `0017→0029` на populated disposable PG — EXIT=0 (§C) |
| G2.10 | Регрессии + отдельное разрешение оператора | **PARTIAL** | Регрессии: SQLite 867 OK, PG 867 (1 pre-existing), focused-наборы OK на обоих; **операторская подпись отсутствует — это настоящий лист** |

**Scope принимаемого (если оператор подпишет):**
- Техническое состояние B2/B2-7/PAPER, зафиксированное в `PHASE_B_FINAL_REPORT.md` (SHA256 §7 ниже), на момент 27.12.2026 01:55.
- Результаты верификаций: SQLite + disposable PostgreSQL 16 (179 focused, 867 full, конкурентность, append-only 11/11, reverse/forward), e2e 22/22, HTTP smoke.
- Признание G2.4 и G2.9 закрытыми (ранее PARTIAL).

**Известные ограничения (принимаются вместе с подписью):**
1. PAPER-данные и все проверки — на **disposable**-БД; production `db.sqlite3` повреждена и не восстанавливается этой приёмкой (см. Decision B).
2. G2.6 data-level проверен на синтетических данных: production-наблюдений `StrategyReturnObservation` не существует ни в одной verified-копии.
3. A-1/A-2: reverse `0027`/применение `0028` на **крайне заполненных** production-таблицах остаётся с предварительной проверкой (на disposable с данными цикл прошёл).
4. Pre-existing PG-особенность `test_radar_fragment` (sequence vs `account.pk==1`) — не исправляется этой приёмкой.
5. Принятые ранее ограничения: D-G2-1 (нет DB `uq_portfolio_strategy`), `_b1_internal` форжируемость, raw SQL вне ORM-границы, mojibake E-2.
6. В decision record нет письменной авторизации M5-2B/B2-7 (см. §1) — подпись фиксирует задним числом только **приёмку результата**, не отменяя порядок авторизаций.

**Отдельная формулировка принятия B2-7:**
> «Принимаю B2-7 (интеграция M5 в `PortfolioService`) как завершённый: `AVAILABLE_METHODS = M1–M5`, 222 focused-теста OK (SQLite), PG-верификация §C OK, математическая спецификация M5-2B и P13/B1-инварианты не изменены, production DB не затронута.»

**Последствия принятия:**
- G2 формально переходит в **PASSED** (G2.10 закрывается подписью) → выполнено условие из decisions record для следующего шага «после G2 PASSED».
- PAPER получает статус, пригодный для запуска оператором по `PAPER_LAUNCH_PROCEDURE.md` (в границах disposable/отдельно разрешённой БД).
- Фиксируется письменная запись, закрывающая документационный пробел M5-2B/B2-7.

**Что принятие НЕ разрешает (явно):**
- LIVE, реальные ордера, execution, активация Advisor;
- production-миграции и любые изменения production `db.sqlite3` (в т.ч. восстановление — только Decision B);
- запуск scheduler'а, изменение heartbeat/lease;
- изменения P13/DSR-порогов, математических спецификаций, B1;
- Git-операции (commit/push/reset/clean/checkout);
- B3/B4/B5 (HHI, portfolio DSR gate и пр.), rebalance/замена состава портфеля (F-2: аллокация one-shot);
- пересмотр принятых ранее решений (B2-OD-2…5, M5-2B ACCEPT и т.д.).

**Решение оператора (заполняет оператор):**

- [ ] **G2: PASSED** / [ ] CONDITIONAL (условия: ____________) / [ ] NOT PASSED
- [ ] **B2-7: ACCEPTED** / [ ] NOT ACCEPTED
- Дата: ____________  Подпись/оператор: ____________

---

## 3. Decision A2 — B2-7 Acceptance Sheet (отдельный лист)

**Предмет:** B2-7 — «Integrate M5 into PortfolioService» (increments после B2-6).

| Элемент | Значение |
|---|---|
| Объём работ | Импорт и вызов `m5_weights_from_versions` в `PortfolioService.allocate`; включение `'M5'` в `AVAILABLE_METHODS`; обновление `tests_b2_6` (`test_m5_now_available` → ожидание `InsufficientOverlapError`); без изменений схемы БД (`makemigrations --check` = No changes detected) |
| Доказательство кода | `portfolio_service.py` SHA256 `044EA9A6…` (стр. 41/43/171 прочитаны в этой сессии) |
| Тесты | 222 OK (skip=1) — терминальный отчёт B2-7; PG: 179 focused OK + 867 full (1 pre-existing) — §C |
| Матинварианты | `dsr.py`/`gate.py`/`math_audit.py` — git diff пуст; `TRIALS_MULTIPLICITY=776` неизменен; `portfolio_m5.py` SHA256 `125CF140…` не изменялся после приёмки M5-2B |
| Границы | Схема БД, `.env`, production DB, scheduler, LIVE, Git — не затронуты (§G отчёта) |
| Ограничение | Отчёт B2-7 существует **только в терминале** (нет файла в репозитории); PG-часть отчёта агента не выполнялась им (Docker был недоступен) — закрыто прогоном §C |

**Решение оператора:**

- [ ] **B2-7: ACCEPTED** / [ ] NOT ACCEPTED    Дата: ____________  Подпись: ____________

*(Принятие B2-7 входит в решение G2 выше; лист отделён для точности фиксации.)*

---

## 4. Decision B — SQLite Recovery Decision Sheet (лист решения по SQLite)

**Состояние:** production `db.sqlite3` (1 571 999 744 байт, SHA256 `f3d34663…44bc7` по finalization-readiness §1.1, mtime 26.12 23:59) — **malformed** (`strategies_strategy`, invalid rootpage), не читается. `db.sqlite3-wal` (0 байт) и `-shm` исчезли при forensic-чтении — коммиченных данных не потеряно (раскрыто в отчёте §G). Восстановление **не выполнялось**.

**Кандидаты (verified, с manifest):**

| Копия | Label | Время среза | SHA256 (факт = manifest) | integrity |
|---|---|---|---|---|
| `…20261225T212656Z_595fe05e` | `s4_6_pre_cleanup_migration` | **2026-12-25T21:26:56Z** | `e77100eb…60bec1` | ok, 0 FK |
| `…20261225T125648Z_eea56cd8` | `s4_5_pre_migration` | 2026-12-25T12:56:48Z | `2aef36a4…cdb949` | ok, 0 FK |

Обе до B1/B2 (strategies до `0016`), 67 таблиц; для текущего кода после восстановления нужны миграции `strategies 0017–0029` + `core 0002` — **отдельное разрешение**.

### Вариант 1 — восстановить S4.6 (РЕКОМЕНДУЕТСЯ)

- **Ожидаемая потеря:** все изменения production-БД после **2026-12-25T21:26:56Z** (объём неизвестен — текущая БД нечитаема; разница размеров 957 464 байта).
- **Преимущества:** самая свежая verified-копия; SHA=manifest; integrity ok; максимум сохранённых данных.
- **Риски:** потеря неизвестного объёма записей после среза; B1/B2-таблицы создаются пустыми (нет production-наблюдений B2-0 — так и останется); A-1/A-2 при последующих миграциях.
- **Обратимость:** высокая — повреждённый файл сохраняется как `db.sqlite3.corrupt.<дата>`; откат = вернуть его обратно.
- **Процедура исполнения (выполняет оператор/по его разрешению):**
  1. Остановить всех писателей (Django-процессы, scheduler, ноутбуки с БД).
  2. Скопировать повреждённую `db.sqlite3` (+ sidecar, если появятся) в forensic-каталог; не удалять.
  3. Скопировать `…_595fe05e/db.sqlite3` → `db.sqlite3`; сверить SHA256 `e77100eb…60bec1`.
  4. Read-only: `PRAGMA integrity_check` → ok; `PRAGMA foreign_key_check` → 0.
  5. Отдельным решением: `migrate strategies 0017→0029` и `core 0002` — с предпроверкой данных (A-2: веса ≤ 40% и пр.) и пост-проверкой `showmigrations`.
  6. Прогнать focused-тесты на восстановленной копии (не на «боевой» сразу).
- **Формат решения:** [ ] Вариант 1  /  Дата: ______  Подпись: ______

### Вариант 2 — восстановить S4.5

- **Потери:** всё после **2026-12-25T12:56:48Z** — заметно больше (в S4.5 меньше строк в `market_data_*`, `decision_*`, `execution_tradeproposal`).
- **Преимущества:** так же verified; допустим, если S4.6 почему-то неприемлема.
- **Риски:** выше объём потерь; тот же шаг миграций.
- **Обратимость:** та же (corrupt-копия сохраняется).
- **Процедура:** как в варианте 1, но источник `…_eea56cd8`, SHA `2aef36a4…cdb949`.
- **Формат решения:** [ ] Вариант 2  /  Дата: ______  Подпись: ______

### Вариант 3 — не восстанавливать

- **Потери:** нет (ничего не меняется).
- **Преимущества:** нулевой риск для остатков данных; время на forensic-извлечение из повреждённого файла (если оператор решит инвестировать).
- **Риски:** production-контур (включая PAPER на production-БД) остаётся неработоспособным; проект живёт на disposable/тестовых БД.
- **Обратимость:** полная — варианты 1/2 остаются доступны в любой момент.
- **Процедура:** нет действий; зафиксировать решение.
- **Формат решения:** [ ] Вариант 3  /  Дата: ______  Подпись: ______

**Рекомендация пакета (из финального отчёта §B и finalization-readiness §1.4): Вариант 1 (S4.6).** Оператор может также заказать отдельный forensic-план извлечения данных после среза до принятия варианта 1/2.

**Дополнительное решение (отдельная строка):** применение миграций `0017–0029` + `core 0002` к восстановленной БД — [ ] разрешить / [ ] запретить / [ ] отложить. Дата: ______

---

## 5. PAPER Launch Checklist (проверка `PAPER_LAUNCH_PROCEDURE.md`)

| Требуемый пункт | Наличие в процедуре |
|---|---|
| Prerequisites | ✓ §1 (env-переменные, fail-closed-правило disposable `DATABASE_PATH`) |
| Команды запуска | ✓ §2.1–2.4 (check → showmigrations → DB-connect → migrate → runserver) |
| Проверка DB | ✓ §2.1–2.2 (check, `ensure_connection` с выводом `NAME`) |
| Smoke test | ✓ §2.5 (self-test 22/22) + §3 (HTTP 200/400, KPI) |
| Проверка отсутствия real execution | ✓ §5 (счётчики execution = до запуска) |
| Остановка | ✓ §4 (Ctrl+C/PID, проверка процессов) |
| Recovery при ошибках | ✓ §6 (таблица симптом → действие, включая malformed DB, fail-closed, gate-ошибки) |
| **Проверка PAPER mode** | **✗ ПРОБЕЛ** — нет отдельного шага проверки, что контур работает именно в PAPER и что ни один флаг/настройка не указывает LIVE (есть только §7-запреты, нет шага-проверки перед запуском) |
| Baseline execution **до** запуска | **✗ ЧАСТИЧНЫЙ ПРОБЕЛ** — §5 требует равенство «значениям до запуска», но не предписывает команду снятия baseline-снимка перед стартом |
| Guard production-БД у runserver | **✗ ПРОБЕЛ** — fail-closed-отказ есть у demo-скрипта, но не у `runserver`: если забыть `$env:DATABASE_PATH` (§2.2), сервер стартует на production-пути без предупреждения (сейчас production-БД повреждена → упадёт на первом запросе, но защиты-инструкции в §2.4 нет) |
| Recovery после сбоя сессии | **минорный пробел** — §6 даёт таблицу симптомов, но нет пошагового «перезапуск/очистка состояния после падения mid-session» |

Пробелы **перечислены, не исправлены** (изменение процедуры/конфигурации — не в рамках read-only приёмки). Production-конфигурация не менялась.

---

## 6. Оставшиеся блокеры

1. **Decision B (SQLite)** — production `db.sqlite3` повреждена; до решения варианта 1/2/3 production-контур PAPER недоступен.
2. **Decision A/A2 (G2 + B2-7 подпись)** — до подписи G2 формально NOT PASSED (G2.10 PARTIAL).
3. **Документационный пробел** — нет письменной авторизации/отчёта по M5-2B implementation и B2-7 в decisions record (закрывается подписью Decision A; терминальный отчёт B2-7 не сохранён в репозитории).
4. **Production-миграции `0017–0029` + `core 0002`** — не авторизованы (после решения 1).
5. **Нет production-данных B2-0** — data-level G2.6 только на синтетике; бэкфилл 1839 строк запрещён (B2-0 решение).
6. **Pre-existing `test_radar_fragment` на PG** — sequence vs `account.pk==1`; не блокирует PAPER, фиксация на будущее.
7. **LIVE / scheduler / Advisor** — запрещены вне зависимости от исхода приёмки.

---

## 7. SHA256 исходных документов приёмки

```
C774F8BBA4DFAFF39B32DA458A310895CC152FAE83301BEB4618F66A45BE941C  docs/PHASE_B_FINAL_REPORT.md
492EAE330ECD485921E57156BDA65FE7D1654B0100073E4DE233CEC05CC414BD  docs/PAPER_LAUNCH_PROCEDURE.md
DA8DE3B6B07343C17BF027E4225E9D18A0D775868FE39A313957FBA174479EE9  docs/superpowers/specs/nautilus-phase-b-finalization-readiness.md
4CFE3BF8809585695EDCF577167C1E1A220103410D614386DF03EC8CC604C9BB  docs/superpowers/specs/nautilus-phase-b-b2-operator-decisions-record.md
C2F2012E1154D387EB9123BC35BC9B839792697FD94E091F4194F8FEED03862F  docs/superpowers/specs/nautilus-phase-b-b2-operator-decision-sheet.md
DC4C015C46DE80D572117F66BD5056D4E43D07D7834EA42DBF5848097CD1874  docs/superpowers/specs/nautilus-phase-b-b2-m5-2b-blocker-operator-decisions.md
```

B2-7 implementation report — **файла нет** (источник: терминал orca `term_310798c8…`, tab `d39ff72e…`; хэшированию не подлежит — см. пробел §1 и блокер 3).

Хэши кода (сверены с отчётом §G в этой сессии, совпали все 9): `paper_e2e_demo.py 52313620…`, `portfolio_service.py 044EA9A6…`, `tests_b2_6.py 009ACE7B…`, `portfolio_views.py 5DDF979A…`, `tests_portfolios.py 59DD9BE9…`, `portfolio_paper.py 0407A902…`, `portfolio_m5.py 125CF140…`, `PAPER_LAUNCH_PROCEDURE.md 492EAE33…`, `phase_b_operational_readiness.md E4C18C6C…`.

---

## 8. Подтверждение отсутствия изменений (read-only сессия приёмки)

| Объект | Проверено (27.12.2026 ~10:37) | Результат |
|---|---|---|
| Git HEAD | `b18cc92ee563f1da6d957939a2279814dd313d6f` | ✓ не менялся; commit/push/reset/clean/checkout **не выполнялись** |
| Рабочее дерево | `git status --porcelain` = 242 строки (241 как в отчёте §G + 1 новый файл этой сессии) | ✓ без изменений существующих файлов; **единственное добавление этой сессии — новый файл `docs/PHASE_B_OPERATOR_ACCEPTANCE.md` (настоящий пакет)** |
| Production `db.sqlite3` | mtime 26.12.23:59:26, размер 1 571 999 744 | ✓ не изменялся |
| `.env` | mtime 26.12 01:41:06 | ✓ не изменялся |
| Код/миграции | не открывались на запись; только чтение | ✓ |
| Docker | `docker ps -a`: `spannercg-omni` (Up, не трогался), `eloquent_lamarr`/`nervous_hellman` (Exited 2 дня — не трогались); `nautilus-pg-e2e` отсутствует (удалён в Phase B, раскрыто в отчёте §G) | ✓ в этой сессии Docker **не запускался и не изменялся** |
| Порты/процессы | 8099/5433/8000 — слушателей нет; disposable-файлов нет | ✓ |
| Восстановление SQLite / production-миграции / LIVE / scheduler / Git | не выполнялись | ✓ |

---

**DECISIONS RECORDED — WAITING FOR OPERATOR SIGNATURES**

Решения оператора (27.12.2026): **G2: ACCEPT**, **B2-7: ACCEPT**, **SQLite: DEFERRED**, **production migrations: NOT AUTHORIZED** — дословно записаны в `docs/superpowers/specs/nautilus-phase-b-final-operator-decisions-record.md`. Поля даты/подписи в §2–§4 заполняет оператор. Приёмка не подписана агентом.
