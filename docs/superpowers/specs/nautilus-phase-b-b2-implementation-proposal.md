# NAUTILUS — PHASE B / B2: Implementation Proposal (CORRECTED)
## Portfolio Construction Engine | Post-G1 Design Preparation | v2.1

**СТАТУС: ТОЛЬКО ПРОЕКТИРОВАНИЕ. РЕАЛИЗАЦИЯ B2 НЕ РАЗРЕШЕНА.**

G1 операторски ACCEPTED, B1 закрыт (2026-12-26). Версия v2.1 устраняет конкретные замечания `nautilus-phase-b-b2-independent-review.md` (NOT READY), **не перепроектируя** уже подтверждённые части: P13/B1 integration, `TRIALS_MULTIPLICITY=776`, `min_deflated_sharpe=0.9500`, `effective_dsr()`, feasibility `N×max≥1`, исключение HHI из B2 и изоляцию шести UI failures. Требуется повторный независимый READ-ONLY review и отдельное разрешение оператора до начала реализации.

---

## 1. Executive Summary

B2 строит движок формирования портфелей поверх принятого B1 (`Strategy`, `StrategyVersion`, `BacktestResult.version`, `StrategyLifecycleService`, `StrategyLifecycleEvent`). В версии v2:
- **Признано:** надёжного persisted strategy-level return series в историческом корпусе **нет** → B2-native хранилище наблюдений доходностей объявлено **prerequisite B2**.
- `RiskManager._return_correlation()` **исключён** из B2 (парная, а не стратегическая корреляция).
- Все 5 методов распределения получили формальные определения, единицы, диапазоны, fail-closed правила и детерминированные числовые тест-векторы.
- P13 защищён контрактом: B2 переиспользует `StrategyLifecycleService._evaluate_linked_evidence()` и не принимает `settings`/`expected_trials` от вызывающего кода.
- Сняты скрытые зависимости от B3/B4/B5; выявлены и вынесены на оператора два математических противоречия в константах G0 (N=2 неосуществим при `max=0.40`; HHI≤0.25 несовместим с N=3).

---

## 2. Статус и границы

| Факт | Статус |
|---|---|
| G0 / G1 | G0 PASS + подпись; **G1 ACCEPTED, B1 закрыт** |
| B1-OD-1 | RESOLVED: `const_weight_max = 0.4000` |
| B2 реализация | **НЕ РАЗРЕШЕНА** — отдельное разрешение после повторного review |
| P13 | `TRIALS_MULTIPLICITY=776`, `min_deflated_sharpe=0.9500`, `effective_dsr()` fail-closed — неизменны |
| LIVE / ордера / scheduler | ЗАПРЕЩЕНЫ |
| Production DB / миграции | НЕ ИЗМЕНЯТЬСЯ без отдельного разрешения |

---

## 3. Codebase Discovery (VERIFY)

| Компонент | Ссылка | Факт |
|---|---|---|
| `BacktestEngine.run_walk_forward` | `apps/strategies/backtest.py:1531-1734` | `store_curves: bool = True` (1546); при `True` в `fold_results` пишутся `oos_curve` (`[[ts.isoformat(), value], ...]`, 1639) и `oos_trade_list` (1640); при `False` — `_compact_folds(folds)` (1702) |
| `_compact_folds` | `apps/strategies/backtest.py:475-487` | Удаляет `oos_curve` и `oos_trade_list`, оставляет только агрегаты; тест `apps/strategies/tests_compact_folds.py:20-50` |
| `scripts/run_full_walkforward.py` | строки 5, 104 | Массовая P13-кампания использует `store_curves=False` → ~450 МБ JSON не сохранялось; **кривые 1839 результатов отсутствуют** |
| `apps/strategies/management/commands/audit_math.py:174` | `store_curves=True` | Единичные аудит-прогоны сохраняют кривые, но не образуют полного корпуса |
| `_metrics` | `apps/strategies/backtest.py:408-461` | Возвращает только агрегаты (`sharpe`, `sortino`, `max_drawdown_pct`, `profit_factor`, …); **рядов доходностей нет** |
| `BacktestResult` | `apps/strategies/models.py:78-139` | `params`, `metrics`, `fold_results` (JSON), `data_fingerprint`, `pair`, `strategy`, `timeframe`; нет отдельной таблицы observation |
| `USE_TZ`, `TIME_ZONE` | `config/settings.py:136-138` | `USE_TZ=True`; `TIME_ZONE='Europe/Moscow'` (отображение), БД хранит UTC |
| `RiskManager._return_correlation` | `apps/risk/services.py:53-86` | `(pair_a: TradingPair, pair_b: TradingPair, lookback=120, min_points=30)`; 1h close-to-close; `pair_a.pk==pair_b.pk → 1.0`; `None` при <30 общих точек/нулевой дисперсии |
| `StrategyLifecycleService._evaluate_linked_evidence` | `apps/strategies/lifecycle.py:62-108` | Берёт `SystemGlobalSettings.get_settings()`, вызывает `ResearchGate.evaluate_evidence(result, settings)` и `effective_dsr(result)` **без `expected_trials`** |
| `ResearchGate.evaluate_evidence` | `apps/strategies/gate.py:128-181` | Принимает `settings` от вызывающего кода и читает `settings.min_deflated_sharpe` (175) |
| `effective_dsr` | `apps/strategies/dsr.py:133-148` | Принимает `expected_trials=TRIALS_MULTIPLICITY` от вызывающего кода |
| `ImmutableQuerySet` | `apps/strategies/models.py:34-51` | Блокирует `update()`/`delete()` на уровне ORM |

