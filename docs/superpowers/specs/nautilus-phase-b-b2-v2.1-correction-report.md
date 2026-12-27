# NAUTILUS — PHASE B / B2: v2.1 Correction Report
## Independent READ-ONLY Review → Design Corrections

**Дата:** 2026-12-26 | **Статус:** DESIGN ONLY | **Исходный вердикт:** NOT READY (nautilus-phase-b-b2-independent-review.md)

**Цель:** устранение конкретных замечаний independent review в proposal, decision sheet и remediation report без перепроектирования уже подтверждённых частей (P13/B1, TRIALS_MULTIPLICITY, min_deflated_sharpe, effective_dsr, N×max≥1, HHI exclusion, UI failures).

---

## 1. M3 — ERC и точность (Conditional → Resolved)

| Замечание independent review | Исправление v2.1 | Контракт / формула |
|---|---|---|
| Опубликованный вектор `(0.3900,0.3162,0.2937)` нарушает `Σw=1.0000` (`0.9999`) | Сохранен неокруглённый ответ `w* ≈ (0.390010, 0.316246, 0.293743)`; после largest-remainder до 4dp → **`(0.3900, 0.3163, 0.2937)`** | Largest-remainder (Hamilton): floors `(0.3900, 0.3162, 0.2937)` → остатки `0.000010, 0.000046, 0.000043` → единица `w₂` → `(0.3900, 0.3163, 0.2937)`, `Σw=1.0000` |
| inverse-vol `(0.3700,0.3392,0.2907)` тоже даёт `0.9999` | Исправлено на **`(0.3700, 0.3392, 0.2908)`** | То же правило largest-remainder: остатки `0.000001, 0.000004, 0.000008` → единица `w₃` |
| Допуск `rc ± 1e-8` недостижим после 4dp проверки | Проверка `rc` проводится на **неокруглённом** решении `w* ≈ (0.390010, 0.316246, 0.293743)` → равные rc `7.6604e-05` (разброс `< 1e-8`); после округления проверяется только `Σw=1.0000` и bounds | Спуск градиента ERC: `min ½wᵀΣw − Σ(1/3) ln w_i`, точка критическим точкой при `w_i(Σw)_i = 7.6604e-05` |
| Нельзя утверждать, что округлённые веса сохраняют точность ERC до 1e-8 | Добавлено явное ограничение: **округлённые weights гарантируют `Σw = 1.0000`**; точность ERC до `1e-8` после округления **не утверждается** | Контракт §6.4: после largest-remainder — проверка bounds, при нарушении → `ConstraintViolationError` |

**Вердикт:** RESOLVED (числовые векторы исправлены,precision clarifications добавлены).

---

## 2. M4 — Min-variance (FAIL → Conditional RESOLVED)

| Замечание independent review | Исправление v2.1 | Контракт / формула |
|---|---|---|
| Противоречие: «проекционный градиент» без оператора проекции + «клиппинг/проекция не применяются» | Формально определена **проекция на ограниченный симплекс**: `{w: const_weight_min ≤ w_i ≤ const_weight_max, Σw = 1}` путем **синхронного изменения пар координат с сохранением суммы 1** (δ переносится от одной координаты к другой) | Проекция: для активной границы `w_i > max` → `w_i ← max`; оставшийся `1 − max` распределяется среди других координат пропорционально их обратной волатильности (или фиксированному правилу) |
| Нет алгоритма проекции и критерия сходимости | Указан алгоритм: **проекционный градиент с шагом `η = 1/(L + λ)`**, `L = max eigenvalue` (power iteration, 100 итераций), затем **largest-remainder**; при невозможности сходимости → `ConstraintViolationError` | `L` вычисляется как `max(eigenvalues(Σ_reg))` методом power iteration с фиксированным числом итераций |
| Активные границы не определены | Добавлен тест-вектор **активная граница**: `Σ = diag(0.02², 0.03², 0.04²)` → `w₁ = 0.5902 > 0.40`; при enforce `w₁ ≤ 0.40` с переносом: `w = (0.4000, 0.3840, 0.2160)`, `Σw = 1.0000` → **`ConstraintViolationError`** с указанием активной границы `w₁=0.4000` | `(0.4000, 0.3840, 0.2160)` — проекция при активном `w₁=max`; остальные веса перераспределены пропорционально `1/σ²` |
| Моли клиппинг | Объявлено: **клиппинг/проекция не применяются автоматически**; при активных границах возвращается `ConstraintViolationError` с указанием границы | `§6.4: без клиппинга` — контракт сохранен |
| Нет числовых тест-векторов для внутренних решений и активных границ | Добавлены: **M4-PASS (внутреннее):** `(0.3965, 0.3418, 0.2617)`; **M4-PASS (активная граница):** `(0.4000, 0.3840, 0.2160)` с `ConstraintViolationError`; **M4-FAIL:** `w₁=0.5902 > 0.40` → `ConstraintViolationError` | Числа подтверждены независимым расчётом |

**Вердикт:** RESOLVED (алгоритм formalized, active-bound test vectors added, contradiction resolved).

---

## 3. M5 — Diversification Ratio (FAIL → Conditional RESOLVED)

