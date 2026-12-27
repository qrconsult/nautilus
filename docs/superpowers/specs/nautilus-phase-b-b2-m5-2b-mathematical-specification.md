# M5-2B — Standard Maximum Diversification: математическая спецификация

**Дата:** 2026-12-26 (UTC)  
**Статус:** `PROPOSED FOR OPERATOR REVIEW`  
**Область действия:** только математическая спецификация и независимая проверка.  
**Это не разрешение на реализацию.**

## 1. Статус и область действия

Документ описывает предложенный вариант M5-2B со стандартной diversification ratio
`DR_std`. Он подготовлен после фиксации противоречия в старой спецификации M5
(`nautilus-phase-b-b2-operator-decisions-record.md`, §11.3).

Документ не изменяет принятые B1/B2-0–B2-6 компоненты, статус G2 и не запускает
B2-7, G2.9 или G2.10. Реализация M5 запрещена без отдельного явного решения
оператора.

Нормативные правила ниже определяют поведение эталонной реализации. Все численные
проверки выполнены независимо и не используют агентский NumPy-прототип.

## 2. Обоснование выбора стандартной DR

Обозначения:

- `σ_i > 0` — волатильность стратегии `i`, вычисленная из исходной covariance;
- `Σ` — исходная covariance matrix;
- `Σ_reg = Σ + λI`, где `λ = 10^-8`;
- `σ_p(w) = sqrt(wᵀΣ_reg w)`;
- `A(w) = Σ_i w_i σ_i`.

M5-2B максимизирует:

\[
DR_{std}(w)=\frac{A(w)}{\sigma_p(w)}
=\frac{\sum_i w_i\sigma_i}{\sqrt{w^T\Sigma_{reg}w}}
\]

при ограничениях:

\[
\sum_i w_i=1,\qquad 0.05\leq w_i\leq0.40.
\]

Старая inverse-метрика определяется как:

\[
DR_{inv}(w)=\frac{\sigma_p(w)}{A(w)}=\frac{1}{DR_{std}(w)}.
\]

При положительных `A(w)` и `σ_p(w)` функция `1/x` строго убывает. Поэтому
максимизация `DR_inv` эквивалентна **минимизации** `DR_std`, а не максимизации
стандартной diversification ratio. Инverse-метрика не используется в M5-2B и не
может быть критерием приёмки.

Важно: `σ_i` берётся из **исходной** diagonal `Σ_ii`; регуляризация `λI` применяется
только к знаменателю `σ_p`. Замена `σ_i` на `sqrt((Σ_reg)_ii)` была бы другой
спецификацией и дала бы другие численные результаты.

## 3. Определения и численный контракт

### 3.1. Параметры

| Параметр | Значение |
|---|---:|
| `LOOKBACK_BARS` | 720 |
| `MIN_COMMON_OBSERVATIONS` | 30 |
| `λ` | `1e-8` |
| `min_weight` | `0.05` |
| `max_weight` | `0.40` |
| `delta` | `0.0001 = 1/10000` |
| `max_passes` | 20 000 |
| `tol` | `1e-10` |
| Квант округления | `0.0001` (4 знака после запятой для fraction) |

### 3.2. Участники и их порядок

Множество участников — **именно явно переданный в функцию M5 непустой список
StrategyVersion**. M5 не выбирает версии из БД неявно, не фильтрует их по портфелю
и не отбрасывает версии без observations. Если сервис передаёт участников портфеля,
он должен передать их явно; это отдельный caller contract, не часть математики M5.

Участники сортируются по возрастанию `(strategy.key, version_number)`:
`strategy.key` сравнивается по **Unicode code point order**, `version_number` —
численно. Индексы `0…N-1` назначаются после сортировки. Порядок pairs, правило
разрешения равенств и вывод весов используют эти индексы.

Дублирующаяся пара `(strategy.key, version_number)` во входном списке вызывает
`InvalidObservationError`.

### 3.3. Эталонная арифметика

Для устранения неопределённости округления, сингулярности и равенств фиксируется
следующий контракт:

1. Значения `net_return` — это `DecimalField(decimal_places=8)` из модели
   `StrategyReturnObservation`. Эталонная реализация использует значение `Decimal`,
   возвращённое ORM, и преобразует его в точное рациональное число
   (`fractions.Fraction`). Двоичное представление float запрещено; не-Decimal
   входные значения вызывают `InvalidObservationError`.
