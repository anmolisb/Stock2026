# =============================================================================
# portfolio/portfolio.py — Portfolio state management
#
# Tracks all open positions in a JSON file. Handles entry/exit logging,
# trailing stop updates, and portfolio-level metrics.
# =============================================================================

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import json
import shutil
from datetime import datetime
import pandas as pd
from config import PORTFOLIO_FILE, TOTAL_CAPITAL, TRAILING_ACTIVATE_PCT, TRAILING_STOP_PCT

# A held position's cached close diverging from re-fetched (adjusted) history by
# more than this means a corporate action (split/bonus/large dividend) happened.
CORPORATE_ACTION_THRESHOLD = 0.01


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

    try:
        with open(PORTFOLIO_FILE, "r") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        # Corrupt file (e.g. crash mid-write). Recover from the last good backup
        # rather than silently resetting to a fresh ₹TOTAL_CAPITAL portfolio.
        backup = PORTFOLIO_FILE + ".bak"
        if os.path.exists(backup):
            try:
                with open(backup, "r") as f:
                    recovered = json.load(f)
                print(f"  ⚠ {PORTFOLIO_FILE} is corrupt ({e}) — recovered from {backup}")
                return recovered
            except (json.JSONDecodeError, OSError):
                pass
        raise RuntimeError(
            f"{PORTFOLIO_FILE} is corrupt and no usable backup exists. "
            f"Refusing to start with a fresh portfolio — inspect/restore the file manually."
        ) from e


