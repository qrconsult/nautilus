# Независимый READ-ONLY аудит OOS Remediation Iteration 4 — nautilus

- **Аудитор:** Agent 2 (независимый Principal Quantitative Systems Auditor, Tier 3, bounded scope)
- **Дата аудита:** 2026-12-28 (рабочее время сессии; UTC)
- **Репозиторий:** `D:\qrconsult_backup\nautilus` (generation context: coverage_version 9, SpannerCG может быть stale — граф не использовался как доказательство; вся проверка — targeted read/grep по фактическому working tree)
- **Отчёт реализации (контекст, не доказательство):** `D:\qrconsult_backup\nautilus_restored_20261227\reports\OOS_REMEDIATION_FINAL_REPORT.md` (SHA256 `becc4d9f48bc000011502b9a8e1d6902210ac580dd12d81bf48a6911db75d9b6`)
- **Дизайн-контракт:** `D:\qrconsult_backup\nautilus\OOS_PIPELINE_REMEDIATION_DESIGN.md` (SHA256 `a0cb14211153fc7374c1ae57e03454c3a9c798a348c8d33ca9c6dedd82a48273`)
- **Метод:** статический read-only разбор фактического кода, все call sites, миграции 0030–0035, тесты (статически), in-memory SQLite семантические проверки (не трогали файлы/БД проекта). Тесты НЕ запускались (требуют записи в тестовую БД — отдельного разрешения нет). Git-операции не выполнялись.

---

## 0. Общий вердикт: **CONDITIONAL PASS**

Кодовая база remediations в целом реализована fail-closed и внутренне консистентна: canonical contract, strict B2 loader, sealed provenance/verify, DB guards 0030–0035, quarantine legacy writer — все проверены по фактическому коду, SHA256 всех 37 файлов из таблицы отчёта **совпадают** с фактическим working tree. Обхода strict loader в путях чтения B2/PAPER **не найдено**.

Однако acceptance **условный**, потому что четыре HIGH finding прямо противоречат заявленным гарантиям отчёта/дизайна:

1. **F-1 (HIGH):** PAPER launch eligibility (`EXECUTABLE_CONTINUOUS_ACCOUNT`) самодекларируется при seal — контроль R-03 («normalized index никогда не launch evidence») обходится выбором label, а не доказательством; intended tier-логика (`classify_tier`) — мёртвый код в production.
2. **F-2 (HIGH):** Approval registry необратим: статус `REVOKED` технически недостижим в SQLite и PostgreSQL (триггеры 0035 требуют `ACTIVE` при INSERT и блокируют UPDATE/DELETE).
3. **F-3 (HIGH):** Approval registry не аутентифицирует создателя — «самостоятельное создание operator approval» технически возможно любым кодом/DB writer'ом (контроль процедурный, не технический).
4. **F-4 (HIGH):** Регрессия тестового suites вне `apps.strategies`: `apps/execution/tests_portfolios.py` и `scripts/paper_e2e_demo.py` используют legacy-фикстуры observations, несовместимые со strict loader — детерминированный static fail (не исполнено по ограничениям).

До production rollout / PAPER launch обязательны исправления F-1…F-4 (и учёт F-5…F-7). Production Currently fail-closedsafe: ни один production entry point не создаёт obs-v2 observations (F-5), поэтому эксплуатация найденных дыр в production невозможна до wiring onboarding'а.

---

## 1. Findings (severity / evidence / scenario / impact / minimal fix / blocks)

### F-1 — HIGH — PAPER launch semantics (`EXECUTABLE_CONTINUOUS_ACCOUNT`) самодекларируется при seal; R-03 control обходится

- **Evidence:**
  - `apps/strategies/oos_provenance.py::seal_backtest_result` (строки ~272, 286, 340, 528): параметр `curve_semantics` принимает любое значение из `CURVE_SEMANTICS` (включая `EXECUTABLE_CONTINUOUS_ACCOUNT`) без проверки engine evidence; `build_canonical_from_result` просто(tag) семантику в canonical hash.
  - `apps/strategies/portfolio_paper.py::portfolio_paper_snapshot` (строки 97–113): LAUNCH mode проверяет только `curve_semantics == EXECUTABLE_CONTINUOUS_ACCOUNT` + `full_720` + feasibility `N × const_weight_max ≥ 1`. Никакой approval типа executability, никакой engine proof.
  - `apps/strategies/oos_contract.py::classify_tier` (строка 933) — intended precedence («NORMALIZED + LAUNCH → не launch») **не вызывается нигде в production** (grep: только определение + тесты `tests_oos_contract.py:221–245`). Production tier в loader — `_result_eligibility` (`b2_observations.py`), всегда возвращает `TRUST_B2`.
  - `apps/strategies/tests_oos_paper_semantics.py::test_executable_account_launch_requires_full_720h` (строки 89–108) сам создаёт sealed source с `curve_semantics=CURVE_EXECUTABLE_ACCOUNT` через `make_sealed_source` — тест suite демонстрирует возможность self-asserted label.
  - Дизайн `OOS_PIPELINE_REMEDIATION_DESIGN.md` §4.2.1/§8.2: `EXECUTABLE` требует вариант A (continuous executable simulation) + отдельный operator approval; normalized index «никогда не launch evidence».