2. Средние значения и covariance вычисляются **в точной рациональной арифметике**
   с `ddof=0`. Все накопления по наблюдениям выполняются в порядке возрастания
   timestamp. Исходная `Σ` и `Σ_reg` также являются точными рациональными матрицами.
3. Положительную определённость исходной `Σ` и `Σ_reg` проверяет точный рациональный
   LDLᵀ без epsilon (формула в §4.4), а не Decimal/float Cholesky.
4. Веса во время оптимизации — точные рациональные числа. Начальное `1/N` и шаг
   `1/10000` не проходят через двоичную арифметику с плавающей точкой.
5. Complete DR pipeline фиксируется однозначно. Every exact rational value is
   converted individually to `decimal.Decimal` with precision `50` и
   `ROUND_HALF_EVEN` as `numerator / denominator` in that context. First compute
   `σ_i = Decimal(50).sqrt(Decimal(Σ_ii))`, where `Decimal(Σ_ii)` is the precision-50
   conversion of the exact rational raw variance; the square root is **not** computed
   as an exact rational square root and then rounded.
6. For a weight vector, convert every `w_i` and every `Σ_reg_ij` individually to
   Decimal(50). Compute `A(w)` starting from Decimal(0), adding each two-factor term
   `Decimal(w_i) * σ_i` in ascending `i` order. Compute `Q(w)=wᵀΣ_reg w` starting from
   Decimal(0), with outer `i=0…N-1` and inner `j=0…N-1`. Every three-factor term has
   the explicit left-to-right expression tree
   `(Decimal(w_i) * Decimal(Σ_reg_ij)) * Decimal(w_j)`; evaluate that product first,
   then add it to the running sum in the pinned outer/inner order. Every operation
   uses the same Decimal(50) context. Then `σ_p=Decimal(50).sqrt(Q)` and
   `DR_std=A/σ_p`, all in Decimal(50). `DR_inv`, if reported, is `σ_p/A` in the same
   context.
7. Сравнения DR — строгое `>` и точное equality `==` вычисленных Decimal значений,
   без неявного epsilon.
8. Никакой скрытой нормализации весов, clipping или изменения `delta` не допускается.

Это эталонная арифметика, а не требование добавлять NumPy/SciPy. Если проект решит
использовать float64 common layer вместо неё, спецификация и acceptance tolerances
должны быть отдельно изменены; silent substitution float64 не допускается.

## 4. Источник и подготовка данных

Единственный разрешённый источник — `StrategyReturnObservation` B2-0.
`BacktestResult`, signals и другие альтернативные return series не используются.

### 4.1. Окно и inner join

1. Для каждой явно переданной StrategyVersion сначала применяются `period='1h'`
   и optional `pair_id` filter, затем выбираются последние `720` наблюдений и строки
   сортируются по timestamp по возрастанию. Это per-version window перед join, а не
   «последние 720 общих баров».
2. Версия с нулём 1h observations остаётся участником с `N` и порядком, определёнными
   входным списком. Она не исключается из набора; пустая series приводит к пустому
   inner join и `InsufficientOverlapError`.
3. Timestamps — exact UTC. Inner join выполняется по exact timestamp для всех
   участников.
4. Database uniqueness key для observations:
   `(strategy_version, pair, timestamp, period)`. `pair_id` — raw id foreign key
   `pair`; это одно и то же отношение, а не отдельное поле.
5. После optional `pair_id` filter и выбора последних `720` rows для каждой версии
   must быть не более одного distinct `pair`. Если их несколько — даже при
   непересекающихся timestamp sets — возникает `InvalidObservationError`; rows разных
   pair нельзя смешивать в одну series. Если filter не передан и есть несколько rows
   с одинаковым timestamp, также возникает `InvalidObservationError`. M5 не выводит
   pair semantics самостоятельно; caller должен предоставить `pair_id` для
   pair-specific alignment.
6. После inner join требуется `T >= 30` common rows. Иначе
   `InsufficientOverlapError`; отсутствие overlap не интерпретируется как
   независимость стратегий.

### 4.2. Covariance

