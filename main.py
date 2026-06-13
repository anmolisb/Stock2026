#!/usr/bin/env python3
# =============================================================================
# main.py — Daily entry point for the stock-algo trading system
#
# Run this every market day after market close (3:30 PM IST).
# On Sundays it runs the full weekly screen.
# On weekdays it checks exits + new entries from the saved shortlist.
#
# Usage:
#   python3 main.py          # Normal daily run
#   python3 main.py --screen # Force a full weekly screen today
#   python3 main.py --dry    # Show signals without executing any trades
# =============================================================================

import sys
import os
import argparse
from datetime import datetime, date

# -- Project root on path
sys.path.insert(0, os.path.dirname(__file__))

from config import (
    EXECUTION_MODE, SECTOR_INDICES, NIFTY50_SYMBOL, SHORTLIST_SIZE,
    MAX_POSITIONS, MAX_POSITIONS_PER_SECTOR, TOTAL_CAPITAL,
)
from data.fetcher import (
    get_nifty50_data, get_india_vix, get_sector_data,
    get_bulk_price_data, get_fundamentals,
)
from data.nifty500 import get_nifty500_symbols
from analysis.indicators import compute_market_breadth
from analysis.screener import run_weekly_screen, rank_sectors
from analysis.entry_rules import (
    check_regime, check_entry_rules, get_position_size_multiplier,
)
from analysis.exit_rules import check_all_exits
from portfolio.portfolio import (
    load_portfolio, save_portfolio, get_summary,
    get_portfolio_drawdown, get_positions_by_sector, update_trailing_stops,
    get_total_value,
)
from execution.paper_trader import execute_buy, execute_sell, update_prices
from execution.kite_trader import kite_trader
from reports.reporter import print_full_report
from journal.logger import get_stats


# =============================================================================
# Helpers
# =============================================================================

def is_sunday() -> bool:
    return date.today().weekday() == 6


def is_market_day() -> bool:
    """Basic check: Mon–Fri is likely a market day (ignores NSE holidays)."""
    return date.today().weekday() < 5


def load_shortlist() -> list[str]:
    """Loads the shortlist saved from last Sunday's screen."""
    shortlist_file = "data/cache/shortlist.txt"
    if not os.path.exists(shortlist_file):
        return []
    with open(shortlist_file) as f:
        return [line.strip() for line in f if line.strip()]


def save_shortlist(symbols: list[str]) -> None:
    """Saves the weekly shortlist to disk for use on weekdays."""
    os.makedirs("data/cache", exist_ok=True)
    with open("data/cache/shortlist.txt", "w") as f:
        f.write("\n".join(symbols))


# =============================================================================
# Main run
# =============================================================================

