# OOS Pipeline Remediation Design — Revision 3

**Статус:** DESIGN ONLY / NO CODE CHANGES / NEEDS OPERATOR MATH APPROVAL.
**Основание:** Rev.1 (DR-01…DR-09), Rev.2 review (R-01…R-05) + findings OOS-01…OOS-09.
**Дата:** 2026-12-27.

## Rev.3 — точечные ответы на R-01…R-05 (surface map)

| R | Проблема | Где закрыто в Rev.3 |
|---|---|---|
| R-01 | P1 не исключён явно из B2/PAPER eligibility | §7.1, §7.2, §10.2/10.3 — protocol eligibility matrix; P1 default fail-closed для B2/PAPER; только `APPROVED_*` protocol допускается |
| R-02 | future-dated data/freshness и `now_utc=None` | §7.2, §8.1 — `now_utc` обязателен для B2/PAPER, `closed_candle_cutoff`, запрет future `data_end`/`end_ts`/observation timestamps |
| R-03 | PAPER normalized index semantics | §4.2.1, §7.1, §8.2, §15 — отделены `PAPER_RESEARCH_SIMULATION` (non-executable) и `PAPER_LAUNCH_ELIGIBLE` (требует `EXECUTABLE_CONTINUOUS_ACCOUNT`) |
| R-04 | segmented metrics schema и complete sealed field set | §3.1, §6.5, §9.3 — `oos-segments-v2` schema; полный `SEALED_FIELDS` list; read-time recomputation |
| R-05 | numeric acceptance D1/tolerance proof | §11, §15 — точная tolerance formula без scale-dependent `1e-8` return; parity/tolerance proof обязателен; `PENDING_MATH_APPROVAL` до proof |

### Line-count note (R-09 / документационная точность)

Physical line count в этом документе считается как стандартный `wc -l`/`splitlines()` count
(без добавления phantom-строки от trailing newline). В Rev.2 было ошибочно заявлено 1031 вместо
фактических 1030 физических строк (870 непустых + 160 пустых). Rev.3 пересчитан и указан в
сопроводительном сообщении; внутренняя нумерация разделов не зависит от line count.

> В этой ревизии не изменялись код, миграции, БД, `.env`, Git, Docker и процессы.
> Backtests/ingest не запускались; PAPER/execution/LIVE/scheduler не запускались.
>
> **Quarantine:** все существующие **40 718** `StrategyReturnObservation` в disposable
> `review/oos_disposable.sqlite3` (`volatility_squeeze` v2 / BacktestResult 1848, `gate_passed=False`)
> считаются **quarantined research artifacts** (`RESEARCH_ARTIFACT_ONLY`). Они не удаляются,
> не переименовываются, не обновляются и не используются как доверенные B2/PAPER данные.
>
> **Нумерация findings:** принята нумерация из red-team review:
> OOS-01 canonical curve, OOS-02 coverage, OOS-03 provenance, OOS-04 research isolation,
> **OOS-05 cross-fold reuse**, **OOS-06 B2 windows**, **OOS-07 append-only**, OOS-08 Decimal, OOS-09 tests.
> В Rev.1 порядок OOS-05/06/07 был перепутан — исправлено в §1 и §12.

---

## 1. Трассируемость findings ↔ разделы и статус после Rev.2

| Finding (audit) | Раздел Rev.2 | Что исправлено в Rev.2 относительно Rev.1 |
|---|---|---|
| OOS-01 — canonical OOS curve | §3, §4, §12.1 | Явный gap-aware/segmented canonical contract; `_curve_returns` запрещает gaps; proof/limits trade scaling; boundary liquidation; raw/scaled trade hashes; observation equity basis |
| OOS-02 — calendar coverage | §3, §7.4, §12.2 | Противоречие «incomplete research artifact vs pipeline writes» разрешено: неполный result не порождает `StrategyReturnObservation`; canonical writer пишет только complete; legacy/incomplete — quarantine metadata |
| OOS-03 — provenance | §6, §12.3 | Формальная canonical JSON-спецификация; разделены `strategy_config_hash` / `experiment_config_hash` / `full_params_hash`; полный gate settings snapshot; immutable sealed evidence/BacktestResult guards |
| OOS-04 — research isolation | §7, §12.4 | Детерминированный порядок trust tiers без пересечений; current eligibility/freshness/settings re-validation при каждом read; 40 718 quarantine |
| OOS-05 — cross-fold IS/OOS reuse | §10, §12.5 | Разделены optimization purge и causal indicator warmup; protocol P1–P4; DSR multiplicity отдельное math approval; segmented/gap policy |
| OOS-06 — B2 row-count windows | §8, §12.6 | Единый B2 loader; mandatory pair/period/source/window/continuity/min30/anti-mixing; current trust/eligibility |
| OOS-07 — append-only bypass | §9, §12.7 | Backend-specific SQLite/PG triggers, REPLACE/upsert guard, finite/NULL checks, migration rebuild preservation (rowid/FK/index/sequence/triggers), privilege model, BacktestResult sealing guards |
| OOS-08 — Decimal edges | §11, §12.8 | Реализуемый numeric contract: float engine + canonical Decimal boundary (или отдельный Decimal engine), structured InvalidOperation exclusion, точные rounding/ulp/tolerance правила |
| OOS-09 — tests lock wrong behavior | §13, §12.9 | План исправления фикстур и negative/mutation tests; тесты не выполнялись, статус PLAN ONLY / NOT VERIFIED |

---

## 2. Исходные факты (подтверждены по коду)

1. `BacktestEngine.simulate` (`backtest.py:1012–1224`) использует **float** для cash, prices, indicators,
   qty, fees, PnL; `oos_curve` пишет `(bar.ts, mark_equity(bar.close))`, где `bar.ts` — bar open
   (`Candle.timestamp`), а не closed-bar end. В конце `simulate` открытая позиция принудительно
   закрывается по `bar.close` последнего бара (`backtest.py:1202–1221`).
2. `run_walk_forward` (`backtest.py:1653–1677`) строит `combined_curve`:
   `base = curve[0][1]; scale = carried_equity / base; value * scale`; первый point каждого fold
   принудительно равен carried equity → **нулевой return первого бара fold**; первый point первого fold
   также обнуляет первый OOS bar return; `combined_trades.extend(fold['oos_trade_list'])` не масштабирует
   сделки. `_metrics` (`backtest.py:408–461`) и `_curve_returns` (`backtest.py:394–405`) **игнорируют
   timestamp-разницу** между точками.
3. `BacktestResult.params = folds[-1]['params']` (`backtest.py:1701`) — только последний fold;
   `data_fingerprint` (`backtest.py:1678–1680`) хэширует
   `len(bars):data_start:data_end:len(funding):strategy:timeframe` и не покрывает OHLCV/funding/OI/grid/
   params/engine/curve.
4. `_compact_folds` (`backtest.py:475–487`) удаляет `oos_curve`/trades; fold без curve не может быть
   источником observations.
5. `StrategyReturnObservation` (`models.py:834–938`) append-only только на ORM-уровне; DB-триггеров/CHECK
   нет (`triggers_return_obs=0`); `bulk_create` и raw SQL не блокируются; `source_hash` использует
   `str()` Decimal (scale-sensitive) и не включает `net_return`/period/pair/schema version.
6. B2: `aligned_return_series` (`portfolio_alloc.py:153–166`) использует `pair_id=None` и последние
   `lookback_bars` **строк**; `observation_windows._fetch_observations` — row-count и не фильтрует
   `period`; `portfolio_m5._load_version_window` — `pair_id=None` с эвристикой; ни один B2-путь не
   проверяет trust tier/source result canonical provenance.
7. `PortfolioService.allocate` проверяет `PASSED/ACTIVE` версию и linked evidence, но не проверяет,
   что observations происходят из B2-eligible source result.
8. Тесты B2/PAPER действительно содержат несогласованные фикстуры:
   `tests_b2_3.py:211–212` и `tests_paper_1.py:98–99` — `equity_before=equity_after=100` при
   ненулевом `net_return`; тесты используют 10/40 строк и не проверяют continuity/720h/provenance.
9. В disposable DB существуют BacktestResult IDs 1…1848 (включая legacy pilot 1840, P6 1841–1847,
   OOS disposable 1848); формулировки «только 1840/1841–1847» в Rev.1 неточны — в §14 используется
   общий критерий legacy/sealed, а не перечень ID.

---

## 3. Единая canonical OOS curve (результат 1 и DR-01/DR-03)

### 3.1. Canonical объект и семантика

`CanonicalOOSResult` (schema `wf-oos-v2`) содержит:

- `canonical_curve_semantics`: одно из `NORMALIZED_WALK_FORWARD_RETURN_INDEX` (рекомендуется, вариант B)
  или `EXECUTABLE_CONTINUOUS_ACCOUNT` (вариант A); смешивать семантики в одном evidence запрещено;
- `segments: list[OOSSegment]` — каждый сегмент это непрерывная последовательность OOS-баров;
- `canonical_returns`: Decimal-string series `r_j`;
- `canonical_equity_curve` (только если `len(segments)==1` и сегмент полный/contiguous):
  `[(bar_open_boundary_ts, equity), (bar_close_ts_j, equity_j), ...]` или эквивалентная пара
  `boundary_equity` + `[(closed_bar_ts_j, equity_j)]`; формат фиксируется canonical serializer (§6.1).

Для fold `k` с окном `[S_k, E_k)` (UTC, bar open grid, `Δ = timeframe`; для B2/PAPER `Δ=1h`):

- `N_k = (E_k - S_k) / Δ` — целое `> 0`;
- expected bar-open grid: `T_{k,n} = S_k + n·Δ`, `n=0..N_k-1`;
- `equity_start_k` — явно сохранённый стартовый капитал fold;
- `equity_{k,n}` — equity на close бара `T_{k,n}`;
- fold bar return: `r_{k,n} = equity_{k,n}/equity_{k,n-1} - 1`, `equity_{k,-1} = equity_start_k`;
- observation timestamp = `T_{k,n} + Δ` (closed-bar end);
- canonical order: folds by `(S_k, E_k, fold_index)`, внутри — timestamp ascending.

**Два режима:**

1. **Contiguous trusted canonical curve** (обязателен для gate/B2/PAPER):
   - все folds входят в один `segment`; `S_{k+1} = E_k`; каждый fold `COMPLETE`;
   - нет ведущих/хвостовых/внутренних gaps; timestamps идут ровно через `Δ`;
   - `canonical_equity` начинается с `(S_first, initial_equity)` и затем для каждого OOS-бара
     `C_j = C_{j-1}·(1+r_j)`; `_curve_returns` по такой кривой возвращает ровно `r_j`;
   - canonical validation function **обязана** проверять:
     * `len(timestamps) == len(returns)+1` (boundary point + бары);
     * для каждой соседней пары точек `ts_{i} - ts_{i-1} == Δ`, за исключением начальной boundary
       точки (`S_first` → первый close ровно `Δ`);
     * `timestamps` UTC, закрытые бары aligned;
     * `r_j` совпадает с `C_j/C_{j-1}-1` в пределах Decimal-контракта (§11).
   - Если canonical curve не проходит эту проверку → `GapInCanonicalCurve` / `CanonicalCurveInvalid`;
     `_curve_returns` **не должен** молча вычислять return через gap.

2. **Segmented research curve** (только research; не gate/B2/PAPER):
   - допускается несколько contiguous segments (например, P3 train→test→train→test);
   - `canonical_returns` не содержит cross-gap return; каждый segment имеет собственную
     boundary equity/index;
   - **никакая** функция не склеивает сегменты через gap и не интерпретирует gap как нулевой return
     или отдельный период;
   - метрики считаются **по сегментам отдельно**; допустимый aggregate (если оператор утвердит):
     pooled per-bar returns для Sharpe/DSR без cross-gap pseudo-return, либо отдельный
     operator-approved `SegmentAggregationPolicy`; max drawdown — per-segment/worst-segment, не
     «единый DD» через gap; `net_return` — только per-segment, не единый compounded net через gap;
   - такие результаты не могут получать `gate_passed=True`/`B2_ELIGIBLE`/`PAPER_ELIGIBLE` до
     отдельного утверждения gap policy.

**Segmented metrics schema (`oos-segments-v2`, R-04):**

```json
{
  "schema_version": "oos-segments-v2",
  "aggregation_policy": "PER_SEGMENT_ONLY | OPERATOR_APPROVED_POOLED_RETURNS",
  "aggregation_policy_hash": null,
  "segments": [
    {
      "segment_index": 0,
      "start_open_ts": "...Z", "end_close_ts": "...Z",
      "bars": 720, "coverage_status": "COMPLETE",
      "metrics": {
        "net_return_pct": "...", "max_drawdown_pct": "...",
        "sharpe": "...", "sortino": "...", "trades": 0,
        "dsr_stored": "...", "dsr_multiplicity": "...", "dsr_trials": 776,
        "gate_eligible": false
      }
    }
  ],
  "aggregate": {
    "defined": false,
    "policy": null,
    "gate_eligible": false,
    "net_return_defined": false,
    "max_drawdown_defined": false,
    "pooled_bar_returns": null,
    "reason": "GAPS_BETWEEN_SEGMENTS: no zero-fill and no cross-gap pseudo-return"
  }
}
```