Все return values должны быть finite. NaN/Inf → `InvalidObservationError`.
Оценка covariance — `ddof=0`:

\[
\bar r_i=\frac1T\sum_{t=1}^{T}r_{t,i},\qquad
\Sigma_{ij}=\frac1T\sum_{t=1}^{T}(r_{t,i}-\bar r_i)(r_{t,j}-\bar r_j).
\]

В эталонной арифметике все операции выполняются как точные рациональные операции,
а строки перебираются в порядке возрастания timestamp. `σ_i` вычисляется по pipeline
из §3.3 item 5: точная рациональная `Σ_ii` преобразуется в Decimal(50), затем берётся
`Decimal.sqrt()`. Zero raw variance → `ZeroVarianceError`.

### 4.3. Positive definiteness

Исходная `Σ` должна быть exact symmetric и positive definite; `Σ_reg` также
проверяется. Failure → `InvalidObservationError`.

**Strict fail-closed policy:** exactly singular исходная `Σ` отклоняется даже если
`Σ_reg` после добавления `λI` стала positive definite. Regularization не спасает
singular исходную matrix. Near-singular, но положительно определённая исходная
matrix может быть принята; это numerical sensitivity, а не guarantee of stability.

### 4.4. Точный рациональный LDLᵀ check

Для symmetric rational matrix `A` вычисляются `d_k` и `L_ik` без pivoting:

```text
for k = 0…N-1:
    d_k = A_kk - sum(L_kl^2 * d_l for l < k)
    if d_k <= 0: matrix is not positive definite
    for i = k+1…N-1:
        L_ik = (A_ik - sum(L_il * L_kl * d_l for l < k)) / d_k
```

Все операции — точные `Fraction` операции; `L_kk=1`. Любое `d_k <= 0` означает
failure. Этот точный test устраняет проблему знака pivot из-за округления
конечной точности Cholesky для singular matrices.

### 4.5. Порядок ошибок

Порядок reachable input errors:

1. caller C-04/C-05 count checks, если они применяются, затем explicit participant
   list, duplicate participant check и M5 feasibility checks;
2. observations, inner join, finite values и covariance;
3. exact raw/regularized positive-definiteness checks;
4. optimization and convergence.

Initial equal-weight feasibility — то же математическое условие, что в §5, и не
является отдельным поздним input-error stage.

Defensive internal assertions — negative pass improvement, negative variance,
raw weight sum не равна `1`, нарушение post-rounding invariants — не входят в
input-error precedence и означают implementation defect. При их нарушении нужно
fail closed с `ConstraintViolationError`, но compliant exact arithmetic не должна
их генерировать.

## 5. Feasibility и начальный вектор

До оптимизации проверяются:

\[
N>0,\qquad min\leq max,\qquad N\,min\leq1\leq N\,max.
\]

При фиксированных `min=0.05`, `max=0.40` условие `N×0.40<1` означает пустое
допустимое множество. Например, `N=2` невозможно: максимальная сумма `0.80`.
Также `N×min>1` означает пустое множество.

Начальный вектор `w_i=1/N` допустим тогда и только тогда, когда выполнены оба
условия выше. Если условие не выполнено, возвращается `ConstraintViolationError`;
проекция, clipping и альтернативный start не выполняются.

Существующие C-04/C-05 participant count ограничения остаются в силе как отдельный
caller contract и не переопределяются этим документом. M5-2B добавляет только
математические условия feasibility above.

## 6. Полная спецификация coordinate ascent

### 6.1. Инициализация и pairs

- `w = (1/N, …, 1/N)` в точной рациональной арифметике.
- Непорядованные pairs enumerируются лексикографически по индексам:
  `(0,1), (0,2), …, (0,N-1), (1,2), …, (N-2,N-1)`.
- Пары обрабатываются последовательно; после accepted move следующая пара видит уже
  обновлённый `w` (Gauss–Seidel style), а не snapshot начала pass.

### 6.2. Кандидаты для пары `(i,j)`

Для текущих `w_i,w_j` генерируются ровно два кандидата в фиксированном порядке:

1. `w_i += delta`, `w_j -= delta`;
2. `w_i -= delta`, `w_j += delta`.