- **Scenario:** оператор/любой код, вызывающий `seal_backtest_result(result, curve_semantics='EXECUTABLE_CONTINUOUS_ACCOUNT', ...)` на обычном normalized-index результате (v2 engine всегда строит normalized, но не сохраняет семантику в result — seal выбирает label), получает sealed результат с executable label. При ≥720h contiguous window и feasible портфеле `portfolio_paper_snapshot(paper_mode='LAUNCH')` возвращает `tier=PAPER_LAUNCH_ELIGIBLE, executable=true, launch_evidence=true`.
- **Impact:** launch evidence для PAPER может быть самосертифицирован без math/execution approval на executability (capital scaling, min-notional, order feasibility) — прямой обход R-03 и §4.2.1 дизаина.
- **Minimal fix:** выводить `curve_semantics` из engine evidence (отдельный engine_version/protocol для variant A) либо запретить `EXECUTABLE` label в `seal_backtest_result` до реализации variant A + отдельного approval type; подключить `classify_tier` в loader/PAPER или удалить мёртвый код.
- **Blocks:** R-03, PAPER launch readiness, OOS-01 (semantics choice).

### F-2 — HIGH — Approval registry необратим: `REVOKED` технически недостижим

- **Evidence:** `apps/strategies/migrations/0035_research_approval_registry.py`:
  - SQLite `oos_approval_insert_validate`: `WHEN ... OR NEW.status IS NULL OR NEW.status <> 'ACTIVE' → RAISE(ABORT)` — INSERT с `REVOKED` блокируется;
  - SQLite `oos_approval_no_update`/`oos_approval_no_delete` — любой UPDATE/DELETE блокируется;
  - PostgreSQL `oos_approval_insert_validate()`: то же требование `NEW.status = 'ACTIVE'`; `oos_approval_no_update_delete` + `ENABLE ALWAYS TRIGGER`;
  - ORM: `ResearchApprovalRecord.save()` (models.py:208–216) запрещает update не-adding, `delete()` запрещён.
  - При этом модель declares `STATUS_REVOKED='REVOKED'` (models.py:184–187) и код проверяет `rec.status != STATUS_ACTIVE` (`oos_provenance.py::approval_contract_errors`, строка ~111) — проверка мертва: состояние недостижимо.
  - In-memory SQLite проверка (не трогала проект): INSERT с `REVOKED` при таком триггере блокируется.
- **Scenario:** оператор выдаёт approval, потом обнаруживает ошибку/компрометацию — отозвать нельзя ни ORM, ни SQL, ни триггерами. `verify_sealed_result`/`approval_contract_errors` всегда видят `ACTIVE`.
- **Impact:** approvals — необратимые trust anchors; revocation control objective не реализован (fail-open при необходимости отзыва).
- **Minimal fix:** разрешить controlled transition `ACTIVE→REVOKED` (триггер `WHEN OLD.status='ACTIVE' AND NEW.status='REVOKED'` с запретом иных полей) либо схему tombstone-записей с новым `approval_ref`.
- **Blocks:** approval registry lifecycle, DR-04/DR-06.

### F-3 — HIGH — Approval registry не аутентифицирует создателя: self-approval технически возможно

- **Evidence:** `apps/strategies/models.py::ResearchApprovalRecord` (строки 172–222): `objects.create(...)` открыт любому коду; `approved_by` — free text; `payload_hash` вычисляется кодом (`canonical_hash_v2('research.approval.v1', payload)`) — любой writer может вычислить корректный hash. Миграция 0035 валидирует только форму строки (64 hex), не identity. `apps/strategies/oos_test_helpers.py::ensure_test_approvals` (строки 56–76) демонстрирует создание records programmatically (в репозитории используется только тестами, но технически nothing prevents production use). `seal_backtest_result` → `approval_contract_errors` (`oos_provenance.py:93–125`) проверяет только наличие ACTIVE record с matching payload hash.
- **Scenario:** скомпрометированный кодовый путь или прямой DB writer создаёт `ResearchApprovalRecord(approval_type='PROTOCOL'/'MULTIPLICITY'/'NUMERIC', status='ACTIVE', payload={...})` с корректным `payload_hash`, затем seals результат с self-asserted approved статусами — вся цепочка пройдёт.
- **Impact:** требование аудита «невозможность самостоятельного создания operator approval» **не выполнено технически** — контроль процедурный (никто в production code не вызывает создание), не криптографический. Подмена после создания блокируется (append-only + hash), самосоздание — нет.
- **Minimal fix:** подпись payload операторомOutside-DB key (HMAC/sig, verifiable без DB write), либо разделение DB привилегий (отдельная рольonly для registry), либо approval через Signed payload с operator certificate.
- **Blocks:** требование 2 аудита (approval registry), DR-04.