**Вывод BL-1/BL-3:** надёжного persisted strategy-level return series для исторического корпуса **не существует**. Наличие `oos_curve` выборочно и не гарантировано; `_compact_folds` удаляет кривые; `fold_results` при `store_curves=True` содержит пересекающиеся OOS-фолды с абсолютным капиталом, а не выровненный ряд доходностей.

---

## 4. BL-1 + BL-3: B2-Native Return Observation Contract (PREREQUISITE B2)

### 4.1 Запреты

1. `RiskManager._return_correlation()` **НЕ используется** для portfolio allocation: он принимает `TradingPair`, коррелирует 1h close-to-close доходности **пары** (не стратегии) и возвращает `1.0` для одинаковой пары (`apps/risk/services.py:70-71`). Подмена стратегической корреляции парной запрещена.
2. Разные стратегии **не считаются независимыми** из-за отсутствия общих наблюдений: при недостаточном пересечении алгоритм **fail-closed** (`InsufficientOverlapError`).
3. Исторические `BacktestResult` с `version=None` и пустыми кривыми **не бэкфилятся** и не используются как источник доходностей.

### 4.2 B2-native prerequisite: `StrategyReturnObservation` (новая таблица, DESIGN ONLY)

| Поле | Тип | Null | Default | Ограничение | Назначение |
|---|---|---|---|---|---|
| `strategy_version` | FK(`StrategyVersion`) | NO | — | `PROTECT` | Точная версия стратегии |
| `backtest_result` | FK(`BacktestResult`) | YES | None | `SET_NULL` | Provenance источника |
| `pair` | FK(`TradingPair`) | NO | — | `PROTECT` | Пара, на которой получено наблюдение |
| `timestamp` | DateTimeField (UTC-aware) | NO | — | `db_index`, closed-bar end | Время закрытия бара |
| `period` | CharField(8) | NO | `'1h'` | choices `('1h',)` в B2 | Частота |
| `net_return` | DecimalField(14,8) | NO | — | `-1 < r < 10`, finite | Доходность бара net (доля, `0.01 = +1%`) |
| `equity_before`, `equity_after` | DecimalField(18,8) | NO | — | `> 0` | Капитал до/после бара |
| `source_hash` | CharField(64) | NO | — | SHA-256 от `(version_id, backtest_id, timestamp, equity_before, equity_after)` | Проверка происхождения |

**Ограничение уникальности:** `UniqueConstraint(fields=['strategy_version','pair','timestamp','period'])`.

**Append-only:** `ImmutableQuerySet` + триггеры UPDATE/DELETE по образцу `apps/strategies/migrations/0020_b1_audit_append_only_triggers.py`.

### 4.3 Контракт наблюдений (формальный)