Кандидат допустим только если все его weights satisfy exact
`min ≤ w_k ≤ max`. Недопустимый кандидат отбрасывается. Нельзя clipping, уменьшение
шага, перенос остатка или замена пары. Если оба кандидата недопустимы, pair
пропускается.

### 6.3. Выбор лучшего кандидата и равенства

Для пары формируется набор `{current} ∪ valid candidates`. Пусть `max_dr` —
максимум `DR_std` по этому набору.

- Если `max_dr <= DR_std(current)`, accepted move нет; current сохраняется.
  Candidate с current DR не вызывает move.
- Если `max_dr > DR_std(current)`, среди **improving candidates** с
  `DR_std == max_dr` выбирается lexicographically smallest weight vector.
  Lexicographic comparison выполняется по `w_0,w_1,…,w_{N-1}` в deterministic
  participant order; меньший weight на первой различающейся позиции wins.
- Direction evaluation order не влияет на результат благодаря этому явному
  tie-break. Strict improvement гарантирует, что accepted moves не могут
  циклически возвращаться к прежнему DR.

### 6.4. Improvement, остановка и лимит

Для pass `p`:

\[
DR_{start}=DR(w_{p-1}),\qquad DR_{end}=DR(w_p),\qquad
improvement_p=DR_{end}-DR_{start}.
\]

Improvement — именно разность DR в начале и конце полного pass, а не сумма
отдельных pair improvements и не максимальное изменение weights.

- `0 ≤ improvement_p < 1e-10` → successful stop после этого pass;
- если `improvement_p ≥ 1e-10` после pass 20 000 →
  `ConstraintViolationError` с code literal
  `'M5 did not converge within 20000 passes'`;
- если stop condition выполнилась именно на pass 20 000, результат принимается.

Negative `improvement_p` является defensive internal assertion (§4.5), а не
отдельным input-error case.

**Ограничение:** это deterministic discrete local optimizer. Fixed `delta` и
absolute DR tolerance не гарантируют ни global optimum, ни continuous local
stationarity. Raw result может отличаться от continuous refinement, как показано
на fixture ниже.

## 7. Largest-remainder rounding и constraints

Raw weights перед rounding должны быть non-negative и иметь exact sum `1`.
Normalized raw weights не допускаются. Если sum не равна `1`, это defensive
internal assertion и `ConstraintViolationError` (§4.5).

Пусть `q=1/10000`, `s_i=w_i/q=10000w_i`:

1. `f_i=floor(s_i)` — целое число units;
2. `r_i=s_i-f_i` — exact remainder;
3. `U=10000-Σf_i` — целое число units для распределения;
4. indices sorted by `(-r_i, participant_index)`;
5. первые `U` indices получают `+1` unit;
6. rounded weight `w'_i=(f_i + awarded_i)/10000`, представленное ровно как 4dp
   Decimal fraction.

Ties remainders разрешаются только по participant order. Никакой повторной
нормализации после floors не выполняется.

После rounding mandatory defensive checks:

- `Σw'_i == Decimal('1.0000')` exactly;
- каждый `w'_i` satisfies `0.05 ≤ w'_i ≤ 0.40`;
- все values finite and non-negative;
- DR и отчётные metrics пересчитываются для **rounded** vector; raw DR сохраняется
  отдельно только как diagnostic.

При нарушении любого check → `ConstraintViolationError`. Не разрешены clipping,
перераспределение остатка, другой tie-break или возврат raw vector. При compliant
exact arithmetic эти checks являются защитными assertions; их нарушение означает
ошибку реализации, а не допустимый input case.

**Примечание о совместимости с исходником:** текущий helper
`apps/strategies/portfolio_alloc.py::largest_remainder_round` сначала нормализует
raw weights к sum 1. Его нельзя использовать без изменений для M5-2B, потому что это
было бы скрытой нормализацией. Будущей реализации нужен non-normalizing Hamilton
rounding path либо отдельно утверждённое изменение спецификации.

## 8. Fixture и независимые расчёты

### 8.1. Input

Participant order `(0,1,2)`;

\[
\sigma=(0.02,0.03,0.04),\qquad \rho=0.5\ \text{(equicorrelation)}.
\]

Исходная covariance:

```text
Σ = [
  [0.0004, 0.0003, 0.0004],
  [0.0003, 0.0009, 0.0006],
  [0.0004, 0.0006, 0.0016],
]
Σ_reg = Σ + 0.00000001 * I
```

Bounds `[0.05,0.40]`, `delta=0.0001`.

### 8.2. Основная таблица

Значения ниже получены в `Decimal(50/80)`; `DR_inv` приведено только для исключения
путаницы формул и никогда не является целью оптимизации.

| Случай | Веса | Сумма | `DR_std` raw Σ | `DR_std` Σ_reg | `DR_inv` Σ_reg |
|---|---|---:|---:|---:|---:|
| Точный equal-weight baseline | `(1/3,1/3,1/3)` | 1 | 1.213559752433836 | **1.213556442738960** | 0.824024301451551 |
| M5 coordinate raw result | `(5999/15000, 5183/15000, 1909/7500)` = `(0.399933333333…, 0.345533333333…, 0.254533333333…)` | 1 | 1.222795202834150 | 1.222791342209576 | — |
| M5 rounded result | `(0.4000,0.3455,0.2545)` | **1.0000** | 1.222799283712331 | **1.222795422629088** | 0.817798285382797 |
| Continuous analytic refinement | `(0.4,0.3454528306067684…,0.2545471693932316…)` | 1 | 1.222799286566747 | **1.222795425707342** | — |
| Old inverse-spec grid vector | `(0.2,0.4,0.4)` | 1 | 1.192569587999888 | 1.192566606587098 | 0.838527587873530 |

Точный equal-weight baseline намеренно не округлён как `1/N`. Если вместо него
использовать собственный 4dp largest-remainder vector M1 `(0.3334,0.3333,0.3333)`,
его `DR_std(Σ_reg)=1.213564531386631`; это другой baseline, и его нельзя неявно
подменять контрольное значение выше.

Старый declared rounded vector `(0.2001,0.3999,0.3999)` имеет sum `0.9999` и не
является допустимым candidate под C-03.

### 8.3. Независимые методы

1. **Метод нормативного алгоритма:** точные `Fraction` веса + `Decimal(50)` DR,
   sequential unordered-pair ascent. Результат: **456 проходов**, raw vector
   `(5999/15000,5183/15000,1909/7500)`. Все три largest-remainder remainders равны
   точно `1/3`; participant order `[0,1,2]` передаёт оставшийся unit индексу 0,
   что даёт `(0.4000,0.3455,0.2545)`.
2. **Независимый язык и метод:** TypeScript float64 direct-matrix calculation,
   exhaustive grid с шагом `0.001` и analytic stationary equation на active
   boundary `w_0=0.4`. Grid best был `(0.4,0.345,0.255)`, DR
   `1.2227951421093273`; analytic refinement дал `x=0.3454528306067684`, DR
   `1.222795425707342`.
3. **Высокоточная cross-check:** `Decimal(80)` analytic derivative, golden-section
   и derivative bisection независимо согласовались на одной continuous point и DR.
   NumPy prototype не использовался.

### 8.4. Расхождение в ранее заданной control point

Ранее приближённая continuous point `(0.4,0.345452840613,0.254547159387)` отличается
от независимо проверенной точки примерно на `1.0006×10^-8` по `w_1`. Её DR
отличается примерно на `1.4×10^-16`, потому что objective плоский рядом.
Высокоточная аналитическая производная, golden-section и bisection все поддерживают:

```text
w_1 = 0.345452830606768411…
w_2 = 0.254547169393231589…
```

Причина расхождения — недостаточная точность предыдущего golden-section
approximation, а не различие формулы. Значение не подгонялось под старый control;
rounded M5 vector и его DR не изменились. Оператор должен видеть это исправление
при review.

### 8.5. Влияние regularization

| Vector | `DR_std` raw Σ | `DR_std` Σ_reg |
|---|---:|---:|
| Exact equal weight | 1.213559752433836 | 1.213556442738960 |
| Rounded M5 vector | 1.222799283712331 | 1.222795422629088 |
| Continuous refinement | 1.222799286566747 | 1.222795425707342 |

Regularization изменяет последних цифры, но не меняет rounded vector или порядок
этих fixture candidates. Спецификация использует `Σ_reg` в знаменателе
последовательно.

## 9. Применимость и граничные случаи