### F-4 — HIGH — Тестовая регрессия вне `apps.strategies`: execution UI tests и demo скрипт несовместимы со strict loader

- **Evidence (static proof, не исполнено по ограничениям):**
  - `apps/execution/tests_portfolios.py::add_observations` (строка 106) создаёт `StrategyReturnObservation` напрямую через ORM без `observation_schema_version` (legacy `''`); `make_version` (строка ~60) создаёт `BacktestResult` без `validation_evidence` и unsealed.
  - `apps/execution/portfolio_views.py::api_portfolios_allocate` (строка 113) → `PortfolioService.allocate` → `_validate_observations` (`portfolio_service.py:186–207`) → `load_b2_window` → при legacy-only rows `NO_VALIDATED_OBSERVATIONS` → `InsufficientOverlapError` → view returns 400 (`DOMAIN_ERRORS` включает `InsufficientOverlapError`, portfolio_views.py:35–45).
  - Следовательно `test_allocate_m1_success` (tests_portfolios.py:175, ожидает 200), `test_allocate_m5_available` (:190), `test_allocate_repeat_blocked` (:207, первый запрос ожидает 200), `test_paper_snapshot_no_db_writes` (:228, PAPER snapshot → `aligned_b2_windows` → strict loader) детерминированно падают (400/ошибка вместо успеха).
  - `scripts/paper_e2e_demo.py::make_observations` (строка 130) также создаёт legacy observations напрямую — demo несовместим со strict loader (алlocation в demo упадёт с `InsufficientOverlapError`).
  - Отчёт реализации утверждает только `manage.py test apps.strategies` (504 tests) — `apps.execution` не покрыт заявленными прогонами.
- **Impact:** полный `manage.py test` упадёт; OOS-09 («tests lock wrong behavior» / полное покрытие) не закрыт; заявленное «504 tests OK» не покрывает затронутые suites.
- **Minimal fix:** перевести `apps/execution/tests_portfolios.py` и `scripts/paper_e2e_demo.py` на `oos_test_helpers.make_sealed_source` (sealed canonical + writer), как сделано в `apps/strategies` tests.
- **Blocks:** OOS-09, DR-09, claim о зелёном full test suite.

### F-5 — MEDIUM — V2 pipeline не wired в production entry points (fail-closed safe, но inoperable)

- **Evidence:** grep по `apps/scripts/config`: `run_walk_forward_v2` вызывается только из тестов; management command `run_backtest` (apps/strategies/management/commands/run_backtest.py:55) вызывает legacy `run_walk_forward` (v1); `seal_backtest_result`/`write_canonical_observations`/`ingest_oos_observations` не имеют production callers (только `oos_test_helpers` и тесты). `ingest_oos_observations` legacy branch в любом случае создаёт 0 observations (quarantine, oos_observations.py:711–724).
- **Impact:** в production ни один кодовый путь не может создать obs-v2 observations → B2/PAPER/allocation fail-closed (безопасно), но pipeline operationally не wired. Соответствует blocker #4 отчёта, но требуется явное operator решение по onboarding'у.
- **Minimal fix:** operator decision + wiring production onboarding (отдельная авторизация).
- **Blocks:** production rollout (не code defect, operational gap).

### F-6 — MEDIUM — Deviation от дизайн §8: auto-window permite 30..719h для allocation/PAPER без explicit research flag

- **Evidence:** `b2_observations.py::load_b2_window` auto mode (`window_hours` omitted) принимает фактическое contiguous окно 30..720 (`full_720=False`) без `allow_research_window`. `PortfolioService._validate_observations` (portfolio_service.py:187), `portfolio_alloc.aligned_return_series`/`aligned_b2_windows` (`_window_args(720)` → `{}` → auto), `portfolio_paper.portfolio_paper_snapshot` используют auto mode. Дизайн §8.1.4 («default L=720… никаких zero-fill/truncation/row-count»), §8.1.5 (MIN 30 только для explicit research window, «не Portfolio/PAPER»), §8.2.1 (PAPER_RESEARCH_SIMULATION требует contiguous 720h).
- **Impact:** allocation (M1–M5) и PAPER research snapshot могут proceeds на 30h истории без explicit research flag — слабее дизайн-контракта; `full_720` возвращается, но не enforce'ится.
- **Minimal fix:** в Portfolio/PAPER путях требовать explicit 720h или explicit research flag; либо зафиксировать operator math decision об изменении контракта.
- **Blocks:** OOS-06/DR-06 строгость (design decision pending operator).

### F-7 — MEDIUM — Multi-fold seal: нет валидации консистентности equity_start между фолдами и metrics vs canonical curve

