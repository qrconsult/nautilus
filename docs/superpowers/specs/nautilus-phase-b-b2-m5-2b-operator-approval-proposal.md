# M5-2B — Operator Approval Proposal

**Дата:** 2026-12-26 (UTC)  
**Статус:** `PROPOSED — PENDING OPERATOR CONFIRMATION`  
**Область действия:** только документальное предложение оператору.  
**Это не решение оператора и не разрешение на реализацию M5.**

## 1. Источники и статус независимого review

Основной источник:

- `docs/superpowers/specs/nautilus-phase-b-b2-m5-2b-mathematical-specification.md`
- SHA-256: `ef8bcd354f436dee8b37c5c7358bd85cc9e2acc4eee294071be26100964c7d42`.

Текущий B2 decision record прочитан:

- `docs/superpowers/specs/nautilus-phase-b-b2-operator-decisions-record.md`;
- §11.3 фиксирует M5 как `POSTPONED` из-за противоречия старой спецификации;
- §14.2 фиксирует G2 как `NOT PASSED` и M5 как отложенный компонент.

Этот decision record не изменялся.

Переданный независимый review имеет вердикт:

```text
CONDITIONAL PASS
```

Переданные результаты review:

- 24 численные проверки воспроизведены;
- coordinate ascent: 456 проходов, raw vector совпадает;
- AC-01…AC-18: PASS;
- CRITICAL/HIGH замечаний нет;
- F-01/F-02: LOW;
- F-03: открытый вопрос контракта данных;
- F-04…F-08: INFO.

**Ограничение источника:** отдельного файла именно M5-2B independent review в
доступном репозитории не найдено. Существующий
`nautilus-phase-b-b2-independent-review.md` является более ранним B2 review и не
используется как доказательство M5-2B. Ниже зафиксированы только переданные в
задании вердикт, классификации и требуемые dispositions; отсутствующий текст
замечаний не реконструируется.

## 2. Предлагаемые решения оператора

Все решения ниже являются **предложениями** и остаются `PENDING OPERATOR
CONFIRMATION` до отдельного явного подтверждения пользователя.

| № | Предлагаемое решение | Статус |
|---|---|---|
| 1 | Принять Standard Maximum Diversification: `DR_std = Σ(w_i × σ_i) / sqrt(wᵀΣ_reg w)`. | `PROPOSED — PENDING OPERATOR CONFIRMATION` |
| 2 | Принять arithmetic policy: exact rational calculations + Decimal(50) reference pipeline. | `PROPOSED — PENDING OPERATOR CONFIRMATION` |
| 3 | Принять strict rejection при singular raw covariance. | `PROPOSED — PENDING OPERATOR CONFIRMATION` |
| 4 | Принять continuous control point `0.345452830606768411…` и соответствующий второй weight `0.254547169393231589…`; полный вектор: `(0.4, 0.345452830606768411…, 0.254547169393231589…)`. | `PROPOSED — PENDING OPERATOR CONFIRMATION` |
| 5 | Для F-03 принять latest-window semantics: последние 720 доступных observations; без отдельного as-of cutoff; совместимость с существующими M2–M4; не заявлять point-in-time гарантию для произвольного historical walk-forward анализа. | `PROPOSED — PENDING OPERATOR CONFIRMATION` |

## 3. Реестр замечаний independent review

| ID | Переданная классификация | Предлагаемая обработка | Статус |
|---|---|---|---|
| F-01 | LOW | Записать как LOW documentation note; не менять алгоритм и не расширять scope. | `PENDING OPERATOR CONFIRMATION` |
| F-02 | LOW | Записать как LOW documentation note; не менять алгоритм и не расширять scope. | `PENDING OPERATOR CONFIRMATION` |
| F-03 | Открытый вопрос контракта данных | Рассмотреть решение №5: latest-window semantics без отдельного as-of cutoff и без point-in-time guarantee для произвольного historical walk-forward. | `PENDING OPERATOR CONFIRMATION` |
| F-04 | Implementation requirement | Явно требуется проверка distinct pair; не переиспользовать существующие helpers без этой проверки. | `PENDING OPERATOR CONFIRMATION` |
| F-05 | INFO | Зафиксировать как informational note; не менять алгоритм и не расширять scope. Детальный текст не передан в доступных источниках. | `PENDING OPERATOR CONFIRMATION` |
| F-06 | INFO | Зафиксировать как informational note; не менять алгоритм и не расширять scope. Детальный текст не передан в доступных источниках. | `PENDING OPERATOR CONFIRMATION` |
| F-07 | INFO | Зафиксировать как informational note; не менять алгоритм и не расширять scope. Детальный текст не передан в доступных источниках. | `PENDING OPERATOR CONFIRMATION` |
| F-08 | INFO | Зафиксировать как informational note; не менять алгоритм и не расширять scope. Детальный текст не передан в доступных источниках. | `PENDING OPERATOR CONFIRMATION` |

