# M5-2B — Operator Confirmation Sheet

**Дата:** 2026-12-26 (UTC)  
**Статус:** `PROPOSED — PENDING OPERATOR CONFIRMATION`  
**Назначение:** восемь независимых операторских решений; ни одно не утверждается
автоматически.  
**Это не разрешение на реализацию M5.**

## Sources and review baseline

- Mathematical specification:
  `docs/superpowers/specs/nautilus-phase-b-b2-m5-2b-mathematical-specification.md`
- Verified specification SHA-256:
  `ef8bcd354f436dee8b37c5c7358bd85cc9e2acc4eee294071be26100964c7d42`.
- Operator approval proposal:
  `docs/superpowers/specs/nautilus-phase-b-b2-m5-2b-operator-approval-proposal.md`
- Current B2 decision record:
  `docs/superpowers/specs/nautilus-phase-b-b2-operator-decisions-record.md`;
  §11.3 keeps M5 `POSTPONED`, and §14.2 keeps G2 `NOT PASSED`.

Переданный independent review verdict — `CONDITIONAL PASS`; переданные результаты:
24 numerical checks reproduced, coordinate ascent 456 passes, AC-01…AC-18 PASS,
no CRITICAL/HIGH findings, F-01/F-02 LOW, F-03 open data-contract question, and
F-04…F-08 INFO. Отдельного M5-2B review file в доступном репозитории нет; старый
B2 independent review не используется как доказательство M5-2B. Поэтому details
F-05…F-08 не реконструируются.

Каждое решение ниже имеет собственные поля оператора. Поля intentionally blank:
`ACCEPT / REJECT / DEFER`. Все статусы remain `PENDING OPERATOR CONFIRMATION`.

---

## Decision 1 — Формула диверсификации

**Предлагаемая формулировка:** подтвердить или отклонить использование стандартного
Maximum Diversification:

\[
DR_{std}=\frac{\sum_i w_i\sigma_i}{\sqrt{w^T\Sigma_{reg}w}},
\qquad \Sigma_{reg}=\Sigma+10^{-8}I.
\]

`DR_inv` не смешивать с этой формулой.

**Что означает для алгоритма:** maximize `DR_std`; numerator uses raw `σ_i`, denominator
uses `Σ_reg`. Инverse metric is not the optimization target.

**Подтверждающие разделы спецификации:** §2, §3.3, §8.2; AC-01, AC-02.

**Замечания independent review:** переданный verdict `CONDITIONAL PASS`; AC-01 и AC-02
PASS; CRITICAL/HIGH замечаний нет.

**Последствия принятия:** standard DR becomes the proposed M5-2B objective; inverse
metric remains excluded.

**Последствия отклонения или альтернатива:** objective remains unconfirmed; M5 stays
deferred or requires a separate mathematical specification. Инverse formula не
должна подставляться молча.

**Статус:** `PENDING OPERATOR CONFIRMATION`  
**Оператор:** `ACCEPT / REJECT / DEFER`  
**Комментарий оператора:** ______________________________________________

---

## Decision 2 — Арифметика и детерминизм

**Предлагаемая формулировка:** подтвердить или отклонить:

- exact rational calculations wherever required by the specification;
- Decimal(50) reference pipeline;
- deterministic candidate comparison;
- largest-remainder rounding to four decimal places;
- prohibition of normalization, hidden clipping, and nondeterministic tie-breaks.

**Что означает для алгоритма:** exact rational covariance/LDLᵀ and Fraction weights;
Decimal(50) conversion, σ_i, A(w), Q(w), DR evaluation and comparisons follow the pinned
pipeline in §3.3. Rounding is non-normalizing Hamilton largest-remainder. Potential
Decimal(50) versus exact-rational divergence must be recognized for extremely close
values, including exact-tie decisions.

**Подтверждающие разделы спецификации:** §3.3, §4.4, §6.3–6.4, §7; AC-09…AC-15.

**Замечания independent review:** переданный review reports AC-09…AC-15 PASS and
F-01/F-02 LOW; no CRITICAL/HIGH findings.

**Последствия принятия:** deterministic reference arithmetic and rounding become the
proposed contract; near-tie numerical behavior must be documented and tested.

**Последствия отклонения или альтернатива:** arithmetic policy remains unconfirmed;
requires a separate specification amendment. Silent float64 substitution is not an
alternative.