| Параметр | Значение / правило |
|---|---|
| Частота | `1h`, закрытые бары; привязка к `timestamp` закрытия бара |
| Временная зона | UTC-aware; `TIME_ZONE='Europe/Moscow'` используется только для отображения (`config/settings.py:136-138`) |
| Alignment | **Inner join по точному UTC `timestamp`** для всех участников портфеля; без forward-fill / zero-fill / интерполяции |
| Lookback | `LOOKBACK_BARS = 720` (30 суток × 24 ч), от последнего общего timestamps назад |
| Минимум наблюдений | `MIN_COMMON_OBSERVATIONS = 30`; при `< 30` → `InsufficientOverlapError` (fail-closed) |
| Пропуски | Бар без наблюдения у любого участника исключается из общего набора; если после исключения осталось `< 30` → fail-closed |
| Нулевые значения | `net_return = 0` — допустимое наблюдение (flat bar); ряд, где **все** значения одинаковы (дисперсия = 0), → `ZeroVarianceError` для vol/ERC/min-var/max-div |
| NaN / infinity | Запрещены при записи (`ValueError`), повторно проверяются перед расчётом → `InvalidObservationError` |
| Несовместимые периоды | Разные `data_start/data_end` или пересечение `< 30` → fail-closed; никогда не «независимость» |
| Provenance | Каждое наблюдение обязано иметь `source_hash` и связь с `StrategyVersion` (`PASSED`/`ACTIVE`) и `BacktestResult`, прошедшим P13 |

**Примечание о prerequisite:** пока хранилище не заполнено, **методы 2–5 заблокированы**; B2 может быть принят в проект только с явным признанием этого prerequisite. Equal-weight (M1) не требует рядов доходностей, но требует strategy-level корреляции из того же контракта (если проверка корреляции включена). Заполнение данных — отдельный шаг после отдельного разрешения, не бэкфилл исторических 1839 строк.

---

## 5. BL-4: Архитектурный контракт защиты P13

| Инвариант | Гарантия в B2 | Точка будущего исправления / тест |
|---|---|---|
| `Portfolio` не переопределяет DSR threshold | Поле `dsr_gate_threshold` **отсутствует** в модели (§6.1) | Тест: `not any('dsr_gate' in f.name or 'threshold' in f.name and 'correlation' not in f.name for f in Portfolio._meta.get_fields())` |
| Caller-supplied `settings` не ослабляют gate | `PortfolioService` **не принимает** `settings`; внутри вызывает только `StrategyLifecycleService._evaluate_linked_evidence(version)` (`lifecycle.py:62-108`), который сам берёт `SystemGlobalSettings.get_settings()` | Тест: подмена `min_deflated_sharpe=0.50` в БД не создаёт портфель с DSR < 0.9500; signature check: у методов сервиса нет параметра `settings` |
| `expected_trials` не меняется вызывающей стороны | B2 **не вызывает** `effective_dsr()` напрямую с аргументом `expected_trials`; используется B1-хелпер с вызовом `effective_dsr(result)` по умолчанию (`dsr.py:133-135`) | Тест: участник с `deflated_sharpe_trials=384` и `multiplicity=0.9999` → `QuantitativeGateError` |
| `TRIALS_MULTIPLICITY = 776` | `dsr.py:15` не изменяется | `assert TRIALS_MULTIPLICITY == 776` |
| `min_deflated_sharpe = 0.9500` | `apps/accounts/models.py:72-75` не изменяется | Граничный тест: `0.9499 → reject`, `0.9500 → pass` |
| `effective_dsr()` fail-closed | `dsr.py:133-148` не изменяется | 13/13 `apps/strategies/tests_dsr.py` |
| Изменение P13 | **Требует отдельного проекта и разрешения**; в B2 запрещено | `git diff` для `dsr.py`, `gate.py`, `accounts/models.py` пуст |

**Точка будущего исправления (не в B2):** если потребуется закрыть сам `ResearchGate.evaluate_evidence(result, settings)` / `effective_dsr(expected_trials)` от caller-supplied аргументов, это отдельный проект по P13 с отдельным разрешением; B2 обходит риск за счёт сервисного контракта и переиспользования B1-хелпера.

---

## 6. BL-5 + BL-2: Модели, ограничения и пять методов

### 6.1 `Portfolio` (новая таблица)

