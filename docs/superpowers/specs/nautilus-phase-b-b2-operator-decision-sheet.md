# NAUTILUS — PHASE B / B2: Operator Decision Sheet (REMEDIATED)
## Portfolio Construction Engine | Post-G1 Design Gate | v2.0

**ВНИМАНИЕ: ЛИСТ НЕ ПОДПИСАН. РЕАЛИЗАЦИЯ B2 НЕ РАЗРЕШЕНА.**

**Дата:** 2026-12-26
**Gate:** G1 ACCEPTED, B1 закрыт → подготовка B2 (после устранения BL-1…BL-5)
**Статус:** PENDING OPERATOR RESOLUTION
**Verdict:** PENDING — требуется повторный независимый READ-ONLY review (v2.1) и отдельное решение оператора

---

## 1. Подтверждённое состояние

| Факт | Статус |
|---|---|
| G0 / G1 | PASS + подпись; **G1 ACCEPTED, B1 закрыт** |
| B1-OD-1 | RESOLVED: `const_weight_max = 0.4000` |
| B2 дизайн | v2.0: BL-1…BL-5 устранены в `nautilus-phase-b-b2-implementation-proposal.md`; требуется повторный READ-ONLY review |
| P13 | `TRIALS_MULTIPLICITY=776`, `min_deflated_sharpe=0.9500`, `effective_dsr()` fail-closed — неизменны |
| Реализация B2 | **НЕ РАЗРЕШЕНА** |

---

## 2. Решения оператора

### 2.1 B2-OD-2 — Отдельная модель `StrategyVersion` (из G0)

| Аспект | Содержание |
|---|---|
| Точная формулировка G0 | «Whether to create separate `StrategyVersion` model: Keep in BacktestResult (current) or separate model» |
| Факт B1 | Отдельная модель `StrategyVersion` создана (`apps/strategies/models.py`, миграция `0017`), FK `BacktestResult.version` (`0018`); proposal v2 §3 подтверждает |
| **A (рекомендуется)** | Подтвердить отдельную модель `StrategyVersion`; `PortfolioMembership.strategy_version` → `PROTECT` |
| **B** | Пересмотреть структуру — риск нарушения принятого G1 и исторических связей |
| Требует решения оператора | **ДА** |

### 2.2 B2-OD-3 — `Portfolio.dsr_gate_threshold` и защита P13

| Опция | Содержание | Последствия |
|---|---|---|
| **A (рекомендуется)** | **Не добавлять** поле; использовать только `StrategyLifecycleService._evaluate_linked_evidence(version)` (`apps/strategies/lifecycle.py:62-108`), который берёт `SystemGlobalSettings.get_settings()` и `effective_dsr(result)` без `expected_trials` | P13 защищён по построению; `settings`/`expected_trials` не открыты в сервисе B2 |
| **B** | Поле только для чтения, жёстко `0.9500` | Избыточно, риск будущего override |
| **C** | Per-portfolio override | **Нарушает DM-03/P13; недопустимо без пересмотра G0** |

**Требует решения оператора:** **ДА** (блокирует B2-1).

### 2.3 B2-OD-4 — Min-variance без новых зависимостей

| Опция | Содержание | Последствия |
|---|---|---|
| **A (рекомендуется)** | Реализовать M4/M5 на стандартной библиотеке с `Σ_reg = Σ + 1e-8·I` и детерминированным алгоритмом (proposal v2 §6.4), без `scipy` и без правок `pyproject.toml` | Зависит от prerequisite B2-0 (наличия observation) |
| **B** | Отложить B2.5 до отдельного решения о `scipy` | B2 неполный |
| **C** | Добавить `scipy` | **Запрещено текущими границами** (инфраструктура) |

**Требует решения оператора:** **ДА**.

### 2.4 B2-OD-5 (НОВОЕ) — Математическая неосуществимость `N=2`

**Обнаружено при устранении BL-2:** при `const_weight_max = 0.4000` (B1-OD-1/DM-08) и требовании `Σw = 1` portfolio из `N=2` участников неосуществим: максимум суммы весов `2 × 0.40 = 0.80 < 1`. Минимальное возможное `N` при `max=0.40` — **3**; additionally требуется `N × const_weight_min ≤ 1`.

| Опция | Содержание | Последствия |
|---|---|---|
| **A (рекомендуется)** | Сохранить config `min_strategies=2` (DM-11), но ввести сервисное условие осуществимости `N × const_weight_max ≥ 1` → для распределения фактически `N ≥ 3`; тест C-04 ожидает `ConstraintViolationError` при `N=2` | Без изменения DM-11 и B1-OD-1; явно фиксирует границу |
| **B** | Отложить разрешение до B4-OD-4 (`min_strategies`: 2 vs 3) | Блокирует B2-3 |
| **C** | Повысить `const_weight_max` | **Нарушает B1-OD-1 (0.40); не рекомендуется** |

**Требует решения оператора:** **ДА**.

### 2.5 Prerequisite B2-0 — Источник доходностей (BL-1/BL-3)

**Факт из кода:** масштабная P13-кампания `scripts/run_full_walkforward.py:104` использует `store_curves=False`; `_compact_folds` (`apps/strategies/backtest.py:475-487`) удаляет `oos_curve`/`oos_trade_list`; `_metrics` (`backtest.py:408-461`) хранит только агрегаты. Надёжного persisted strategy-level return series нет.

**Решение дизайна (не требует отмены):**
- `RiskManager._return_correlation()` (`apps/risk/services.py:53-86`) **запрещён** для portfolio allocation (парная, а не стратегическая корреляция; `1.0` для одной пары).
- Введена B2-native таблица `StrategyReturnObservation` (proposal v2 §4.2–4.3) с UTC 1h-барами, inner-join alignment, `MIN_COMMON_OBSERVATIONS=30`, fail-closed при недостаточном пересечении наблюдений.
- Пока наблюдения не заполнены, методы M2–M5 заблокированы; бэкфилл исторических 1839 строк запрещён.