- **Evidence:** `oos_contract.py::build_canonical_oos` проверяет только contiguity окон (`test_start/test_end`), не chaining `equity_start` фолдов; `oos_provenance.py::build_canonical_from_result` (строка ~185) использует `fold.get('equity_start', init)` — отсутствующий `equity_start` у каждого фолда дефолтится к `initial_equity`. V1 (`run_walk_forward`, backtest.py:1532+) и V2 используют один `ENGINE_VERSION='wf-v1'` (backtest.py:502), поэтому seal не отличает multi-fold v1 результат. V1 metrics считаются от `combined_curve` со scaling капитала (backtest.py:1662–1676), canonical index компаундирует per-fold returns — траектории расходятся, а seal/verify не пересчитывают и не сверяют stored metrics (`oos_net_return_pct`, DSR) с canonical curve. Дизайн OOS-01 acceptance требует «metrics/DSR == recomputed» и 2-fold тест с ненулевым первым баром второго фолда — такого теста нет (tests покрывают single-fold canonical и gap→segmented: tests_oos_contract.py:114–150, tests_oos_contract_hardening.py:261–295).
- **Scenario:** seal legacy multi-fold v1 результата → canonical curve/observations (variant B index) не совпадают со stored metrics/gate-полями результата; verify_sealed_result это не детектит (хэши считаются по каждому артефакту отдельно).
- **Impact:** Potential inconsistency между gate metrics и B2/PAPER observations одного sealed результата для multi-fold источников.
- **Minimal fix:** при seal пересчитывать metrics из canonical curve и fail на mismatch с stored, либо restricted seal только single-fold v2 результатам; добавить 2-fold тесты.
- **Blocks:** OOS-01 acceptance критерий (частично).

### F-8 — LOW — Несоответствие numeric approval между gate и B2 loader

- `gate.py::evaluate_evidence` (строки ~170–178) принимает `numeric_contract == 'decimal_engine_v2'` (D2) **без** `numeric_contract_approval_status == 'APPROVED'`, тогда как `b2_observations._result_eligibility` и `classify_tier` требуют APPROVED для обоих D1/D2. Gate (LIVE) lenientнее B2. Также legacy unsealed путь ResearchGate сохранён для LIVE (accepted boundary отчёта §4.7).
- **Minimal fix:** unify numeric approval rule между gate и loader.
- **Blocks:** нет (low).

### F-9 — LOW — Dead code / spec drift

- `build_canonical_oos(..., require_contiguous=True)` — параметр никогда не используется (oos_contract.py:495); `classify_tier` — мёртв в production (см. F-1); `observation_windows._fetch_observations`/`inner_join_observations` — нет production callers (чтение obs-v2 без hash verify, но не задействованы).
- **Minimal fix:** удалить/ wired dead code.

### Позитивные подтверждения (проверено по коду)

- Legacy/unsealed writer создаёт **0 observations** (quarantine `LEGACY_OR_UNSEALED_SOURCE`, oos_observations.py:711–724); sealed делегируется canonical writer с `verify_sealed_result`.
- Strict loader: mandatory pair/period/now_utc; mixed provenance (`MIXED_PROVENANCE`), mixed sources (`MIXED_SOURCES`), pair scope, future observations, stale/future data, per-observation `source_hash`/`fold_curve_hash`/provenance hashes пересчитываются — обходов не найдено.
- `verify_sealed_result` пересчитывает полный набор hashes/evidence snapshot; tamper-тесты есть (`tests_oos_contract_hardening.py::test_every_sealed_field_tamper_is_detected`).
- Self-attested approvals без registry rejected (`tests_oos_contract_hardening.py::test_self_attested_approvals_without_registry_are_rejected`).
- DB guards 0031–0035 присутствуют для SQLite и PostgreSQL (UPDATE/DELETE/REPLACE/upsert/TRUNCATE, non-finite, cross-table provenance, obs-v2 requires sealed result with matching hashes, D1 tolerance `1e-8 + |equity_before|·5e-9` совпадает с contract).
- In-memory SQLite проверки: `INSERT OR REPLACE` блокируется duplicate-guard на BEFORE INSERT даже без `recursive_triggers`; NUMERIC affinity хранит decimal как `real` (typeof checks в 0034 проходят для ORM writes).
- SHA256 всех 37 файлов из таблицы отчёта **совпадают** с working tree.

---

## 2. Матрица OOS-01…09 / DR-01…09 / R-01…05