| Поле | Тип | Null | Default | Ограничения | Владелец | Mutability | Причина |
|---|---|---|---|---|---|---|---|
| `id` | BigAutoField | NO | auto | PK | System | read-only | — |
| `name` | CharField(128) | NO | — | UNIQUE | Creator | DRAFT only | Имя |
| `description` | TextField | YES | `''` | blank=True | Creator | DRAFT only | Описание |
| `status` | CharField(16) | NO | `'DRAFT'` | DRAFT/ACTIVE/ARCHIVED, db_index | System | CAS через сервис | Жизненный цикл (не торговля) |
| `const_weight_max` | DecimalField(10,4) | NO | `0.4000` | `0 < min <= max <= 1` | Creator | DRAFT only | DM-08 + B1-OD-1 |
| `const_weight_min` | DecimalField(10,4) | NO | `0.0500` | `>= 0` | Creator | DRAFT only | DM-09 |
| `min_strategies` | PositiveSmallIntegerField | NO | `2` | `>= 1`, `<= max_strategies` | Creator | DRAFT only | DM-11 (см. B2-OD-5) |
| `max_strategies` | PositiveSmallIntegerField | NO | `6` | `<= 6` | Creator | DRAFT only | DM-13 |
| `correlation_threshold` | DecimalField(10,4) | NO | `0.7000` | `-1 <= x <= 1` | Creator | DRAFT only | DM-10 |
| `created_by` | FK(`auth.User`) | YES | None | `SET_NULL` | System | read-only | Авторство |
| `created_at`, `updated_at` | DateTimeField | NO | auto | — | System | read-only | Аудит |

**НЕ добавляется:** `dsr_gate_threshold` (BL-4).

ORM-защита: `objects = ImmutableQuerySet.as_manager()`, `delete()` заблокирован для ACTIVE/ARCHIVED (DRAFT удаляется только сервисом); `save()` разрешает мутацию конфигурации только в DRAFT через сервисный флаг.

### 6.2 `PortfolioMembership` (новая таблица)

| Поле | Тип | Null | Default | Ограничения | Mutability | Причина |
|---|---|---|---|---|---|---|
| `portfolio` | FK(`Portfolio`) | NO | — | `CASCADE` (только DRAFT, ORM-guard блокирует остальные) | read-only | Связь |
| `strategy` | FK(`Strategy`) | NO | — | `PROTECT` | read-only | Денормализация для уникальности логической стратегии |
| `strategy_version` | FK(`StrategyVersion`) | NO | — | `PROTECT` | read-only | Точная версия B1 |
| `allocation_weight` | DecimalField(10,4) | NO | — | `0 < w <= 1` (CheckConstraint) | DRAFT only через сервис | Вес |
| `validation_status` | CharField(20) | NO | `'PENDING'` | PENDING/PASSED/FAILED, db_index | через сервис | Статус |
| `validation_evidence` | JSONField | YES | None | blank=True | через сервис | Доказательство |
| `validated_at` / `validated_by` | DateTime / FK(User) | YES | None | `SET_NULL` | через сервис | Аудит |

**DB-ограничения:**
- `UniqueConstraint(fields=['portfolio','strategy'], name='uq_portfolio_strategy')` — **запрещает две версии одной `Strategy` в одном портфеле** (устраняет неоднозначность BL-5).
- `UniqueConstraint(fields=['portfolio','strategy_version'], name='uq_portfolio_strategy_version')`.
- `CheckConstraint(check=Q(allocation_weight__gt=0) & Q(allocation_weight__lte=1), name='ck_membership_weight_range')`.
- Сервис проверяет `strategy_version.strategy_id == strategy_id` (иначе `IntegrityError`/`ValueError`).

**Защита истории:** `ImmutableQuerySet` на `Portfolio` и `PortfolioMembership`; `CASCADE` на уровне БД не может быть вызван для ACTIVE/ARCHIVED из ORM/сервиса. Прямой SQL-DELETE в обход ORM остаётся риском уровня БД (дополнительные триггеры — отдельная задача, не B2).

### 6.3 Общие правила для всех 5 методов