**Требует подтверждения оператора:** **ДА** — признать B2-0 prerequisite B2 и запрет парной корреляции.

### 2.6 Зафиксированные ограничения (не кнопки выбора)

- Две версии одной `Strategy` в одном `Portfolio` **запрещены** (`uq_portfolio_strategy`) → устранена неоднозначность BL-5.
- HHI ≤ 0.25 и portfolio DSR gate относятся к **B3**, не к B2 (HHI≤0.25 при N=3 неосуществим: min = 1/3).
- `_b1_internal()` и триггеры `StrategyVersion` остаются ограничением B5 (оговорка G1).
- Источник корреляции — только `StrategyReturnObservation` (strategy-level).

---

## 3. Подтверждённые параметры

| Параметр | Значение | Основание |
|---|---|---|
| `const_weight_max` | `0.4000` | DM-08 + B1-OD-1 |
| `const_weight_min` | `0.0500` | DM-09 |
| `correlation_threshold` | `0.7000` | DM-10 (strategy-level correlation) |
| `min_strategies` / `max_strategies` | `2` / `6` | DM-11 / DM-13 (см. B2-OD-5) |
| `min_deflated_sharpe` | `0.9500` | DM-03 (неизменяемо) |
| `TRIALS_MULTIPLICITY` | `776` | DM-04 (неизменяемо) |
| `LOOKBACK_BARS` / `MIN_COMMON_OBSERVATIONS` | `720` (30 дн.) / `30` | proposal v2 §4.3 |

---

## 4. Границы B2 (после отдельного разрешения)

**Включает:** таблицы `0021–0024` (`StrategyReturnObservation`, `Portfolio`, `PortfolioMembership`, `PortfolioEvent`), 5 методов M1–M5, ограничения C-01…C-12, `PortfolioService`, тест-векторы, регрессия B1/P13.

**Исключено:** реализация до отдельного разрешения; B3 (HHI, portfolio DSR gate), B4, B5; P13/DSR изменения; LIVE/ордера/scheduler; production DB/миграции; `.env`/инфраструктура; destructive Git; 6 предсуществующих UI-падений и `test_counts.txt`; подписание decision sheet агентом.

---

## 5. G2 Acceptance Checklist (с тест-векторами)

| # | Критерий | Тест-вектор | Статус |
|---|---|---|---|
| G2.1 | 4 новые таблицы, diff B1/P13 пуст | `0021–0024`, `git diff` | [Pending] |
| G2.2 | `uq_portfolio_strategy`, `uq_portfolio_strategy_version`, `PROTECT` | C-10, C-11 | [Pending] |
| G2.3 | P13 через `_evaluate_linked_evidence`, без `settings`/`expected_trials` | C-08, C-09; BL-4 signature check | [Pending] |
| G2.4 | M1–M5 детерминированные векторы | M1-PASS/FAIL, M2-PASS/FAIL/ZERO, M3-PASS/FAIL (ERC≠inv-vol, векторы `(0.3900,0.3163,0.2937)`/`(0.3700,0.3392,0.2908)`), M4-PASS/FAIL (включая активные границы `(0.4000,0.3840,0.2160)`), M5-PASS/FAIL (алгоритмический `(0.2001,0.3999,0.3999)`/`DR=0.838508`) | [Pending] |
| G2.5 | Ограничения C-01…C-07, без клиппинга | C-01…C-07 | [Pending] |
| G2.6 | Prerequisite B2-0; при отсутствии данных M2–M5 fail-closed | C-07 + тест пустого хранилища наблюдений | [Pending] |
| G2.7 | Нет `dsr_gate_threshold`; P13 константы неизменны | BL-4 тесты | [Pending] |
| G2.8 | Нет LIVE/ордеров/scheduler | проверка границ | [Pending] |
| G2.9 | Миграции forward/reverse без потери данных | C-12 | [Pending] |
| G2.10 | B1 (34) + P13 (77) regression; отдельное разрешение | pytest + подпись | [Pending] |

---

## 6. Separate Approval Sections (НЕ ЗАПОЛНЯТЬ ЗА ОПЕРАТОРА)

### 6.1 Решение по проектированию

- [ ] B2-OD-2: A (подтвердить отдельную `StrategyVersion`) / B: ________
- [ ] B2-OD-3: A (без `dsr_gate_threshold`) / B / C: ________
- [ ] B2-OD-4: A (без новых зависимостей) / B: ________
- [ ] B2-OD-5: A (`N × max ≥ 1`, allocate N≥3) / B / C: ________
- [ ] Prerequisite B2-0 и запрет `RiskManager._return_correlation()`: принять / отклонить: ________
- [ ] Запрет двух версий одной `Strategy` в портфеле: подтвердить: ________

**Design verdict:** ________________________ (PASS / CONDITIONAL PASS / FAIL)
**Дата:** ________________________

### 6.2 Отдельное разрешение на реализацию B2

- [ ] Разрешить реализацию B2 в границах раздела 4 (B2-0 … B2-7)
- [ ] Разрешить миграции `0021–0024` и применение **только** к одноразовой тестовой БД
- [ ] Подтвердить: production DB, `.env`, scheduler, LIVE, ордера, Git и P13 не затрагиваются
- [ ] Подтвердить: G2 требует отдельной приёмки и не подписывается агентом

**Operator:** ________________________
**Date:** ________________________
**Implementation authorization:** ________________________ (APPROVED / NOT APPROVED)

---

**STOP:** До заполнения раздела 6.2 и повторного независимого review реализация B2 не начинается.