Правила: `net_return`/`max_drawdown` **не определяются** через gap; per-segment значения хранятся
отдельно; `aggregate.defined=true` только при наличии `OPERATOR_APPROVED_POOLED_RETURNS` с
`aggregation_policy_hash` — и даже тогда `gate_eligible=false`, пока отдельным решением не
утверждён gate/B2 aggregation; `max_drawdown` не объединяется в «единый DD» через gap
(допускается только явно поименованное `WORST_SEGMENT`/`PER_SEGMENT`). `segments_manifest_hash`
входит в manifest/evidence.

### 3.2. Исправление `_curve_returns` и metrics

- В `backtest.py` вводится `validate_canonical_curve(curve, period)`; `_curve_returns` вызывает его
  (или получает уже валидированный curve object) и **не принимает** curve с неравными интервалами.
- `_metrics`, `_max_drawdown_pct`, `deflated_sharpe*`, `ResearchGate.evaluate_evidence` принимают только
  validated canonical returns/curve (при необходимости — отдельный `compute_metrics_v2`).
- Existing `_curve_returns` сохраняется для legacy только в quarantined research; новые gate/B2/PAPER
  результаты не могут его использовать.

### 3.3. Единый источник для всех потребителей

| Потребитель | Вход |
|---|---|
| `BacktestResult.metrics` | `CanonicalOOSResult` (returns + equity) |
| Sharpe/Sortino/max DD/net | те же canonical returns/equity |
| DSR / ResearchGate evidence | canonical returns + `canonical_oos_hash` + full gate settings snapshot |
| OOS Observation Pipeline | canonical per-bar returns/equity (closed-bar end), provenance hashes |
| B2 M2–M5 | observations, проверенные против `canonical_oos_hash`/fold hashes и B2 contract |

---

## 4. Перенос капитала между folds (результат 2, DR-03)

### 4.1. Варианты и влияние на метрики

| Вариант | Описание | Влияние на существующие metrics | Плюсы/минусы |
|---|---|---|---|
| A — continuous carried capital | Одна continuous simulation на весь OOS; капитал и **открытые позиции** переносятся через границы fold; params переключаются на границе | Максимальное: все сделки/equity/DD/Sharpe/DSR меняются | Реальный continuous account; но нужна политика handover позиции/параметров, сложная реализация, полный перепрогон |
| B — independent fold returns + carried return index | Folds независимы; canonical returns scale-invariant; equity index компаундирует fold returns с carried capital; позиции ликвидируются на границе fold | Умеренное, но ненулевое: исчезает zero-return первого бара fold, первый бар первого fold учитывается; trades не масштабируются как USD (см. 4.2) | Минимальная переделка; прозрачно; требует явного определения semantics (index а не executable account) |
| C — pooled fold returns без единой кривой | Sharpe/DSR по пулу returns, DD по fold | Несовместимо с DSR/ResearchGate/единым DD | Отклонить для gate/B2/PAPER |

### 4.2. Доказательство/опровержение scale invariance (важно для B)

`simulate` использует:

- `cash` — масштабируемая величина;
- `notional = min(risk_usd/stop_pct, cash·max_leverage, cash·max_position_pct/100)`;
- `risk_usd = max(0,cash)·risk_pct/100`; `qty = notional/entry`;
- комиссии `notional·TAKER_FEE`, exit fee `qty·exit·TAKER_FEE`;
- funding `-side·rate·qty·bar.close`; PnL `(exit-entry)·qty·side`;
- **абсолютный порог** `if qty > 0 and notional >= 5.0` (`backtest.py:1083`);
- `entry = open·(1+slip)`, stop/tp — относительные проценты.

При масштабировании стартового cash `cash_0 → α·cash_0` и всех денежных величин `α`:

- все пропорциональные правила (risk_pct, leverage cap, max_position_pct, комиссии, funding, PnL,
  slippage) **масштабируются точно** (при отсутствии округлений/абсолютных лимитов);
- **`notional >= 5.0` не scale-invariant**: при `α < 1` часть сделок с малым notional станет
  недоступной; при `α > 1` могут появиться сделки, которых не было при базовом капитале;
- следовательно, **нельзя утверждать**, что перенос carried capital через `scale_k` даёт
  эквивалент исполнимого счёта с другим капиталом.

**Решение для варианта B (рекомендация):**

1. Считать canonical curve **normalized walk-forward return index**, а не «executable account path»:
   - `r_{k,n}` берутся из raw fold simulation при стандартном `initial_equity` (каждый fold
     стартует с одинакового `equity_start_k`), где внутренние правила и min-notional согласованы
     внутри fold;
   - canonical `C_j = C_{j-1}·(1+r_j)` — это индекс доходности, а не гарантия исполнимости на
     carried capital;
   - `fees_paid`, `funding_net`, `turnover_usd` **не суммируются как USD-portfolio** через разные
     folds; публикуются per-fold и/или нормализованные `*_pct_of_initial` (fees/initial, funding/initial,
     turnover/initial), а per-trade `return_pct` (scale-invariant) используется для trade-статистики;
2. **Не масштабировать исторические trades** для canonical metrics; если нужен USD-агрегат,
   требуется либо:
   - вариант A (continuous executable simulation), либо
   - отдельное изменения engine (сделать min-notional относительным, например
     `min_notional_pct_of_equity`, с повторным тестированием стратегий) — **отдельное math-решение**;
3. raw trades сохраняются per fold с `raw_trades_hash`; если создаётся scaled/normalized trade view,
   для него определяется отдельный `normalized_trades_hash` и правила (см. §4.3);
4. **Обязательный тест-контрпример** `min_notional` включается в acceptance: тест показывает, что
   наивное `scale_k`-масштабирование trades не является эквивалентом исполнимого счёта; поэтому
   canonical metrics не используют USD-scaled trades.

### 4.2.1. PAPER semantics для normalized index (R-03)

`NORMALIZED_WALK_FORWARD_RETURN_INDEX` — это **research/return index**, а не executable account:
в нём не доказана исполнимость при carried capital из-за `notional >= 5.0` и абсолютных
исполнительных ограничений. Поэтому вводятся два разных PAPER-режима:

| Режим | Условия | Разрешённое использование |
|---|---|---|
| `PAPER_RESEARCH_SIMULATION` | `B2_ELIGIBLE` + явный `paper_mode='RESEARCH_ONLY'`; `curve_semantics` может быть `NORMALIZED_WALK_FORWARD_RETURN_INDEX` | read-only virtual simulation для исследования; **`executable=false`, `launch_evidence=false`**; не является доказательством PAPER launch readiness, не запускает PAPER/execution/LIVE автоматически |
| `PAPER_LAUNCH_ELIGIBLE` (резервируется для launch-oriented PAPER) | требует `curve_semantics == EXECUTABLE_CONTINUOUS_ACCOUNT` (вариант A) + проверка реального deposit/capital/min-notional/order constraints + `PAPER_ELIGIBLE` полный контракт | только после отдельного operator approval и только на disposable; реальные ордера/LIVE запрещены |

`portfolio_paper_snapshot` для normalized-index обязан возвращать/маркировать
`executable=false`, `launch_evidence=false`, `curve_semantics=NORMALIZED_WALK_FORWARD_RETURN_INDEX`;
такой snapshot **никогда** не получает `PAPER_ELIGIBLE`/`PAPER_LAUNCH_ELIGIBLE` и не используется
как launch readiness evidence. Если оператор когда-либо захочет использовать normalized-index для
launch-oriented PAPER, требуется отдельный math/execution feasibility approval (capital scaling,
min-notional, actual order/position feasibility, slippage/fees), без автоматического elevation.

### 4.3. Boundary liquidation и observation equity basis

- **Boundary liquidation:** текущий `simulate` принудительно закрывает открытую позицию на close
  последнего бара fold (`backtest.py:1202–1221`) с slippage/fee; в Rev.2 это фиксируется явно как
  `boundary_liquidation="AT_LAST_BAR_CLOSE"`; позиция не переносится в следующий fold; последний
  bar return fold включает liquidation. Вариант A должен явно определить иной boundary rule
  (`CARRY_OPEN_POSITION` + параметры handover) и не смешиваться с B.
- **Observation equity basis (trusted obs-v2):**
  - `equity_before`, `equity_after` = **canonical index equity** в точках границы (carried index);
  - `net_return` = canonical bar return `r_j`, совпадающий с `C_j/C_{j-1}-1` (в пределах §11);
  - raw fold equity (`equity_start_k`, raw fold equity points) сохраняются в `fold_results`/manifest
    и хэшируются `fold_curve_hash`; они не подменяют canonical поля observation;
  - `source_hash` включает canonical поля + `canonical_oos_hash`/fold hash;
  - для segmented research curve observation не пишутся (см. §7.4).
- **Hashes trades:**
  - `raw_trades_hash` per fold: canonical JSON over ordered trades с полями
    `{entry_time, exit_time, side, entry, exit, qty, notional, pnl, return_pct, fees, funding,
    hold_bars, reason, risk_usd, stop_pct}` (Decimal strings, порядок по `(entry_time, exit_time,
    ordinal)`);
  - `normalized_trades_hash` (если включён normalized view) — отдельный payload с явными
    нормализованными полями; нельзя подменять `raw_trades_hash`;
  - top-level `trades_manifest_hash` объединяет fold raw hashes; включается в `canonical_oos_hash`.

**Требует math approval:** semantics `NORMALIZED_WALK_FORWARD_RETURN_INDEX` vs `EXECUTABLE_CONTINUOUS_ACCOUNT`;
изменение min-notional правила; выбор A vs B; правило boundary liquidation и trade accounting.

---

## 5. Строгий календарный контракт и gap-aware политика (результат 3, DR-01/DR-02)

### 5.1. Expected hourly grid

Для каждого fold:

- `test_start`, `test_end` — UTC, aligned к `Δ`;
- `(test_end - test_start) % Δ == 0`, `N_k = (test_end - test_start)/Δ > 0`;
- expected bar-open `T_{k,n} = test_start + nΔ`, expected closed-bar `C_{k,n} = T_{k,n} + Δ`;
- canonical fold curve обязана иметь **ровно** `N_k` баров с этими open/close timestamps;
- `fold_errors`/`coverage_status` фиксируют `expected_bars`, `actual_bars`, missing ranges, gaps;
- `coverage_manifest_hash` входит в evidence.

### 5.2. Классификация нарушений и поведение

| Нарушение | Код | Доверенный gate/B2/PAPER | Research/legacy |
|---|---|---|---|
| leading gap / первый бар позже `test_start` | `LEADING_GAP` | fail-closed, `INCOMPLETE` | не писать observations; только BacktestResult/INCOMPLETE metadata |
| trailing gap | `TRAILING_GAP` | fail-closed | то же |
| internal gap `T_{n+1}-T_n != Δ` | `INTERNAL_GAP` | fail-closed | то же |
| duplicate timestamp | `DUPLICATE_TIMESTAMP` | fail-closed | то же |
| bar вне `[test_start,test_end)` (IS/train) | `OUT_OF_WINDOW` | fail-closed | то же |
| empty/missing curve | `EMPTY_OR_MISSING_OOS_CURVE` | fail-closed | то же |
| test windows overlap | `OVERLAPPING_FOLDS` | fail-closed (double count) | то же |
| test windows separated by train gap | `GAP_BETWEEN_FOLDS` | для trusted/contiguous — fail-closed; segmented research — отдельный режим §3.1 | observations запрещены для trusted; только segmented research policy (operator approval) |
| Candle отсутствует в OOS баре | `MISSING_BAR_DATA` | fold incomplete, fail-closed | no zero-fill/forward-fill; no observation |

**Правило:** отсутствие данных никогда не трактуется как нулевая доходность; никаких synthetic bars.

### 5.3. Противоречие «incomplete research artifact vs pipeline writes» (DR-08)

Разделяются два разных артефакта:

1. **`BacktestResult` (workflow/report artifact):** может сохранять `status=INCOMPLETE`/`FAILED`,
   `coverage_manifest`, fold metadata, raw curves как audit/research metadata; **не** порождает
   `StrategyReturnObservation`.
2. **`StrategyReturnObservation` (trusted observation row):** пишется только `CanonicalTrustedWriter`
   при `wf-oos-v2` + `coverage_status=COMPLETE` + canonical contiguous segment + полный sealed
   provenance/evidence. Incomplete/legacy/segmented/non-linked результаты **не создают новых
   observations**.