**Статус:** `PENDING OPERATOR CONFIRMATION`  
**Оператор:** `ACCEPT / REJECT / DEFER`  
**Комментарий оператора:** ______________________________________________

---

## Decision 3 — Сингулярная ковариация

**Предлагаемая формулировка:** подтвердить или отклонить strict rejection при singular
raw covariance.

**Что означает для алгоритма:** exactly singular raw `Σ` is rejected even if `Σ_reg`
after adding `λI` is positive definite. No pseudo-inverse and no silent alteration of
input data are permitted.

**Подтверждающие разделы спецификации:** §4.3–4.4; AC-07.

**Замечания independent review:** переданный review reports AC-07 PASS and no
CRITICAL/HIGH findings.

**Последствия принятия:** strict fail-closed covariance policy becomes the proposed
contract; near-singular but positive-definite matrices remain a numerical-sensitivity
case.

**Последствия отклонения или альтернатива:** strict policy remains unconfirmed; any
alternative covariance policy requires a separate explicit specification decision.
Pseudo-inverse or data alteration is not an automatic fallback.

**Статус:** `PENDING OPERATOR CONFIRMATION`  
**Оператор:** `ACCEPT / REJECT / DEFER`  
**Комментарий оператора:** ______________________________________________

---

## Decision 4 — Continuous control point

**Предлагаемая формулировка:** подтвердить или отклонить исправленную контрольную точку
и второй вес:

\[
w_2=\frac{608007}{1760029}
\approx 0.345452830606768411\ldots
\]

Полный continuous vector:

\[
(0.4,\ 0.345452830606768411\ldots,\ 0.254547169393231589\ldots).
\]

Это независимая математическая control point, а не обещание, что дискретный
coordinate ascent обязан попасть в неё.

**Что означает для алгоритма:** continuous reference is used for mathematical
verification only. The discrete fixture remains raw `(5999/15000,5183/15000,1909/7500)`
and rounded `(0.4000,0.3455,0.2545)` as specified in §8.

**Подтверждающие разделы спецификации:** §8.2–8.4; AC-14, AC-15.

**Замечания independent review:** переданный review reports 24 numerical checks
reproduced, 456 passes with matching raw vector, and AC-14/AC-15 PASS.

**Последствия принятия:** corrected continuous control point becomes the proposed
reference; it does not change the discrete algorithm or rounded acceptance vector.

**Последствия отклонения или альтернатива:** corrected continuous point remains
unconfirmed and requires a separate mathematical decision; the earlier approximate
point is not automatically restored.

**Статус:** `PENDING OPERATOR CONFIRMATION`  
**Оператор:** `ACCEPT / REJECT / DEFER`  
**Комментарий оператора:** ______________________________________________

---

## Decision 5 — F-03, временная семантика

**Предлагаемая формулировка:** подтвердить или отклонить:

- использовать последние 720 доступных observations на момент расчёта;
- не добавлять параметр `as-of`;
- явно документировать отсутствие point-in-time guarantee для произвольного
  historical walk-forward.

**Что означает для алгоритма:** current-window calculation takes the latest available
720 rows per version after the pair filter, then performs the exact UTC inner join.
A historical simulation for a past date would require an explicit historical cutoff and
only information available by that date. Latest-window semantics does not provide that
cutoff or a point-in-time guarantee.

**Подтверждающие разделы спецификации:** §4.1–4.2; AC-04.

**Замечания independent review:** F-03 is the open data-contract question in the
supplied review; AC-04 is reported PASS, but the proposed latest-window decision remains
pending.

**Последствия принятия:** current-window semantics is documented; arbitrary historical
walk-forward remains outside the guarantee and requires separate design if needed.

**Последствия отклонения или альтернатива:** latest-window semantics remains
unconfirmed; no `as-of` parameter is added silently. Historical walk-forward requires
a separate data-contract decision.

**Статус:** `PENDING OPERATOR CONFIRMATION`  
**Оператор:** `ACCEPT / REJECT / DEFER`  
**Комментарий оператора:** ______________________________________________

---

## Decision 6 — F-01 и F-02

**Предлагаемая формулировка:** подтвердить или отклонить следующие LOW documentation
notes:

- **F-01:** clarify in the table whether DR refers to raw or rounded weights;
- **F-02:** explicitly state that the stopping criterion does not guarantee a pairwise
  local optimum.

