# Capital Manager - Quick Reference Card

## CLI Commands

### View Balance (Zerodha Style)
```bash
python3 portfolio/capital_manager.py status
```
Shows: Cash available, Invested (margin), Total value, Peak value, Open positions

---

### Add Capital (Top-up Funds)
```bash
python3 portfolio/capital_manager.py add 10000 "Monthly investment"
```
- Amount required: ✓
- Reason optional: ✓ (default: "Top-up")
- Restrictions: None (can add any amount)

---

### Remove Capital (Withdraw Funds)
```bash
python3 portfolio/capital_manager.py remove 5000 "Profit withdrawal"
```
- Amount required: ✓
- Reason optional: ✓ (default: "Withdrawal")
- Restrictions: Cannot exceed available cash
- Error handling: Returns shortfall if insufficient

---

### Set Capital (Reconciliation)
```bash
python3 portfolio/capital_manager.py set 75000 "Bank reconciliation"
```
- Amount required: ✓
- Reason optional: ✓ (default: "Manual correction")
- Restrictions: Adjusted cash cannot be negative
- Use case: Match with actual bank balance

---

### View Transaction History
```bash
python3 portfolio/capital_manager.py history 30        # Last 30 days (default)
python3 portfolio/capital_manager.py history 90        # Last 90 days
python3 portfolio/capital_manager.py history 365       # Last year
```
Shows: Type, Amount, Previous balance, New balance, Timestamp

---

## Python API (In Your Code)

### Get Current Balance
```python
from portfolio.capital_manager import get_portfolio_value
from portfolio.portfolio import load_portfolio

portfolio = load_portfolio()
stats = get_portfolio_value(portfolio)

print(stats['cash'])           # ₹50,000
print(stats['invested'])       # ₹5,000
print(stats['total_value'])    # ₹55,000
print(stats['peak_value'])     # ₹60,000
print(stats['margin_used_pct'])  # 9.09
```

### Add Capital
```python
from portfolio.capital_manager import add_capital

result = add_capital(10000, "Monthly investment")
if result["status"] == "success":
    print(result["message"])  # ✓ Added ₹10,000...
else:
    print(result["message"])
```

### Remove Capital
```python
from portfolio.capital_manager import remove_capital

result = remove_capital(5000, "Profit withdrawal")
if result["status"] == "success":
    print(result["message"])
else:
    print(f"Error: {result['message']}")
    print(f"Shortfall: ₹{result['shortfall']}")
```

### Set Capital
```python
from portfolio.capital_manager import set_capital

result = set_capital(100000, "Reconciliation")
if result["status"] == "success":
    print(result["message"])
else:
    print(result["message"])
```

### View History
```python
from portfolio.capital_manager import get_capital_history

transactions = get_capital_history(days=30)
for t in transactions:
    print(f"{t['type']:15} {t['amount']:>10} {t['reason']}")
```

### Display Balance (Zerodha Format)
```python
from portfolio.capital_manager import display_balance

display_balance()
```

---

## Common Workflows

### Monthly DCA (Dollar-Cost Averaging)
```bash
# First of every month
python3 portfolio/capital_manager.py add 5000 "June 2026 DCA"
python3 portfolio/capital_manager.py add 5000 "July 2026 DCA"
python3 portfolio/capital_manager.py add 5000 "August 2026 DCA"
```

### Profit Taking
```bash
# After profitable trade closes
python3 portfolio/capital_manager.py remove 2000 "Profit from SBIN-TCS arbitrage"
```

### Month-End Reconciliation
```bash
# Check bank balance: ₹87,500
# Reconcile portfolio:
python3 portfolio/capital_manager.py set 87500 "Monthly reconciliation"

# Verify:
python3 portfolio/capital_manager.py status
```

### Tax Report Export
```bash
# Save transaction history for taxes
python3 portfolio/capital_manager.py history 365 > tax_transactions_2026.txt
```

---

## Data Files

| File | Purpose |
|------|---------|
| `portfolio/portfolio.json` | Current portfolio state |
| `portfolio/capital_history.json` | Transaction audit trail |

---

## Safety Features

✅ Prevents over-withdrawal  
✅ Full transaction logging  
✅ Peak value tracking  
✅ Reason tracking for each operation  
✅ Audit trail with timestamps  
✅ No forced position liquidation  

---

## Error Handling

```bash
# Insufficient cash
$ python3 portfolio/capital_manager.py remove 100000
❌ Insufficient cash. Available: ₹50,000.00, Requested: ₹100,000.00
   Shortfall : ₹50,000.00

# Invalid amount
$ python3 portfolio/capital_manager.py add -5000
Error: Amount must be positive. Got: -5000

# Help/Usage
$ python3 portfolio/capital_manager.py
(shows all commands and examples)
```

---

## Integration with main.py

The capital manager **does not** interfere with live trading:

1. Trading engine reads current cash from `portfolio.json`
2. Positions are sized based on available cash
3. When you `add` or `remove` capital, cash value updates
4. Position sizing automatically adapts to new capital
5. Transaction history stays separate from trade logs

---

## Version Info

- **Created**: 2026-06-13
- **Status**: ✅ Production Ready
- **Last Updated**: 2026-06-13
- **Python Version**: 3.8+

---

See [CAPITAL_MANAGER_README.md](CAPITAL_MANAGER_README.md) for complete documentation.