3. **Quarantine/legacy:** существующие 40 718 observations не удаляются/не переименовываются;
   они помечаются `RESEARCH_ARTIFACT_ONLY` на read/derived basis (нет `obs-v2` canonical provenance)
   и никогда не пишутся заново. Для будущих incomplete research-кривых при необходимости создаётся
   **отдельный** append-only `OOSResearchArtifact`/report storage (не `StrategyReturnObservation`)
   только после отдельного schema approval.
4. **FAILED/DRAFT canonical complete results:** trusted canonical writer может писать observations с
   полным `obs-v2` provenance, но tier будет `VALIDATED_RESEARCH` (не B2/PAPER), если gate не пройден
   или версия не PASSED/ACTIVE (см. §7). Это не противоречит §3.4: канонический complete writer —
   один, а tier отделяет research от B2.

---

## 6. Provenance contract (результат 4, DR-04)

### 6.1. Canonical serialization specification (`canonical_json_v2`)

`canonical_bytes(value)`:

- UTF-8 без BOM; JSON RFC 8259; `ensure_ascii=False`;
- строки Unicode **NFC**; сортировка ключей объектов по Unicode code point (лексикографически);
- только integer numbers (без float, leading zeros, `-0`); **все decimal-величины кодируются строками**
  с фиксированной шкалой: equity/returns — 8 знаков (`"123.45678900"`), проценты/ratios — явно
  указанная шкала; NaN/Infinity запрещены;
- даты/время: UTC ISO-8601 строго `YYYY-MM-DDTHH:MM:SS.ffffffZ` (6 цифр микросекунд) для timestamp,
  `YYYY-MM-DD` для date; UUID — lowercase hyphenated; boolean — `true/false`; nullable —
  явный `null`; отсутствующие обязательные ключи запрещены (optional key = `null` или не включается
  согласно schema);
- массивы: явный порядок в schema (folds: `(test_start, fold_index)`; bars: timestamp ascending;
  trades: `(entry_time, exit_time, ordinal)`, keys вложенных объектов сортируются);
- domain separation: hash вход = `b"<domain>\\n" + canonical_bytes(payload)`; SHA-256 lowercase hex;
- `canonical_json_v2` реализуется отдельным модулем/функцией с conformance-тестами (UTF-8/NFC,
  вложенные объекты, Decimal strings, order, duplicate keys, timestamps, UUID, null).
- Существующий `canonical_config_hash` (`models.py:27-30`) и legacy hashes **не меняются** для старых
  записей; новые hashes имеют schema-version prefix и не смешиваются с legacy.

### 6.2. Config hash vs experiment/full params hash

Явно разделяются три разных объекта:

1. **`StrategyVersion.config_hash` (`strategy-config-v2`):**
   - новый canonical payload `StrategyConfigV2`:
     ```json
     {"schema_version":"strategy-config-v2","strategy_key":"...","timeframe":"1h",
      "period":"1h","engine_version":"...","strategy_params":{...},
      "walk_forward_policy":{...},"metadata":{...}}
     ```
   - `strategy_config_hash = SHA256("strategy.config.v2\n" + canonical_json_v2(payload))`;
   - хранится в `StrategyVersion.config_hash` для новых версий и проверяется по `config_snapshot`;
     legacy snapshot/legacy hash остаются legacy и не допускаются в trusted evidence;
   - `version.config_snapshot` больше не произвольный слабо-типизированный dict для новых версий;
     lifecycle `create_strategy_version` валидирует `StrategyConfigV2`.
2. **`experiment_config` / `experiment_config_hash` (`wf-experiment-v2`):**
   - полный набор параметров запуска: strategy, timeframe, period, pair_id, train_days/test_days/
     step_days, embargo_bars, initial_equity, risk_pct, max_leverage, max_position_pct,
     min_train_bars, min_test_bars, grid (или canonical grid hash + grid_size/trials),
     protocol_version, engine_version, initial code/version identifier;
   - hash = `SHA256("wf.experiment.v2\n" + canonical_json_v2(experiment_config))`.
3. **`full_params_hash` (`wf-params-v2`):**
   - canonical list всех folds: `[{"fold_index":0,"train_start":...,"test_start":...,"params":{...},
     "params_hash":...}, ...]`; `params_hash` на каждый fold; `full_params_hash` на весь список;
   - `BacktestResult.params` legacy-поле не используется как полный источник; полный params
     хранится в `fold_results`/manifest и хэшируется;
   - связь с версией: `experiment_config.strategy_config_hash == version.config_hash`;
     `result.strategy == version.strategy.key`; pair_id/timeframe/period совпадают.

### 6.3. Data/fold/curve/trades manifest (exact payloads)

- `candles_manifest` / `candles_hash`: canonical JSON bars actually used (pair_id, timeframe,
  timestamp_open, open/high/low/close/volume Decimal strings) в диапазоне OOS + warmup/training
  (либо явный список диапазонов/строк с source hash); `bars_count`, `data_start`, `data_end`;
- `funding_manifest`/`funding_hash` (timestamp, rate, interval) если funding используется;
- `oi_manifest`/`oi_hash` (timestamp, open_interest, open_interest_usd) если OI используется;
- `derivatives_manifest` при необходимости; `coverage_manifest` (expected/actual/gaps/incomplete);
- `data_manifest_hash = SHA256("wf.data.v2\n" + canonical_json_v2({...manifest...}))`;
- `fold_curve_hash`: SHA256 over `fold_index, test_start/test_end, equity_start, [(open_ts,
  equity_string), ...]`; `fold_returns_hash`: SHA256 over `[(close_ts, net_return_string)]`;
- `raw_trades_hash` per fold и `normalized_trades_hash` (если есть) — payload как §4.3;
- `fold_manifest_hash`: SHA256 over упорядоченный список fold descriptors с их hashes;
- `canonical_oos_hash`: SHA256 over canonical payload:
  `{schema_version, curve_semantics, engine_version, strategy_config_hash, experiment_config_hash,
    full_params_hash, pair_id, timeframe, period, data_manifest_hash, coverage_manifest_hash,
    fold_manifest_hash, trades_manifest_hash, initial_equity, canonical_segments/returns,
    canonical_equity_curve}`;
- `manifest_hash`: SHA256 over полный manifest payload; входит в evidence.

### 6.4. Full gate settings / DSR / ResearchGate evidence snapshot

Evidence snapshot (`wf-oos-v2-evidence`) должен содержать **все** gate inputs и implementation IDs:

- protected thresholds/values: `min_deflated_sharpe`, `min_oos_trades`, `max_oos_drawdown_pct`,
  `research_max_age_days`, `require_research_approval`, `strategy_mode`,
  `TRIALS_MULTIPLICITY=776`, `DSR_CONTRACT_VERSION`/`dsr_impl_hash` (hash канонизированного
  `dsr.py`/P13 math contract version), `ResearchGate.ENGINE_VERSION`/`gate_engine_version`,
  `active_studio_config_hash`/`studio_config_id` (если `studio_rules`);
- exact snapshot values + `gate_settings_hash`;
- result metrics and DSR fields: `oos_samples`, `oos_trades`, `oos_net_return_pct`,
  `oos_max_drawdown_pct`, `oos_sharpe`, `dsr_stored`, `dsr_multiplicity`, `effective_dsr`,
  `deflated_sharpe_trials=776`, `min_dsr`;
- provenance: `version_id`, `version_config_hash`, `backtest_result_id`, `pair_id`, `timeframe`,
  `period`, `canonical_oos_hash`, `fold_manifest_hash`, `data_manifest_hash`, `full_params_hash`,
  `manifest_hash`, `coverage_status`;
- gate result: `gate_passed`, `gate_reason`, `gate_evaluated_at`, `evidence_sealed_at`;
- `evidence_hash = SHA256("wf.evidence.v2\n" + canonical_json_v2(evidence_payload))`.

`StrategyLifecycleService.link_backtest_to_version`:

- recomputes/checks canonical/experiment/params/data/fold/curve/trades hashes from immutable result
  before sealing;
- validates version/config/pair/timeframe/period/engine/coverage;
- calls ResearchGate evaluation with full settings snapshot; writes evidence + `evidence_hash` only
  after validation; `validation_status` remains based on gate result;
- never accepts caller-provided `dsr_evidence` (existing B1 rule);
- thresholds/DSR formula/transitions не меняются; изменение `ResearchGate.evaluate_evidence` для
  проверки manifest/hash — **protected change, требует отдельного operator approval**.

### 6.5. Immutability of source/evidence (DR-04)

`BacktestResult` сейчас mutable; observations одни не защищают source. Вводится:

- отдельная append-only `BacktestEvidence` (или immutable sealed columns) с canonical manifest и
  `evidence_hash`, `sealed_at`, `version_id`, `backtest_result_id`;
- после sealing запрещены UPDATE/DELETE sealed полей `BacktestResult` (params, fold_results,
  metrics, canonical_oos_hash, data_fingerprint, manifest_hash, version, validation_evidence,
  status/gate fields, pair/timeframe); ORM guard + DB trigger/append-only row;
- изменения workflow/metadata после seal допускаются только в отдельных полях, не входящих в hash;
  любые lifecycle-переходы идут в `StrategyLifecycleEvent` (append-only), не переписывают evidence;
- B2/Pipeline при каждом чтении сверяют observation canonical hashes с sealed evidence/result;
  если result/evidence изменён/подменён → fail-closed;
- tests: попытка modify/delete sealed evidence/result после observations → ORM/DB abort или
  B2 reject; hash recomputation mismatch fork.

**Complete sealed field set (R-04):** для sealed `BacktestResult` (и дублирующего immutable
`BacktestEvidence` payload) запрещены UPDATE/DELETE/изменение любых evidence-relevant полей:

```
id, pair_id, strategy, engine_version, timeframe, data_start, data_end,
folds, params, metrics, fold_results, data_fingerprint, status, failure_reason,
oos_net_return_pct, oos_max_drawdown_pct, oos_sharpe, oos_trades,
deflated_sharpe, deflated_sharpe_multiplicity, deflated_sharpe_trials,
is_oos_positive, approved_for_live,
version_id, validation_status, validation_evidence,
evidence_schema_version, curve_semantics, protocol_version, numeric_contract,
experiment_config, experiment_config_hash, full_params_hash,
data_manifest, data_manifest_hash, coverage_manifest, coverage_manifest_hash,
segments_manifest, segments_manifest_hash, trades_manifest, trades_manifest_hash,
fold_manifest_hash, canonical_oos_hash, manifest_hash, evidence_hash,
gate_settings_snapshot, gate_settings_hash, dsr_contract_version, dsr_impl_hash,
multiplicity_contract, sealed_at, evidence_id/reference
```

Sealed set фиксируется unit-тестом `SEALED_FIELDS` equality с моделью; любое изменение之外的
workflow metadata допускается только через явный allowlist полей, **не входящих** в manifest/hash.
При чтении B2/Pipeline **пересчитывает** `evidence_hash`/`canonical_oos_hash`/`manifest_hash` из
immutable snapshot и сверяет с сохранёнными; для legacy/sealed mismatch → fail-closed.
`approved_for_live` входит в sealed snapshot (snapshot gate decision не переписывается); current
eligibility/gate freshness — отдельная read-only derived проверка (§7.2), не обновляющая sealed row.

---

## 7. Trust tiers, isolation и текущая eligibility (результат 5, DR-05/DR-08)

### 7.1. Детерминированный precedence

Классификация вычисляется **без UPDATE** observation (read-time по immutable hashes/provenance + current
lifecycle/settings/now); для legacy/quarantine — по отсутствию `obs-v2` полей.

Порядок строгий (первое подходящее сверху; пересечений нет):

1. **`RESEARCH_ARTIFACT_ONLY`** — если:
   - legacy observation без `obs-v2` canonical provenance (включая все 40 718), **или**
   - observation source result/evidence не sealed/неlinked/hash mismatch/повреждён, **или**
   - result `wf-oos-v1`/legacy, **или**
   - incomplete/segmented/non-contiguous/no canonical curve, **или**
   - mandatory provenance fields отсутствуют/неверны.
   → только audit/offline research; B2/PAPER/Portfolio запрещены.
2. **`VALIDATED_RESEARCH`** — если provenance/hash/coverage/canonical complete **валидны**, но
   **не выполнено** хотя бы одно условие B2:
   - `gate_passed=False` или `validation_status!='PASSED'`, или version не PASSED/ACTIVE, или
   - current eligibility check не проходит (истёк `research_max_age_days`, изменились/не совпали
     protected settings/snapshot, gate hash/studio hash/engine не совпадают, evidence expired), или
   - нет B2-compatible source/window (например, research-only использование).
   → explicit research diagnostics only (`allow_research=True` отдельный API); **не** B2/PAPER.
