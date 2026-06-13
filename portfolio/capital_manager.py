# =============================================================================
# portfolio/capital_manager.py — Manage invested capital (wallet-like operations)
#
# Provides utilities to add (top-up) or remove (withdraw) capital from the
# portfolio, similar to Zerodha wallet balance management.
# =============================================================================

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import json
from datetime import datetime
from portfolio.portfolio import load_portfolio, save_portfolio
from config import PORTFOLIO_FILE


def get_portfolio_value(portfolio: dict) -> dict:
    """
    Calculate total portfolio value, invested amount, and available cash.
    
    Returns:
        dict with keys:
            - cash: available cash in wallet
            - invested: total value of open positions (cost basis)
            - total_value: cash + invested
            - peak_value: highest portfolio value ever recorded
            - num_positions: number of open positions
            - margin_used_pct: percentage of capital that is invested
    """
    cash = portfolio.get("cash", 0.0)
    invested = portfolio.get("total_invested", 0.0)
    total_value = cash + invested
    peak_value = portfolio.get("peak_value", total_value)
    num_positions = len(portfolio.get("positions", {}))
    
    margin_used_pct = (invested / total_value * 100) if total_value > 0 else 0
    
    return {
        "cash": round(cash, 2),
        "invested": round(invested, 2),
        "total_value": round(total_value, 2),
        "peak_value": round(peak_value, 2),
        "num_positions": num_positions,
        "margin_used_pct": round(margin_used_pct, 2),
    }