def run(force_screen: bool = False, dry_run: bool = False):
    today = datetime.now().strftime("%Y-%m-%d")

    print(f"\n🚀 Stock-Algo starting — {today}")
    print(f"   Mode: {EXECUTION_MODE.upper()} | {'Sunday full screen' if is_sunday() or force_screen else 'Daily screen'}")

    # -------------------------------------------------------------------------
    # Step 1: Fetch market-level data
    # -------------------------------------------------------------------------
    print("\n[1/6] Fetching market data...")
    nifty_df = get_nifty50_data()
    vix = get_india_vix()
    sector_data = get_sector_data(SECTOR_INDICES)

    if nifty_df is None:
        print("  ✗ Could not fetch Nifty 50 data. Check internet connection.")
        return

    print(f"  Nifty 50: {nifty_df['Close'].iloc[-1]:.0f} | VIX: {vix}")

    # -------------------------------------------------------------------------
    # Step 2: Fetch all Nifty 500 price data (needed for breadth + screening)
    # -------------------------------------------------------------------------
    print("\n[2/6] Fetching Nifty 500 price data...")
    symbols = get_nifty500_symbols()
    price_data = get_bulk_price_data(symbols)

    # Compute market breadth (% of stocks above 200 SMA)
    breadth_pct = compute_market_breadth(price_data)
    print(f"  Market breadth: {breadth_pct:.1%} of Nifty 500 above 200 SMA")

    # -------------------------------------------------------------------------
    # Step 3: Regime gate check
    # -------------------------------------------------------------------------
    print("\n[3/6] Checking regime gate...")
    regime_result = check_regime(nifty_df, vix, breadth_pct, sector_data=sector_data)
    regime_ok = regime_result["passed"]
    regime_size_multiplier = regime_result.get("regime_size_multiplier", 1.0)

    # -------------------------------------------------------------------------
    # Step 4: Screen all Nifty 500 stocks with today's price data
    # (fresh fundamentals on Sundays, cached on weekdays)
    # -------------------------------------------------------------------------
    if is_sunday() or force_screen:
        print("\n[4/6] Running full screen (Sunday — fetching fresh fundamentals)...")
    else:
        print("\n[4/6] Running daily screen against today's prices...")

    fundamentals = {}
    eligible = [s for s, df in price_data.items() if df is not None and len(df) >= 200]
    for sym in eligible[:200]:
        fundamentals[sym] = get_fundamentals(sym)

    shortlist_df = run_weekly_screen(
        price_data=price_data,
        nifty_df=nifty_df,
        sector_data=sector_data,
        fundamentals=fundamentals,
    )

    shortlist_symbols = []
    if not shortlist_df.empty:
        shortlist_symbols = shortlist_df["symbol"].tolist()
        save_shortlist(shortlist_symbols)
        print(f"\n  Top {min(5, len(shortlist_symbols))} today:")
        for _, row in shortlist_df.head(5).iterrows():
            r6 = row.get('return_6m')
            r6_str = f"{r6:+.1%}" if r6 is not None else "N/A"
            print(f"    #{int(row.name)} {row['symbol']:<14} Score: {row['composite_score']:.1f}  6M: {r6_str}")

    # -------------------------------------------------------------------------
    # Step 5: Exit checks for all held positions
    # -------------------------------------------------------------------------
    print("\n[5/6] Checking exit conditions for open positions...")
    portfolio = load_portfolio()
    current_prices = {sym: float(df["Close"].iloc[-1]) for sym, df in price_data.items() if df is not None}

    # If cash was added externally, bump peak_value so drawdown isn't distorted
    total_now = get_total_value(portfolio, current_prices)
    if total_now > portfolio.get("peak_value", 0):
        portfolio["peak_value"] = total_now
        save_portfolio(portfolio)

    exit_signals = []
    for symbol, position in list(portfolio["positions"].items()):
        df = price_data.get(symbol)
        if df is None:
            print(f"  ⚠ No price data for held position {symbol} — skipping exit check")
            continue

        exit_result = check_all_exits(position, df, nifty_df)

        # Update position state (trailing stop, highest close) even if no exit
        portfolio["positions"][symbol] = exit_result["updated_position"]

        if exit_result["exit_signal"]:
            exit_signals.append({
                "symbol": symbol,
                "current_price": exit_result["current_price"],
                "gain_pct": exit_result["gain_pct"],
                "exit_reason": exit_result["exit_reason"],
            })
            print(f"  🔴 EXIT signal: {symbol} — {exit_result['exit_reason']}")

            if not dry_run:
                if EXECUTION_MODE == "paper":
                    execute_sell(symbol, exit_result["current_price"], exit_result["exit_reason"])
                else:
                    pos = portfolio["positions"].get(symbol, {})
                    kite_trader.execute_sell(symbol, pos.get("quantity", 1),
                                             exit_result["current_price"], exit_result["exit_reason"])
        else:
            print(f"  ✓ HOLD {symbol} — {exit_result['gain_pct']:+.1%}")

    save_portfolio(portfolio)

    # -------------------------------------------------------------------------
    # Step 6: Entry checks for shortlisted stocks
    # -------------------------------------------------------------------------
    print("\n[6/6] Checking entry conditions for shortlisted stocks...")

    # Re-load portfolio (may have changed from exits above)
    portfolio = load_portfolio()
    current_positions = list(portfolio["positions"].keys())
    positions_by_sector = get_positions_by_sector(portfolio)
    portfolio_drawdown = get_portfolio_drawdown(portfolio, current_prices)
    vix_multiplier = get_position_size_multiplier(vix)
    # Combined size multiplier: VIX scaling × regime scaling (sector override path)
    # e.g. VIX=18 (0.75×) + sector override (0.50×) = 0.375× of normal size
    combined_multiplier = vix_multiplier * regime_size_multiplier

    # Rank sectors for entry validation
    ranked_sectors = rank_sectors(sector_data)
    sector_rank_map = {name: i + 1 for i, name in enumerate(ranked_sectors)}

    buy_signals = []

    if not regime_ok:
        print("  Regime gate failed — skipping all entry checks")
    else:
        for symbol in shortlist_symbols:
            if symbol in current_positions:
                continue

            df = price_data.get(symbol)
            if df is None:
                continue

            # Determine sector rank for this stock
            funda = get_fundamentals(symbol)
            yahoo_sector = funda.get("sector", "")
            from analysis.screener import _map_to_sector_index
            sector_name = _map_to_sector_index(yahoo_sector, set(ranked_sectors[:3]))
            sector_rank = sector_rank_map.get(sector_name, 99)

            # Check sector concentration limit
            sector_count = positions_by_sector.get(sector_name or "Unknown", 0)
            if sector_count >= MAX_POSITIONS_PER_SECTOR:
                continue

            entry_result = check_entry_rules(
                symbol=symbol,
                df=df,
                nifty_df=nifty_df,
                sector_rank=sector_rank,
                in_shortlist=True,
                wallet_balance=portfolio["cash"],
                current_positions=current_positions,
                portfolio_drawdown=portfolio_drawdown,
                total_capital=get_total_value(portfolio, current_prices),
                size_multiplier=combined_multiplier,
            )

            if entry_result["buy_signal"]:
                # VIX scaling already applied inside sizing via size_multiplier
                buy_signals.append(entry_result)
                print(f"  🟢 BUY signal: {symbol} @ ₹{entry_result['limit_price']:.2f}  Qty: {entry_result['quantity']}")

                if not dry_run:
                    if EXECUTION_MODE == "paper":
                        execute_buy(entry_result, sector=sector_name or "Unknown")
                    else:
                        kite_trader.execute_buy(entry_result)

                    # Only buy one new stock per day (avoid over-trading)
                    break
            else:
                failed = [(r, n) for r, p, n in entry_result["rules"] if not p]
                if failed:
                    top_fail = failed[0]
                    print(f"  ✗ SKIP {symbol}: {top_fail[0]}")

    # -------------------------------------------------------------------------
    # Report
    # -------------------------------------------------------------------------
    portfolio = load_portfolio()
    portfolio_summary = get_summary(portfolio, current_prices)
    journal_stats = get_stats()

    print_full_report(
        regime_result=regime_result,
        exit_signals=exit_signals,
        buy_signals=buy_signals,
        portfolio_summary=portfolio_summary,
        journal_stats=journal_stats,
        shortlist_df=shortlist_df,
        mode=EXECUTION_MODE,
        is_sunday=is_sunday() or force_screen,
    )


# =============================================================================
# CLI entry point
# =============================================================================

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Stock-Algo daily runner")
    parser.add_argument("--screen", action="store_true", help="Force a full weekly screen")
    parser.add_argument("--dry", action="store_true", help="Show signals without executing trades")
    args = parser.parse_args()

    run(force_screen=args.screen, dry_run=args.dry)