3. **`B2_ELIGIBLE`** — если:
   - provenance/hash/coverage/canonical complete valid;
   - source result sealed evidence `gate_passed=True`, `validation_status='PASSED'`;
   - **current** version.status ∈ {PASSED, ACTIVE}; version config hash/immutable evidence совпадают;
   - **current eligibility revalidation** проходит (см. 7.2);
   - `pair_id`/`period='1h'`/single validated source result scope соблюдены;
   - observations `obs-v2` provenance совпадает с source canonical hash/fold hash.
   → B2 loader/M2–M5/PortfolioService (mатематика не меняется).
4. **`PAPER_RESEARCH_SIMULATION`** — `B2_ELIGIBLE` + explicit `paper_mode='RESEARCH_ONLY'` +
   contiguous 720h validated window + Portfolio membership/allocation; допускает
   `NORMALIZED_WALK_FORWARD_RETURN_INDEX`, но всегда `executable=false`, `launch_evidence=false`;
   read-only virtual snapshot только для исследования; **не** PAPER launch readiness.
5. **`PAPER_LAUNCH_ELIGIBLE`** — `B2_ELIGIBLE` + contiguous 720h validated window + Portfolio
   membership/allocation + PAPER environment gate + **`curve_semantics == EXECUTABLE_CONTINUOUS_ACCOUNT`**
   + отдельная проверка actual deposit/capital/min-notional/order constraints (PAPER environment gate).
   Нормализованный индекс не допускается; запуск PAPER — только после отдельного operator approval;
   реальные ордера/LIVE запрещены. `PAPER_ELIGIBLE` в тексте ниже означает именно этот launch-tier.

`classify_observation(...)` — единственная функция; разные ветки не пересекаются. Если observation
удовлетворяет B2 условиям, она не может одновременно быть VALIDATED_RESEARCH/RESEARCH_ARTIFACT_ONLY;
если условие B2 позже перестаёт выполняться (stale/expired/settings mismatch/version change) —
tier понижается **на чтении**, без изменения строки.

### 7.2. Current eligibility / freshness / settings re-check (R-01/R-02)

**`now_utc` contract (R-02):**
- для B2/PAPER/PortfolioService/eligibility APIs параметр `now_utc` **обязателен** (передаётся
  явно из clock provider/UTC; `now_utc=None` → `MissingNowUtcError`, fail-closed, **никакого**
  неявного `timezone.now()` внутри B2/PAPER/eligibility API). Read-only diagnostic/UI также
  обязаны передать `now_utc=timezone.now()` явно;
- `now_utc` нормализуется в UTC; `now_utc` вне допустимого окна (например, future clock skew >
  документированного `MAX_CLOCK_SKEW`, default 0/или утверждённый) → fail-closed;
- `closed_candle_cutoff(now_utc) = floor_hour_utc(now_utc)` (для 1h; для другого timeframe —
  floor к концу последнего полностью закрытого бара);
- `end_ts <= closed_candle_cutoff(now_utc)`; все observation timestamps <= cutoff; последний
  ожидаемый closed-bar timestamp окна <= cutoff; bars beyond closed-candle cutoff запрещены;
- `data_end` (canonical last closed-bar timestamp; **не** bar-open timestamp) обязан удовлетворять
  `data_end <= closed_candle_cutoff(now_utc)`; `age = now_utc - data_end` обязан быть
  `0 <= age <= research_max_age_days` (текущий threshold). Если `data_end > now_utc`/`cutoff` →
  `FUTURE_DATA` fail-closed (downgrade/deny, не проходит freshness);
  если `age < 0` → fail-closed; `age > max_age` → downgrade `VALIDATED_RESEARCH`/stale;
- любые observations с timestamp в будущем (`timestamp > closed_candle_cutoff(now_utc)` или
  `timestamp > now_utc`) или `end_ts > cutoff` → `FUTURE_DATA`/`FUTURE_OBSERVATION` fail-closed;
  evidence `sealed_at`/`evaluated_at` в будущем (> `now_utc` + allowed skew) → fail-closed;
- `research_max_age_days` должен быть положительным/не None; отсутствие/невалидное значение →
  fail-closed (без fallback на нулевую свежесть).

**Protocol/multiplicity eligibility (R-01):**

- В `validate_current_eligibility(...)` входят обязательные проверки:
  `protocol_version`, `protocol_eligibility_status`, `multiplicity_approval_status`,
  `multiplicity_contract_hash`, `curve_semantics`, `numeric_contract_approval_status`;
- **P1 (`P1_ROLLING_ADAPTIVE`) явно запрещён для `B2_ELIGIBLE`/`PAPER_*`/launch по умолчанию**:
  даже если canonical P1 result имел `gate_passed=True`/`validation_status=PASSED`/version
  PASSED/ACTIVE, он классифицируется как `VALIDATED_RESEARCH`/`PROTOCOL_NOT_B2_ELIGIBLE`
  (или quarantine, если legacy wf-v1) и **не** допускается в B2/PAPER. Исключение возможно только
  при отдельном явном `PROTOCOL_APPROVAL` оператора/математика для P1 (protocol eligibility
  approval + multiplicity memo); без записи approval в sealed evidence/registry — fail-closed;
- **P2/P3/P4** также требуют `multiplicity_approval_status='APPROVED_WITH_776'` или
  `'APPROVED_NEW_CONTRACT'` и `protocol_eligibility_status='APPROVED_FOR_B2'`; при
  `PENDING_MATH_APPROVAL`/`NOT_APPROVED` результат остаётся `VALIDATED_RESEARCH`, gate/B2/PAPER
  disabled; P3/P4 дополнительно требуют утверждённой segmented/gap policy;
- разрешённый protocol set для B2/PAPER не является неявным: он хранится в утверждаемой
  `protocol_approval_registry`/sealed evidence; default set = {P2_FROZEN_TRAIN_CONTIGUOUS_V2}
  **только после** multiplicity memo approval; P1 и любые adaptive/P4 без отдельного approval
  запрещены;
- `multiplicity_contract_hash`/`dsr_contract_version`/`dsr_impl_hash`/`protocol_version` обязательны
  в evidence; при отсутствии/несовпадении → fail-closed (не elevation);
- **numeric contract:** для D1 (`float_sim+canonical_decimal_boundary_v2`) до утверждения
  parity/tolerance proof `numeric_contract_approval_status='PENDING_MATH_APPROVAL'` → результат
  остаётся `VALIDATED_RESEARCH`, **не** B2/PAPER_LAUNCH; после approval статус фиксируется в
  sealed evidence; D2 Decimal engine требует отдельного parity/performance approval.

**Остальные current checks:**

- protected settings snapshot vs current: `min_deflated_sharpe`, `min_oos_trades`,
  `max_oos_drawdown_pct`, `require_research_approval`, `DSR_CONTRACT_VERSION/TRIALS_MULTIPLICITY`,
  `ResearchGate.ENGINE_VERSION`, `active_studio_config_hash` — при несовпадении evidence
  считается stale/invalid для B2/PAPER (не elevation);
- version.status current PASSED/ACTIVE; version config_hash immutable check;
- evidence hash/canonical/result file hash re-verify (tamper); full sealed fields §6.5;
- в evidence хранятся `evaluated_at`, `gate_passed`; current re-evaluation использует текущие
  thresholds/now для freshness; если gate thresholds изменились, старые evidence не повышаются,
  нужно новое sealed evidence;
- для PAPER дополнительно `PAPER_RESEARCH_SIMULATION` vs `PAPER_LAUNCH_ELIGIBLE` semantics §4.2.1:
  normalized-index допускается только в read-only `PAPER_RESEARCH_SIMULATION`
  (`executable=false`, `launch_evidence=false`), launch-tier требует
  `EXECUTABLE_CONTINUOUS_ACCOUNT`; PortfolioService eligibility + PAPER env gate; PAPER read-only
  diagnostic не создаёт Portfolio и не запускает PAPER.

### 7.3. Existing quarantine

- 40 718 observations имеют legacy schema/no canonical provenance → `RESEARCH_ARTIFACT_ONLY`;
- никаких DELETE/UPDATE/rename; UI/audit показывает `QUARANTINED_LEGACY`/`RESEARCH_ARTIFACT_ONLY`
  и причину (`no_obs_v2_provenance`, `legacy_wf_v1`, `gate_failed`);
- read-only readiness diagnostic считает их quarantined и не включает в B2/PAPER.

### 7.4. Разделение writer-ов (DR-08)

| Writer | Вход | Что пишет | Tier после записи |
|---|---|---|---|
| `CanonicalTrustedWriter` (`ingest_canonical_oos_observations`) | linked sealed `wf-oos-v2`, coverage COMPLETE, contiguous canonical curve, full provenance/evidence | `StrategyReturnObservation` obs-v2 (только canonical bars; no gaps) | VALIDATED_RESEARCH если gate failed/version не PASSED; B2_ELIGIBLE если current gate/version/eligibility проходит |
| Legacy/Quarantine/Research writer | legacy/incomplete/non-linked/segmented | **не пишет** `StrategyReturnObservation`; пишет только `BacktestResult` metadata/INCOMPLETE report/отдельный `OOSResearchArtifact` (после отдельного schema approval) | RESEARCH_ARTIFACT_ONLY/quarantine |
| Migration/backfill | существующие rows | не создаёт и не изменяет observations; только nullable canonical provenance columns; legacy rows remain NULL/quarantined | RESEARCH_ARTIFACT_ONLY |

Explicit status table:

- `COMPLETE + canonical + sealed + gate PASSED + version PASSED/ACTIVE + current eligibility` →
  writer создаёт obs-v2 → `B2_ELIGIBLE`;
- `COMPLETE + canonical + sealed + gate FAILED / version DRAFT/ARCHIVED` → writer может создать
  obs-v2 → `VALIDATED_RESEARCH` (research only; B2/PAPER reject);
- `INCOMPLETE/gap/segmented/legacy/unsealed` → **0** `StrategyReturnObservation`; только
  BacktestResult/INCOMPLETE metadata/quarantine report;
- `legacy existing` → не пишутся, остаются `RESEARCH_ARTIFACT_ONLY`.

---

## 8. Единый B2 query contract (результат 6, DR-05/DR-06)

Создаётся `apps/strategies/b2_observations.py`; **все** M2–M5/PAPER/PortfolioService/
observation_windows читают только через него.

```python
load_b2_window(
    *,
    strategy_version_id,
    pair_id,                 # mandatory, no None
    period="1h",             # only "1h"
    end_ts=None,             # UTC hour-aligned; default latest validated timestamp
    window_hours=720,        # default 720; max 720
    source_result_id=None,   # optional pin; otherwise single exclusive source required
    now_utc,                 # REQUIRED for B2/PAPER/eligibility; None -> MissingNowUtcError
    allow_research=False,    # separate research API only; never True in B2/PAPER/Portfolio
)
```

### 8.1. Обязательные условия

1. `pair_id` mandatory; `strategy_version_id` mandatory; verify `version↔result↔pair`:
   `result.pair_id == pair_id`, `result.version_id == version_id`, `result.strategy ==
   version.strategy.key`, `result.timeframe == '1h' == period`.
2. `period='1h'` (query filter + observation check + source result check).
3. **Validated source result:**
   - all rows in window share one `backtest_result_id` (or `source_result_id` pinned);
   - source classification == `B2_ELIGIBLE` at **explicit `now_utc`** (not just at write time;
     `now_utc=None` → `MissingNowUtcError`; read-only diagnostics pass `now_utc` explicitly);
   - `validation_status='PASSED'`, sealed evidence `gate_passed=True`, `canonical_oos_hash`/
     `fold_manifest_hash`/`data_manifest_hash` match observation provenance;
   - `protocol_version` ∈ approved B2 protocol set and `multiplicity_approval_status` approved
     (§7.2/§10.3); **P1/adaptive and PENDING/PROTOCOL_NOT_APPROVED fail-closed even if old
     gate_passed=True**;
   - `curve_semantics`: для B2/M2–M5 и `PAPER_RESEARCH_SIMULATION` допускается только явно
     классифицированный `NORMALIZED_WALK_FORWARD_RETURN_INDEX` (read-only research semantics);
     для launch-PAPER требуется `EXECUTABLE_CONTINUOUS_ACCOUNT` (§4.2.1);
   - version current status PASSED/ACTIVE; evidence/current settings/freshness pass §7.2;
   - future data checks: `end_ts <= closed_candle_cutoff(now_utc)`, all observation timestamps <=
     cutoff, `0 <= now_utc - data_end <= research_max_age_days`, no future `data_end`/`sealed_at`/
     `evaluated_at`; иначе `FUTURE_DATA`/`FUTURE_OBSERVATION` → fail-closed/downgrade;
   - любые legacy/quarantine/research rows, смесь `backtest_result_id`/tier/hash →
     `MixedSourceError` / `ProvenanceError`.