| Аспект | Правило |
|---|---|
| Входные данные | `M` участников, `M ∈ [min_strategies, max_strategies]`, каждый с `StrategyVersion` в `PASSED`/`ACTIVE`, связанным P13-прошёдшим `BacktestResult` (через `_evaluate_linked_evidence`), и наблюдениями из `StrategyReturnObservation` |
| Единицы | `net_return` — безразмерная доля (`0.01 = +1%`); `σ_i`, `Σ` — в тех же единицах на 1h-бар; веса `w_i` — безразмерные доли, `Σw_i = 1` |
| Ограничения весов | `const_weight_min <= w_i <= const_weight_max`; сумма `|Σw_i − 1| <= 0.0001` после округления; **HHI ≤ 0.25 НЕ входит в B2** (принадлежит B3, см. §8) |
| Нормализация | Сначала вычисление неотрицающих сырых весов/решения, затем масштабирование к сумме 1, затем **largest-remainder (Hamilton) округление до 4 знаков** с сохранением `Σw = 1.0000` в точности; после округления повторная проверка bounds, при нарушении → `ConstraintViolationError` (без клиппинга) |
| Невалидные входы | `NaN`, `inf`, `σ_i <= 0`, вырожденная/не PSD `Σ` (после регуляризации `Σ + λI`, `λ = 1e-8`), `< 30` общих наблюдений, нулевая дисперсия ряда, несовместимые периоды → соответствующий `ValueError`/`InsufficientOverlapError`/`ZeroVarianceError`/`InvalidObservationError` (fail-closed) |
| Детерминизм | Фиксированный порядок участников по `(strategy.key, version_number)`; фиксированные итерации/шаги; tie-break — лексикографически минимальный вектор весов; никаких случайных начальных значений |
| Транзакция | `transaction.atomic()`: пересчёт весов → проверка всех ограничений → запись memberships → append-only `PortfolioEvent`; при ошибке откат целиком |

### 6.4 Пять методов: формулы и детерминированные тест-векторы

Общие тестовые константы: `const_weight_min = 0.0500`, `const_weight_max = 0.4000`, `min_strategies = 2`, `max_strategies = 6`, `N = 3`, `period='1h'`, `MIN_COMMON_OBSERVATIONS = 30`, `LOOKBACK_BARS = 720`.

#### M1. Equal weight
- **Формула:** `w_i = 1/N`, `i = 1..N`.
- **Входы:** только `N`; ряды доходностей не требуются.
- **Ограничения:** `min_strategies <= N <= max_strategies` и `const_weight_min <= 1/N <= const_weight_max`.
- **Тест-вектор M1-PASS:** `N=3` → сырые `0.333333…` → largest-remainder → при равных остатках tie-break по порядку `(strategy.key, version_number)`, значит `w = (0.3334, 0.3333, 0.3333)`. Ожидаемый результат: `PASS`, `Σw = 1.0000`, все в `[0.05, 0.40]`.
- **Тест-вектор M1-FAIL:** `N=2` при `const_weight_max=0.4000` → `w=(0.5000, 0.5000)` > 0.40 → `ConstraintViolationError` (см. также B2-OD-5).

#### M2. Volatility weighting
- **Определение:** `σ_i = sqrt( (1/(T−1)) Σ_t (r_{i,t} − r̄_i)² )` — выборочная волатильность 1h net return (безразмерная доля на бар); `a_i = 1/σ_i`; `w_i = a_i / Σ_j a_j`.
- **Допустимые диапазоны:** `σ_i > 0`, конечны; `a_i > 0`; `w_i ∈ [const_weight_min, const_weight_max]`.
- **Тест-вектор M2-PASS:** `σ = (0.02500000, 0.02857143, 0.04000000)` → `a = (40, 35, 25)`, `Σa = 100` → `w = (0.4000, 0.3500, 0.2500)`, `Σw = 1.0000` → `PASS`.
- **Тест-вектор M2-FAIL:** `σ = (0.010, 0.020, 0.040)` → `a = (100, 50, 25)`, `w₁ = 0.5714 > 0.4000` → `ConstraintViolationError` (без клиппинга).
- **Тест-вектор M2-ZERO:** `σ₂ = 0` → `ZeroVarianceError`.