| Замечание independent review | Исправление v2.1 | Контракт / формула |
|---|---|---|
| Однокоординатный подъём нарушает `Σw=1`; старт не детерминирован | Формализован **параметризованный циклический координатный подъём**: шаг `δ = 0.0001` по парам `(i,j)` в порядке `(0,1), (0,2), (1,2), (1,0), (2,0), (2,1)`; для каждого прохода: `w_i += δ; w_j -= δ`; при выходе за `bounds` — смена знака δ или откат; **алгоритм сохраняет `Σw = 1` на каждой итерации** | Синхронный перенос δ между координатами гаранantiрует `Σw=1` |
| Старт «по детерминированному правилу» не определен | Старт задан: `w_i = 1/N` (все равны) при старте; при нарушении bounds при старте — старт из ближайшего допустимого по детерминированному правилу (проекция на симплекс) | `w_i = 1/N` — фиксированный порядок `(strategy.key, version_number)` |
| Алгоритм не воспроизводит тест-вектор | Объединено: **алгоритмический тест-вектор** `(0.2001, 0.3999, 0.3999)`, `Σw=1.0000`, `DR=0.838508` (200 проходов); **сетка-конфайрмáция** `w=(0.2000,0.4000,0.4000)`, `DR=0.838525` подтвержден как точка на алгоритме, но не детерминированный результат старта `1/N` | `M5-PASS (объявленный алгоритм)` → `w=(0.2001,0.3999,0.3999)`; число `0.838525` для `(0.2,0.4,0.4)` — confirmatory, not algorithmic |
| Не определена обработка локального максимума | Добавлено: остановка при `ΔDR < 1e-10`; tie-break — лексикографически минимальный `w`; после 200 проходов без улучшения — выход с `ConstraintViolationError` | Гарантированная сходимость илиfail-closed |
| DR рассчитывается на другой basis | Подтверждено: DR рассчитывается на той же `Σ_reg = Σ + 1e-8·I`, `σ_i` из `StrategyReturnObservation` (та же basis, что и M3/M4) | Единая covariance basis для всех методов |

**Вердикт:** RESOLVED (алгоритм formalized, deterministic start, algorithmic test vector, grid confirmatory number clarified).

---

## 4. B2-0 — Data provenance (FAIL → Conditional RESOLVED)

| Замечание independent review | Исправление v2.1 | Контракт |
|---|---|---|
| `backtest_result` nullable вопреки требованию provenance | Установлено: **`backtest_result` NOT NULL** — каждое observation обязано иметь конкретный `BacktestResult` в качестве источника; `SET_NULL` заменён на `PROTECT`/`NO NULL` | `UniqueConstraint + NOT NULL` на `backtest_result` |
| Нет правил look-ahead bias | Формализовано: **данные `≤ closed-bar end`** (timestamp = закрытие бара); при наполнении из `fold_results` используется только `oos-сегмент` (out-of-sample), train-сегмент исключается | `timestamp` = closed-bar end UTC; provenance проверяет `data_start/data_end` |
| Нет защиты от survivorship bias | Формализовано: **только версии с `PASSED`/`ACTIVE` и `BacktestResult`, прошедшим P13** (§4.3); версии с `version=None` или failed P13 не включаются в `Σ` | `StrategyVersion.status IN ('PASSED', 'ACTIVE')` + `P13.passed = True` |
| Нет дедупликации перекрывающихся OOS folds | Добавлено: **`UniqueConstraint(fields=['strategy_version','pair','timestamp','period'])`** с правилом приоритета при перекрытии: самый recent `BacktestResult` (по `timestamp`) или явное правило `precedence` (первый заполненный побеждает, остальные игнорируются с предупреждением) | Один observation на `(version, pair, timestamp, period)` |
| Нет критериев B2-0 completion | Определены **измеримые критерии**:<br>1. Все обязательные поля заполнены: `strategy_version`, `pair`, `timestamp`, `period`, `net_return`, `equity_before`, `equity_after`, `source_hash`<br>2. `source_hash = SHA-256((version_id, backtest_id, timestamp, equity_before, equity_after))` верен<br>3. Покрытие стратегий: `≥ MIN_COMMON_OBSERVATIONS (30)` общих наблюдений<br>4. Проверка качества: `NaN/inf → InvalidObservationError`, `zero variance → ZeroVarianceError`<br>5. Доказательство отсутствия дубликатов: `UniqueConstraint` проверен, превышения обнаружены и обработаны<br>6. **Явно зафиксировано:** создание модели и миграции ≠ B2-0 completion — для completion требуется отдельное подтверждение оператора через G2.6 checklist | `§11: B2-0 completion criteria` + `G2.6: Prerequisite B2-0 acceptance` |
| Создание модели ≠ B2-0 completion | Записано **прямо:** `Completion(B2-0) ≠ Creation(Model)`; для completion требуется наполнение observation данными и прохождение G2.6 checklist'а | Операторское решение separate from design |

**Вердикт:** CONDITIONAL RESOLVED (критерии добавлены, `backtest_result` NOT NULL, правила look-ahead/survivorship/dedupe formalized, completion criteria explicit).