4. **Calendar window 720h:**
   - `end_ts` UTC hour-aligned; `end_ts <= closed_candle_cutoff(now_utc)`; future `end_ts` →
     `END_TS_IN_FUTURE` fail-closed; expected grid `G = {end_ts - i·1h | i=0..L-1}`, default `L=720`;
   - выбираются **календарные часы**, а не последние `L` строк;
   - для каждого `(version,pair)` каждый timestamp из `G` присутствует ровно один раз;
   - leading/trailing/internal gaps/duplicates → fail-closed (`IncompleteWindowError`,
     `ContinuityError`), **никаких zero-fill/truncation/row-count**;
   - M3–M5: common timestamps = пересечение = полная `G`, один `end_ts` у всех участников;
   - M2: каждая series contiguous на своей `G`; cross alignment не требуется, но окно и source
     проверяются; mixed `end_ts` запрещён, если не задан общий `end_ts`.
5. **Minimum 30 common observations:** `MIN_COMMON_OBSERVATIONS=30` сохраняется как математический
   low bound для явного research-окна (`window_hours in [30,720]`, только отдельный
   `allow_research_window=True`, не Portfolio/PAPER). Для B2 allocation/PAPER рекомендуется
   **ровно 720h** и ≥30 common (при 720h = 720); окончательное решение — operator math decision.
6. **Fail-closed:** mixed pair/timeframe/period/source/tier, any missing hour, duplicate, NaN/Inf,
   zero variance, insufficient overlap → typed error; no implicit fallback to row count/pair=None.
7. **Return `B2Window`:** `values`, `timestamps`, `end_ts`, `window_hours`, `pair_id`, `period`,
   `source_result_id`, `canonical_oos_hash`, `tier`, `coverage` — все M2–M5 получают только это.
8. **Math unchanged:** формулы M2–M5, `LOOKBACK_BARS=720`, `CONST_WEIGHT_MIN`, `const_weight_max`,
   `MIN_COMMON_OBSERVATIONS`, веса и пороги не меняются; меняется только входной контракт/валидация.
9. **Deprecated API:** `aligned_return_series(version_id, pair_id=None)`, `observation_windows`
   без pair/period/continuity, `m5 pair_id=None` не используются; обёртки fail-closed.

### 8.2. PAPER readiness contract (R-03)

PAPER не запускается диагностикой; read-only readiness различает два режима:

1. **`PAPER_RESEARCH_SIMULATION`** (`paper_mode='RESEARCH_ONLY'`):
   - `B2_ELIGIBLE` + contiguous 720h validated window + ≥30 common observations;
   - `curve_semantics` может быть `NORMALIZED_WALK_FORWARD_RETURN_INDEX`;
   - snapshot/output обязан содержать `executable=false`, `launch_evidence=false`,
     `curve_semantics=...`; является только исследовательской симуляцией и **не** launch evidence;
   - Portfolio не создаётся read-only диагностикой; PAPER не запускается.
2. **`PAPER_LAUNCH_ELIGIBLE`** (launch-oriented PAPER — только после отдельного operator approval):
   - `B2_ELIGIBLE` + ровно contiguous 720h validated window + ≥30 common observations (720);
   - **`curve_semantics == EXECUTABLE_CONTINUOUS_ACCOUNT`** (variant A), не normalized index;
   - ≥3 PASSED/ACTIVE версий для feasibility `N×const_weight_max ≥ 1` (const_weight_max=0.40);
   - actual deposit/capital/min-notional/order feasibility + PAPER environment gate; PortfolioService
     allocation проходит штатно; snapshot read-only; реальные ордера/LIVE/execution не вызываются.
3. Normalized-index snapshot **никогда** не получает `PAPER_LAUNCH_ELIGIBLE`/`PAPER_ELIGIBLE`; для
   его использования в launch-PAPER потребуется отдельное math/execution approval с проверкой
   min-notional/capital scaling/slippage/fees; до этого — fail-closed.

---

## 9. DB-level append-only и migration contract (результат 7, DR-06)

### 9.1. Защита строк observations (SQLite и PostgreSQL)

Дополнительно к ORM-guards:

**SQLite (BEFORE triggers, backend-specific migration):**

- `BEFORE UPDATE ON strategies_strategyreturnobservation` → `RAISE(ABORT, 'append-only')`;
- `BEFORE DELETE ...` → `RAISE(ABORT)`;
- `BEFORE INSERT` duplicate/PK guard:
  `SELECT RAISE(ABORT, 'append-only duplicate/replace') WHERE EXISTS (SELECT 1 FROM ... WHERE
  strategy_version_id=NEW... AND pair_id=NEW... AND timestamp=NEW... AND period=NEW...)
  OR EXISTS (SELECT 1 FROM ... WHERE id=NEW.id);`
  — блокирует `INSERT OR REPLACE`, `ON CONFLICT DO UPDATE`, replacement по PK;
- **не полагаться только на `PRAGMA recursive_triggers`**: `configure_sqlite` (`apps/core/apps.py`)
  устанавливает `PRAGMA recursive_triggers=ON` на каждом новом connection (connection_created signal),
  но BEFORE INSERT guard + тесты обязательны на каждом connection; SQLite REPLACE delete-trigger
  тестируется отдельно с ON и без ON; guard должен блокировать независимо от pragma;
- INSERT consistency/provenance validation trigger:
  - `backtest_result_id` exists; `result.version_id == NEW.strategy_version_id`;
    `result.pair_id == NEW.pair_id`; result timeframe/period=1h;
  - canonical provenance columns: либо все NULL (legacy/quarantine), либо все заполнены и
    согласованы (obs-v2), source_hash/provenance hash проверяются сервисом+триггером;
  - finite/range checks (см. 9.2);
- all triggers recreated after table rebuild; migration reverse drops triggers only.

**PostgreSQL:**

- PL/pgSQL function `strategy_return_observation_append_only()`:
  `BEFORE UPDATE OR DELETE FOR EACH ROW` → `RAISE EXCEPTION`;
- `BEFORE TRUNCATE FOR EACH STATEMENT` → `RAISE EXCEPTION`;
- `BEFORE INSERT` guard function: `IF EXISTS (same unique key/PK) THEN RAISE EXCEPTION` (blocks
  `ON CONFLICT DO UPDATE` and replacement); INSERT provenance/consistency validation;
- `ENABLE ALWAYS` triggers; migration owner separate from app role; app role не имеет
  UPDATE/DELETE/TRUNCATE/ALTER/DROP прав (defense-in-depth: revoke + triggers); migration role
  privileged; residual privileged `DROP/ALTER` cannot be prevented by triggers — threat model
  documented; tests run with app role and assert permission/trigger failure.

**ORM:**
- сохранить `ImmutableStrategyReturnObservationQuerySet` (`update/delete/bulk_update`);
- `bulk_create` override → `ImmutableVersionError` (public path); internal writer uses
  `objects.create()` per row (save computes canonical hash); no raw SQL;
- `save()` existing/delete guards remain.

### 9.2. CHECK constraints — portable finite/NULL/invariant guards

Не полагаться только на `>/-<` из-за SQL three-valued logic / PG NaN/Infinity semantics:

- columns `NOT NULL` explicit: `period`, `net_return`, `equity_before`, `equity_after`, `source_hash`;
- backend-specific constraints/triggers:
  - SQLite: `typeof(net_return) IN ('integer','real')` + `net_return IS NOT NULL` +
    `net_return > -1 AND net_return < 10`; `typeof(equity_before) IN ('integer','real')` etc;
    SQLite не хранит NaN как numeric (преобразует в NULL) — дополнительный trigger/ORM отклоняет;
  - PostgreSQL: `net_return IS NOT NULL AND net_return::text NOT IN ('NaN','Infinity','-Infinity')`
    + range; `pg_column_size`/numeric finite; test via raw SQL insertion of `'NaN'::numeric`,
    `'Infinity'::numeric`;
  - cross-field consistency `abs(equity_after - equity_before*(1+net_return)) <= tolerance`
    (backend-specific numeric; exact tolerance §11), plus trigger validation in both;
  - `period='1h'`; source_hash exact 64 lowercase hex (`GLOB` SQLite / regex `~` PG);
  - `equity_before >0 AND equity_after >0`; max digits.
- SQLite migration table rebuild requirements:
  - перед rebuild снять/проверить `sqlite_master` (table/index/trigger), `sqlite_sequence`,
    rowid/id counts, checksum rows;
  - rebuild через `CREATE TABLE new` → `INSERT INTO new (columns incl id) SELECT ...` → verify
    row count/hash/rowid mapping → drop old → rename → recreate indexes/checks/triggers;
  - явный тест сохранения: rowid/id values, all indexes (names/unique), FK references (incoming/
    outgoing; PRAGMA foreign_key_check), `sqlite_sequence` autoincrement next value, trigger list,
    `PRAGMA integrity_check`, count/sha256 of row data before/after; на disposable DB до production;
  - порядок миграций: add columns → rebuild/check constraints → recreate triggers;
- PG: `AddConstraint`/raw SQL `NOT VALID` + `VALIDATE` для existing rows; existing legacy rows
  must satisfy row-local checks (equity/return/period/source_hash) — проверить на disposable до
  production; canonical provenance fields nullable для legacy.

### 9.3. Защита BacktestResult/evidence от mutation (DR-04/DR-06)

- `BacktestEvidence` append-only (UPDATE/DELETE triggers SQLite/PG; `TRUNCATE` PG guard);
- BacktestResult sealed поля не могут изменяться после `sealed_at`/`evidence_id`:
  ORM save guard + DB trigger; разрешённые post-seal изменения — только отдельные workflow metadata
  вне hashed payload; lifecycle transitions — в append-only events;
- tests: после создания observations попытка напрямую изменить `params`, `fold_results`,
  `validation_evidence`, `version_id`, `canonical_oos_hash`, `data_fingerprint` в BacktestResult/
  evidence → ORM/DB reject; B2 при подмене файла/строки (в тестовой копии) detect hash mismatch.

### 9.4. Bypass-тесты и ограничения

- Обязательны на **SQLite и PostgreSQL** (CI job; текущий PG-only skip не маскирует):
  ORM save/delete/update/delete/bulk_update, `bulk_create`, raw SQL UPDATE/DELETE,
  SQLite `INSERT OR REPLACE`, PG/SQLite `ON CONFLICT DO UPDATE`, PG `TRUNCATE`, wrong
  source_hash/NaN/Infinity/NULL/отрицательный equity, cross-table provenance mismatch.
- residual privileged DROP/ALTER triggers: cannot prevent owner; document privilege model and
  require production app role non-owner; SQLite file-owner threat documented.
- 40 718 legacy rows: migration не делает UPDATE/DELETE; nullable canonical columns default NULL;
  row-local checks должны проходить для существующих (verified read-only before migration);
  исключение из B2/PAPER через trust tier.

---

## 10. Cross-fold rolling protocol и статистика (результат 8, DR-02/DR-05)

### 10.1. Два разных понятия (фиксируется явно)

1. **`optimization_purge`** — training/optimization data fold `k` не должно содержать timestamps
   test-окон других folds; embargo `E` (≥ max_hold_bars/утверждённый) до test_start; параметры
   fold выбираются только из purged train.
2. **`causal_indicator_warmup`** — indicators/signals для OOS бара `t` могут использовать только
   strictly прошлые бары (`timestamp < t`), включая прошлые train/OOS бары, если они причинно
   доступны; это не оптимизация и не leakage, но должно быть явно описано и записано
   (`warmup_policy`, `warmup_start`, `warmup_bar_count`). Запрещены full-sample нормализация,
   центрирование, использующее будущее, подгонка индикаторов на test/future.
   Для первого OOS-бара сигнал `i-1` (последний закрытый pre-test бар) разрешён как causal
   boundary signal; это фиксируется в protocol evidence.

### 10.2. Протоколы

| Protocol | Optimization data | Causal warmup | OOS timeline | Stats impact / B2-PAPER eligibility |
|---|---|---|---|---|
| P1 rolling adaptive (current) | rolling window перекрывает прошлые test → reuse | causal history | test-окна встык | нельзя называть pristine OOS; adaptive reuse; **default fail-closed для B2/PAPER** (`PROTOCOL_NOT_B2_ELIGIBLE`); только отдельный explicit P1 protocol+multiplicity approval может разрешить (см. 10.3) |
| P2 frozen-train contiguous OOS (recommended для clean contiguous) | один initial train до первого OOS (purged; embargo); **параметры фиксированы на весь OOS, без retrain** | causal history (прошлые OOS допустимы как features, не как optimization labels); либо warmup только initial train — фиксируется | test-окна встык, continuous 720h | нет optimization reuse; меньше независимых trials/адаптивности; serial dependence/regime risk; требует approved multiplicity memo → potential B2/PAPER eligible |
| P3 sequential disjoint blocks | fresh train после предыдущего test, purge/embargo; adaptation allowed | causal history (флаг) или train-only warmup | test-блоки разделены train/embargo → segmented/gap | OOS fewer blocks/days; gap aggregation required; B2 full720 только если test_days≥30d (1h) внутри одного блока; требуется утверждённая segmented policy + multiplicity memo; default не B2/PAPER |
| P4 CPCV/purged K-fold | train исключает test block + embargo | causal history; per-path | overlapping OOS paths, не единая timeline | сложная зависимость; DSR multiplicity/aggregation требует отдельного мат. описания; B2/PAPER отложить до отдельного approval |