def save_portfolio(portfolio: dict) -> None:
    """
    Saves portfolio state atomically: write to a temp file, back up the previous
    good state, then rename into place. A crash mid-write can no longer destroy
    or truncate the live portfolio file.
    """
    os.makedirs(os.path.dirname(PORTFOLIO_FILE), exist_ok=True)
    portfolio["last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    tmp_path = PORTFOLIO_FILE + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump(portfolio, f, indent=2)
    if os.path.exists(PORTFOLIO_FILE):
        shutil.copy2(PORTFOLIO_FILE, PORTFOLIO_FILE + ".bak")
    os.replace(tmp_path, PORTFOLIO_FILE)


def add_position(
    portfolio: dict,
    symbol: str,
    entry_price: float,
    quantity: int,
    stop_loss: float,
    sector: str = "Unknown",
    charges: float = 0.0,
    entry_date: str | None = None,
    entered_via_override: bool = False,
) -> dict:
    """
    Adds a new position to the portfolio after a buy is executed.
    Deducts cost + transaction charges from available cash; charges are part
    of the cost basis so P&L is net of friction.

    entry_date overrides "today" — used by the backtester for simulated dates.
    entered_via_override marks a sector-override entry (exempt from the Layer 4
    macro regime exit — see analysis/exit_rules).
    """
    cost = entry_price * quantity + charges
    portfolio["positions"][symbol] = {
        "symbol": symbol,
        "entry_price": entry_price,
        "entry_date": entry_date or datetime.now().strftime("%Y-%m-%d"),
        "quantity": quantity,
        "stop_loss": stop_loss,
        "cost_basis": cost,
        "entered_via_override": entered_via_override,
        "highest_close_since_entry": entry_price,
        "trailing_stop_active": False,
        "trailing_stop_price": None,
        "sector": sector,
        # Corporate-action detection markers (see reconcile_corporate_actions)
        "last_seen_close": entry_price,
        "last_seen_date": entry_date or datetime.now().strftime("%Y-%m-%d"),
    }
    portfolio["cash"] -= cost
    portfolio["total_invested"] += cost
    return portfolio


def remove_position(
    portfolio: dict,
    symbol: str,
    exit_price: float,
    exit_reason: str,
    charges: float = 0.0,
    exit_date: str | None = None,
) -> tuple[dict, dict]:
    """
    Removes a position from the portfolio after a sell is executed.
    Sell-side transaction charges are deducted from proceeds, so P&L is net.
    Returns updated portfolio and the closed trade summary.

    exit_date overrides "today" — used by the backtester for simulated dates.
    """
    if symbol not in portfolio["positions"]:
        return portfolio, {}

    pos = portfolio["positions"][symbol]
    quantity = pos["quantity"]
    entry_price = pos["entry_price"]
    proceeds = exit_price * quantity - charges
    pnl = proceeds - pos["cost_basis"]
    pnl_pct = pnl / pos["cost_basis"]

    trade_summary = {
        "symbol": symbol,
        "entry_price": entry_price,
        "exit_price": exit_price,
        "quantity": quantity,
        "entry_date": pos["entry_date"],
        "exit_date": exit_date or datetime.now().strftime("%Y-%m-%d"),
        "pnl": round(pnl, 2),
        "pnl_pct": round(pnl_pct, 4),
        "charges": round(charges, 2),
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


def reconcile_corporate_actions(
    portfolio: dict,
    price_data: dict[str, pd.DataFrame],
    threshold: float = CORPORATE_ACTION_THRESHOLD,
) -> list[str]:
    """
    Detects splits/bonuses/large dividends on held positions and rebases stored
    prices so stops don't fire on phantom moves. Mutates portfolio in place;
    returns human-readable notes for every adjustment (caller should print them).

    How: each position remembers the close it last saw (`last_seen_close` on
    `last_seen_date`). yfinance returns back-adjusted history, so after a 2:1
    split that same historical date suddenly shows half the price. When the
    re-fetched close for that date diverges beyond `threshold`, every stored
    price (entry, stop, highest close, trailing stop) is scaled by the same
    factor and quantity is scaled inversely — preserving cost basis and P&L.
    Without this, a 2:1 split looks like a -50% crash and the hard stop sells
    a healthy position at a fake loss.
    """
    notes = []
    for symbol, pos in portfolio.get("positions", {}).items():
        df = price_data.get(symbol)
        if df is None or df.empty:
            continue

        last_date = pos.get("last_seen_date")
        last_close = pos.get("last_seen_close")
        if last_date and last_close and last_close > 0:
            ts = pd.to_datetime(pos["last_seen_date"], errors="coerce")
            if not pd.isna(ts) and ts in df.index:
                refetched = df["Close"].loc[ts]
                if isinstance(refetched, pd.Series):  # duplicate index entries
                    refetched = refetched.iloc[-1]
                factor = float(refetched) / float(last_close)

                if abs(factor - 1.0) > threshold:
                    old_entry = pos["entry_price"]
                    old_qty = pos["quantity"]
                    pos["entry_price"] = round(pos["entry_price"] * factor, 2)
                    pos["stop_loss"] = round(pos["stop_loss"] * factor, 2)
                    pos["highest_close_since_entry"] = round(
                        pos.get("highest_close_since_entry", old_entry) * factor, 2
                    )
                    if pos.get("trailing_stop_price"):
                        pos["trailing_stop_price"] = round(pos["trailing_stop_price"] * factor, 2)
                    new_qty = max(1, int(round(old_qty / factor)))
                    pos["quantity"] = new_qty
                    qty_note = f", qty {old_qty} → {new_qty}" if new_qty != old_qty else ""
                    notes.append(
                        f"{symbol}: adjusted history shifted ×{factor:.4f} "
                        f"(split/bonus/dividend) — entry rebased "
                        f"₹{old_entry:.2f} → ₹{pos['entry_price']:.2f}{qty_note}. "
                        f"Verify share count against your broker if trading live."
                    )

        # Refresh markers to the latest bar for the next run's comparison
        pos["last_seen_close"] = float(df["Close"].iloc[-1])
        pos["last_seen_date"] = df.index[-1].strftime("%Y-%m-%d")

    return notes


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


def rebase_peak_if_flat(portfolio: dict, current_prices: dict[str, float] = None) -> bool:
    """
    Resets the drawdown high-water mark to current value when the portfolio
    holds NO positions. Returns True if it rebased.

    Why this exists: the drawdown halt (entry Rule 8 + circuit breaker) blocks
    new entries while you're >HALT% below peak. If you fall past that line and
    the breaker (or normal stops) take you fully to cash, the portfolio value
    can no longer move — so the drawdown can never recover and entries are
    locked out forever. A high-water mark is only meaningful while you hold
    something; once you're entirely in cash, the slate resets from here.
    The Stage-3 kill switch (manual --rearm) still guards catastrophic losses.
    """
    if portfolio.get("positions"):
        return False
    total = get_total_value(portfolio, current_prices)
    if total < portfolio.get("peak_value", total):
        portfolio["peak_value"] = total
        return True
    return False


def circuit_breaker_actions(
    portfolio: dict,
    current_prices: dict[str, float],
) -> dict:
    """
    Staged drawdown response. Returns the stage and the positions to exit:

        {"stage": "none" | "halt" | "derisk" | "flatten",
         "drawdown": float,
         "to_exit": [symbol, ...]}   # ordered weakest-first

    Stages (config.py): -10% halt (entries already blocked by entry Rule 8),
    -15% derisk → exit the weakest half (ceil) of open positions by current
    gain, -20% flatten → exit everything and engage the kill switch (caller
    writes KILL_SWITCH_FILE; cleared only by `main.py --rearm`).

    Derisk re-evaluates every run: if the drawdown persists, it keeps shedding
    the weakest half until either the drawdown recovers or flatten triggers —
    progressive de-risking is the intent, not a one-shot trim.
    """
    from config import PORTFOLIO_DRAWDOWN_HALT, DRAWDOWN_DERISK, DRAWDOWN_FLATTEN

    drawdown = get_portfolio_drawdown(portfolio, current_prices)
    positions = portfolio.get("positions", {})

    def by_weakness() -> list[str]:
        gains = []
        for sym, pos in positions.items():
            price = current_prices.get(sym, pos["entry_price"])
            gains.append((sym, (price - pos["entry_price"]) / pos["entry_price"]))
        gains.sort(key=lambda x: x[1])
        return [sym for sym, _ in gains]

    if drawdown <= -DRAWDOWN_FLATTEN:
        return {"stage": "flatten", "drawdown": drawdown, "to_exit": by_weakness()}
    if drawdown <= -DRAWDOWN_DERISK:
        weakest = by_weakness()
        n_exit = (len(weakest) + 1) // 2  # ceil — bias toward safety
        return {"stage": "derisk", "drawdown": drawdown, "to_exit": weakest[:n_exit]}
    if drawdown <= -PORTFOLIO_DRAWDOWN_HALT:
        return {"stage": "halt", "drawdown": drawdown, "to_exit": []}
    return {"stage": "none", "drawdown": drawdown, "to_exit": []}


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