| ID | Требование (design) | Статус | Комментарий / finding |
|----|--------------------|--------|----------------------|
| OOS-01 | Canonical OOS curve, единый источник для metrics/B2/PAPER | **ЧАСТИЧНО** | Single-fold v2 consistent; multi-fold seal consistency gap (F-7); EXECUTABLE label self-asserted (F-1) |
| OOS-02 | Строгое календарное покрытие folds | **PASS** | `validate_fold_curve` strict grid, gaps/dups/out-of-window fail-closed; v2 engine проверяет всю 1h сетку |
| OOS-03 | Provenance binding (config/fingerprint/DSR evidence) | **PASS** | Полный manifest/evidence hash set, verify пересчитывает; tamper tests |
| OOS-04 | Research isolation / quarantine | **PASS** | Legacy writer 0 observations; loader rejects legacy/mixed; 40 718 quarantine rows не тронуты (не проверялись в production DB по ограничениям) |
| OOS-05 | Cross-fold IS/OOS reuse, protocols P1–P4 | **ЧАСТИЧНО** | P2 frozen-train implemented in v2; P1 fail-closed; multi-fold equity_start validation gap (F-7) |
| OOS-06 | Единый B2 loader, windows, anti-mixing | **ЧАСТИЧНО** | Loader строгий и без обходов; deviation от §8 по auto-window 30..719 для allocation/PAPER (F-6) |
| OOS-07 | Append-only DB guards (bulk/raw SQL/upsert) | **PASS (caveat)** | ORM + SQLite/PG triggers; production DB guards absent until migrations applied (0030–0035 не применялись) |
| OOS-08 | Decimal edges / numeric contract D1 | **PASS** | `validate_equity_return_v2`, structured errors, tolerance `1e-8+|eb|·5e-9` во всех слоях; numeric approval inconsistency gate vs B2 (F-8, low) |
| OOS-09 | Tests: negative/mutation coverage, no wrong behavior locked | **FAIL** | F-4 (execution tests + demo broken), v2 engine имеет только 1 happy-path тест (`tests_oos_engine_v2.py`), нет 2-fold canonical теста (F-7) |
| DR-01 | Canonical curve contract | **PASS** | oos_contract.py canonical JSON/hash/curve |
| DR-02 | Calendar coverage / statistics | **PASS** | grid validation, P2 protocol |
| DR-03 | Capital transfer between folds | **ЧАСТИЧНО** | Variant B (normalized index) implemented; no equity_start chaining validation (F-7) |
| DR-04 | Provenance + immutability | **ЧАСТИЧНО** | Seal/verify/guards implemented; approval registry irreversible (F-2) and unauthenticated (F-3) |
| DR-05 | Trust tiers / current eligibility | **ЧАСТИЧНО** | Loader re-validates at read; `classify_tier` dead code (F-1) |
| DR-06 | B2 query contract + DB guards | **ЧАСТИЧНО** | Loader implemented; auto-window deviation (F-6) |
| DR-07 | Decimal contract | **PASS** | D1 boundary contract implemented and tested |
| DR-08 | Writer separation / quarantine | **PASS** | Legacy writer quarantined; canonical writer only for sealed |
| DR-09 | Test remediation | **FAIL** | F-4 |
| R-01 | P1 fail-closed для B2/PAPER | **PASS** | `protocol_b2_eligible` P1 requires explicit approval; registry-backed |
| R-02 | now_utc mandatory, future/stale fail-closed | **PASS** | `MissingNowUtcError`, `closed_candle_cutoff`, future checks everywhere |
| R-03 | PAPER normalized vs launch semantics | **FAIL** | F-1: launch label self-asserted; intended logic in dead `classify_tier` |
| R-04 | Segmented schema + complete sealed fields | **PASS** | `oos-segments-v2`, no cross-gap aggregation, gate_eligible=False |
| R-05 | Numeric D1/tolerance proof | **ЧАСТИЧНО** | Contract implemented + numeric proof tests; operator parity/tolerance memo approval still pending (report §4.1) |

---

## 3. Полная матрица B2/PAPER call sites (StrategyReturnObservation чтение/запись)

| # | Call site | Тип | Through strict loader? | Note |
|---|-----------|-----|------------------------|------|
| 1 | `b2_observations.load_b2_window` | ЧТЕНИЕ (validated) | — (self) | Sole trusted read path; full hash/provenance/freshness re-validation |
| 2 | `b2_observations.resolve_b2_scope` | ЧТЕНИЕ (scope) | частично | Resolver pair/source только при однозначности; иначе fail-closed |
| 3 | `oos_provenance.write_canonical_observations` | ЧТЕНИЕ+ЗАПИСЬ | да (verify_sealed_result first) | sole obs-v2 writer; conflict fail-closed; idempotent |
| 4 | `oos_observations.ingest_oos_observations` | ЧТЕНИЕ/legacy | n/a | sealed → канонический writer; legacy → 0 observations (quarantine); нет production callers |
| 5 | `observation_windows.compute_series_for_strategy_pair` | ЧТЕНИЕ | да (`load_b2_window`) | legacy wrapper; tests only callers |
| 6 | `observation_windows._fetch_observations` / `inner_join_observations` | ЧТЕНИЕ (raw obs-v2, no hash verify) | **нет** | **нет production callers** (dead diagnostic helpers) — не эксплуатируется |
| 7 | `portfolio_alloc.aligned_return_series` / `aligned_b2_windows` / `validate_versions_correlation` / M2/M3/M4 | ЧТЕНИЕ | да | M1–M4 via strict loader |
| 8 | `portfolio_m5._load_version_window` / `m5_weights_from_versions` | ЧТЕНИЕ | да | M5 via strict loader |
| 9 | `portfolio_service.PortfolioService._validate_observations` / `_compute_weights` | ЧТЕНИЕ | да | allocate() validates every participant |
| 10 | `portfolio_paper.portfolio_paper_snapshot` / `portfolio_kpis` | ЧТЕНИЕ | да (`aligned_b2_windows`) | PAPER via strict loader; launch checks rely on self-declared semantics (F-1) |
| 11 | `execution/portfolio_views.api_portfolios_allocate` / `api_portfolios_paper` | ЧТЕНИЕ через service | да | UI endpoints → PortfolioService/PAPER |
| 12 | `oos_test_helpers.make_sealed_source` | ЗАПИСЬ (test fixtures) | да (production writer) | test-only usage in repo |
| 13 | `scripts/paper_e2e_demo.py::make_observations` | **ЗАПИСЬ direct ORM (legacy)** | **нет** | disposable DB only (DATABASE_PATH guard); stale vs strict loader (F-4) |
| 14 | `apps/execution/tests_portfolios.py::add_observations` | **ЗАПИСЬ direct ORM (legacy, test)** | **нет** | test fixtures incompatible with strict loader (F-4) |
| 15 | ORM `StrategyReturnObservation.objects.create` в production app code | — | — | **нет таких call sites** в apps/ (кроме canonical writer) |

