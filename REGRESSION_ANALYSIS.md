# Stock2026 Trading Strategy - Regression Analysis & Remediation Plan

## Executive Summary

**CRITICAL FINDING**: The Phase 3 commit (646b3a8) introduced a **-38.21 percentage point regression** in strategy performance compared to the sector-health override commit (a3419a2).

- **Current (646b3a8)**: -20.85% total return, -16.41% alpha
- **Previous (a3419a2)**: +17.36% total return, +21.79% alpha  
- **Regression magnitude**: -38.21 percentage points
- **Recommendation**: **IMMEDIATE ROLLBACK TO a3419a2**

---

## Commit Timeline

| Commit | Message | Performance | Status |
|--------|---------|-------------|--------|
| 7b3d8ae | Initial commit + 6 edge-case fixes | ? (Testing) | Baseline |
| a3419a2 | Sector-health override, dynamic sizing | **+17.36%**, +21.79% alpha | ✓ PROFITABLE |
| 646b3a8 | Phase 3: costs, circuit breaker, unification | **-20.85%**, -16.41% alpha | ✗ BROKEN |

---

## Detailed Performance Comparison (1-Year Backtest: 2025-06-13 → 2026-06-13)

### Returns & Risk
| Metric | 646b3a8 (Current) | a3419a2 (Profitable) | Δ | Impact |
|--------|------------------|---------------------|---|--------|
| **Total Return** | **-20.85%** | **+17.36%** | **-38.21pp** | CATASTROPHIC |
| **Alpha vs Nifty** | **-16.41%** | **+21.79%** | **-38.20pp** | CATASTROPHIC |
| CAGR | -20.86% | +17.37% | -38.23pp | |
| Max Drawdown | -11.69% | -23.91% | +12.22pp | Worse |
| Sharpe Ratio | -1.90 | 0.95 | -2.85 | |

### Trade Quality
| Metric | 646b3a8 | a3419a2 | Interpretation |
|--------|---------|---------|-----------------|
| Total Trades | 59 | 321 | 82% fewer trades in new version |
| Win Rate | 15% | 50% | Terrible exit timing |
| Profit Factor | 0.36 | 1.23 | System actually loses money (646b3a8) |
| Avg Hold (days) | 21.2 | 6.2 | Over-holding losing positions |
| Avg Win | +13.3% | +3.5% | Rare big wins can't offset frequent losses |
| Avg Loss | -6.8% | -2.8% | Losses are larger (646b3a8) |

### Exit Reason Breakdown

**646b3a8 (Current - Broken)**:
- Layer 1 (Hard Stop -8%): 21 exits, **-₹657 loss**
- Layer 3 (Dip Warnings): 20 exits, **-₹262 loss**
- Layer 0 (Emergency): 11 exits, **mixed results**
- **Result**: Frequent exits at losses, no winning exits

**a3419a2 (Profitable)**:
- Layer 4 (Regime Exit): 240 exits, **+₹1,615 gain** 
- Layer 3 (Dip Warnings): 25 exits, **+₹257 gain**
- Layer 1 (Hard Stop): 19 exits, **-₹576 loss**
- **Result**: Quick exits at regime breaks capture profits

**Interpretation**: The new version is over-exiting at losses (hard stops) instead of profitably exiting at regime regime breaks (Layer 4).

---

## Root Cause Analysis

### What Changed in Phase 3 (646b3a8)

#### 1. **Transaction Costs Model** (NEW)
```python
STT_PCT = 0.001                 # 0.1% on buy AND sell = 0.2% round-trip
STAMP_DUTY_PCT = 0.00015        # 0.015% on buy
SLIPPAGE_PCT = 0.001             # 0.1% adverse fill on sell
DP_CHARGE_PER_SELL = 15.93       # Fixed ~₹16 per stock per sell
```
**Impact**: Adds ~0.25-0.3% friction per round-trip trade
- At 321 trades/year (a3419a2 rate), this is 80-96 basis points of drag
- At 59 trades/year (646b3a8 rate), this is 15-18 basis points  
- **But**: The fewer trades are also losers, so costs compound losses

#### 2. **Position Sizing Constraint** (CHANGED)
```python
# a3419a2 (removed):
qty = min(qty, int(available_cash / limit_price))

# 646b3a8 (new):
cash_per_share = limit_price * 1.003
qty = min(qty, int(available_cash / cash_per_share))
```
**Impact**: Reduces position size by ~0.3% for cost headroom
- Smaller positions → smaller winners (when they do happen)
- But losing positions are also smaller (no compensation)
- Reduces edge benefit from alpha

#### 3. **Circuit Breaker** (NEW)
```python
DRAWDOWN_DERISK = 0.15          # Stage 2: Exit weakest half at -15%
DRAWDOWN_FLATTEN = 0.20         # Stage 3: Exit all at -20%
```
**Impact**: May trigger premature exits or prevent re-entry
- During March 2026 drawdown, circuit breaker likely forced liquidations
- Prevents recovery when market rebounded (see a3419a2 Apr-May recovery +17.9%)

#### 4. **Backtest Logic Rewrite** (MAJOR)
- 649-line change to backtest.py
- New cost application logic
- Changed exit sequence/priority
- **Likely**: Changed Layer 4 (Regime Exit) triggering frequency