**Protocol eligibility matrix (R-01):**

| Protocol | `VALIDATED_RESEARCH` | B2_ELIGIBLE | PAPER_RESEARCH_SIMULATION | PAPER_LAUNCH_ELIGIBLE |
|---|---|---|---|---|
| P1 rolling adaptive | да (research only) | **нет по умолчанию**; только `PROTOCOL_APPROVAL(P1)` + multiplicity approval + sealed evidence | нет по умолчанию | нет; требует executable semantics + P1 approval |
| P2 frozen-train contiguous | да | только `APPROVED_WITH_776`/`APPROVED_NEW_CONTRACT` + `APPROVED_FOR_B2` | да (normalized index, read-only) | только если `curve_semantics=EXECUTABLE_CONTINUOUS_ACCOUNT` (обычно variant A) |
| P3 disjoint segmented | да | нет по умолчанию; только отдельная segmented policy + multiplicity approval + contiguous 720h window; иначе fail-closed | только explicit research; не PAPER launch | нет до отдельного approval |
| P4 CPCV | да | нет до отдельного math approval | нет | нет |

### 10.3. DSR multiplicity и statistical memo

- **`TRIALS_MULTIPLICITY=776` и `min_deflated_sharpe=0.9500` не менять кодом в этой задаче.**
- **P1 не получает автоматического исключения из multiplicity/eligibility правила:** P1 является
  adaptive/not-pristine OOS и **по умолчанию запрещён для B2_ELIGIBLE/PAPER**; даже если P1
  result имеет sealed `gate_passed=True`, `validate_current_eligibility` возвращает
  `PROTOCOL_NOT_B2_ELIGIBLE` и классифицирует как `VALIDATED_RESEARCH`/quarantine. Допуск P1
  возможен только через отдельное явное `PROTOCOL_APPROVAL(P1)` + multiplicity memo/approval,
  записанное в sealed evidence/registry; без него — fail-closed.
- Фиксированное N=776 **нельзя считать автоматически валидным** для P2/P3/P4 (и P1 при
  отдельном рассмотрении) после изменения protocol/folds/trials. В evidence вводится
  `multiplicity_contract`:
  - `campaign_family_definition_hash`, `protocol_version`, `folds_count`, per-fold
    `grid_size`/`optimization_trials`, `campaign_trials_basis`;
  - `dsr_contract_version`/`dsr_impl_hash`, `multiplicity_approval_status`
    (`PENDING_MATH_APPROVAL` / `APPROVED_WITH_776` / `APPROVED_NEW_CONTRACT`), `approval_ref`.
- До получения утверждённого statistical memo (независимый расчёт DSR/семейства гипотез для
  выбранного protocol) новые P2/P3/P4 результаты имеют `gate_eligibility=PENDING_MATH_APPROVAL`
  / `protocol_eligibility_status='PENDING_MATH_APPROVAL'`, не попадают в B2/PAPER и не получают
  `gate_passed=True`; для P1 — default `PROTOCOL_NOT_B2_ELIGIBLE` даже с multiplicity. При этом
  DSR formula/threshold не меняются. Если memo покажет, что 776 не валидно, необходимо отдельное
  изменение protected DSR/P13 contract (только по прямому решению оператора); в рамках remediation
  не подменять N.
- Различать per-fold optimization `trials=max(1,len(grid))` в `_metrics.deflated_sharpe` и
  campaign `deflated_sharpe_multiplicity` с `TRIALS_MULTIPLICITY=776`; evidence хранит оба и
  `effective_dsr` требует trials=776 (B1 fail-closed сохраняется).

**Требует math approval:** P2/P3/P4, embargo length, DSR multiplicity memo, gap/segmentation
aggregation, causal warmup policy.

---

## 11. Decimal contract — implementable версия (DR-07)

### 11.1. Явный выбор numeric engine contract

Текущий `BacktestEngine.simulate` — **float64**; нельзя декларировать «никакой float-арифметики в
canonical returns/equity», не меняя движок. Поэтому предлагаются два варианта, один из них должен
быть утверждён оператором:

- **Вариант D1 (рекомендуемый pragmatic):** simulation остаётся float64 (сохраняем производительность
  и существующую математику стратегий), но **canonical boundary** полностью Decimal:
  - из float выводится строка через `Decimal(repr(value))` (короткое round-trip представление;
    для `-0.0` → `0`), с проверкой `math.isfinite` до конвертации;
  - canonical equity/return — Decimal 8dp half-even, хранятся только decimal strings;
  - canonical returns/equity/observation invariants считаются из canonical Decimal, не из float;
  - в evidence фиксируется `numeric_contract="float_sim+canonical_decimal_boundary_v2"` и
    `float_engine_version`; допускается, что underlying simulation имеет float rounding,
    но любые расхождения выявляются boundary validation;
  - M2–M5 по-прежнему float64 внутри формул (без изменения математики), вход — canonical Decimal.
- **Вариант D2:** полностью Decimal/фиксированная арифметика в simulate (`cash`, price, notional,
  indicators, fees, funding, PnL). Это отдельная крупная переработка с риском производительности
  и численного изменения стратегий; требует parity-тестов и отдельного approval. **Не входит**
  в минимальный remediation без решения оператора.

### 11.2. Canonical quantization и обработка ошибок

- Контекст `Decimal`: явная точность (например, `localcontext(prec=50)`), traps контролируются;
  перед любой операцией проверять `is_finite()`.
- `MAX_EQUITY = 10^(18-8) - 10^-8`, `MAX_RETURN_FIELD = 10^(14-8)-10^-8`.
- `_to_decimal`: только `int/float/Decimal`; bool/str/None отвергаются; float `nan/inf` отвергаются;
  Decimal `sNaN/qNaN/Infinity` отвергаются; `-0` нормализуется.
- `quantize_decimal(value, digits=8)`:
  - **до** `quantize` проверить magnitude: `value.adjusted()`/`abs(value)` в допустимых пределах,
    чтобы huge finite Decimal (`Decimal('1e1000000')`, `Decimal('9'*100)`) не вызвал
    `InvalidOperation`/`Overflow`; при превышении → structured error `DECIMAL_OUT_OF_RANGE`;
  - обернуть `quantize` в try/except `(InvalidOperation, Overflow, ValueError)` → structured
    `DECIMAL_INVALID_OR_QUANTIZE_ERROR`, никогда unhandled exception;
  - округление `ROUND_HALF_EVEN`;
  - нормализация нуля: `Decimal('0.00000000')`.
- Range check: raw finite value проверяется строго `-1 < r < 10`; затем canonical quantize; если
  rounded value hits boundary (`<= -1` или `>= 10`) → `RETURN_OUT_OF_RANGE`; equity `<=0` или
  > `MAX_EQUITY` → `NON_POSITIVE_EQUITY`/`EQUITY_OUT_OF_RANGE`.
- Canonical identity (R-05 — scale-independent правило):
  - `equity_before_q`, `equity_after_q` — 8dp canonical Decimal;
  - `net_return_q := quantize_decimal(equity_after_q / equity_before_q - 1)` — **единственный
    authoritative return**, производный от canonical equity;
  - **default:** если источник предоставляет explicit return `r_src`, после canonical quantize
    8dp требуется **точное равенство** `r_src_q == net_return_q`; никакой фиксированный
    return-tolerance `1e-8` по умолчанию не допускается (он зависит от equity scale);
  - если оператор утвердит tolerance для независимо посчитанного `r_src`, проверка делается в
    equity-пространстве по scale-aware формуле:
    `implied_after = quantize(equity_before_q * (1 + r_src_q))`;
    `TOL_EQ = 1 quantum_eq + |equity_before_q| * 5e-9` (quantum_eq=1e-8; первая часть — округление
    equity, вторая — максимум 0.5 quantum возврата, умноженный на equity); допустимо
    `|implied_after - equity_after_q| <= TOL_EQ`; формула и округление `TOL_EQ` фиксируются в
    numeric memo и тестах; без утверждённого memo действует точное равенство;
  - пер-bar/последний бар используют ту же формулу (без special-case);
  - для canonical curve (наш pipeline) explicit return не нужен: `net_return_q` — производная от
    canonical equity; invariant проверяется тождественно.
- `source_hash obs-v2` использует canonical strings (включая `net_return_q`, period, pair, schema,
  canonical_oos_hash/fold hash), не legacy scale-sensitive `str()`; schema version входит в hash.
- Tests: huge finite `Decimal`, `Decimal('9'*100)`, `sNaN`, `qNaN`, `Infinity`, `-0`, tiny values,
  exact half-even ties, boundary -1/10 before/after rounding, tolerance `TOL_EQ` на equity scales
  `{1e0, 1e3, 1e6, 1e9}` (доказать, что возврат не использует fixed return-tolerance),
  cross-DB SQLite/PostgreSQL roundtrip/hash stability, structured errors (no uncaught exceptions).
- **Numeric acceptance proof (R-05):** D1 не считается принятым до parity/tolerance proof:
  1) зафиксировать float simulation result для репрезентативных стратегий/пар/timeframe;
  2) доказать, что канонизация `Decimal(repr(float))` + 8dp half-even даёт bounded error ≤0.5
     quantum на каждом equity point и не создаёт trade-set/return расхождений beyond documented
     tolerance;
  3) проверить независимые explicit returns только через exact equality или утверждённую
     scale-aware `TOL_EQ`;
  4) прогнать тесты на scales 1e0…1e9 и разных equity paths, включая near-boundary returns;
  5) до утверждения `numeric_contract_approval_status=PENDING_MATH_APPROVAL` → результаты D1
     остаются research-only (не B2_ELIGIBLE/PAPER_LAUNCH_ELIGIBLE); D2 Decimal engine требует
     отдельного parity/performance-проекта.

**Требует math approval:** D1 vs D2, допустимый float simulation contract/tolerance, numeric
acceptance proof, canonical scale/hash schema.

---

## 12. Findings OOS-01…OOS-09: remediation matrix (с учётом DR)

### OOS-01 — CRITICAL: combined OOS curve ≠ per-fold observations

- **Первопричина:** `combined_curve` scaling by `curve[0][1]` теряет первый return fold и первого fold,
  `_curve_returns` ignores timestamps, trades не масштабируются; pipeline/metrics/DSR используют разные
  траектории.
- **Исправление:** §3–§4: единый `CanonicalOOSResult` (`wf-oos-v2`); gap-aware validation; single
  contiguous segment для gate/B2/PAPER; normalized return index (B) или непрерывная симуляция (A) —
  только после math approval; boundary liquidation; raw/scaled trade policy/hashes; observation
  equity — canonical; metrics/Sharpe/DD/DSR/pipeline/B2 — один источник; `_curve_returns` rejects gaps.
- **Файлы:** `backtest.py`, `oos_observations.py`, `models.py`, `lifecycle.py`, `gate.py`
  (protected approval), migrations manifest/evidence, tests.
- **Тесты:** 2-fold с ненулевым первым баром второго fold; `_curve_returns` gap raises; canonical
  hash recompute; metrics/DSR == recomputed; trade scaling/min-notional контрпример; tamper detection.
- **Риск регрессии:** высокий для gate metrics/DSR verdicts; wf-v1 quarantine.
- **Критерий приёмки:** независимый пересчёт из canonical curve воспроизводит все 4 потребителя;
  zero-return boundary bug и gap-return bug ловятся тестами; gate/B2/PAPER используют только
  contiguous validated canonical curve.

### OOS-02 — HIGH: неполное календарное покрытие folds

- **Первопричина:** folds допускаются по `min_test_bars=10`, curve может быть короче/с gap/leading/
  trailing; нет строгой сетки.
- **Исправление:** §5 calendar contract; exact expected grid; leading/trailing/internal/duplicate/
  out-of-window → fail-closed; no zero-fill; coverage manifest/hash; incomplete result не пишет
  observations; contiguous trusted requirement.
- **Файлы:** `backtest.py`, `oos_observations.py`, `models.py`, `lifecycle.py`/`gate.py`, tests.
- **Тесты:** missing first/middle/last; non-multiple window; overlap; IS point; incomplete fold →
  0 observations/no gate; complete 720h passes; coverage manifest tamper.
- **Риск регрессии:** средний/высокий — часть старых результатов INCOMPLETE; quarantine.
- **Критерий приёмки:** property test expected timestamps; incomplete/legacy не получают trusted
  observations/gate; no fabricated zero returns; B2 только exact contiguous grid.

### OOS-03 — HIGH: недостаточная привязка config, fingerprint, DSR evidence

- **Первопричина:** `params` последний fold, слабый fingerprint, evidence неполный, canonical JSON
  не определён, BacktestResult mutable.