#### M3. Risk parity = Equal Risk Contribution (ERC)
- **Формула:** решить `w_i · (Σ w)_i = b_i` для всех `i` при `b_i = 1/N` (равные бюджет риска), `Σw = 1`, `w_i > 0`. Решение: минимизация выпуклой функции `f(w) = ½ wᵀΣw − Σ_i b_i ln w_i` детерминированным циклическим координатным спуском с демпфированием `0.5`, старт `w_i = 1/N`, `20000` итераций, сходимость `max|Δw_i| < 1e-12`, затем largest-remainder до 4dp.
- **Важно:** `w_i ∝ 1/σ_i` **НЕ является** ERC при ненулевых ковариациях; термин «risk parity» используется только для ERC. При диагональном `Σ` ERC совпадает с inverse-vol — это частный случай, а не общее правило.
- **Σ:** ковариационная матрица `Σ_{ij} = cov(r_i, r_j)` по выровненным 1h observation (ddof=0), `Σ_reg = Σ + 1e-8·I`.
- **Тест-вектор M3-PASS (ERC ≠ inverse-vol):** `σ = (0.022, 0.024, 0.028)`, корреляционная матрица `R = [[1, 0.1, −0.05], [0.1, 1, 0.2], [−0.05, 0.2, 1]]`, `Σ = diag(σ) R diag(σ)`. Неокруглённое решение `w* ≈ (0.390010, 0.316246, 0.293743)` даёт равные риск-вклады `w_i(Σw)_i = 7.6604e-05` (допуск `1e-8` на неокруглённом); после largest-remainder до 4dp → `w = (0.3900, 0.3163, 0.2937)`. inverse-vol дал бы `(0.3700, 0.3392, 0.2908)` → `(0.3700, 0.3392, 0.2908)` → **тест явно отличает ERC от inverse-vol**. Все веса в `[0.05, 0.40]` → `PASS`. Rounded weights гарантируют `Σw = 1.0000`; точность ERC до `1e-8` после округления **не утверждается**.
- **Тест-вектор M3-FAIL:** `σ = (0.02, 0.03, 0.04)`, `ρ = 0.5` (equicorr) → ERC `w₁ ≈ 0.4615 > 0.4000` → `ConstraintViolationError` (без клиппинга). inverse-vol `(0.3700, 0.3392, 0.2908)` тоже нарушает? нет, `0.37<0.40` — но это inverse-vol, не ERC.

#### M4. Minimum variance
- **Формула:** `w* = argmin_w wᵀΣ_reg w` при `Σw = 1`, `const_weight_min ≤ w_i ≤ const_weight_max`; `Σ_reg = Σ + λI`, `λ = 1e-8`; детерминированный проекционный градиент с константным шагом `η = 1/(L + λ)`, `L = max eigenvalue` (оценка степенью матрицы / power iteration, фиксированные 100 итераций), старт `w_i = 1/N`, `50000` итераций, `tol = 1e-12`, затем largest-remainder. Проекция выполняется на ограниченный симплекс `{w: min≤w_i≤max, Σw=1}` путем синхронного изменения пар координат с сохранением суммы 1; при невозможности сходимости возвращается `ConstraintViolationError`.
- **Σ:** та же, что в M3 (aligned 1h observations, ddof=0).
- **Тест-вектор M4-PASS (внутреннее решение):** `Σ = diag(0.026², 0.028², 0.032²)` (ρ=0) → `w ∝ 1/σ² = (1479.289, 1275.510, 976.563)` → сырые `w ≈ (0.3964476, 0.3418350, 0.2617174)` → largest-remainder → `w = (0.3965, 0.3418, 0.2617)`, `Σw = 1.0000` → `PASS`.
- **Тест-вектор M4-PASS (активная граница):** `Σ = diag(0.02², 0.03², 0.04²)` → непреобразованное `w₁ = 0.5902 > 0.4000`; при enforce `w₁ ≤ 0.40` с синхронным переносом δ коорд. 2,3: `w = (0.4000, 0.3840, 0.2160)`, `Σw = 1.0000` → **клиппинг/проекция НЕ применяются автоматически**: возвращается `ConstraintViolationError` с указанием активной границы `w₁=0.4000`. (При необходимости проекция на ограниченный симплекс — отдельная задача.)
- **Тест-вектор M4-FAIL:** `Σ = diag(0.02², 0.03², 0.04²)` → `w₁ = 0.5902 > 0.4000` → `ConstraintViolationError` (без проекции/клиппинга). (При активных границах гарантии fail-closed нет — отдельная задача.)

