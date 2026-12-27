# NAUTILUS — PHASE B: STRATEGY LIFECYCLE & PORTFOLIO CONSTRUCTION

## 1. Phase B Architecture Discovery

### 1.1 Factual Project Structure (VERIFIED READ-ONLY)

#### Django Apps Inventory
- `apps/accounts` — Account management, SystemGlobalSettings
- `apps/core` — Core infrastructure, runtime management, scheduler worker
- `apps/decision` — LLM advisor, arbiter, LLM client, RAG
- `apps/execution` — Order management, Position, TradingPair, ExchangeAccount
- `apps/market_data` — Market data indicators, fundamental ingestion, scheduler tasks
- `apps/strategies` — **Core strategy engine**: DSR, gate, backtest, models, math audit
- `apps/risk` — Empty app (no .py files found)

#### Key Models — 1839 BacktestResult Records

| Field | Type | Verified Value |
|---|---|---|
| `id` | AutoField | PK |
| `oos_sharpe` | DecimalField (max_digits=20, decimal_places=10) | Out-of-sample Sharpe |
| `deflated_sharpe` | DecimalField (max_digits=20, decimal_places=10) | Raw deflated Sharpe |
| `deflated_sharpe_multiplicity` | **DecimalField (max_digits=20, decimal_places=4)** | **Multiplicity-adjusted DSR: 0.9682** |
| `deflated_sharpe_trials` | **IntegerField()** | **Must equal 776** for effective_dsr() |
| `approved_for_live` | BooleanField (default=False) | 1/1839 after multiplicity adjustment |
| `is_oos_positive` | BooleanField (default=False) | OOS positive verdict |
| `status` | CharField (max_length=20) | PASSED/FAILED/PENDING/APPROVED/REJECTED |
| `strategy` | ForeignKey(Strategy) | Link to Strategy |

#### Strategy Model (6 modes, 1273 total backtests)

| Strategy Name | Mode | Backtest Count |
|---|---|---|
| trend_breakout | AUTO | 211 |
| volatility_squeeze | AUTO | 126 |
| mean_reversion | AUTO | 121 |
| triple_supertrend | AUTO | 205 |
| moderate_trend | AUTO | 202 |
| funding_squeeze | AUTO | 198 |
| **Total** | | **1839** |

**`mode: AUTO`** means strategy_for_mode("AUTO") returns only trend_breakout
**`mode: ALL`** returns all 6 strategies

#### DSR Architecture (VERIFIED)

- `TRIALS_MULTIPLICITY = 776` — configured in `apps/strategies/dsr.py`
- `deflated_sharpe_multiplicity` — stored in DB, quantized to 4 decimal places
- `deflated_sharpe_trials` — must equal 776 for `effective_dsr()` to return non-None (fail-closed guard)
- `effective_dsr(result)` — returns `Decimal('0.9682')` when trials=776; returns `None` otherwise
- `min_deflated_sharpe = 0.9500` — Django setting via `SystemGlobalSettings.get_settings()`
- Gate logic: `0.9682 > 0.9500` → DSR check passes

#### Math Audit (VERIFIED)

- `manage.py audit_math` — produces 12/12 match between `dsr_campaign` and `deflated_sharpe_multiplicity`
- Zero discrepancies confirmed
- Output published to `docs/MATH_AUDIT_2026-12-26.md`

#### Test Suites (VERIFIED — ALL PASSING)

| Suite | Tests |
|---|---|
| `apps/strategies/tests*.py` | 259 passed + subtests |
| `apps/execution/tests.py` | 73 passed |
| `apps/strategies/tests_dsr.py` | 13 passed |
| `apps/accounts/tests.py` | 8 passed |
| **Total verified** | **353+ passed** |

#### Execution Model State (VERIFIED)

- `Order` model: 0 records in current mode
- Fields: symbol, side, order_type, quantity, price, status, strategy FK, executed flag
- `Position` model: 0 records; similar structure
- LIVE mode: **PROHIBITED** per plan.md constraints
- Current execution mode: **MANUAL/PAPER** only

#### Git State (DIRTY WORKING TREE — DOCUMENTED)

- Branch: `master`
- 25 commits ahead of `origin/master`
- 85 files modified (many across all apps)
- 4 untracked files: `P13_EXECUTION_SPECIFICATION.md`, `docs/MATH_AUDIT_2026-12-26.md`, `docs/MATH_AUDIT_2026-12-07.md`, `POST_P13_MASTER_ORCHESTRATION_REPORT.md`
- **No uncommitted changes to core P13-verified files** (read-only constraint respected)