- **Исправление:** §6: canonical_json_v2, разделение config/experiment/full_params hashes, полный
  data/trades/fold/curve manifest, полный gate settings snapshot + DSR fields, sealed append-only
  evidence, immutability guards, strict link/gate checks; legacy reject; no threshold changes.
- **Файлы:** `backtest.py`, `models.py`, `lifecycle.py`, `gate.py` (protected), `oos_observations.py`,
  migrations, tests.
- **Тесты:** tamper каждого поля/manifest/hash/settings/DSR/evidence_hash; legacy reject; canonical
  serialization conformance (NFC/order/Decimal/timestamp/UUID/null); sealed mutation reject; all-fold
  params/grid preserved.
- **Риск регрессии:** высокий для existing PASSED/ACTIVE/gate; protected approval; no automatic
  elevation.
- **Критерий приёмки:** ни один trusted result без полного sealed manifest; любой tamper/manifest
  mismatch → reject; evidence reproducible на SQLite/PostgreSQL/Python.

### OOS-04 — HIGH: research artifacts не изолированы от B2

- **Первопричина:** observations не имеют canonical provenance/tier; direct B2 functions читают
  любые rows; tests используют FAILED/DRAFT.
- **Исправление:** §7 deterministic tiers/precedence; current eligibility/freshness/settings
  revalidation; B2 loader only B2_ELIGIBLE; PAPER only PAPER_ELIGIBLE; 40 718 quarantine; no
  update/delete/rename; writer separation §7.4.
- **Файлы:** `models.py`, `oos_observations.py`, `b2_observations.py`, `observation_windows.py`,
  `portfolio_alloc.py`, `portfolio_m5.py`, `portfolio_paper.py`, `portfolio_service.py`, tests.
- **Тесты:** research artifact/gate failed/DRAFT/legacy reject in B2/PAPER; tier precedence no
  overlap; stale evidence/expired/settings mismatch downgrade on read; **future-dated data_end/
  timestamp/end_ts reject; now_utc=None reject**; **P1 sealed gate_passed=True classified
  VALIDATED_RESEARCH/PROTOCOL_NOT_B2_ELIGIBLE not B2**; **PAPER_RESEARCH_SIMULATION non-executable
  vs PAPER_LAUNCH_ELIGIBLE executable-only**; 40 718 quarantine read-only; no mutation.
- **Риск регрессии:** средний (existing tests need valid trusted data); strict API.
- **Критерий приёмки:** ни один research/legacy/gate-failed/P1/future-dated observation не может
  попасть в B2/PAPER; tiers deterministic; current freshness/settings/protocol проверяются при каждом
  eligibility; normalized index never launch evidence.

### OOS-05 — MEDIUM: cross-fold IS/OOS reuse

- **Первопричина:** rolling train fold k+1 включает test fold k; warmup/optimization не разделены;
  DSR inference игнорирует reuse.
- **Исправление:** §10: разделить optimization_purge и causal_indicator_warmup; выбрать P2/P3/P4;
  записывать protocol_version/warmup_policy/embargo; P1 tagged adaptive/not pristine; DSR
  multiplicity отдельный statistical memo/approval; gap/segmented aggregation policy.
- **Файлы:** `backtest.py`, `models.py`, `lifecycle.py`/evidence, pipeline, tests; optional
  `audit_math.py`.
- **Тесты:** property tests `train ∩ test = ∅` для optimization; embargo respected; warmup only
  causal timestamps < t; context_start не заходит в другой test; P1 tagged; P2 contiguous/P3
  segmented metadata; legacy reuse rejected for pristine/B2; **P1 sealed gate_passed=True всё равно
  B2/PAPER-ineligible**; P2 with PENDING/PROTOCOL_NOT_APPROVED rejected; explicit approval record
  allows only approved protocol; `now_utc` required.
- **Риск регрессии:** очень высокий — количество folds/OOS/метрик меняется; math approval обязателен.
- **Критерий приёмки:** независимый тест доказывает отсутствие optimization reuse test bars;
  causal warmup корректен; protocol/multiplicity approval записан; старые adaptive/P1 результаты не
  выдаются за pristine/B2/PAPER; no threshold changes.

### OOS-06 — HIGH: B2 row-count windows без непрерывности/pair/result scope

- **Первопричина:** `aligned_return_series` optional pair + `[:720]`; observation_windows row count;
  no period/source/tier/continuity.
- **Исправление:** §8 single `b2_observations.py` loader; mandatory pair_id/period/validated
  B2_ELIGIBLE source; calendar 720h expected grid; continuity; min30; anti-mixing; fail-closed;
  math formulas unchanged.
- **Файлы:** new `b2_observations.py`, `observation_windows.py`, `portfolio_alloc.py`,
  `portfolio_m5.py`, `portfolio_paper.py`, `portfolio_service.py`, tests.
- **Тесты:** row-count 720 с gap reject; leading/trailing/internal; pair_id=None reject; period≠1h;
  mixed result/tier/pair reject; duplicate; exact 720 contiguous pass; 30..720 research flag;
  M2–M5 deterministic on valid 720h; zero variance/NaN/insufficient overlap fail-closed;
  **future `data_end`/observation/end_ts reject; `now_utc=None` reject; age<0 reject; P1/invalid
  protocol reject; expired/stale downgrade; normalized-index PAPER_RESEARCH_SIMULATION vs
  PAPER_LAUNCH_ELIGIBLE split**.
- **Риск регрессии:** средний/высокий (API tightening, fixtures); math unchanged.
- **Критерий приёмки:** ни один B2 расчёт не читает observations вне loader; row-count/gap/mixed
  source attacks rejected; future/P1/stale rejected; M2–M5 deterministic; full720 eligibility enforced;
  normalized index never launch-eligible.

### OOS-07 — HIGH: append-only ORM обходится bulk upsert/raw SQL

- **Первопричина:** нет DB triggers/CHECK; bulk_create/raw SQL bypass; table rebuild/NaN/immutability
  не спроектированы.
- **Исправление:** §9: SQLite/PG UPDATE/DELETE/TRUNCATE triggers; BEFORE INSERT duplicate/PK guard
  для REPLACE/upsert; connection-independent recursive_triggers + guard; finite/NULL backend-specific
  CHECK; migration rebuild preserving rowid/FK/index/sequence/triggers; privilege model; sealed
  BacktestResult/evidence immutability; ORM bulk_create block.
- **Файлы:** migrations checks/triggers, `models.py`, `apps/core/apps.py` (optional pragma),
  tests `tests_observation_db_guards.py`.
- **Тесты:** ORM save/delete/update/bulk_update/bulk_create; raw SQL SQLite/PG UPDATE/DELETE/
  INSERT OR REPLACE/ON CONFLICT DO UPDATE/TRUNCATE; NaN/Inf/NULL/range/source_hash/provenance;
  rowid/FK/index/sequence/triggers/integrity before/after rebuild; sealed result mutation abort.
- **Риск регрессии:** высокий из-за SQLite rebuild/triggers; disposable proof + migration order;
  40 718 rows not updated/deleted.
- **Критерий приёмки:** на SQLite и PostgreSQL все bypass-операции блокируются DB; valid insert
  работает; integrity/FK/sequence/rows preserved; source result sealed mutation blocked; privilege
  limits documented/tested.

### OOS-08 — MEDIUM: Decimal edge handling

- **Первопричина:** float engine, scale-dependent str/hash, quantize/exception/boundary/tolerance
  не определены.
- **Исправление:** §11 explicit D1 float-engine+canonical Decimal boundary (recommended) or D2
  Decimal engine; structured InvalidOperation/Overflow handling before quantize; exact 8dp half-even,
  range pre/post, tolerance/ulp definition, -0 normalization, obs-v2 hash; legacy quarantined.
- **Файлы:** `backtest.py` serialization, `oos_observations.py`, `models.py`, tests; no DSR math change.
- **Тесты:** huge finite Decimal, sNaN/qNaN/Inf/-0, half-even ties, boundary -1/10, tolerance exact
  in equity space across scales 1e0…1e9, string/bool/None, cross-DB hash stability, no uncaught
  exceptions; D1 parity proof tests; numeric_contract_approval_status gate rejects unapproved D1
  from B2/PAPER.
- **Риск регрессии:** средний (hash/format new rows; legacy quarantine; M2–M5 float64 math unchanged).
- **Критерий приёмки:** edge matrix проходит; никакой unhandled InvalidOperation; hash deterministic
  across SQLite/PG/Python; D1 numeric/parity proof и tolerance formula утверждены; до approval
  D1 results `PENDING_MATH_APPROVAL` (research only).

### OOS-09 — MEDIUM: tests закрепляют ошибочное поведение

- **Первопричина:** fixtures с `equity_before=equity_after=100` и nonzero net_return; 10/40 row
  windows; B2 на FAILED/DRAFT; нет negative/DB bypass/canonical/coverage tests.
- **Исправление:** §13 test plan: valid equity paths; trusted 720h contiguous fixtures; отдельные
  research artifact negative tests; canonical/coverage/provenance/DB/PG/mutation tests; update all
  affected suites; не ослаблять существующие math assertions.
- **Файлы:** `tests_oos_observations.py`, `tests_b2_3/4/5/6.py`, `tests_b2_portfolio.py`,
  `tests_m5_2b.py`, `tests_paper_1.py`, `tests_b1_lifecycle.py`, `tests_dsr.py`,
  `tests_math_audit.py`, `tests_walkforward_report.py`, new DB guard tests.
- **Тесты:** fixture invariant checks; mutation tests; PG CI job; legacy quarantine tests;
  test suite must fail on each OOS-01…09 injected defect.
- **Риск регрессии:** средний (broad test update); math thresholds invariant.
- **Критерий приёмки:** no tests lock invalid equity/return, row-count windows, research-in-B2,
  legacy PASSED; all new negative/security tests pass; independent red-team verifies.

---

## 13. Test remediation plan (OOS-09, DR-09)

### 13.1. Test fixtures

- Заменить все фикстуры с несогласованными `equity_before/equity_after/net_return` на генератор
  consistent equity path (Decimal/8dp), например:
  `equity_after = quantize(equity_before*(1+r))`; хранить `net_return` производным;
- B2/PAPER positive fixtures:
  - canonical wf-oos-v2 result + sealed evidence + gate PASSED + version PASSED/ACTIVE;
  - 720 consecutive hourly timestamps (или явный `allow_research_window` для short-window тестов);
  - pair_id обязателен; один source result;
- Research artifact tests:
  - gate FAILED/DRAFT canonical complete → observations possible only как VALIDATED_RESEARCH, B2 reject;
  - legacy/incomplete/segmented → no new observations;
  - 40 718 quarantine fixture read-only classification;
- 10/40-bar tests либо переводятся в явный `research_window_hours` contract, либо расширяются до 720;
  `tests_b2_*` M2-M5 positive тесты — 720h валидные;
- negative tests: duplicate timestamps, gaps, pair/timeframe/period/source/tier mixing, stale
  evidence, settings mismatch, future-dated data/observations/end_ts, `now_utc=None`, P1 sealed
  gate_passed=True rejected for B2/PAPER, PENDING/PROTOCOL_NOT_APPROVED rejected, huge Decimal,
  NaN/Inf, raw SQL attacks, normalized-index PAPER launch rejection.

### 13.2. Новые test suites

1. `tests_canonical_oos.py`: boundary returns, gap rejection `_curve_returns`, segments,
   hash determinism/canonical JSON conformance, trade scaling/min-notional counterexample.
2. `tests_coverage.py`: leading/trailing/internal/duplicate/overlap, coverage manifest tamper.
3. `tests_provenance.py`: config/experiment/full_params/data/fold/curve/trades/evidence hash tamper,
   sealed result mutation, full gate settings snapshot.
4. `tests_trust_tiers.py`: deterministic precedence, current freshness/settings/version downgrade,
   quarantine 40 718 classification (read-only fixture).
5. `tests_b2_contract.py`: mandatory pair/period/source, 720 contiguous, gaps/mix/duplicates,
   fail-closed, M2–M5 determinism on valid fixtures.
6. `tests_observation_db_guards.py`: SQLite + PG raw SQL/ORM/upsert/replace/truncate/NaN/NULL,
   migration rebuild preservation (rowid/FK/index/sequence/triggers).
7. `tests_protocol_purge.py`: train/test disjoint, embargo, causal warmup, P1 tagging + explicit
   B2/PAPER-ineligibility even with sealed gate_passed=True, P2/P3/P4 approval matrix, protocol
   eligibility registry/tamper.
8. `tests_decimal_contract.py`: huge finite/NaN/Inf/-0/ulp/equity-space tolerance across scales,
   D1 parity proof, numeric_contract_approval gate, cross-DB hash.