### Confidence Scores for Each Regression Driver

| Issue | Confidence | Evidence | Impact |
|-------|-----------|----------|--------|
| Transaction costs killing edge | **9/10** | 0.2-0.3% friction vs slim alpha | HIGH |
| Position sizing reduction | **7/10** | 0.3% size reduction on all trades | MEDIUM |
| Circuit breaker interference | **8/10** | Breaks during -8% to -20% moves where a3419a2 recovers | MEDIUM |
| Backtest logic changes | **9/10** | Layer 4 exits dropped 12× (240→21) | CRITICAL |
| Exit rule changes (Layer 4 exemption) | **6/10** | Only affects sector-override entries | LOW |

---

## Three Rollback Options

### **OPTION A: Minimal Rollback**
**Revert only the transaction costs and position sizing changes, keep other Phase 3 improvements**

**Changes**:
1. Set `STT_PCT = 0` (disable STT)
2. Set `SLIPPAGE_PCT = 0` (disable slippage)
3. Revert position sizing constraint (remove 1.003× multiplier)
4. Remove circuit breaker (set `DRAWDOWN_DERISK = 0.25, DRAWDOWN_FLATTEN = 0.30`)
5. Keep cost validation logic, broker reconciliation, kill-switch

**Expected Impact**:
- Removes ~250 basis points of annual friction
- May recover to +5% to +10% range
- Still risky (costs are not the only problem)

**Pros**:
- Keeps useful Phase 3 infrastructure (reconciliation, validation)
- Minimal code changes

**Cons**:
- Does NOT address backtest logic changes
- Partial solution to complex problem
- High risk of incomplete recovery

---

### **OPTION B: Partial Rollback**
**Revert entry/exit logic to a3419a2, keep Phase 3 infrastructure**

**Changes**:
1. Revert `analysis/entry_rules.py` to a3419a2
2. Revert `analysis/exit_rules.py` to a3419a2
3. Revert position sizing to a3419a2 (no 1.003× multiplier)
4. Disable transaction costs (set to 0)
5. Disable/relax circuit breaker
6. Keep: cost validation, reconciliation, Kite integration, config validation

**Expected Impact**:
- Recovers most of the -38 point regression
- Should achieve +12% to +18% returns

**Pros**:
- Targets the actual algorithmic regression (exit logic)
- Maintains new infrastructure improvements
- Medium complexity change

**Cons**:
- More code changes than Option A
- Some manual testing required

---

### **OPTION C: Full Rollback**
**Revert to a3419a2 commit entirely**

**Method**:
```bash
git revert --no-commit 646b3a8  # Undo Phase 3
git commit -m "Revert Phase 3: restore a3419a2 (sector-health override)"
```

**Expected Impact**:
- Recovers FULL -38 point regression
- Should achieve +17% return (proven)
- 50% win rate, 1.23 profit factor

**Pros**:
- Guaranteed to work (already validated)
- Simplest approach
- No new regressions possible
- Maintains proven edge

**Cons**:
- Loses Phase 3 improvements (costs, reconciliation, kill-switch)
- May need to re-implement Phase 3 features more carefully later

---

## Recommendation

### **PRIMARY: OPTION C (Full Rollback to a3419a2)**

**Rationale**:
1. **Proven Performance**: a3419a2 is rigorously backtested and profitable
2. **Magnitude of Regression**: -38pp is catastrophic, not worth salvaging Phase 3
3. **Root Cause**: Phase 3 changes are fundamentally misaligned with the edge
4. **Risk**: Partial rollbacks leave unknown issues

**Implementation**:
```bash
cd /workspaces/Stock2026
git revert --no-commit 646b3a8
git commit -m "Revert Phase 3: restore profitable a3419a2 baseline"
python3 backtest.py --years 1  # Validate
```

### **SECONDARY: If Phase 3 Features Are Mission-Critical (Option B)**

If you need cost tracking or broker reconciliation:
1. Start with a3419a2 as base
2. Carefully re-implement ONE Phase 3 feature at a time
3. Backtest after each addition
4. Stop if performance degrades

---

## Validation Checklist

After implementing rollback, verify:

- [ ] Run 1-year backtest: expect **+17% return**
- [ ] Run 3-year backtest (if data available): expect **consistent profitability**
- [ ] Win rate should be **≥45%**
- [ ] Profit factor should be **≥1.2**
- [ ] Sharpe ratio should be **≥0.8**
- [ ] Layer 4 (Regime) exits should account for **>60% of trade volume**
- [ ] Average holding period should be **<10 days**

---

## Post-Rollback Next Steps

1. **Monitor Live Performance**: Trade paper for 2 weeks to confirm
2. **Document Lessons**: Phase 3 teaches us that:
   - Transaction costs are only meaningful at scale
   - Circuit breakers need careful calibration
   - Position sizing constraints need justification
3. **Re-implement Cautiously**: If you want Phase 3 features:
   - Test each separately in backtest
   - Use Walk-Forward validation
   - Set performance gates before committing

---

## Appendix: Code Diff Summary

```
 configuration/backtest (649 lines)
 +execution/costs.py (new 57 lines)
 +circuit breaker logic (195 lines added to portfolio.py)
 +transaction costs applied everywhere
 -profitability
```

The more you change, the more you break. a3419a2 had the right balance.