def add_capital(amount: float, reason: str = "Top-up") -> dict:
    """
    Add capital to the portfolio (like a Zerodha wallet deposit).
    
    Args:
        amount: Amount to add (in ₹)
        reason: Reason for deposit (default: "Top-up")
    
    Returns:
        dict with updated portfolio status and transaction details
    """
    if amount <= 0:
        return {
            "status": "error",
            "message": f"Amount must be positive. Got: {amount}",
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
    
    portfolio = load_portfolio()
    
    portfolio["cash"] += amount
    
    # Update peak_value if new total exceeds previous peak
    new_total = get_portfolio_value(portfolio)["total_value"]
    if new_total > portfolio.get("peak_value", 0):
        portfolio["peak_value"] = new_total
    
    save_portfolio(portfolio)
    
    # Log transaction
    transaction = {
        "type": "ADD_CAPITAL",
        "amount": amount,
        "reason": reason,
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "previous_balance": round(new_total - amount, 2),
        "new_balance": round(new_total, 2),
    }
    _log_transaction(transaction)
    
    stats = get_portfolio_value(portfolio)
    
    return {
        "status": "success",
        "transaction": transaction,
        "portfolio": stats,
        "message": f"✓ Added ₹{amount:,.2f}. New balance: ₹{stats['total_value']:,.2f}",
    }


def remove_capital(amount: float, reason: str = "Withdrawal") -> dict:
    """
    Remove capital from the portfolio (like a Zerodha wallet withdrawal).
    Only allows withdrawal if sufficient cash is available (no forced liquidation).
    
    Args:
        amount: Amount to withdraw (in ₹)
        reason: Reason for withdrawal (default: "Withdrawal")
    
    Returns:
        dict with transaction details and new portfolio status
    """
    if amount <= 0:
        return {
            "status": "error",
            "message": f"Amount must be positive. Got: {amount}",
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
    
    portfolio = load_portfolio()
    current_cash = portfolio.get("cash", 0.0)
    
    if amount > current_cash:
        return {
            "status": "error",
            "message": f"Insufficient cash. Available: ₹{current_cash:,.2f}, Requested: ₹{amount:,.2f}",
            "available_cash": round(current_cash, 2),
            "requested_amount": round(amount, 2),
            "shortfall": round(amount - current_cash, 2),
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
    
    previous_cash = current_cash
    portfolio["cash"] -= amount
    
    save_portfolio(portfolio)
    
    # Log transaction
    transaction = {
        "type": "REMOVE_CAPITAL",
        "amount": amount,
        "reason": reason,
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "previous_balance": round(previous_cash, 2),
        "new_balance": round(portfolio["cash"], 2),
    }
    _log_transaction(transaction)
    
    stats = get_portfolio_value(portfolio)
    
    return {
        "status": "success",
        "transaction": transaction,
        "portfolio": stats,
        "message": f"✓ Withdrawn ₹{amount:,.2f}. Remaining balance: ₹{stats['total_value']:,.2f}",
    }


def set_capital(amount: float, reason: str = "Manual correction") -> dict:
    """
    Manually set the capital to a specific amount (useful for reconciliation).
    
    Args:
        amount: New total capital amount (in ₹)
        reason: Reason for adjustment (default: "Manual correction")
    
    Returns:
        dict with adjustment details and new portfolio status
    """
    if amount < 0:
        return {
            "status": "error",
            "message": f"Amount cannot be negative. Got: {amount}",
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
    
    portfolio = load_portfolio()
    stats_before = get_portfolio_value(portfolio)
    current_total = stats_before["total_value"]
    
    # Calculate adjustment to cash (since invested amount is fixed)
    delta = amount - current_total
    new_cash = portfolio["cash"] + delta
    
    if new_cash < 0:
        return {
            "status": "error",
            "message": f"Cannot set total capital to {amount} (would require cash = ₹{new_cash:,.2f}, which is negative)",
            "current_total": stats_before["total_value"],
            "current_invested": stats_before["invested"],
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
    
    portfolio["cash"] = new_cash
    
    # Update peak_value if new total exceeds previous peak
    if amount > portfolio.get("peak_value", 0):
        portfolio["peak_value"] = amount
    
    save_portfolio(portfolio)
    
    # Log transaction
    transaction = {
        "type": "SET_CAPITAL",
        "amount": amount,
        "delta": round(delta, 2),
        "reason": reason,
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "previous_balance": round(current_total, 2),
        "new_balance": round(amount, 2),
    }
    _log_transaction(transaction)
    
    stats = get_portfolio_value(portfolio)
    
    return {
        "status": "success",
        "transaction": transaction,
        "portfolio": stats,
        "message": f"✓ Capital adjusted from ₹{current_total:,.2f} to ₹{amount:,.2f}",
    }


def get_capital_history(days: int = 30) -> list:
    """
    Get transaction history for capital management operations.
    
    Args:
        days: Number of days to look back (default: 30)
    
    Returns:
        list of transactions (most recent first)
    """
    history_file = os.path.join(
        os.path.dirname(PORTFOLIO_FILE), "capital_history.json"
    )
    
    if not os.path.exists(history_file):
        return []
    
    with open(history_file, "r") as f:
        transactions = json.load(f)
    
    # Filter by date if needed
    cutoff_date = datetime.now().timestamp() - (days * 86400)
    filtered = [
        t for t in transactions 
        if datetime.strptime(t["timestamp"], "%Y-%m-%d %H:%M:%S").timestamp() >= cutoff_date
    ]
    
    return sorted(filtered, key=lambda x: x["timestamp"], reverse=True)


def _log_transaction(transaction: dict) -> None:
    """Internal: Log capital transaction to history file."""
    history_file = os.path.join(
        os.path.dirname(PORTFOLIO_FILE), "capital_history.json"
    )
    
    os.makedirs(os.path.dirname(history_file), exist_ok=True)
    
    transactions = []
    if os.path.exists(history_file):
        with open(history_file, "r") as f:
            transactions = json.load(f)
    
    transactions.append(transaction)
    
    with open(history_file, "w") as f:
        json.dump(transactions, f, indent=2)


def display_balance() -> None:
    """Display current portfolio balance and position summary."""
    portfolio = load_portfolio()
    stats = get_portfolio_value(portfolio)
    
    print("\n" + "=" * 60)
    print("  PORTFOLIO BALANCE (Zerodha Wallet Style)")
    print("=" * 60)
    print(f"\n  Cash Available    : ₹{stats['cash']:>12,.2f}")
    print(f"  Invested (Margin) : ₹{stats['invested']:>12,.2f} ({stats['margin_used_pct']}%)")
    print(f"  ─" * 30)
    print(f"  Total Value       : ₹{stats['total_value']:>12,.2f}")
    print(f"  Peak Value        : ₹{stats['peak_value']:>12,.2f}")
    print(f"\n  Open Positions    : {stats['num_positions']}")
    print("=" * 60 + "\n")


# =============================================================================
# CLI Interface
# =============================================================================

if __name__ == "__main__":
    import sys
    
    def show_usage():
        print("""
Usage: python3 capital_manager.py <command> [args]

Commands:
  status                           Show current balance and positions
  add <amount> [reason]            Add capital to portfolio
  remove <amount> [reason]         Withdraw capital from portfolio
  set <amount> [reason]            Manually set total capital
  history [days]                   Show capital transaction history (default: 30 days)

Examples:
  python3 capital_manager.py status
  python3 capital_manager.py add 5000 "Monthly deposit"
  python3 capital_manager.py remove 2000 "Profit withdrawal"
  python3 capital_manager.py set 25000 "Reconciliation"
  python3 capital_manager.py history 60
        """)
    
    if len(sys.argv) < 2:
        show_usage()
        sys.exit(1)
    
    command = sys.argv[1]
    
    if command == "status":
        display_balance()
    
    elif command == "add":
        if len(sys.argv) < 3:
            print("Error: 'add' requires amount")
            show_usage()
            sys.exit(1)
        try:
            amount = float(sys.argv[2])
            reason = " ".join(sys.argv[3:]) if len(sys.argv) > 3 else "Top-up"
            result = add_capital(amount, reason)
        except ValueError:
            print(f"Error: Invalid amount '{sys.argv[2]}'")
            sys.exit(1)
        
        print(f"\n{result['message']}")
        print(f"  Type  : {result['transaction']['type']}")
        print(f"  Time  : {result['transaction']['timestamp']}")
        print(f"  Reason: {result['transaction']['reason']}")
        print()
    
    elif command == "remove":
        if len(sys.argv) < 3:
            print("Error: 'remove' requires amount")
            show_usage()
            sys.exit(1)
        try:
            amount = float(sys.argv[2])
            reason = " ".join(sys.argv[3:]) if len(sys.argv) > 3 else "Withdrawal"
            result = remove_capital(amount, reason)
        except ValueError:
            print(f"Error: Invalid amount '{sys.argv[2]}'")
            sys.exit(1)
        
        if result["status"] == "error":
            print(f"\n❌ {result['message']}")
            print(f"  Available : ₹{result.get('available_cash', 0):,.2f}")
            print(f"  Requested : ₹{result.get('requested_amount', 0):,.2f}")
            if "shortfall" in result:
                print(f"  Shortfall : ₹{result['shortfall']:,.2f}")
            print()
            sys.exit(1)
        
        print(f"\n{result['message']}")
        print(f"  Type  : {result['transaction']['type']}")
        print(f"  Time  : {result['transaction']['timestamp']}")
        print(f"  Reason: {result['transaction']['reason']}")
        print()
    
    elif command == "set":
        if len(sys.argv) < 3:
            print("Error: 'set' requires amount")
            show_usage()
            sys.exit(1)
        try:
            amount = float(sys.argv[2])
            reason = " ".join(sys.argv[3:]) if len(sys.argv) > 3 else "Manual correction"
            result = set_capital(amount, reason)
        except ValueError:
            print(f"Error: Invalid amount '{sys.argv[2]}'")
            sys.exit(1)
        
        if result["status"] == "error":
            print(f"\n❌ {result['message']}")
            print()
            sys.exit(1)
        
        print(f"\n{result['message']}")
        print(f"  Type  : {result['transaction']['type']}")
        print(f"  Time  : {result['transaction']['timestamp']}")
        print(f"  Reason: {result['transaction']['reason']}")
        print()
    
    elif command == "history":
        days = 30
        if len(sys.argv) > 2:
            try:
                days = int(sys.argv[2])
            except ValueError:
                print(f"Error: Invalid days '{sys.argv[2]}'")
                sys.exit(1)
        
        transactions = get_capital_history(days)
        
        if not transactions:
            print(f"\nNo transactions in last {days} days.\n")
            sys.exit(0)
        
        print(f"\nCapital Transaction History (Last {days} days):")
        print("=" * 80)
        print(f"{'Type':<15} {'Amount':>12} {'Previous':>12} {'New':>12} {'Timestamp':<20}")
        print("=" * 80)
        
        for t in transactions:
            print(
                f"{t['type']:<15} "
                f"₹{t['amount']:>10,.2f} "
                f"₹{t.get('previous_balance', 0):>10,.2f} "
                f"₹{t.get('new_balance', 0):>10,.2f} "
                f"{t['timestamp']:<20}"
            )
        
        print("=" * 80)
        print()
    
    else:
        print(f"Unknown command: {command}")
        show_usage()
        sys.exit(1)