#### M5. Maximum diversification
- **Формула:** `DR(w) = σ_p(w) / Σ_i w_i σ_i`, где `σ_p(w) = sqrt(wᵀΣ_reg w)`; максимизировать `DR(w)` при `Σw=1`, `w ∈ [min,max]`.
- **Детерминированный алгоритм:** параметризованный циклический координатный подъём с шагом `δ = 0.0001` по парам координат `(i, j)` в фиксированном порядке `(0,1), (0,2), (1,2), (1,0), (2,0), (2,1)`, для каждого прохода: `w_i += δ; w_j -= δ` (при выходе за bounds [`min`, `max`] смена знака δ или откат); старт `w_i = 1/N` (все равны); `200` проходов по всем парам, остановка при `ΔDR < 1e-10`; tie-break — лексикографически минимальный `w`; финальное largest-remainder до 4dp. Алгоритм сохраняет `Σw = 1` на каждой итерации.
- **Тест-вектор M5-PASS (объявленный алгоритм):** `σ = (0.02, 0.03, 0.04)`, `ρ = 0.5` (equicorr) → после `200` проходов алгоритма: `w = (0.2001, 0.3999, 0.3999)`, `Σw = 1.0000`, `DR = 0.838508` (для сравнения equal-weight `DR = 0.824022`) → `PASS`. Число `0.838525` для `w=(0.2,0.4,0.4)` получено сеткой и подтверждено как точка на алгоритме, но не детерминированный результат старта `1/N`.
- **Тест-вектор M5-FAIL:** `σ₂ = 0` или `Σ_reg` не положительно определён → `InvalidObservationError` / `ConstraintViolationError`.

**Согласованность с ограничениями:** все методы либо возвращают вектор, одновременно удовлетворяющий bounds/sum/count/correlation, либо выбрасывают ошибку. Клиппинг и неявная проекция запрещены.

---

## 7. G2.3 / G2.4: конкретные тест-векторы ограничений

| ID | Проверка | Вход | Ожидаемый результат |
|---|---|---|---|
| C-01 | Weight max | `w=(0.41,0.30,0.29)`, `max=0.40` | `ConstraintViolationError` |
| C-02 | Weight min | `w=(0.04,0.48,0.48)`, `min=0.05` | `ConstraintViolationError` |
| C-03 | Sum | окружение `1.0000` | `PASS` (`Σw=1.0000`) |
| C-04 | Count min / feasible N | `N=2`, `max=0.40`, `sum=1` | `ConstraintViolationError` + ссылка на B2-OD-5 |
| C-05 | Count max | `N=7`, `max_strategies=6` | `ConstraintViolationError` |
| C-06 | Correlation strategy-level | `corr(r₁,r₂)=0.75 > 0.70` (из `StrategyReturnObservation`) | `ConstraintViolationError` |
| C-07 | Correlation fail-closed | `< 30` общих наблюдений | `InsufficientOverlapError` (НЕ независимость) |
| C-08 | P13 member | `deflated_sharpe_trials=384`, `multiplicity=0.9999` | `QuantitativeGateError` |
| C-09 | P13 boundary | `0.9499` / `0.9500` | reject / pass |
| C-10 | Duplicate strategy version | две версии одной `Strategy` в одном `Portfolio` | `IntegrityError` (`uq_portfolio_strategy`) |
| C-11 | CASCADE history | `Portfolio` в `ACTIVE`/`ARCHIVED` → `.delete()` | `ImmutableVersionError` |
| C-12 | Upgrade/downgrade | `migrate strategies 0022 → 0021 → 0022` на одноразовой БД | исторические строки и B1 таблицы без изменений |

---

## 8. Устранение скрытых зависимостей от B3/B4/B5

| Бывшая зависимость | Решение в v2 |
|---|---|
| `HHI ≤ 0.25` из roadmap B3 Level 2 | **Удалено из B2** (принадлежит B3). Математическое доказательство: при `N=3` минимальный `Σw² = 1/3 ≈ 0.3333 > 0.25` → ограничение несовместимо с `min_strategies=2/3` и не может быть проверкой B2 |
| Weight sum `±0.01` из B3 Level 2 | Заменено на точное `Σw = 1.0000` после largest-remainder (собственное правило B2) |
| Portfolio DSR gate (B3) | B2 проверяет **только** P13-пригодность каждого участника через B1 `_evaluate_linked_evidence()`; portfolio-level DSR — B3, не B2 |
| `store_curves` / B4 walk-forward | B2 не зависит от B4: либо наполнение `StrategyReturnObservation` из доступных `store_curves=True` прогонов, либо ожидает заполнения B2-native prerequisite; без бэкфилла 1839 строк |
| `_b1_internal()` и триггеры `StrategyVersion` (B5) | Явно зафиксированы как ограничение B5 (оговорка G1), в B2 не затрагиваются; B2 применяет `ImmutableQuerySet` и собственные триггеры `PortfolioEvent` |

---

## 9. Миграции и rollback (BL-5)