## 4. Acceptance criteria AC-01…AC-18

Переданный review verdict для всех критериев: **PASS**. Ниже воспроизведены
критерии из математической спецификации без пересчёта математических результатов.

| ID | Критерий | Ожидаемый результат / проверка |
|---|---|---|
| AC-01 | Формула — `DR_std`, не `DR_inv` | Числитель `Σwσ`, знаменатель `sqrt(wᵀΣ_reg w)`; inverse не максимизируется. |
| AC-02 | Одно определение `Σ_reg` | `Σ_reg=Σ+1e-8I`; `σ_i` берётся из raw diagonal. |
| AC-03 | Только источник B2-0 | Нет BacktestResult или alternate return source. |
| AC-04 | UTC 1h inner join, окно 720 и pair isolation | Per-version последние 720 rows после pair filter, exact UTC inner join; duplicates и несколько distinct `pair` в одной версии вызывают `InvalidObservationError`. |
| AC-05 | `ddof=0` | Covariance делится на `T`, не на `T-1`; reference computation — точная рациональная. |
| AC-06 | Детерминированный порядок участников и duplicates | Unicode code-point `(strategy.key,version_number)` order; duplicate вызывает `InvalidObservationError`. |
| AC-07 | Fail-closed data validation | Правильный тип ошибки; exact rational LDLᵀ отклоняет singular raw matrix; нет result или DB write при failure. |
| AC-08 | Feasibility bounds | `N=2` fixed bounds и empty-set cases дают `ConstraintViolationError`; no clipping/projection. |
| AC-09 | Точная семантика pair candidates | Только exact `±delta` candidates; invalid candidates отбрасываются. |
| AC-10 | Детерминированные DR ties | Strict improvement требуется; equal current DR не вызывает move; improving ties используют participant lexicographic order. |
| AC-11 | Stop и pass limit | Stop при `<1e-10`; если improvement остаётся `≥1e-10` на pass 20 000, возникает ошибка; silent unconverged result запрещён. |
| AC-12 | Non-normalizing largest remainder | Exact Hamilton units; raw sum≠1 отклоняется как internal assertion; hidden normalization отсутствует. |
| AC-13 | Post-rounding sum и bounds | Exact `1.0000`, все weights в bounds; injected violation вызывает ошибку, never clips. |
| AC-14 | Fixture reproducibility | Raw `(5999/15000,5183/15000,1909/7500)`; rounded `(0.4000,0.3455,0.2545)`; rounded `DR_std(Σ_reg)≈1.222795422629`. |
| AC-15 | Независимая численная проверка | Separate implementation/method, не agent NumPy prototype; direct-matrix/grid/analytic results согласуются в documented numerical tolerance. |
| AC-16 | Boundary и error cases | N=2, larger N, equal vol, high/negative correlation, near-singular, boundary, no-improvement tests имеют explicit expected behavior. |
| AC-17 | Local-optimizer limitation | Документация указывает отсутствие global или continuous-local guarantee; sensitivity видна. |
| AC-18 | Отсутствие побочных эффектов | Нет DB writes, orders, LIVE, scheduler или production operations. |

## 5. Ограничения реализации

Даже после отдельного подтверждения этих предложений реализация M5 требует
отдельного явного разрешения. До такого разрешения запрещено:

- реализовывать M5 или изменять `portfolio_alloc.py`;
- изменять `PortfolioService` или allocation logic;
- изменять tests;
- создавать или применять migrations;
- менять DB или production configuration;
- менять `.env`, секреты или credentials;
- запускать scheduler или менять heartbeat/lease/процессы;
- изменять P13, DSR, B1, B2-0 или существующие M1–M4;
- начинать B2-7, G2.9 или G2.10;
- менять G2 status;
- выполнять Git commit, push, reset, checkout, clean или другие destructive Git
  operations.

Все существующие dirty/untracked изменения должны быть сохранены. Настоящий
dокумент является отдельным proposal-документом и не изменяет исторические
решения в B2 operator decision record.

## 6. Неподтверждённые решения

До отдельного явного подтверждения оператора решения остаются pending:

1. Standard Maximum Diversification (`DR_std`).
2. Arithmetic policy: exact rational calculations + Decimal(50) reference pipeline.
3. Strict rejection при singular raw covariance.
4. Continuous control point и соответствующий второй weight.
5. F-03 latest-window semantics и отсутствие point-in-time guarantee для
   произвольного historical walk-forward.
6. Обработка F-01/F-02 как LOW documentation notes.
7. F-04: требование реализации — обязательная проверка distinct pair.
8. Обработка F-05…F-08 как informational notes без расширения scope.

**Итоговый статус документа:** `PROPOSED — PENDING OPERATOR CONFIRMATION`.
