# Capital Manager - Zerodha Wallet-Style Portfolio Management

The `capital_manager.py` script provides wallet-like management of your trading capital, similar to Zerodha's wallet balance system. It allows you to:

- **Add capital** (top-up deposits)
- **Remove capital** (withdraw profits or funds)
- **Set capital** (manual reconciliation)
- **View balance** (current cash, invested amount, total value)
- **Track history** (transaction audit trail)

## Features

✅ **Multiple operations**: Add, remove, and set capital  
✅ **Safety checks**: Prevents withdrawals exceeding available cash  
✅ **Transaction logging**: Complete audit trail with timestamps  
✅ **Peak tracking**: Records highest portfolio value  
✅ **Margin tracking**: Shows how much capital is deployed vs cash available  
✅ **Zerodha-style display**: Familiar wallet balance format  

---

## Installation

The script is already integrated into your portfolio system. No additional dependencies required.

```bash
cd /workspaces/Stock2026
```

---

## Usage

### 1. View Current Balance

Shows your current wallet balance (like Zerodha):

```bash
python3 portfolio/capital_manager.py status
```

**Output:**
```
============================================================
  PORTFOLIO BALANCE (Zerodha Wallet Style)
============================================================

  Cash Available    : ₹   25,000.00
  Invested (Margin) : ₹        5,000.00 (20.0%)
  ──────────────────────────────────────────────────────────
  Total Value       : ₹   30,000.00
  Peak Value        : ₹   32,000.00

  Open Positions    : 3
============================================================
```

**Interpretation:**
- **Cash Available**: Liquid money in your wallet (ready to trade)
- **Invested (Margin)**: Money currently deployed in open positions
- **Total Value**: Cash + Invested (your total portfolio value)
- **Peak Value**: Highest value your portfolio has reached (for drawdown tracking)
- **Open Positions**: Number of active trades

---

### 2. Add Capital (Top-up)

Deposit additional capital into your trading account:

```bash
python3 portfolio/capital_manager.py add <amount> [reason]
```

**Examples:**

```bash
# Add ₹10,000 for monthly investment
python3 portfolio/capital_manager.py add 10000 "Monthly investment"

# Add ₹5,000 (with default reason)
python3 portfolio/capital_manager.py add 5000
```

**Output:**
```
✓ Added ₹10,000.00. New balance: ₹35,000.00
  Type  : ADD_CAPITAL
  Time  : 2026-06-13 09:53:18
  Reason: Monthly investment
```

---

### 3. Remove Capital (Withdraw)

Withdraw available cash from your account (requires sufficient cash available):

```bash
python3 portfolio/capital_manager.py remove <amount> [reason]
```

**Examples:**

```bash
# Withdraw ₹3,000 from profits
python3 portfolio/capital_manager.py remove 3000 "Profit withdrawal"

# Withdraw ₹2,500 (with default reason)
python3 portfolio/capital_manager.py remove 2500
```

**Output (Success):**
```
✓ Withdrawn ₹3,000.00. Remaining balance: ₹32,000.00
  Type  : REMOVE_CAPITAL
  Time  : 2026-06-13 09:53:18
  Reason: Profit withdrawal
```

**Output (Error - Insufficient Cash):**
```
❌ Insufficient cash. Available: ₹5,000.00, Requested: ₹50,000.00
  Available : ₹5,000.00
  Requested : ₹50,000.00
  Shortfall : ₹45,000.00
```

---

### 4. Set Capital (Reconciliation)

Manually set your total capital to a specific amount (useful for reconciliation with actual bank balance):

```bash
python3 portfolio/capital_manager.py set <amount> [reason]
```

**Examples:**

```bash
# Reconcile to actual bank balance
python3 portfolio/capital_manager.py set 50000 "Bank reconciliation"

# Update after a bonus
python3 portfolio/capital_manager.py set 75000 "Annual bonus deposit"
```

**Output:**
```
✓ Capital adjusted from ₹25,000.00 to ₹50,000.00
  Type  : SET_CAPITAL
  Time  : 2026-06-13 09:53:26
  Reason: Bank reconciliation
```

---

### 5. View Transaction History

See all capital management transactions with timestamps and amounts:

```bash
python3 portfolio/capital_manager.py history [days]
```

**Examples:**

```bash
# View last 30 days (default)
python3 portfolio/capital_manager.py history

# View last 90 days
python3 portfolio/capital_manager.py history 90

# View everything (since you started)
python3 portfolio/capital_manager.py history 365
```