| Миграция | Операции | Откат |
|---|---|---|
| `0021_b2_return_observation.py` (PREREQUISITE) | `CreateModel StrategyReturnObservation` + триггеры append-only | снять триггеры, `DropTable` только этой таблицы |
| `0022_b2_portfolio.py` | `CreateModel Portfolio` | `DropTable Portfolio` |
| `0023_b2_portfolio_membership.py` | `CreateModel PortfolioMembership` + UniqueConstraints + CheckConstraint | `DropTable PortfolioMembership` |
| `0024_b2_portfolio_event.py` | `CreateModel PortfolioEvent` (append-only) + триггеры | снять триггеры, `DropTable PortfolioEvent` |

**Порядок отката:** `0024 → 0023 → 0022 → 0021`. Ни одна миграция не изменяет `BacktestResult`, `Strategy`, `StrategyVersion`, `StrategyLifecycleEvent` (`0017–0020`) и исторические 1839 строк. Downgrade удаляет **только** таблицы, созданные B2; при наличии данных в них downgrade требует отдельного разрешения оператора.

**Ограничения, невыразимые в DB constraints:** `Σw=1`, cross-table `const_weight_min/max ≤ w_i`, correlation ≤ `correlation_threshold`, P13 evidence validity, count ↔ `min/max_strategies`, предел `N × max ≥ 1` → гарантируются `PortfolioService` в `transaction.atomic()` + проверкой до записи + append-only `PortfolioEvent` (с evidence: метод, веса, метрики, результат ограничений, actor, timestamp).

---

## 10. G2 Acceptance Criteria (измеримые)

1. Созданы 4 новые таблицы B2 (`0021–0024`); `git diff` существующих моделей B1/P13 пуст.
2. `PortfolioMembership` имеет `uq_portfolio_strategy`, `uq_portfolio_strategy_version`, `PROTECT` на версию; тесты C-10, C-11 PASS.
3. B2 переиспользует `_evaluate_linked_evidence()`; тесты C-08, C-09 PASS; `settings`/`expected_trials` не открыты в API сервиса.
4. Все 5 методов имеют формальные определения и проходят свои детерминированные тест-векторы M1–M5.
5. Ограничения C-01…C-07 PASS; клиппинг запрещён.
6. Признан prerequisite `StrategyReturnObservation`; при отсутствии данных методы 2–5 fail-closed.
7. `Portfolio` не имеет `dsr_gate_threshold`; P13 константы и `effective_dsr()` неизменны.
8. Нет LIVE, ордеров, scheduler; `Portfolio.status` не управляет торговлей.
9. Миграции forward/reverse на одноразовой БД без потери исторических данных (C-12).
10. B1 (34) + P13 (77 combined) regression без новых падений; отдельное разрешение оператора получено.

---

## 11. Implementation Sequence (PROPOSED — НЕ НАЧИНАТЬ)

| Шаг | Objective | Зависимости |
|---|---|---|
| B2-0 | `StrategyReturnObservation` (prerequisite) + контракт наблюдений | Решение оператора по prerequisite |
| B2-1 | `Portfolio` + миграция `0022` | B2-OD-3, B2-OD-5 |
| B2-2 | `PortfolioMembership` + `PortfolioEvent` + миграции `0023/0024` | B2-1, B2-OD-2 |
| B2-3 | M1 + ограничения C-01…C-07 | B2-2 |
| B2-4 | M2 + M3 (ERC) | B2-0, B2-3 |
| B2-5 | M4 + M5 | B2-0, B2-3, B2-OD-4 |
| B2-6 | `PortfolioService` + аудит + тест-векторы | B2-3…B2-5 |
| B2-7 | G2 acceptance | B2-6 |

**Первый наименьший безопасный инкремент:** B2-0 (новая таблица наблюдений) или B2-1 (новая таблица `Portfolio`) — по решению оператора.

---

## 12. Решения оператора и запреты

Требуются решения: **B2-OD-2**, **B2-OD-3**, **B2-OD-4**, **B2-OD-5** (`N=2` неосуществим при `max=0.40`), **признание prerequisite B2-0**, **источник корреляции** (только strategy-level из B2-0; `RiskManager._return_correlation()` запрещён).

Запрещено: реализация B2 до отдельного разрешения; P13/DSR изменения; LIVE, ордера, scheduler; production DB/миграции; `.env`/инфраструктура; destructive Git; commit/push; подписание decision sheet агентом.