Вывод: все production paths чтения B2 M1–M5/PAPER идут через `load_b2_window`; обходов strict loader в чтении не найдено. Прямые ORM-записи observations существуют только в test/demo کد (F-4).

---

## 4. SQLite/PostgreSQL guard matrix (миграции 0030–0035)

| Guard | SQLite | PostgreSQL | Note |
|-------|--------|------------|------|
| 0030 additive fields (sealed provenance columns) | ✅ | ✅ | schema only |
| 0031 obs append-only UPDATE/DELETE | ✅ trigger | ✅ trigger | both backends |
| 0031 obs duplicate/replace/upsert INSERT guard | ✅ (BEFORE INSERT, works w/o recursive_triggers — in-memory verified) | ✅ | REPLACE blocked at INSERT time |
| 0031 obs row-local validation (period/return range/equity>0/hash len) | ✅ | ✅ (+ NaN/±Inf text checks) | PG non-finite covered |
| 0032 sealed BacktestResult immutable UPDATE/DELETE | ✅ | ✅ | `WHEN OLD.sealed_at IS NOT NULL` |
| 0033 obs-v2 provenance/equity consistency | ✅ | ✅ | superseded by 0034 |
| 0034 hardened INSERT validation (typeof/hex/cross-table FK match) | ✅ | ✅ | cross-table: obs→result version/pair/timeframe |
| 0034 obs-v2 requires sealed result + hash match | ✅ | ✅ | `br.sealed_at IS NOT NULL AND br.canonical_oos_hash=... AND br.evidence_hash=...` |
| 0034 D1 tolerance `1e-8 + \|eb\|·5e-9` | ✅ | ✅ | matches contract |
| 0034 sealed BacktestResult INSERT skeleton guard | ✅ | ✅ | |
| 0034 PG TRUNCATE guards (obs + sealed backtestresult) | n/a | ✅ | |
| 0034 PG `ENABLE ALWAYS TRIGGER` | n/a | ✅ | fires even under session_replication_role |
| 0035 approval registry append-only | ✅ | ✅ | |
| 0035 approval INSERT validation | ✅ requires `status='ACTIVE'` | ✅ requires `status='ACTIVE'` | **F-2: REVOKED unreachable** |
| Reverse migrations | ✅ defined (restore 0031/0033 defs) | ⚠️ partial (restores function, ENABLE ALWAYS flags not reverted) | minor |
| Production DB state | guards **absent** (0030–0035 не применялись к production) | n/a | ORM guards only in production until operator applies migrations |

In-memory SQLite checks performed (no project files/DBs touched): REVOKED insert blocked by status trigger; `INSERT OR REPLACE` blocked by duplicate guard; decimal NUMERIC affinity → `typeof=real`.

---

## 5. Test coverage matrix (статический разбор; тесты не запускались)

