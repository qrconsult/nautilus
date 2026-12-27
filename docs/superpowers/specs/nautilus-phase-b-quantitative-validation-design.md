# NAUTILUS — PHASE B: STRATEGY LIFECYCLE & PORTFOLIO CONSTRUCTION

## 4. Phase B Quantitative Validation Design

### 4.1 Validation Level 1 — Individual Strategy Validation

#### Purpose
Validate each strategy independently before portfolio inclusion.

#### Input Data per Strategy Version

| Data Element | Source | Format | Verification |
|---|---|---|---|
| `deflated_sharpe_multiplicity` | BacktestResult DB field | Decimal (4dp) | Must be quantized correct value |
| `deflated_sharpe_trials` | BacktestResult DB field | Integer | **Must equal 776** (fail-closed) |
| `effective_dsr()` output | `effective_dsr(result)` function | Decimal or None | None if trials != 776 |
| `oos_sharpe` | BacktestResult DB field | Decimal (10dp) | Out-of-sample confirmation |
| `is_oos_positive` | BacktestResult DB field | Boolean | OOS verdict quality |

#### Mathematical Operations

**1. DSR Gate Check (Fail-Closed)**

```
IF BacktestResult.deflated_sharpe_trials != 776:
    RETURN effective_dsr = None → STRATEGY FAILS GATE

ELSE:
    dsr = BacktestResult.deflated_sharpe_multiplicity
    IF dsr < SystemGlobalSettings.min_deflated_sharpe (0.9500):
        RETURN dsr FAILS gate
    ELSE:
        RETURN dsr PASSES gate
```

**2. Effective DSR Computation**

```python
def validate_strategy_dsr(br):
    """Validate individual strategy DSR gate."""
    if br.deflated_sharpe_trials != TRIALS_MULTIPLICITY:
        return None  # fail-closed
    return br.deflated_sharpe_multiplicity
```

**3. Acceptance Criterion**