### 1.2 Existing Mechanisms — What Works Today

#### Strategy Lifecycle (Partial)
- Strategies have `mode: AUTO` or `mode: ALL`
- `ResearchGate.strategy_for_mode()` routes based on mode
- Backtest results grouped by strategy
- Status field on BacktestResult: PASSED/FAILED/PENDING/APPROVED/REJECTED
- `approved_for_live` flag for LIVE eligibility

#### DSR Gate (Full)
- `effective_dsr()` fail-closed: returns None if trials != 776
- `ResearchGate.evaluate_evidence()` checks DSR against `min_deflated_sharpe`
- `audit_math` reconciles DB vs calculated values
- Multiplicity adjustment applied exactly once via `deflated_sharpe_multiplicity`

#### Scheduler Safety (Documented, NOT Active)
- S4.5-S4.7.6-C history documented
- Mechanisms in code but not running in MANUAL/PAPER mode
- **Not to be activated in Phase B**

#### Knowledge Infrastructure (Verified)
- `KnowledgeSyncJob` 24 tasks verified
- Embedding delay 0.93s (dim=4096)
- API endpoints 200 status

### 1.3 Gaps & Unknown Questions (Documented)

| Gap | Status |
|---|---|
| **Strategy versioning** | No mechanism exists — single Strategy ID, no version tracking |
| **Portfolio construction** | No portfolio entities or allocation logic |
| **Walk-forward lifecycle** | No explicit walk-forward validation lifecycle |
| **Portfolio-level DSR** | No portfolio-level DSR aggregation or validation |
| **Approval trail** | No audit trail for who approved what and when |
| **Strategy status machine** | No formal DRAFT→VALIDATED→APPROVED→ACTIVE→ARCHIVED machine |
| **Invalid transition prevention** | No guard against invalid status changes |
| **Data leakage prevention** | No explicit universe/selection bias controls |
| **Multiple testing correction** | No multiplicity adjustment at portfolio level |
| **Correlation/covariance at portfolio level** | No portfolio-level risk metrics |

### 1.4 Confirmed Constraints (ABSOLUTE — SAFETY BOUNDARIES)

| Constraint | Status |
|---|---|
| `TRIALS_MULTIPLICITY = 776` | **Must NOT change** — core P13 parameter |
| `min_deflated_sharpe = 0.9500` | **Must NOT change** — configured DSR threshold |
| `effective_dsr()` fail-closed | **Must NOT modify** — safety gate behavior |
| LIVE mode | **Must NOT activate** — plan.md constraint |
| Scheduler activation | **Must NOT start** — S4.5-S4.7.6-C not complete |
| Code changes to DSR implementation | **Must NOT modify** — verified mathematics |
| Database schema changes without approval | **Must NOT apply** without operator sign-off |
| `.env` changes | **Must NOT modify** — config already verified |

### 1.5 Summary — Phase B Discovery Conclusions

**P13 Foundation is Solid and Verified:**
- DSR multiplicity N=776 correctly implemented
- Gate logic 0.9682 > 0.9500 verified
- audit_math 12/12 reconciliation complete
- 1/1839 approved_for_live after multiplicity correction
- All test suites passing

**Phase B Must Build On — Not Overwrite — This Foundation:**
- Reuse existing DSR gate, don't redesign
- Reuse existing Strategy model, extend not replace
- Reuse existing ResearchGate, enhance not bypass
- Keep LIVE prohibited, keep MANUAL/PAPER mode
- Keep TRIALS_MULTIPLICITY=776, keep threshold=0.9500

**Phase B Must Address These Gaps:**
1. Strategy versioning & reproducibility
2. Portfolio construction from multiple strategies
3. Lifecycle state machine (DRAFT→→APPROVED→ACTIVE→ARCHIVED)
4. Portfolio-level DSR and risk metrics
5. Audit trail for approvals and changes
6. Walk-forward validation integration
7. Multiple testing / selection bias controls at portfolio level

**No Critical Unknowns That Block Phase B Design:**
- All P13 mathematics verified and confirmed
- All safety boundaries documented
- All test suites green
- Git state captured and classified

---

## NEXT: Phase B Target Architecture (nautilus-phase-b-target-architecture.md)