Эти случаи являются анализом применимости, а не доказательством для всех N.

| Случай | Требуемое или исследованное поведение |
|---|---|
| `N=2` с фиксированными `[0.05,0.40]` | До оптимизации решение невозможно: `2×0.40=0.80<1`; `ConstraintViolationError`. |
| `N×max<1` или `N×min>1` | Пустое допустимое множество; fail closed, без clipping. |
| `N=3` fixture | Воспроизведено независимыми методами; этот один fixture не является общим доказательством. |
| Большие N | Число pairs составляет `O(N²)`; лимит 20 000 pass может быть достигнут. Exploratory float runs для N=4 и N=6 с diagonal unequal-vol cases сошлись, но они не являются нормативными fixtures и не доказывают сходимость для других матриц. |
| Равные volatilities, valid equicorrelation `ρ<1` | Для symmetric equicorrelation equal weights минимизируют `Σw_i²` и являются symmetric optimum при допустимости; improving pair move не ожидается. Exploratory N=4 `ρ=0.5` остановился на pass 1. |
| Высокая положительная correlation | Near-singular но PD raw matrix может пройти validation; DR и stopping могут быть numerically sensitive. Exact `ρ=1` equicorrelation является singular и отклоняется по strict policy. |
| Отрицательная correlation | Allowed только при PD raw covariance. Invalid equicorrelation `N=4, ρ=-0.5` не является covariance matrix и отклоняется; valid negative-correlation exploratory case сошёлся, без общего guarantee. |
| Почти singular covariance | Exact raw и regularized LDLᵀ checks обязательны. Tiny positive pivots могут пройти, но results могут быть ill-conditioned; stability claim отсутствует. |
| Optimum на bounds | Fixture имеет `w_0=0.40`; candidates, пересекающие bound, отбрасываются, never clipped. |
| Нет improvement на pass | `improvement=0 < tol` → successful stop после этого pass; equal-weight symmetric case является примером. |
| Local versus global optimum | Нет global guarantee и нет continuous-local guarantee из fixed-step stopping. Конкретный counterexample local/global не утверждается; multi-start и независимые global/grid checks нужны для более широких claims, особенно N≥4. |

### 9.1. Delta/order/start sensitivity

Exploratory float64 runs на fixture показали, что delta может изменить result:

| Delta | Raw result (approx.) | Rounded result | DR (exploratory) |
|---:|---|---|---:|
| `0.001` | `(0.399333333,0.346333333,0.254333333)` | `(0.3994,0.3463,0.2543)` | 1.2227541198 |
| `0.0001` | `(0.399933333,0.345533333,0.254533333)` | `(0.4000,0.3455,0.2545)` | 1.2227913422 |
| `0.00001` | `(0.399993333,0.345453333,0.254553333)` | `(0.4000,0.3455,0.2545)` | 1.2227950177 |

Это наблюдения sensitivity, а не дополнительные нормативные test vectors. Reverse
pair order дал тот же result на этом fixture, а alternative starts изменили raw
path/pass count, но не final rounded vector здесь; ни одно наблюдение не является
доказательством order/start independence для других inputs. Нормативные pair order
и start остаются обязательными, потому что общая independence не установлена.

## 10. Acceptance criteria для будущей реализации

