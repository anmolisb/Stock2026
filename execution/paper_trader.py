# =============================================================================
# execution/paper_trader.py — Paper trading simulator
#
# Simulates buy/sell orders without real money.
# Tracks all trades in portfolio.json and the trade journal.
# Produces identical output to kite_trader.py so switching is seamless.
# =============================================================================

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from datetime import datetime
from portfolio.portfolio import (
    load_portfolio, save_portfolio, add_position, remove_position,
    update_trailing_stops, get_total_value,
)
from execution.costs import buy_charges, sell_charges, sell_fill_price
from journal.logger import log_trade


def execute_buy(signal: dict, sector: str = "Unknown", entered_via_override: bool = False) -> dict:
    """
    Simulates a buy order in paper trading mode.

    Args:
        signal: Output from entry_rules.check_entry_rules(), e.g.:
            {
                "symbol": "TCS",
                "limit_price": 3507.0,
                "stop_loss": 3220.0,
                "quantity": 1,
            }
        sector: Sector of the stock (for concentration tracking)

    Returns:
        Order result dict with status and filled details.
    """
    symbol = signal["symbol"]
    price = signal["limit_price"]
    quantity = signal["quantity"]
    stop_loss = signal["stop_loss"]

    portfolio = load_portfolio()

    # Check we have enough cash including transaction charges (safety check)
    charges = buy_charges(price, quantity)
    cost = price * quantity + charges
    if portfolio["cash"] < cost:
        return {
            "status": "REJECTED",
            "reason": f"Insufficient cash: need ₹{cost:.0f} (incl. ₹{charges:.0f} charges), have ₹{portfolio['cash']:.0f}",
            "symbol": symbol,
        }

    # Check not already holding
    if symbol in portfolio["positions"]:
        return {
            "status": "REJECTED",
            "reason": f"Already holding {symbol}",
            "symbol": symbol,
        }

    # Fill at limit price (the limit already carries the entry buffer over close)
    fill_price = price

    portfolio = add_position(portfolio, symbol, fill_price, quantity, stop_loss, sector,
                             charges=charges, entered_via_override=entered_via_override)

    # Update peak value
    total = get_total_value(portfolio, {symbol: fill_price})
    portfolio["peak_value"] = max(portfolio.get("peak_value", 0), total)

    save_portfolio(portfolio)

    order_result = {
        "status": "FILLED",
        "mode": "PAPER",
        "symbol": symbol,
        "action": "BUY",
        "fill_price": fill_price,
        "quantity": quantity,
        "cost": cost,
        "charges": charges,
        "stop_loss": stop_loss,
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

    # Log to trade journal
    log_trade({
        **order_result,
        "entry_price": fill_price,
        "exit_price": None,
        "pnl": None,
        "pnl_pct": None,
        "exit_reason": None,
    })

    print(f"  [Paper] 🟢 BUY  {symbol} × {quantity} @ ₹{fill_price:.2f} | Stop: ₹{stop_loss:.2f} | Cost: ₹{cost:.2f} (incl. ₹{charges:.2f} charges)")
    return order_result


def execute_sell(symbol: str, exit_price: float, exit_reason: str) -> dict:
    """
    Simulates a sell order in paper trading mode.

    Args:
        symbol:      Stock symbol to sell
        exit_price:  Price at which to simulate the sell (typically last close)
        exit_reason: Human-readable reason (e.g. "Layer 1 — Hard Stop")

    Returns:
        Order result dict with P&L details.
    """
    portfolio = load_portfolio()

    if symbol not in portfolio["positions"]:
        return {
            "status": "REJECTED",
            "reason": f"{symbol} not found in portfolio",
            "symbol": symbol,
        }

    pos = portfolio["positions"][symbol]
    quantity = pos["quantity"]
    fill_price = sell_fill_price(exit_price)  # Slight adverse fill vs close
    charges = sell_charges(fill_price, quantity)

    portfolio, trade_summary = remove_position(portfolio, symbol, fill_price, exit_reason,
                                               charges=charges)
    save_portfolio(portfolio)

    order_result = {
        "status": "FILLED",
        "mode": "PAPER",
        "symbol": symbol,
        "action": "SELL",
        "fill_price": fill_price,
        "quantity": quantity,
        "proceeds": fill_price * quantity - charges,
        "charges": charges,
        "pnl": trade_summary["pnl"],
        "pnl_pct": trade_summary["pnl_pct"],
        "exit_reason": exit_reason,
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

    # Log to trade journal
    log_trade({
        **order_result,
        "entry_price": pos["entry_price"],
        "exit_price": fill_price,
    })

    pnl_sign = "+" if trade_summary["pnl"] >= 0 else ""
    print(
        f"  [Paper] 🔴 SELL {symbol} × {quantity} @ ₹{fill_price:.2f} | "
        f"P&L: {pnl_sign}₹{trade_summary['pnl']:.2f} ({pnl_sign}{trade_summary['pnl_pct']:.1%}) | "
        f"Reason: {exit_reason}"
    )
    return order_result


def update_prices(current_prices: dict[str, float]) -> None:
    """
    Updates trailing stops in the portfolio with latest prices.
    Call this daily after fetching today's closing prices.
    """
    portfolio = load_portfolio()
    portfolio = update_trailing_stops(portfolio, current_prices)
    save_portfolio(portfolio)