- `effective_dsr() returns Decimal('0.9682')` → PASS
- `effective_dsr() returns None` → FAIL (gate blocks)
- `0.9682 > 0.9500` → PASS (DSR above threshold)
- `0.9682 <= 0.9500` → FAIL (below threshold — shouldn't occur)

#### Failure Modes

| Failure Mode | Condition | Result |
|---|---|---|
| FM-1 | `deflated_sharpe_trials == 1` (no multiplicity) | `effective_dsr() = None` → gate blocks |
| FM-2 | `deflated_sharpe_trials == 25` (different multiplicity) | `effective_dsr() = None` → gate blocks |
| FM-3 | `deflated_sharpe_multiplicity = 0.9400` (below threshold) | Gate rejects even though calculated |
| FM-4 | `deflated_sharpe_multiplicity = 0.9900` (above) | Gate passes — acceptable |
| FM-5 | Field missing or NULL | Treat as fail-closed → gate blocks |

#### Acceptance Criteria (Level 1)

| Criterion | Threshold | Verification |
|---|---|---|
| AC-1.1 | `deflated_sharpe_trials == 776` | Check DB field |
| AC-1.2 | `effective_dsr() == Decimal('0.9682')` | Function call |
| AC-1.3 | `0.9682 > 0.9500` | Decimal comparison |
| AC-1.4 | `deflated_sharpe_multiplicity` quantized to 4dp | Field property |

---

### 4.2 Validation Level 2 — Portfolio Composition Validation

#### Purpose
Validate portfolio-level constraints: correlation, concentration, weight bounds.

#### Input Data per Portfolio

| Data Element | Source | Format |
|---|---|---|
| `allocation_weight_i` | PortfolioMembership.allocation_weight | Decimal (4dp) per strategy |
| `deflated_sharpe_multiplicity_i` | Each constituent BacktestResult | Decimal (4dp) |
| `pairwise_correlation_ij` | Computed from return series | Decimal (4dp) |
| `const_weight_max` | Portfolio config | Decimal (4dp, default 0.40) |
| `const_weight_min` | Portfolio config | Decimal (4dp, default 0.05) |
| `correlation_threshold` | Portfolio config | Decimal (4dp, default 0.70) |

#### Mathematical Operations

**1. Weight Bound Check**

```
FOR each strategy i in portfolio:
    IF allocation_weight_i > const_weight_max:
        RETURN FAIL — weight exceeds maximum
    IF allocation_weight_i < const_weight_min:
        RETURN FAIL — weight below minimum
RETURN PASS — all weights within bounds
```

**2. Correlation Threshold Check**

```
FOR each pair (i, j) of strategies in portfolio:
    IF pairwise_correlation_ij > correlation_threshold:
        RETURN FAIL — correlation exceeds threshold
RETURN PASS — all correlations acceptable
```

*Note: For N strategies, need N*(N-1)/2 correlation checks.
- N=2: 1 check
- N=3: 3 checks
- N=4: 6 checks
- N=5: 10 checks
- N=6: 15 checks (max with 6 strategies)*

**3. Concentration Check (Herfindahl-Hirschman Index)**

```
HHI = Σ(allocation_weight_i^2) for i=1 to N
IF HHI > 0.25:  # equivalent to top strategy > 50%
    RETURN FAIL — too concentrated
ELSE:
    RETURN PASS — sufficiently diversified
```

**4. Weight Sum Check**

```
total_weight = Σ(allocation_weight_i) for i=1 to N
IF abs(total_weight - 1.0) > 0.01:  # allow 1% tolerance
    RETURN FAIL — weights don't sum to ~100%
ELSE:
    RETURN PASS — weights properly allocated
```

#### Failure Modes (Level 2)

| Failure Mode | Condition | Result |
|---|---|---|
| FM-1 | Single strategy weight > 40% | Portfolio fails concentration |
| FM-2 | Pairwise correlation > 0.70 | Portfolio fails diversification |
| FM-3 | HHI > 0.25 | Portfolio too concentrated |
| FM-4 | Weights don't sum to ~100% | Portfolio rebalancing needed |
| FM-5 | Fewer strategies than min_strategies | Portfolio fails minimum requirement |

#### Acceptance Criteria (Level 2)

| Criterion | Threshold | Verification |
|---|---|---|
| AC-2.1 | All weights ≤ const_weight_max (0.40) | Weight check |
| AC-2.2 | All weights ≥ const_weight_min (0.05) | Weight check |
| AC-2.3 | Pairwise correlation ≤ correlation_threshold (0.70) | Correlation matrix |
| AC-2.4 | HHI ≤ 0.25 | Concentration check |
| AC-2.5 | Σweights ≈ 1.0 (within 1%) | Sum check |

---

### 4.3 Validation Level 3 — Portfolio Statistical Validation

#### Purpose
Validate aggregate portfolio behavior: returns, volatility, drawdown, risk metrics.

#### Input Data per Portfolio

| Data Element | Source | Format |
|---|---|---|
| `portfolio_return_series` | Computed from constituent returns | Time series |
| `constituent_returns_i` | Each strategy's return series | Time series |
| `portfolio_weight_i` | Each strategy's allocation weight | Decimal |
| `risk_free_rate` | Configurable | Decimal (e.g., 0.02) |

#### Mathematical Operations

**1. Portfolio Return Series**

```
portfolio_return_t = Σ(weight_i * constituent_return_i_t) for i=1 to N
```

**2. Portfolio Sharpe Ratio (Annualized)**

```
excess_returns = portfolio_return_t - risk_free_rate/252  (daily)
mean_excess = mean(excess_returns)
std_excess = std(excess_returns)
sharpe = (mean_excess / std_excess) * sqrt(252)  # annualized
```

**3. Portfolio Volatility (Annualized)**

```
daily_vol = std(portfolio_return_series)
annual_vol = daily_vol * sqrt(252)
```

**4. Portfolio Maximum Drawdown**

```
running_max = running max of portfolio_value
drawdown_t = (running_max - portfolio_value_t) / running_max
max_drawdown = max(drawdown_t)
```

**5. Portfolio Sortino Ratio**

```
downside_deviation = std(min(excess_returns, 0))
sortino = (mean_excess / downside_deviation) * sqrt(252)
```

**6. Multiple Testing Correction (Portfolio-Level)**

*Problem: N strategies → multiple DSR gates → inflated Type I error*

**Bonferroni Correction:**
```
adjusted_alpha = alpha / N_tests
# or for DSR gates:
adjusted_threshold = min_deflated_sharpe + adjustment
```

**More Practical Approach:** Use the existing N=776 multiplicity adjustment already built into DSR. No additional correction needed at portfolio level if each constituent already passed the multiplicity-DSR gate.

**Alternative:** Fisher's method for combining p-values from individual strategy DSR gates.

#### Failure Modes (Level 3)

| Failure Mode | Condition | Result |
|---|---|---|
| FM-1 | Portfolio Sharpe < 0 (negative expectation) | Portfolio fails statistical validation |
| FM-2 | Portfolio volatility > 2× average strategy volatility | High risk concentration |
| FM-3 | Max drawdown > 30% (or configured limit) | Portfolio fails risk threshold |
| FM-4 | Sortino ratio < 1.0 | Poor risk-adjusted returns |
| FM-5 | Portfolio returns correlate > 0.8 with single strategy | Lack of diversification benefit |

#### Acceptance Criteria (Level 3)

| Criterion | Threshold | Verification |
|---|---|---|
| AC-3.1 | Portfolio Sharpe > 0 | Positive expectation |
| AC-3.2 | Portfolio annual vol < configured limit | Risk tolerance |
| AC-3.3 | Max drawdown < configured limit (e.g., 20%) | Capital preservation |
| AC-3.4 | Sortino ratio > 1.0 | Risk-adjusted returns |
| AC-3.5 | Diversification benefit: σ_portfolio < Σ(weight_i * σ_i) | True diversification |

---

### 4.4 Validation Level 4 — Governance Validation

#### Purpose
Validate audit trail, approval integrity, version consistency, stale evidence detection.

#### Input Data

| Data Element | Source | Verification |
|---|---|---|
| `approval_timestamp` | PortfolioMembership / StrategyVersion | Must be >= strategy creation |
| `approved_by` | User FK | Valid user in system |
| `validated_at` | BacktestResult / PortfolioMembership | Must be after version creation |
| `evidence_retention_confirmation` | Archive action | Explicit confirmation recorded |
| `stale_evidence_threshold` | 90 days (configurable) | Days since last validation |

#### Mathematical Operations

**1. Stale Evidence Detection**

```
stale = (current_date - validated_at).days > stale_evidence_threshold
IF stale:
    RETURN WARNING — evidence may be outdated
ELSE:
    RETURN OK — evidence current
```

**2. Approval Integrity Check**

```
IF approved_by is None AND status != DRAFT:
    RETURN FAIL — approved strategy without approver
ELSE IF approved_by is not None AND status == DRAFT:
    RETURN FAIL — DRAFT strategy has approval (illogical)
ELSE:
    RETURN PASS — approval integrity OK
```

**3. Version Consistency Check**

```
FOR each strategy in portfolio:
    IF strategy.version is None:
        RETURN WARNING — strategy not bound to version
    IF strategy.version.dsr_at_version is None:
        RETURN FAIL — DSR not recorded at version time
    IF current_dsr != strategy.version.dsr_at_version AND
       current_effective_dsr() is not None:
        RETURN WARNING — DSR drift detected (investigate)
    ELSE:
        CONTINUE — version binding intact
```

**3. Audit Trail Completeness**

```
REQUIRED_records = [strategy_creation, version_promotions, 
                    approvals, portfolio_construction, validations]
ACTUAL_records = query audit_trail for strategy/portfolio
IF missing_records ⊈ ACTUAL_records:
    RETURN FAIL — incomplete audit trail
ELSE:
    RETURN PASS — audit trail complete
```

#### Failure Modes (Level 4)

| Failure Mode | Condition | Result |
|---|---|---|
| FM-1 | No approval record for approved strategy | Governance failure |
| FM-2 | Validated_at before version creation | Temporal impossibility |
| FM-3 | Stale evidence > 90 days without re-validation | Quality degradation |
| FM-4 | Version binding broken (version=None) | Orphaned result |
| FM-5 | Audit trail incomplete (missing records) | Compliance failure |

#### Acceptance Criteria (Level 4)

| Criterion | Threshold | Verification |
|---|---|---|
| AC-4.1 | All approved strategies have approval record | Governance |
| AC-4.2 | All validated strategies have validated_at after version creation | Temporal integrity |
| AC-4.3 | No stale evidence without re-validation | Quality |
| AC-4.4 | All strategies bound to version (version != None) | Data integrity |
| AC-4.5 | Audit trail complete for all state transitions | Compliance |

---

### 4.5 Multiple Testing & Selection Bias Controls

#### The Problem

When selecting portfolio from M strategies, running N individual DSR gates inflates Type I error probability.

**Example:** If testing 6 strategies at α=0.05 each, family-wise error rate = 1 - (1-0.05)^6 ≈ 0.265 (26.5% chance of at least one false positive).

#### Controls Built Into P13 Framework

| Control | Implementation | Effect |
|---|---|---|
| **Multiplicity N=776** | Already in DSR calculation | Guards against overfitting per strategy |
| **Fail-closed effective_dsr()** | Returns None if trials != 776 | No gate evasion |
| **Threshold 0.9500** | Configured minimum | Fixed baseline |
| **1/1839 approved** | Real-world ratio | Empirical rate |

#### Additional Portfolio-Level Controls

| Control | Implementation | When Applied |
|---|---|---|
| **Bonferroni-style adjustment** | `adjusted_dsr = dsr - (0.05 / N_strategies)` | Optional; conservative |
| **Pre-specified universe** | Fixed strategy list; no retroactive addition | At portfolio creation |
| **Minimum evidence age** | Strategies must be ≥ 30 days old | New portfolio creation |
| **Maximum age of backtest** | Backtest data ≤ 180 days old | Data freshness |
| **No look-ahead** | Walk-forward: in-sample ≠ out-of-sample | Design principle |

#### Selection Bias Prevention

| Bias Type | Prevention |
|---|---|
| Survivorship bias | Include all strategies; no filtering by survival |
| Look-ahead bias | Walk-forward validation; separate in/out-of-sample |
| Selection bias | Pre-specified selection criteria; no retroactive add |
| Overfitting | DSR multiplicity N=776 guards per strategy |
| Data snooping | Multiple testing correction at portfolio level |

---

### 4.6 Bias Controls Summary Table

| Bias | Built-In Guard | Additional Control | Phase B Implementation |
|---|---|---|---|
| Survivorship bias | N/A (all strategies included) | Pre-specified universe | ✅ Yes — fixed strategy list |
| Look-ahead bias | Walk-forward design | Separate in/out-of-sample | ✅ Yes — walk-forward lifecycle |
| Selection bias | Pre-existing strategies | Fixed selection criteria | ✅ Yes — at portfolio creation |
| Overfitting | DSR multiplicity N=776 | Additional multiplicity at portfolio | ⚠️ Optional — use conservatively |
| Data snooping | Individual DSR gate fail-closed | Multiple testing correction | ⚠️ Optional — Bonferroni if needed |
| Regression to mean | Not explicitly guarded | Long-term performance tracking | ⚠️ Deferred — Phase C |

---

### 4.7 Quantitative Validation Design Summary

| Level | Focus | Key Metric | Threshold | Status |
|---|---|---|---|---|
| **L1** | Individual DSR gate | `effective_dsr()` | 0.9682 > 0.9500 | ✅ Verified |
| **L2** | Portfolio composition | Weight bounds, correlation, HHI | As configured | ⚠️ New |
| **L3** | Portfolio statistics | Sharpe, vol, drawdown, Sortino | As configured | ⚠️ New |
| **L4** | Governance | Audit trail, approval, version consistency | Complete trail | ⚠️ New |

**Key Principle:** L1 is **non-negotiable** — built on verified P13 mathematics. L2-L4 are **configurable** — operator sets thresholds and constraints.

**Fail-Closed Guarantee:** If any constituent strategy has `effective_dsr() = None` (trials != 776), the entire portfolio fails at L1 regardless of L2-L3-L4 results.

**No New Mathematics:** All quantitative procedures reuse existing DSR, Sharpe, volatility, drawdown calculations. No new RCE or NP-hard optimization introduced in Phase B.

---

## NEXT: Phase B Implementation Roadmap (nautilus-phase-b-implementation-roadmap.md)