| Suite | Tests (static count) | Coverage assessment |
|-------|---------------------|---------------------|
| `tests_oos_contract.py` | 11 | canonical JSON/decimal/fold coverage/B2 loader negative scenarios (pair ambiguity, mixed, future) — good |
| `tests_oos_contract_hardening.py` | 10 | tamper detection per sealed field, self-attested approvals rejected, segmented schema, SQLite trigger catalog — good |
| `tests_oos_numeric_proof.py` | 8 | D1 boundary/rounding/NaN/Inf/scale parity, 0033 triggers, sealed writer rows — good |
| `tests_oos_engine_v2.py` | **1** | **only happy-path** v2 engine test; no negative (gap/dup/timeframe/warmup causality/frozen-train) tests — gap (F-7/OOS-09) |
| `tests_oos_provenance.py` | 5 | seal/verify/end-to-end strict B2 load/tamper/future obs — good |
| `tests_oos_observations.py` | 28 | legacy quarantine (0 observations), sealed delegation, windows — good |
| `tests_observation_db_guards.py` | 5 | raw SQL UPDATE/DELETE/REPLACE/upsert blocked, bulk_create blocked, invalid rows, sealed immutability — real integration, good |
| `tests_oos_pg_guards.py` | 5 | PG-only, `skipUnless(postgresql)` — skipped on SQLite (expected; PG runtime proof pending) |
| `tests_oos_paper_semantics.py` | 3 | normalized research non-executable; normalized launch rejected; executable requires 720h — but itself demonstrates self-asserted EXECUTABLE label (F-1) |
| `tests_b2_3/4/5/6.py`, `tests_m5_2b.py`, `tests_paper_1.py`, `tests_b2_portfolio.py` | 26/15/12/20/33/5/24 | migrated to `make_sealed_source`; M1–M5/PAPER negative scenarios |
| `apps/execution/tests_portfolios.py` | ~12 | **legacy fixtures → deterministic failures under strict loader (F-4)**; not covered by reported test runs |
| `scripts/paper_e2e_demo.py` | demo | **stale/broken vs strict loader (F-4)** |
| PG concurrency | `tests_b2_6.py::PortfolioServiceConcurrencyTests` (`skipIf vendor != postgresql`) | PG-only row-lock concurrency test; skipped locally (matches report's «1 PG concurrency skipped») |
| Total static `def test_` in apps/strategies | 549 | reported «504 ran, 6 skipped» plausible but **не верифицировано исполнением** (запрещено) |

Negative scenarios present: tamper, mixed provenance/sources, future/stale, duplicate, gaps, invalid rows, raw SQL, bulk ops, self-attested approvals. Missing: v2 engine negatives, multi-fold canonical (2-fold) tests, execution UI suite migration.

---

## 6. Открытые operator approvals и инфраструктурные блокеры

1. **Operator math approvals не предоставлены** (report §4.1): D1 numeric contract parity/tolerance memo; P2 protocol + multiplicity `TRIALS_MULTIPLICITY=776` statistical memo; protected `ResearchGate.evaluate_evidence` изменение. Production/disposable registry: 0 records. `seal_backtest_result` с approved статусами без active `ResearchApprovalRecord` падает `APPROVAL_RECORD_REQUIRED` (verified in code).
2. **PAPER launch readiness:** variant A `EXECUTABLE_CONTINUOUS_ACCOUNT` engine не реализован; plus F-1 makes the label self-assertable — requires design fix before any launch use.
3. **PostgreSQL runtime proof** не выполнен (нет PG DSN); 5 PG guard tests + 1 PG concurrency test skipped on SQLite. required: PG test env/CI.
4. **Production migrations 0030–0035 не применялись** — production DB currently has **no DB-level OOS guards** (ORM only). Operator approval required before applying.
5. **Production onboarding/wiring** of v2 pipeline absent (F-5): no production caller of `run_walk_forward_v2`/seal/writer.
6. **Concurrent restored DB `ses_d4bb96c21ffedf7RWNZRS5w0TJ`** — не затрагивалась (per constraints).

---

## 7. SHA256 проверенных файлов (factually computed during audit; все совпадают с таблицей отчёта реализации)

```
132b0c5a44aa860b58273e503eb8252ecbe11c394e7027f390fe7f86dee59520  apps/strategies/oos_contract.py
 e6507aa15eb6570afc1e9125e9dbb7e691ace09ff46fb05fb53c8597eb96dc58  apps/strategies/b2_observations.py
d20508edc9dba6664a3b1285a8eba91d47504cb4a649e11be6182b94e01ca8f5  apps/strategies/oos_provenance.py
 9a8fae34f6724778f4c7f8b0c24bc200f8e04379ade37f286e1d89001b16e46a  apps/strategies/oos_observations.py
25eaf3007cbac0f835df4dfce5c576889b0d708df71bac2499585e1cbd881c7f  apps/strategies/backtest.py
 3e9c0dfbe0e4cc7a98599bd8001704cffec2e55555bf2527bcb85a79cb016df8  apps/strategies/gate.py
fc31f0864252ff3350a0f2d34e2295416cfab99a060de5d688abcd4c0a62be28  apps/strategies/lifecycle.py
 a637b5397404d1480a150500590659d134cd45dba960a6842f80b70b28e7bcfb  apps/strategies/models.py
 a2c41b2666c5ecd9a2e672596d2f4c308c8858c223d51232f24d66e908cd29b5  apps/strategies/oos_test_helpers.py
454566be6c6156d85af0ee80590718989733818dde4290ae85c4eb86c6dfb4c0  apps/strategies/observation_windows.py
 c50526eb7af67deab15be08cc7e7d5054bd28c81464c868e996b4449941134cf  apps/strategies/portfolio_alloc.py
38695c03259628bf869c25d3462dec647bea63ac1106a0d887b539434aca62e7  apps/strategies/portfolio_m5.py
 4a4688e86f4d0743a84babd416682cb8d1bbe12b11391c027b7d2d8a036b13e2  apps/strategies/portfolio_paper.py
 0b2fa7afcfd4c4a984bffc0d49e18c7a2b94d9e2d00406e2896a6139d0a75d5a  apps/strategies/portfolio_service.py
 02a4b6d773627cdaeb18e7362f6a67440a8774febf0c550ef69dce049a434a11  apps/core/apps.py
 765ad437eb79684eb1b3a5d8b6c76da2a12d6c04266a37df8fe4570fc7640474  apps/strategies/dsr.py (not in report table)
396168fd21d7c9d45a67f1ddbb032dc37c5ea9a777a4c8007c7b4f5fabe6ea71  migrations/0030_...
3543afb79a354daaa234e2195044a5ffa1e345f8ba54d54d58f8e4be6f0a6831  migrations/0031_...
dfa47ae0122406d03551975f8035a45a15e01d91ad8ef53c0cd36e3625b8ecb1  migrations/0032_...
53646e36613f05fcaa0f98b67106c6ae8fb31e1f5961600a3bf23c2cf9e9e764  migrations/0033_...
e44cbf828fbc70f9d7641b88993bd653970dfd8079f1f5a5b8b98840e54fc479  migrations/0034_...
cd93fdf32be0cea2d558df79e2c3e6dcfe869986503e21f723360a034ee43cc9  migrations/0035_...
b6fb3f2344effc70db173cab154687a24c7ab9832055f42ee768c8c9c30da39f  tests_oos_contract_hardening.py
df476b43d80411359402030bcff134be294c14b06a992de5eabf9585cda33e29  tests_oos_numeric_proof.py
6b5ab8dcf86404c18a9f191bcdcc2dd1ce5abf56da66aeec3afdfde20b8b3354  tests_oos_pg_guards.py
09b09f7726029567c49842c8faad3e55e5790e843ca3619dd59d4b11f136c580  tests_oos_paper_semantics.py
4cccb2c6b87e99a4040f78134717e8b3b987a9b17546c16cb9198f1d0e8386cf  tests_oos_contract.py
aa87870e484ceb58bb5ceee620a4135078fcb7225c8b4383f8e665841a738f7d  tests_oos_provenance.py
bcaca44cf23aab545c04e86026d918c82fc1afa83cbf8928f1a1f6e735197975  tests_oos_engine_v2.py
e8b4cf656b3270acc3a33fe34ed2fe4df130c2b270f39470ea04c5cdc771ee31  tests_observation_db_guards.py
53fd3687327f3b2dabad846b5e67afe97b8b3498bfba42149a61605f207884ab  tests_oos_observations.py
c568264472dffad577e19eac19f4e1e1cd2bbc2e9b6d3eda54c8e3909c4550fd  tests_b2_3.py
1aee8bc36742536ee7be7e30ca61460886ed39ed74f39f1862bd902438fd3e68  tests_b2_4.py
df7c60dc1ae8c01f8548d3eeb23fc7e0b0cdc7386212cb090b49ebee248276a7  tests_b2_5.py
16d8fc3ef153502b0af60d57858d0c04b39516231a6ad14ada599cafa9f551c2  tests_b2_6.py
0921982d6ab665110ca19a3a9057b52c070685319574226b9f99aba51c366d8a  tests_b2_portfolio.py
f7e6cffd3f1ea2f097e42f012eddf322fe825dfbc0f99c7865591d748d6eb9b7  tests_m5_2b.py
d3fda5d742bfd1e3374b949a72003ae654796b08feac8171427939ec937a3739  tests_paper_1.py
becc4d9f48bc000011502b9a8e1d6902210ac580dd12d81bf48a6911db75d9b6  reports/OOS_REMEDIATION_FINAL_REPORT.md (restored)
a0cb14211153fc7374c1ae57e03454c3a9c798a348c8d33ca9c6dedd82a48273  OOS_PIPELINE_REMEDIATION_DESIGN.md
```

Не проверялись по ограничениям: `.env`, `db.sqlite3` (production), `restored_copy`, concurrent DB `ses_d4bb96c21ffedf7RWNZRS5w0TJ` — контент не читался и не хэшировался; зафиксированы только size/mtime как evidence non-modification (db.sqlite3: 1571999744 bytes, mtime 2026-12-26 23:59:26 +0300; .env: 1005 bytes, mtime 2026-12-26 01:41:06 +0300 — обе до начала аудита).

---

## 8. Подтверждение неизменности (audit hygiene)

- **Код:** не изменялся — все операции read-only (ls/grep/sed/cat/sha256sum/stat/mkdir только для целевой директории отчёта). Единственное созданное/изменённое в рабочем дереве: настоящий отчёт `docs/superpowers/reviews/nautilus-oos-remediation-independent-acceptance.md` (+ директория `docs/superpowers/reviews/`).
- **БД:** не читались, не записывались, миграции не применялись; in-memory SQLite проверки не касались файлов проекта. production `db.sqlite3`, `restored_copy`, concurrent DB — не тронуты.
- **Git:** git-команды не выполнялись; dirty/untracked файлы сохранены.
- **Runtime:** backtests/ingestion/PAPER/execution/LIVE/scheduler/collectors не запускались; тесты не запускались; другие агенты не запускались.
- **Тесты:** статический разбор только; runtime-подтверждение F-4requires отдельное разрешение на запись в тестовую БД — помечено как static proof, не executed.

---

*Конец отчёта. Исправления не начинались; передача findings оператору для отдельного решения.*
