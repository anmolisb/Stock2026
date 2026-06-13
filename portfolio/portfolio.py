# =============================================================================
# portfolio/portfolio.py — Portfolio state management
#
# Tracks all open positions in a JSON file. Handles entry/exit logging,
# trailing stop updates, and portfolio-level metrics.
# =============================================================================

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import json
from datetime import datetime
from config import PORTFOLIO_FILE, TOTAL_CAPITAL, TRAILING_ACTIVATE_PCT, TRAILING_STOP_PCT


def load_portfolio() -> dict:
    """
    Loads portfolio state from JSON file.
    Returns a dict with structure:
    {
        "cash": float,              # Available cash in wallet
        "total_invested": float,    # Money currently in open positions
        "peak_value": float,        # Highest portfolio value ever (for drawdown calc)
        "positions": {
            "SYMBOL": {
                "symbol": str,
                "entry_price": float,
                "entry_date": "YYYY-MM-DD",
                "quantity": int,
                "stop_loss": float,
                "highest_close_since_entry": float,
                "trailing_stop_active": bool,
                "trailing_stop_price": float | None,
                "sector": str,
            }
        }
    }
    """
    os.makedirs(os.path.dirname(PORTFOLIO_FILE), exist_ok=True)

    if not os.path.exists(PORTFOLIO_FILE):
        # First run — create fresh portfolio
        portfolio = {
            "cash": TOTAL_CAPITAL,
            "total_invested": 0.0,
            "peak_value": TOTAL_CAPITAL,
            "positions": {},
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "last_updated": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        save_portfolio(portfolio)
        return portfolio

    with open(PORTFOLIO_FILE, "r") as f:
        return json.load(f)


def save_portfolio(portfolio: dict) -> None:
    """Saves portfolio state to JSON file."""
    os.makedirs(os.path.dirname(PORTFOLIO_FILE), exist_ok=True)
    portfolio["last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    with open(PORTFOLIO_FILE, "w") as f:
        json.dump(portfolio, f, indent=2)


def add_position(
    portfolio: dict,
    symbol: str,
    entry_price: float,
    quantity: int,
    stop_loss: float,
    sector: str = "Unknown",
) -> dict:
    """
    Adds a new position to the portfolio after a buy is executed.
    Deducts cost from available cash.
    """
    cost = entry_price * quantity
    portfolio["positions"][symbol] = {
        "symbol": symbol,
        "entry_price": entry_price,
        "entry_date": datetime.now().strftime("%Y-%m-%d"),
        "quantity": quantity,
        "stop_loss": stop_loss,
        "cost_basis": cost,
        "highest_close_since_entry": entry_price,
        "trailing_stop_active": False,
        "trailing_stop_price": None,
        "sector": sector,
    }
    portfolio["cash"] -= cost
    portfolio["total_invested"] += cost
    return portfolio


def remove_position(
    portfolio: dict,
    symbol: str,
    exit_price: float,
    exit_reason: str,
) -> tuple[dict, dict]:
    """
    Removes a position from the portfolio after a sell is executed.
    Returns updated portfolio and the closed trade summary.
    """
    if symbol not in portfolio["positions"]:
        return portfolio, {}

    pos = portfolio["positions"][symbol]
    quantity = pos["quantity"]
    entry_price = pos["entry_price"]
    proceeds = exit_price * quantity
    pnl = proceeds - pos["cost_basis"]
    pnl_pct = pnl / pos["cost_basis"]

    trade_summary = {
        "symbol": symbol,
        "entry_price": entry_price,
        "exit_price": exit_price,
        "quantity": quantity,
        "entry_date": pos["entry_date"],
        "exit_date": datetime.now().strftime("%Y-%m-%d"),
        "pnl": round(pnl, 2),
        "pnl_pct": round(pnl_pct, 4),
        "exit_reason": exit_reason,
    }

    portfolio["cash"] += proceeds
    portfolio["total_invested"] -= pos["cost_basis"]
    del portfolio["positions"][symbol]

    # Update peak value from TOTAL portfolio value (cash + remaining holdings),
    # not cash alone. Using cash understated the peak whenever other positions
    # were still open, which in turn understated drawdown and could prevent the
    # PORTFOLIO_DRAWDOWN_HALT from ever firing.
    total_value = get_total_value(portfolio, {symbol: exit_price})
    portfolio["peak_value"] = max(portfolio.get("peak_value", 0), total_value)

    return portfolio, trade_summary


def update_trailing_stops(portfolio: dict, current_prices: dict[str, float]) -> dict:
    """
    Updates trailing stop prices for all open positions based on current prices.
    Call this daily after getting latest prices.

    Args:
        portfolio:       Current portfolio dict
        current_prices:  {symbol: current_close_price}
    """
    for symbol, pos in portfolio["positions"].items():
        if symbol not in current_prices:
            continue

        curr = current_prices[symbol]
        entry = pos["entry_price"]
        gain_pct = (curr - entry) / entry

        # Update highest close seen since entry
        if curr > pos.get("highest_close_since_entry", entry):
            pos["highest_close_since_entry"] = curr

        # Activate trailing stop once we're up enough
        if gain_pct >= TRAILING_ACTIVATE_PCT:
            pos["trailing_stop_active"] = True
            new_trail = pos["highest_close_since_entry"] * (1 - TRAILING_STOP_PCT)
            # Trailing stop only moves UP, never down
            old_trail = pos.get("trailing_stop_price") or 0
            pos["trailing_stop_price"] = max(new_trail, old_trail)

    return portfolio


def get_total_value(portfolio: dict, current_prices: dict[str, float] = None) -> float:
    """
    Returns total portfolio value (cash + current market value of all positions).
    If current_prices not provided, uses entry prices.
    """
    total = portfolio["cash"]
    for symbol, pos in portfolio["positions"].items():
        price = (current_prices or {}).get(symbol, pos["entry_price"])
        total += price * pos["quantity"]
    return total


def get_portfolio_drawdown(portfolio: dict, current_prices: dict[str, float] = None) -> float:
    """
    Returns current drawdown from peak portfolio value.
    E.g. -0.08 means portfolio is currently 8% below its all-time high value.
    """
    current_value = get_total_value(portfolio, current_prices)
    peak = portfolio.get("peak_value", current_value)
    if peak == 0:
        return 0.0
    return (current_value - peak) / peak


def get_positions_by_sector(portfolio: dict) -> dict[str, int]:
    """Returns count of open positions per sector."""
    counts = {}
    for pos in portfolio["positions"].values():
        sector = pos.get("sector", "Unknown")
        counts[sector] = counts.get(sector, 0) + 1
    return counts


def get_summary(portfolio: dict, current_prices: dict[str, float] = None) -> dict:
    """Returns a snapshot summary of the portfolio for reporting."""
    total_value = get_total_value(portfolio, current_prices)
    invested = portfolio.get("total_invested", 0)
    cash = portfolio["cash"]
    peak = portfolio.get("peak_value", total_value)
    drawdown = get_portfolio_drawdown(portfolio, current_prices)

    positions_summary = []
    for symbol, pos in portfolio["positions"].items():
        curr = (current_prices or {}).get(symbol, pos["entry_price"])
        gain = (curr - pos["entry_price"]) / pos["entry_price"]
        positions_summary.append({
            "symbol": symbol,
            "entry": pos["entry_price"],
            "current": curr,
            "qty": pos["quantity"],
            "gain_pct": gain,
            "trailing_stop": pos.get("trailing_stop_price"),
            "stop_loss": pos["stop_loss"],
            "entry_date": pos["entry_date"],
        })

    return {
        "total_value": round(total_value, 2),
        "cash": round(cash, 2),
        "invested": round(invested, 2),
        "peak_value": round(peak, 2),
        "drawdown_from_peak": round(drawdown, 4),
        "position_count": len(portfolio["positions"]),
        "positions": positions_summary,
    }