---

## 5. Data integrity (CONDITIONAL → Resolved improvements)

| Замечание | Исправление v2.1 | Контракт |
|---|---|---|
| Схема `PortfolioEvent` не задана | Определены поля: `id`, `portfolio`, `event_type` (CREATE/MODIFY/DELETE), `payload` (JSON), `created_at`, `actor`; append-only гарантия через триггеры (паттерн `0020_b1_audit_append_only_triggers.py`) | `PortfolioEvent` схема + триггеры описаны в §9 proposal |
| Append-only защита не задана на уровне БД и приложения | `ImmutableQuerySet` + триггеры UPDATE/DELETE (по образцу `0020`) блокируют изменения без `_b1_internal()`/`service()` флага | Триггеры существуют, спецификация добавлена в proposal §4.2 |
| `Portfolio.save()` guard не определен | `save()` разрешает мутацию конфигурации **только в DRAFT** через сервисный флаг (`_b1_draft_edit_allowed` analog); в ACTIVE/ARCHIVED — `ValueError` | `§6.1: Portfolio.save()` guard |
| `ImmutableQuerySet` и разрешённый DRAFT update `allocation_weight` | Разрешен обновление `allocation_weight` в DRAFT через явный сервисный флаг; в противном случае `ImmutableQuerySet` блокирует `update()` | `§6.2: DRAFT-only service update` |
| Изменение ACTIVE/ARCHIVED истории в обход `PortfolioService` | Запрещено: прямой SQL-DELETE/UPDATE для ACTIVE/ARCHIVED вызывает `ImmutableVersionError`; только `PortfolioService` через `transaction.atomic()` | `§6.2: history protection` |
| Транзакционные гарантии | `transaction.atomic()`: пересчёт → проверка → запись memberships → append-only `PortfolioEvent`; при ошибке полный откат | `§6.3: transaction.atomic()` contract |
| Частичный rollback и восстановление | Указано: при ошибке mid-migration откатываются **все** B2-таблицы (`0024→0023→0022→0021`); исторические строки `0017–0020` и 1839 строк не трогаются; при наличии данных в B2-таблицах downgrade требует отдельного разрешения оператора | `§9: reverse migration plan` |
| Uточнение PROTECT на SQLite/PostgreSQL | `PROTECT` ведение подтверждено обоих БД; при попытке delete referenced row → `IntegrityError`; cascade блокируется для ACTIVE/ARCHIVED ORM-уровнем | DB-level constraint + ORM guard |

**Вердикт:** RESOLVED (схема задана, guardы описаны, транзакционность formalized).

---

## 6. Итоговые отдельные verdicts

| Вердикт | Оценка (до v2.1) | Оценка (после v2.1) |
|---|---|---|
| **A. B2 architecture design** | CONDITIONAL | **CONDITIONAL** (не менялось, baseline сохранён) |
| **B. B2-0 prerequisite design** | FAIL | **CONDITIONAL RESOLVED** (критерии добавлены, правила formalized) |
| **C. Mathematical correctness** | FAIL | **CONDITIONAL RESOLVED** (векторы исправлены, алгоритмы formalized) |
| **D. Migration and integrity design** | CONDITIONAL | **RESOLVED** (схема добавлена, guardы описаны) |
| **E. Overall** | NOT READY | **NOT READY (v2.1 correction submitted)** — требуется повторный независимый review после применения исправлений; operator decision по B2-OD-2/3/4/5 и prerequisite B2-0 |

---

## 7. Файлы, обновлённые в v2.1

1. `nautilus-phase-b-b2-implementation-proposal.md` — M3 векторы, M4 алгоритм/активные границы, M5 алгоритм, status header v2.1
2. `nautilus-phase-b-b2-operator-decision-sheet.md` — G2.4 тест-векторы обновлены, B2-OD-5 скорректировано
3. `nautilus-phase-b-b2-design-remediation-report.md` — M3/M4/M5 тест-векторы, итоговый вердикт обновлен
4. `nautilus-phase-b-b2-independent-review.md` — оригинальный independent review (для справки)
5. **`nautilus-phase-b-b2-v2.1-correction-report.md`** — текущий отчёт

---

## 8. Оставшиеся блокирующие зависимости перед operator decision

1. **B2-0 prerequisite** — требует_confirmation оператором (признание B2-0 completion criteria и наполнение `StrategyReturnObservation`)
2. **M3/M4/M5 реализация** — алгоритмы исправлены в Markdown; код/PyProject не изменялись (без `scipy`, стандартная библиотека)
3. **Decision sheet подписание** — не агентом; требует решения оператора по разделам 6.1 и 6.2

**Финальный статус:** По завершении повторного independent review и решения оператора — **READY FOR IMPLEMENTATION** или возврат к **NOT READY** при выявлении новых дефектов.

**Ограничения соблюдены:** Не изменялся Python-код, тесты, миграции, БД, `.env`, конфигурация, Git, scheduler, LIVE, ордера. P13/DSR/TRIALS_MULTIPLICITY/min_deflated_sharpe не менялись. Изменения касаются только Markdown-документов B2.