8a. `tests_freshness_future.py`: `now_utc=None`, future `data_end`, future observation timestamp,
   future `end_ts`, future `sealed_at`/`evaluated_at`, `age<0`, closed-candle cutoff, boundary
   equality; downgrade/fail-closed.
8b. `tests_paper_semantics.py`: `PAPER_RESEARCH_SIMULATION` executable=false/launch_evidence=false;
   normalized index rejected from `PAPER_LAUNCH_ELIGIBLE`; executable account + actual deposit/
   capital/min-notional gate required for launch tier.
8c. `tests_segmented_metrics.py`: `oos-segments-v2` schema, no cross-gap net/DD, per-segment
   metrics, aggregate policy hash, gate_eligible=false default.
8d. `tests_sealed_fields.py`: all `SEALED_FIELDS` equality against model/evidence; mutate each sealed
   field post-seal → ORM/DB abort or read-time hash mismatch reject.
9. Existing suites update: `tests_b1_lifecycle`, `tests_dsr`, `tests_math_audit`, `tests_b2_3/4/5/6`,
   `tests_b2_portfolio`, `tests_m5_2b`, `tests_paper_1`, `tests_walkforward_report.py`.
10. PG matrix: существующий PostgreSQL-only тест не скипать в CI, запускать оба backend.

**Test commands (plan, not executed):** `python manage.py test <updated lists>` + PostgreSQL job;
`manage.py check`; `makemigrations --check --dry-run`; migration tests on disposable SQLite/PG
copy with `PRAGMA integrity_check`, `foreign_key_check`; no production DB.

---

## 14. Таблица изменений и обратной совместимости

| Файл/область | Изменение | Тесты | Миграция (design) | Backward compatibility |
|---|---|---|---|---|
| `apps/strategies/backtest.py` | `CanonicalOOSResult` builder, gap-aware validation, explicit boundary/liquidation, full fold params/grid, manifest/hashes, D1 serialization, protocol hooks | new canonical/coverage/protocol/numeric tests; update walkforward | нет | legacy `wf-v1` читается; новые `wf-oos-v2`; старые untrusted |
| `apps/strategies/oos_observations.py` | CanonicalTrustedWriter only; no writes for incomplete/legacy; strict provenance/tier/Decimal; idempotency; no row-count | rewrite/extend tests | none directly | legacy 40 718 quarantine; old lenient behavior removed |
| `apps/strategies/b2_observations.py` (new) | Single loader mandatory pair/period/source/window/continuity/min30/anti-mixing/current eligibility | new B2 contract tests | нет | all B2 callers migrated; old APIs fail-closed |
| `apps/strategies/observation_windows.py` | Use loader; mandatory pair/period; calendar continuity; keep `_fetch_observations` list fix | observation tests | нет | short research window only explicit flag |
| `apps/strategies/portfolio_alloc.py` | M2–M4 use loader; pair_id mandatory; formulas untouched | tests_b2_3/4/5 updated | нет | API tightened; math unchanged |
| `apps/strategies/portfolio_m5.py` | Use loader; pair_id required; no ambiguous heuristic; formulas untouched | tests_m5_2b, tests_b2_6 | нет | API tightened; math unchanged |
| `apps/strategies/portfolio_paper.py` | Separate `PAPER_RESEARCH_SIMULATION` (`executable=false`, `launch_evidence=false`) vs `PAPER_LAUNCH_ELIGIBLE` (requires `EXECUTABLE_CONTINUOUS_ACCOUNT`); no writes/execution | tests_paper_1, tests_paper_semantics | нет | normalized-index PAPER never launch evidence; PAPER blocked without trusted data |
| `apps/strategies/portfolio_service.py` | Verify observation tier/provenance; keep PASSED/ACTIVE/evidence; math unchanged | tests_b2_6/portfolio | нет | legacy fixtures invalid → updated |
| `apps/strategies/models.py` | BacktestResult manifest/evidence fields; observation obs-v2 provenance/constraints; bulk_create guard; immutable sealed evidence | model/db tests | migrations 0030–0033 | nullable legacy fields; no existing row update/delete |
| `apps/strategies/lifecycle.py` | Verify/recompute sealed manifest/hashes before evidence; full gate snapshot; transitions unchanged | b1 lifecycle/provenance tamper | depends 0030/31 | legacy evidence fail-closed for trusted |
| `apps/strategies/gate.py` | Evidence/manifest/settings/freshness/future-data/protocol/numeric-contract verification; thresholds/formulas unchanged; **protected approval** | gate/trust/freshness/protocol/numeric tests | нет | legacy wf-v1/P1/PENDING no longer trusted for B2/PAPER; no threshold change |
| `apps/strategies/dsr.py` | **None** | dsr/math audit | нет | unchanged |
| `apps/core/apps.py` | optional SQLite connection PRAGMA (recursive_triggers) + test hook | db connection tests | нет | validate no other regression |
| `apps/strategies/migrations/0030_oos_backtest_manifest.py` | Backtest manifest/hash/sealed fields | migration tests | new (not created) | legacy null/default; no rewrite |
| `.../0031_observation_obs_v2_provenance.py` | observation canonical provenance columns/nullable legacy | migration tests | new | 40 718 rows remain unchanged, classified quarantine |
| `.../0032_observation_checks_constraints.py` | Backend-specific CHECK constraints/finite/NULL; SQLite rebuild preserving rowid/FK/index/sequence | DB constraint/rebuild tests | new | existing rows must pass row-local checks (read-only verify first) |
| `.../0033_observation_db_append_only.py` | SQLite/PG triggers UPDATE/DELETE/TRUNCATE/duplicate-replace/upsert + validation; triggers after rebuild | raw SQL/ORM/PG tests | new | existing rows unaffected; rollback drops triggers |
| Tests: `tests_oos_observations.py`, `tests_b2_*`, `tests_paper_1.py`, `tests_m5_2b.py`, `tests_b2_portfolio.py`, `tests_b1_lifecycle.py`, `tests_dsr.py`, `tests_math_audit.py`, `tests_walkforward_report.py` | Update invalid fixtures, split trust tiers/720h, add negative/mutation tests | full suites + PG | нет | math assertions preserved; no legacy PASSED locking |
| New tests: canonical/coverage/provenance/trust/B2/db_guards/protocol/decimal | As §13.2 | full | нет | — |

**Migration/rollout constraints:**
- Production migrations не применять без отдельного operator approval; только disposable SQLite/PG
  proof (integrity/FK/sequence/rowid/trigger checks + full suite) до approval.
- Existing observations 40 718 не UPDATE/DELETE/rename; additive nullable columns; B2 ignores via tier.
- All legacy BacktestResult (IDs 1…1848, включая 1840/1841–1847/1848) без sealed wf-oos-v2 evidence
  остаются читаемыми, но untrusted; точный список legacy определяется полем/evidence отсутствием,
  а не диапазоном ID.
- Existing `StrategyVersion` statuses не переписываются; PAPER eligibility fail-closed пересчитывается.

---

## 15. Решения, требующие математического подтверждения оператора

| № | Решение | Рекомендация к рассмотрению | Что нужно до approval | Блокирует |
|---|---|---|---|---|
| 1 | Capital model A/B | B только после proof/ограничения semantics как normalized return index; A если нужен executable carried account | boundary liquidation, min-notional scale analysis, raw/normalized trade hashes, observation equity basis | OOS-01/03 |
| 2 | Curve semantics & PAPER | `NORMALIZED_WALK_FORWARD_RETURN_INDEX` только research/evidence (`PAPER_RESEARCH_SIMULATION`, executable=false, launch_evidence=false); `PAPER_LAUNCH_ELIGIBLE` требует `EXECUTABLE_CONTINUOUS_ACCOUNT`; normalized index никогда не launch evidence | согласие с разделением; отдельное math/execution approval для any normalized launch use | OOS-01/R-03 |
| 3 | Cross-fold protocol & P1 | P2 frozen-train contiguous для clean contiguous B2/PAPER после multiplicity memo; P3 только segmented research; P4 отложить; **P1 default fail-closed для B2/PAPER даже с gate_passed=True**; P1 только через explicit `PROTOCOL_APPROVAL(P1)` + multiplicity approval; P1 не называть pristine | purge vs causal warmup spec, folds/trials/statistical impact memo, approval registry | OOS-05/R-01 |
| 4 | DSR multiplicity | Не менять 776/threshold кодом; новые protocol results (включая P1 при отдельном рассмотрении) `PENDING_MATH_APPROVAL`/`PROTOCOL_NOT_B2_ELIGIBLE` до statistical memo; 776 можно утвердить только с обоснованием | statistical memo/DSR recomputation; при необходимости отдельное protected contract amendment | OOS-05/R-01 |
| 5 | Gap policy / segments | Trusted B2/PAPER: один contiguous complete segment; segmented research: `oos-segments-v2` per-segment metrics/оператор-approved aggregation; no zero-fill; no cross-gap net/DD | calendar/gap/aggregation spec, segments schema/hash tests, max DD/Sharpe/DSR semantics across segments | OOS-01/02/05/R-04 |
| 6 | B2 window & freshness | Exactly contiguous 720h for allocation/PAPER; 30..720 только explicit research window; MIN30 сохранён; **`now_utc` обязателен, future data/end_ts/observations fail-closed, `0<=age<=max_age`** | calendar/freshness/future tests, common end_ts, closed_candle_cutoff, gap policy | OOS-06/R-02 |
| 7 | Trust/gate | Strict tiers precedence + current freshness/settings/protocol/evidence-hash revalidation; gate evidence strengthening/engine bump требует отдельного protected approval; thresholds неизменны; full sealed field set/read-time recomputation | tier matrix, full settings snapshot/tamper tests, sealed fields tests, ResearchGate approval | OOS-03/04/06/R-01/02/04 |
| 8 | Numeric contract | D1 float engine + canonical Decimal boundary (рекомендуется) с exact equality default и scale-aware equity tolerance только после proof; D2 Decimal engine — отдельный проект; **D1 numeric_contract PENDING до parity/tolerance proof** | quantize/InvalidOperation spec, equity-space TOL_EQ proof across scales 1e0…1e9, parity/performance impact, cross-DB hash tests | OOS-08/R-05 |
| 9 | DB/migration | Production migrations не одобрять сейчас; disposable SQLite+PostgreSQL proof обязательна; privilege model/owner separation | REPLACE/upsert/NaN/Inf/rebuild rowid/FK/index/sequence/trigger/source-mutation tests | OOS-07 |
| 10 | Legacy quarantine | Подтвердить, что 40 718 rows остаются навсегда RESEARCH_ARTIFACT_ONLY без delete/rename; read-only diagnostic/UI status | quarantine report + compatibility matrix | OOS-04/09 |

---

## 16. Порядок внедрения (design-only; не начинать без утверждения)

1. **Gate 0 — math decisions:** утвердить §15 п.1–8 (capital semantics, protocol, multiplicity memo,
   gap policy, B2 window min, numeric contract, protected evidence changes).
2. **Gate 1 — contracts/unit design:** реализовать canonical serializer/validator и новые
   test suites (без production migration/DB).
3. **Gate 2 — disposable SQLite proof:** migrations 0030–0033, rebuild preservation, raw SQL/bypass,
   integrity/FK; синтетические canonical results (не использовать quarantined 40 718 как trusted).
4. **Gate 3 — PostgreSQL proof:** same migration/trigger/constraint tests с отдельной ролью;
   существующий PG-only тест включить в CI.
5. **Gate 4 — integration:** pipeline canonical writer, B2 loader, M2–M5 tests, PAPER read-only
   readiness (PAPER_RESEARCH_SIMULATION vs launch-tier), freshness/future tests, P1 protocol
   exclusion, segmented schema, sealed field set, numeric parity proof; полный regression +
   mutation tests; независимый red-team повторно проверяет OOS-01…OOS-09, DR-01…DR-09 и R-01…R-05.
6. **Gate 5 — operator approval:** только после этого рассматривать production migrations/перепрогон
   результатов; старые 40 718 observations остаются quarantined.

---

## 17. Итоговая acceptance summary

- **Не реализовано в этом документе:** код, миграции, БД, backtests/ingest, PAPER/execution/LIVE/
  scheduler, Git не изменялись.
- **Документ Rev.3 закрывает DR-01…DR-09 и R-01…R-05 на уровне design:** в дополнение к Rev.2
  добавлены explicit protocol eligibility/P1 fail-closed для B2/PAPER, future-data/closed-candle/
  mandatory-now_utc freshness, PAPER_RESEARCH_SIMULATION vs PAPER_LAUNCH_ELIGIBLE,
  `oos-segments-v2` schema, complete sealed field set + read-time recomputation, implementable
  numeric tolerance в equity-space + обязательный D1 parity/tolerance proof; исправлен line-count
  claim и трассировка.
- **Статус готовности:** **NEEDS TARGETED OPERATOR MATH APPROVAL before implementation**;
  production migrations, PAPER/PAPER launch/LIVE/execution не разрешены.