**Output:**
```
Capital Transaction History (Last 30 days):
================================================================================
Type                  Amount     Previous          New Timestamp           
================================================================================
SET_CAPITAL     ₹ 25,000.00 ₹ 12,000.00 ₹ 37,000.00 2026-06-13 09:53:26 
REMOVE_CAPITAL  ₹  3,000.00 ₹ 15,000.00 ₹ 12,000.00 2026-06-13 09:53:18 
ADD_CAPITAL     ₹ 10,000.00 ₹  5,000.00 ₹ 15,000.00 2026-06-13 09:53:18 
================================================================================
```

---

## Python API (For Integration)

You can also use the script's functions directly in your code:

```python
from portfolio.capital_manager import (
    add_capital,
    remove_capital,
    set_capital,
    get_portfolio_value,
    get_capital_history,
    display_balance
)

# Get current portfolio stats
stats = get_portfolio_value(load_portfolio())
print(f"Available cash: ₹{stats['cash']:,.2f}")
print(f"Total value: ₹{stats['total_value']:,.2f}")

# Add capital programmatically
result = add_capital(5000, "Monthly investment")
if result["status"] == "success":
    print(f"✓ {result['message']}")
else:
    print(f"✗ Error: {result['message']}")

# Remove capital
result = remove_capital(2000, "Withdrawal")
if result["status"] == "error":
    print(f"Cannot withdraw: {result['message']}")

# Display balance like Zerodha
display_balance()
```

---

## Data Storage

All transactions and portfolio state are stored in JSON files:

```
portfolio/
├── portfolio.json              # Current portfolio state (cash, invested, positions)
└── capital_history.json        # Transaction audit trail
```

### portfolio.json Structure
```json
{
  "cash": 25000.00,
  "total_invested": 5000.00,
  "peak_value": 32000.00,
  "positions": { ... },
  "created_at": "2026-06-01 10:00",
  "last_updated": "2026-06-13 09:53:26"
}
```

### capital_history.json Structure
```json
[
  {
    "type": "ADD_CAPITAL",
    "amount": 10000.00,
    "reason": "Monthly investment",
    "timestamp": "2026-06-13 09:53:18",
    "previous_balance": 5000.00,
    "new_balance": 15000.00
  },
  ...
]
```

---

## Workflow Examples

### Example 1: Monthly Dollar-Cost Averaging

```bash
# First of every month: deposit ₹10,000
python3 portfolio/capital_manager.py add 10000 "June monthly DCA"

# Check current balance
python3 portfolio/capital_manager.py status
```

### Example 2: Profit Extraction

```bash
# Made ₹5,000 profit on a trade? Withdraw it
python3 portfolio/capital_manager.py remove 5000 "Profit from SBIN trade"

# Verify remaining balance
python3 portfolio/capital_manager.py status
```

### Example 3: End-of-Month Reconciliation

```bash
# Check your bank account → ₹42,500
# Reconcile portfolio to match
python3 portfolio/capital_manager.py set 42500 "Monthly bank reconciliation"

# Verify
python3 portfolio/capital_manager.py status
```

### Example 4: Audit Trail

```bash
# Review all transactions over 3 months
python3 portfolio/capital_manager.py history 90

# Export for tax reporting
python3 portfolio/capital_manager.py history 365 > my_transactions.txt
```

---

## Safety Features

✅ **Prevents over-withdrawal**: Won't let you withdraw more cash than available  
✅ **Transaction logging**: Every operation is recorded with timestamp  
✅ **Peak tracking**: Records highest value for performance analysis  
✅ **Reason tracking**: Know why each transaction happened  
✅ **Audit trail**: Complete history for tax/compliance purposes  

---

## Integration with main.py

The capital manager is designed to work alongside your trading system. Your `main.py` trading engine will:

1. Read current capital from `portfolio.json`
2. Size positions based on available cash
3. Update `total_invested` when executing trades
4. Your capital management operations don't interfere with live trading

---

## Troubleshooting

**Q: Can I withdraw if I have positions?**  
A: Yes, but only the available cash. Invested capital in open positions cannot be withdrawn without closing the trades first.

**Q: What if I withdraw more than available?**  
A: The script will reject it and show you the shortfall. No partial withdrawals.

**Q: Can I manually edit portfolio.json?**  
A: Not recommended. Use `set_capital()` for reconciliation instead. Manual edits could corrupt transaction history.

**Q: How do I backup my transaction history?**  
A: Copy the `capital_history.json` file to a safe location.

---

## Related Files

- [portfolio.py](portfolio.py) - Core portfolio state management
- [config.py](../config.py) - Configuration (TOTAL_CAPITAL, PORTFOLIO_FILE)
- [ROLLBACK_SUMMARY.md](../ROLLBACK_SUMMARY.md) - Strategy regression analysis

---

**Last Updated**: 2026-06-13  
**Version**: 1.0  
**Status**: ✅ Production Ready