| ID | Критерий | Способ проверки | Ожидаемый результат |
|---|---|---|---|
| AC-01 | Формула — `DR_std`, не `DR_inv` | Математическая/source inspection + расчёт fixture | Числитель `Σwσ`, знаменатель `sqrt(wᵀΣ_reg w)`; inverse не максимизируется. |
| AC-02 | Одно определение `Σ_reg` | Проверка construction и тестовой матрицы | `Σ_reg=Σ+1e-8I`; `σ_i` берётся из raw diagonal. |
| AC-03 | Только источник B2-0 | Source/query inspection и mocked observation test | Нет BacktestResult или alternate return source. |
| AC-04 | UTC 1h inner join, окно 720 и pair isolation | Timestamp fixture с missing/duplicate rows и multi-pair version с disjoint timestamps | Per-version последние 720 rows после pair filter, exact UTC inner join; duplicates и несколько distinct `pair` в одной версии вызывают `InvalidObservationError`. |
| AC-05 | `ddof=0` | Малая known return series с независимо рассчитанной covariance | Covariance делится на `T`, не на `T-1`; reference computation — точная рациональная. |
| AC-06 | Детерминированный порядок участников и duplicates | Shuffle input versions; duplicate `(strategy.key,version_number)` case | Unicode code-point `(strategy.key,version_number)` order; duplicate вызывает `InvalidObservationError`. |
| AC-07 | Fail-closed data validation | Отдельные insufficient/NaN/Inf/zero-variance/singular tests | Правильный тип ошибки; exact rational LDLᵀ отклоняет singular raw matrix; нет result или DB write при failure. |
| AC-08 | Feasibility bounds | `N=2` fixed bounds и empty-set cases | `ConstraintViolationError`; no clipping/projection. |
| AC-09 | Точная семантика pair candidates | Pair-level tests для обоих направлений и bound violations | Только exact `±delta` candidates; invalid candidates отбрасываются. |
| AC-10 | Детерминированные DR ties | Symmetric/equal-DR case | Strict improvement требуется; equal current DR не вызывает move; improving ties используют participant lexicographic order. |
| AC-11 | Stop и pass limit | No-improvement case и forced non-convergence test | Stop при `<1e-10`; если improvement остаётся `≥1e-10` на pass 20 000, возникает ошибка; silent unconverged result запрещён. |
| AC-12 | Non-normalizing largest remainder | Exact remainder/tie fixture и raw sum≠1 assertion test | Exact Hamilton units; raw sum≠1 отклоняется как internal assertion; hidden normalization отсутствует. |
| AC-13 | Post-rounding sum и bounds | Fixture plus injected-fault assertion test | Exact `1.0000`, все weights в bounds; injected violation вызывает ошибку, never clips. |
| AC-14 | Fixture reproducibility | Independent reference run | Raw `(5999/15000,5183/15000,1909/7500)`; rounded `(0.4000,0.3455,0.2545)`; rounded `DR_std(Σ_reg)≈1.222795422629`. |
| AC-15 | Независимая численная проверка | Separate implementation/method, не agent NumPy prototype | Direct-matrix/grid/analytic results согласуются в documented numerical tolerance; continuous-point discrepancy documented. |
| AC-16 | Boundary и error cases | N=2, larger N, equal vol, high/negative correlation, near-singular, boundary, no-improvement tests | Каждый case имеет explicit expected fail-closed или deterministic behavior; универсальное claim из одного fixture отсутствует. |
| AC-17 | Local-optimizer limitation | Documentation review + delta/order/start sensitivity tests | Документация states no global или continuous-local guarantee; sensitivity visible. |
| AC-18 | Отсутствие побочных эффектов | Future implementation test/inspection | Нет DB writes, orders, LIVE, scheduler или production operations. |

## 11. Открытые вопросы и пункты operator review

Неразрешённой алгоритмической неопределённости, оставленной на усмотрение
будущего разработчика, нет: participant set, candidate selection, ties, bounds,
improvement, pass limit, rounding и post-checks определены выше.

Для оператора остаются явные пункты повторного рассмотрения и утверждения, а не
скрытые технические вопросы:

1. Подтвердить замену старой inverse-метрики на стандартный `DR_std` как отдельное
   математическое решение.
2. Подтвердить эталонную арифметику: точная рациональная covariance/LDLᵀ, Fraction
   веса и `Decimal(50)` для DR. Если требуется float64 common layer, потребуется
   отдельное изменение спецификации и tolerances.
3. Подтвердить строгое отклонение singular исходной covariance даже когда `Σ_reg`
   является positive definite.
4. Принять исправление continuous control point до
   `(0.4,0.3454528306067684…,0.2545471693932316…)`; rounded acceptance vector не
   меняется.
5. Учесть, что существующий `largest_remainder_round` нормализует raw weights и
   не может быть использован без изменений без нарушения требования отсутствия
   скрытой нормализации.

## 12. Явное отсутствие разрешения

Этот документ **не является разрешением на реализацию M5**. Он не разрешает
изменение кода, тестов, моделей, migrations, БД, `.env`, scheduler, Git operations,
LIVE, orders или B2-7/G2. Требуются решение оператора и отдельное разрешение на
реализацию.