**Что означает для алгоритма:** documentation only. §7 already distinguishes raw DR as
diagnostic and recalculates report metrics for rounded weights; §6.4 states that fixed
step and tolerance do not guarantee continuous local stationarity or global optimality.
No algorithm change is proposed.

**Подтверждающие разделы спецификации:** §6.4, §7, §8.2; AC-11, AC-14, AC-17.

**Замечания independent review:** supplied classification is F-01/F-02 LOW. The detailed
review text is not available in the repository; the formulations above are the proposed
operator documentation positions, not reconstructed review quotations.

**Последствия принятия:** documentation clarifications are recorded without changing
the algorithm.

**Последствия отклонения или альтернатива:** documentation notes remain unconfirmed;
the algorithm remains unchanged and any documentation change requires a separate
decision.

**Статус:** `PENDING OPERATOR CONFIRMATION`  
**Оператор:** `ACCEPT / REJECT / DEFER`  
**Комментарий оператора:** ______________________________________________

---

## Decision 7 — F-04, distinct pair check

**Предлагаемая формулировка:** подтвердить или отклонить обязательную проверку distinct
pair при реализации M5.

**Что означает для алгоритма:** after optional `pair_id` filtering and selection of the
last 720 rows, each participant must contain at most one distinct `pair`. More than one
distinct pair causes `InvalidObservationError`, even when timestamp sets are disjoint.
Existing helper functions cannot be reused without this check if they do not themselves
ensure it.

**Подтверждающие разделы спецификации:** §4.1 item 5; AC-04.

**Замечания independent review:** supplied classification is F-04 INFO; AC-04 pair
isolation is reported PASS. The mandatory implementation requirement is the proposed
operator position.

**Последствия принятия:** distinct-pair validation becomes an explicit implementation
requirement; helpers without the check are not sufficient.

**Последствия отклонения или альтернатива:** the requirement remains unconfirmed;
data-contract handling requires a separate decision, and helpers must not be reused
blindly.

**Статус:** `PENDING OPERATOR CONFIRMATION`  
**Оператор:** `ACCEPT / REJECT / DEFER`  
**Комментарий оператора:** ______________________________________________

---

## Decision 8 — F-05…F-08

**Предлагаемая формулировка:** подтвердить или отклонить сохранение F-05…F-08 как
informational notes, без расширения scope M5-2B и без изменения M2–M4 или существующих
соглашений ради устранения этих замечаний.

| Remark | Подтверждённая информация | Предлагаемая обработка | Оператор |
|---|---|---|---|
| F-05 | INFO; detailed text not available in supplied materials | Informational note only; no scope expansion; no reconstruction | `ACCEPT / REJECT / DEFER` |
| F-06 | INFO; detailed text not available in supplied materials | Informational note only; no scope expansion; no reconstruction | `ACCEPT / REJECT / DEFER` |
| F-07 | INFO; detailed text not available in supplied materials | Informational note only; no scope expansion; no reconstruction | `ACCEPT / REJECT / DEFER` |
| F-08 | INFO; detailed text not available in supplied materials | Informational note only; no scope expansion; no reconstruction | `ACCEPT / REJECT / DEFER` |

**Что означает для алгоритма:** no algorithm or M2–M4 change is proposed. Missing detail
is not filled by inference.

**Подтверждающие разделы спецификации:** §9 and the scope limitations in §12; the
operator approval proposal §3.

**Замечания independent review:** supplied classification is F-05…F-08 INFO; no further
detail is asserted.

**Последствия принятия:** informational notes remain within the current M5-2B scope.

**Последствия отклонения или альтернатива:** notes remain unconfirmed; no scope expansion
or M2–M4 change is authorized, and missing details remain open rather than reconstructed.

**Статус:** `PENDING OPERATOR CONFIRMATION`  
**Оператор:** `ACCEPT / REJECT / DEFER`  
**Комментарий оператора:** ______________________________________________

---

## Implementation boundaries

This sheet prepares decisions only. It does not authorize implementation. No code,
tests, migrations, DB, `.env`, scheduler, infrastructure, B1, P13, DSR, B2-0, M1–M4,
B2-7, G2, or Git mutations are permitted by this document. Existing dirty/untracked
changes must be preserved. A separate explicit implementation authorization is required
after the operator decisions.

**Итоговый статус sheet:**  
`M5-2B CONFIRMATION SHEET PREPARED — PENDING OPERATOR DECISION`
