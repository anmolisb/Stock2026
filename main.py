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
#   python3 main.py --dry    # Show signals without executing or saving anything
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
    EARNINGS_BLACKOUT_DAYS, KILL_SWITCH_FILE,
    validate_config,
)
from data.fetcher import (
    get_nifty50_data, get_india_vix, get_sector_data,
    get_bulk_price_data, get_fundamentals,
    get_next_earnings_date, is_earnings_blackout,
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
    get_portfolio_drawdown, get_positions_by_sector,
    get_total_value, add_position, remove_position,
    reconcile_corporate_actions, circuit_breaker_actions,
    rebase_peak_if_flat,
)
from execution.paper_trader import execute_buy, execute_sell
from execution.kite_trader import kite_trader
from reports.reporter import print_full_report
from journal.logger import get_stats, log_trade, read_journal

# Fail-safe thresholds for degraded data — entries are blocked (never exits)
# when the fetched universe is too thin to trust breadth/screen results.
MIN_UNIVERSE_COVERAGE = 0.60
# Abort entirely if the latest Nifty bar is older than this (pipeline broken).
MAX_INDEX_STALENESS_DAYS = 7
# After this many consecutive runs without data for a held position, demand
# manual review (suspension / delisting / symbol change — exits can't run).
MISSING_DATA_ESCALATION_RUNS = 3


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


def check_position_exits(
    portfolio: dict,
    price_data: dict,
    nifty_df,
) -> tuple[list[dict], list[str]]:
    """
    Runs exit checks for every held position and updates position state
    (trailing stops, highest close, missing-data counters) on the passed
    portfolio dict IN MEMORY. Executes nothing and saves nothing.

    The caller must save the portfolio BEFORE executing any sells: the sell
    functions load/modify/save portfolio.json themselves, so saving this
    in-memory dict afterwards would overwrite the sale on disk — resurrecting
    the sold position with its sale proceeds already credited elsewhere.

    Returns (exit_signals, data_warnings).
    """
    exit_signals = []
    data_warnings = []

    for symbol, position in list(portfolio["positions"].items()):
        df = price_data.get(symbol)
        if df is None or df.empty:
            missing_runs = position.get("data_missing_runs", 0) + 1
            position["data_missing_runs"] = missing_runs
            msg = f"No price data for held position {symbol} ({missing_runs} consecutive run(s)) — exit checks skipped"
            if missing_runs >= MISSING_DATA_ESCALATION_RUNS:
                msg += (
                    ". MANUAL REVIEW NEEDED: possible suspension, delisting or "
                    "symbol change. Stops are NOT being monitored for this position."
                )
            data_warnings.append(msg)
            print(f"  ⚠ {msg}")
            continue
        position.pop("data_missing_runs", None)

        exit_result = check_all_exits(position, df, nifty_df)

        # Update position state (trailing stop, highest close) even if no exit
        portfolio["positions"][symbol] = exit_result["updated_position"]

        if exit_result["exit_signal"]:
            exit_signals.append({
                "symbol": symbol,
                "current_price": exit_result["current_price"],
                "gain_pct": exit_result["gain_pct"],
                "exit_reason": exit_result["exit_reason"],
                "quantity": exit_result["updated_position"]["quantity"],
            })
            print(f"  🔴 EXIT signal: {symbol} — {exit_result['exit_reason']}")
        else:
            print(f"  ✓ HOLD {symbol} — {exit_result['gain_pct']:+.1%}")

    return exit_signals, data_warnings


def execute_exit(signal: dict) -> dict:
    """Executes a sell in the active mode, keeping portfolio.json in sync."""
    symbol = signal["symbol"]
    if EXECUTION_MODE == "paper":
        return execute_sell(symbol, signal["current_price"], signal["exit_reason"])

    # Kite mode: place the order AND mirror it into local state, like the
    # Telegram bot does — otherwise exits stop being tracked entirely.
    result = kite_trader.execute_sell(
        symbol, signal["quantity"], signal["current_price"], signal["exit_reason"]
    )
    portfolio = load_portfolio()
    pos = portfolio["positions"].get(symbol)
    portfolio, trade_summary = remove_position(
        portfolio, symbol, signal["current_price"], signal["exit_reason"]
    )
    save_portfolio(portfolio)
    if pos:
        log_trade({
            "action": "SELL",
            "symbol": symbol,
            "quantity": signal["quantity"],
            "entry_price": pos["entry_price"],
            "exit_price": signal["current_price"],
            "fill_price": signal["current_price"],
            "pnl": trade_summary.get("pnl"),
            "pnl_pct": trade_summary.get("pnl_pct"),
            "exit_reason": signal["exit_reason"],
            "mode": "kite",
        })
    print("  ⚠ Kite order placed at limit — verify the fill on Kite; local state assumes it filled.")
    return result


def execute_entry(entry_result: dict, sector: str, entered_via_override: bool = False) -> dict:
    """Executes a buy in the active mode, keeping portfolio.json in sync."""
    if EXECUTION_MODE == "paper":
        return execute_buy(entry_result, sector=sector, entered_via_override=entered_via_override)

    result = kite_trader.execute_buy(entry_result)
    portfolio = load_portfolio()
    portfolio = add_position(
        portfolio,
        entry_result["symbol"],
        entry_result["limit_price"],
        entry_result["quantity"],
        entry_result["stop_loss"],
        sector,
        entered_via_override=entered_via_override,
    )
    # Mark the fill unconfirmed — next run's reconciliation resolves it against
    # the actual Kite order status (COMPLETE confirms, REJECTED refunds).
    pos = portfolio["positions"][entry_result["symbol"]]
    pos["fill_confirmed"] = False
    pos["order_id"] = str(result.get("order_id", "")) or None
    save_portfolio(portfolio)
    log_trade({
        "action": "BUY",
        "symbol": entry_result["symbol"],
        "quantity": entry_result["quantity"],
        "entry_price": entry_result["limit_price"],
        "exit_price": None,
        "fill_price": entry_result["limit_price"],
        "pnl": None,
        "pnl_pct": None,
        "exit_reason": None,
        "mode": "kite",
    })
    print("  ⚠ Kite order placed at limit — verify the fill on Kite; local state assumes it filled.")
    return result


# =============================================================================
# Kill switch (Stage 3 circuit breaker — manual re-arm required)
# =============================================================================

def kill_switch_engaged() -> bool:
    return os.path.exists(KILL_SWITCH_FILE)


def engage_kill_switch(reason: str) -> None:
    os.makedirs(os.path.dirname(KILL_SWITCH_FILE), exist_ok=True)
    with open(KILL_SWITCH_FILE, "w") as f:
        f.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n{reason}\n")


def rearm() -> None:
    """Clears the kill switch so entries can resume. Invoked by `--rearm`."""
    if kill_switch_engaged():
        with open(KILL_SWITCH_FILE) as f:
            detail = f.read().strip()
        os.remove(KILL_SWITCH_FILE)
        print(f"✅ Kill switch cleared. It was engaged at:\n   {detail}")
        print("   New entries will resume on the next run.")
    else:
        print("ℹ️ Kill switch is not engaged — nothing to re-arm.")


# =============================================================================
# Circuit breaker — staged drawdown response, runs before normal exit checks
# =============================================================================

def apply_circuit_breaker(portfolio, price_data, nifty_df, current_prices, dry_run):
    """
    Evaluates the staged drawdown breaker and force-exits positions as needed.
    Returns (forced_exits, stage). Executes sells immediately (saving first,
    like the normal exit path) unless dry_run. Engages the kill switch at the
    flatten stage.
    """
    cb = circuit_breaker_actions(portfolio, current_prices)
    stage = cb["stage"]
    if stage == "none":
        return [], stage

    print(f"\n  🛑 CIRCUIT BREAKER — portfolio {cb['drawdown']:.1%} from peak (stage: {stage.upper()})")

    if stage == "halt":
        print("     Stage 1: new entries blocked until drawdown recovers (positions held).")
        return [], stage

    forced_exits = []
    for symbol in cb["to_exit"]:
        df = price_data.get(symbol)
        if df is None or df.empty:
            print(f"     ⚠ Cannot exit {symbol} — no price data. Will retry next run.")
            continue
        price = float(df["Close"].iloc[-1])
        pos = portfolio["positions"].get(symbol, {})
        gain = (price - pos.get("entry_price", price)) / pos.get("entry_price", price)
        reason = f"Circuit breaker {stage} ({cb['drawdown']:.1%} drawdown)"
        forced_exits.append({
            "symbol": symbol, "current_price": price, "gain_pct": gain,
            "exit_reason": reason, "quantity": pos.get("quantity", 1),
        })
        print(f"     🔴 FORCE EXIT {symbol} @ ₹{price:.2f} ({gain:+.1%}) — {reason}")

    if stage == "flatten":
        print("     Stage 3: exiting ALL positions and engaging the kill switch.")
        if not dry_run:
            engage_kill_switch(f"Drawdown {cb['drawdown']:.1%} hit flatten threshold")
            print(f"     🔒 Kill switch ON — no new entries until `python3 main.py --rearm`.")

    if not dry_run:
        for signal in forced_exits:
            execute_exit(signal)

    return forced_exits, stage


# =============================================================================
# Self-test — preflight health check (`--selftest`)
# =============================================================================

def selftest() -> int:
    """
    Preflight checks that the system is healthy before trusting a live run.
    Returns the number of failures (0 = all good). Never trades.
    """
    print("\n🩺 Stock-Algo self-test\n" + "=" * 50)
    checks = []

    def check(name, passed, detail=""):
        checks.append(passed)
        print(f"  {'✅' if passed else '❌'} {name}" + (f" — {detail}" if detail else ""))

    # 1. Config validity
    try:
        validate_config()
        check("config.py validates", True)
    except ValueError as e:
        check("config.py validates", False, str(e).replace("\n", " "))

    # 2. Portfolio loads and is internally consistent
    try:
        portfolio = load_portfolio()
        cash_ok = portfolio.get("cash", -1) >= 0
        check("portfolio.json loads", True)
        check("cash is non-negative", cash_ok, f"cash=₹{portfolio.get('cash', 0):.2f}")
        # Position cost basis vs invested total
        invested = sum(p.get("cost_basis", 0) for p in portfolio.get("positions", {}).values())
        recorded = portfolio.get("total_invested", invested)
        drift_ok = abs(invested - recorded) < max(1.0, 0.01 * max(invested, 1))
        check("invested total matches position cost basis", drift_ok,
              f"positions=₹{invested:.2f} vs recorded=₹{recorded:.2f}")
    except Exception as e:
        check("portfolio.json loads", False, str(e))
        portfolio = {"positions": {}}

    # 3. Journal vs portfolio: every open position has an unmatched BUY in the journal
    try:
        journal = read_journal()
        buys = [t for t in journal if t.get("action") == "BUY"]
        sells = [t for t in journal if t.get("action") == "SELL"]
        net_open = {}
        for t in buys:
            net_open[t["symbol"]] = net_open.get(t["symbol"], 0) + 1
        for t in sells:
            net_open[t["symbol"]] = net_open.get(t["symbol"], 0) - 1
        held = set(portfolio.get("positions", {}).keys())
        journal_open = {s for s, n in net_open.items() if n > 0}
        # Held positions should appear as net-open in the journal (allow kite manual edits)
        orphans = held - journal_open
        check("journal reconciles with open positions",
              len(orphans) == 0,
              "all consistent" if not orphans else f"positions without matching BUY: {orphans}")
    except Exception as e:
        check("journal reconciles with open positions", False, str(e))

    # 4. Kill switch state
    check("kill switch not engaged", not kill_switch_engaged(),
          "engaged — entries blocked until --rearm" if kill_switch_engaged() else "clear")

    # 5. Data connectivity (network — may be slow)
    print("  … checking data connectivity (network)")
    nifty = get_nifty50_data(days=30)
    if nifty is not None and not nifty.empty:
        age = (date.today() - nifty.index[-1].date()).days
        check("Nifty 50 data fetch", True, f"latest bar {nifty.index[-1].date()} ({age}d old)")
        check("Nifty data is fresh", age <= MAX_INDEX_STALENESS_DAYS,
              f"{age} days old (limit {MAX_INDEX_STALENESS_DAYS})")
    else:
        check("Nifty 50 data fetch", False, "could not fetch")

    # 6. Symbol universe
    try:
        symbols = get_nifty500_symbols()
        check("Nifty 500 universe loads", len(symbols) >= 50, f"{len(symbols)} symbols")
    except Exception as e:
        check("Nifty 500 universe loads", False, str(e))

    # 7. Execution mode wiring
    if EXECUTION_MODE == "kite":
        authed = kite_trader.is_authenticated()
        check("Kite authenticated (live mode)", authed,
              "ready" if authed else "NOT logged in — run the Telegram /login flow")
    else:
        check("Execution mode", True, "paper (no broker auth needed)")

    failures = checks.count(False)
    print("=" * 50)
    print(f"  {len(checks) - failures}/{len(checks)} checks passed"
          + (f" — {failures} FAILURE(S)" if failures else " — all healthy ✅"))
    return failures


# =============================================================================
# Main run
# =============================================================================

def run(force_screen: bool = False, dry_run: bool = False):
    validate_config()

    today = datetime.now().strftime("%Y-%m-%d")

    print(f"\n🚀 Stock-Algo starting — {today}")
    print(f"   Mode: {EXECUTION_MODE.upper()} | {'Sunday full screen' if is_sunday() or force_screen else 'Daily screen'}")
    if dry_run:
        print("   DRY RUN — no trades will be executed, no state will be saved")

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

    # Staleness guard: trading on week-old data means the pipeline is broken.
    last_bar_age = (date.today() - nifty_df.index[-1].date()).days
    if last_bar_age > MAX_INDEX_STALENESS_DAYS:
        print(
            f"  ✗ Latest Nifty bar is {last_bar_age} days old "
            f"({nifty_df.index[-1].date()}). Data pipeline is broken — aborting "
            f"rather than trading on stale prices."
        )
        return
    if last_bar_age >= 1 and is_market_day():
        print(
            f"  ⚠ Latest Nifty bar is from {nifty_df.index[-1].date()} "
            f"({last_bar_age} day(s) old) — market holiday or data lag. "
            f"Signals below are based on the last completed session."
        )

    if vix is None:
        print("  ⚠ India VIX unavailable — the VIX gate cannot protect this run. Entries proceed at full size.")

    print(f"  Nifty 50: {nifty_df['Close'].iloc[-1]:.0f} | VIX: {vix}")

    # -------------------------------------------------------------------------
    # Step 2: Fetch all Nifty 500 price data (needed for breadth + screening)
    # -------------------------------------------------------------------------
    print("\n[2/6] Fetching Nifty 500 price data...")
    symbols = get_nifty500_symbols()
    price_data = get_bulk_price_data(symbols)

    # Coverage guard: breadth and the screen are meaningless on a thin slice
    # of the universe (e.g. Yahoo rate-limited mid-download). Fail safe:
    # entries blocked, exits still run on whatever data exists.
    coverage = len(price_data) / len(symbols) if symbols else 0.0
    data_ok = coverage >= MIN_UNIVERSE_COVERAGE
    if not data_ok:
        print(
            f"  ⚠ Only {coverage:.0%} of the universe has data "
            f"(need ≥{MIN_UNIVERSE_COVERAGE:.0%}). Breadth and screen results "
            f"are unreliable — ALL NEW ENTRIES BLOCKED this run. Exits still checked."
        )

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
    # (fresh fundamentals on Sundays, 7-day disk cache on weekdays)
    # -------------------------------------------------------------------------
    refresh_fundamentals = is_sunday() or force_screen
    if refresh_fundamentals:
        print("\n[4/6] Running full screen (Sunday — fetching fresh fundamentals)...")
    else:
        print("\n[4/6] Running daily screen against today's prices...")

    eligible = [s for s, df in price_data.items() if df is not None and len(df) >= 200]
    print(f"  Fundamentals for {len(eligible)} eligible stocks "
          f"({'fresh fetch' if refresh_fundamentals else 'disk cache, ≤7 days old'})...")
    fundamentals = {}
    for sym in eligible:
        fundamentals[sym] = get_fundamentals(sym, force_refresh=refresh_fundamentals)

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

    # Live mode: reconcile against the broker BEFORE acting on local state.
    # Resolves pending fills (confirm/refund) and flags any holdings mismatch.
    reconcile_ok = True
    if EXECUTION_MODE == "kite":
        recon_notes, reconcile_ok = kite_trader.reconcile(portfolio)
        for note in recon_notes:
            print(f"  🔄 Reconcile: {note}")
        if not dry_run:
            save_portfolio(portfolio)
        if not reconcile_ok:
            print("  ⚠ Reconciliation found mismatches — NEW ENTRIES BLOCKED until resolved.")

    # Detect splits/bonuses before any stop logic runs — otherwise a 2:1 split
    # looks like a -50% crash and the hard stop fires on a healthy position.
    ca_notes = reconcile_corporate_actions(portfolio, price_data)
    for note in ca_notes:
        print(f"  ⚠ Corporate action: {note}")

    current_prices = {sym: float(df["Close"].iloc[-1]) for sym, df in price_data.items() if df is not None}

    # If cash was added externally, bump peak_value so drawdown isn't distorted
    total_now = get_total_value(portfolio, current_prices)
    if total_now > portfolio.get("peak_value", 0):
        portfolio["peak_value"] = total_now

    # If fully in cash, reset the drawdown high-water mark — otherwise a past
    # drawdown locks out entries forever (the value can't recover from cash).
    if rebase_peak_if_flat(portfolio, current_prices):
        print("  ℹ Portfolio is fully in cash — drawdown high-water mark reset.")

    # Circuit breaker FIRST — staged drawdown response can force-exit positions
    # and engage the kill switch before normal per-stock exit logic runs.
    forced_exits, cb_stage = apply_circuit_breaker(
        portfolio, price_data, nifty_df, current_prices, dry_run
    )
    if forced_exits and not dry_run:
        portfolio = load_portfolio()  # reload after forced sells

    exit_signals, data_warnings = check_position_exits(portfolio, price_data, nifty_df)
    # Don't double-report a position the breaker already exited
    forced_symbols = {f["symbol"] for f in forced_exits}
    exit_signals = [s for s in exit_signals if s["symbol"] not in forced_symbols]

    if dry_run:
        print("  [Dry run] Position state changes and exits NOT saved/executed")
    else:
        # Order matters: save position-state updates FIRST, then execute sells.
        # The sell functions load → modify → save portfolio.json themselves;
        # saving our in-memory dict after them would resurrect sold positions.
        save_portfolio(portfolio)
        for signal in exit_signals:
            execute_exit(signal)
    exit_signals = forced_exits + exit_signals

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

    # One new position per calendar day, across runs — a second run the same
    # day (manual rerun, bot + cron overlap) must not buy a second stock.
    already_bought_today = portfolio.get("last_entry_date") == today
    can_execute_entries = not dry_run and not already_bought_today

    buy_signals = []

    if kill_switch_engaged():
        print("  🔒 Kill switch ENGAGED — no new entries until `python3 main.py --rearm`")
    elif cb_stage in ("halt", "derisk", "flatten"):
        print(f"  Circuit breaker active ({cb_stage}) — new entries blocked this run")
    elif not reconcile_ok:
        print("  Broker reconciliation unresolved — new entries blocked this run")
    elif not regime_ok:
        print("  Regime gate failed — skipping all entry checks")
    elif not data_ok:
        print("  Universe data coverage too low — skipping all entry checks (fail-safe)")
    else:
        if already_bought_today and not dry_run:
            print("  ⏸ Already bought a stock today — showing signals, executing nothing (1 buy/day)")
        for symbol in shortlist_symbols:
            if symbol in current_positions:
                continue

            df = price_data.get(symbol)
            if df is None:
                continue

            # Determine sector rank for this stock (fundamentals are disk-cached)
            funda = fundamentals.get(symbol) or get_fundamentals(symbol)
            yahoo_sector = funda.get("sector", "")
            from analysis.screener import _map_to_sector_index
            sector_name = _map_to_sector_index(yahoo_sector, set(ranked_sectors[:3]))
            sector_rank = sector_rank_map.get(sector_name, 99)

            # Check sector concentration limit
            sector_count = positions_by_sector.get(sector_name or "Unknown", 0)
            if sector_count >= MAX_POSITIONS_PER_SECTOR:
                continue

            # Earnings blackout: don't open a position right before results.
            # Best-effort (yfinance calendar) — unknown dates don't block.
            next_earnings = get_next_earnings_date(symbol, force_refresh=refresh_fundamentals)
            has_earnings_soon = is_earnings_blackout(next_earnings, EARNINGS_BLACKOUT_DAYS)

            entry_result = check_entry_rules(
                symbol=symbol,
                df=df,
                nifty_df=nifty_df,
                sector_rank=sector_rank,
                in_shortlist=True,
                has_earnings_soon=has_earnings_soon,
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

                if can_execute_entries:
                    result = execute_entry(
                        entry_result, sector=sector_name or "Unknown",
                        entered_via_override=(regime_size_multiplier < 1.0),
                    )

                    if result.get("status") in ("FILLED", "PLACED"):
                        # Record the buy date so reruns today don't buy again
                        pf = load_portfolio()
                        pf["last_entry_date"] = today
                        save_portfolio(pf)
                        # Only buy one new stock per day (avoid over-trading)
                        break
                    else:
                        print(f"  ✗ Order not executed for {symbol}: {result.get('reason') or result.get('error', 'unknown')}")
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

    if data_warnings:
        print("  ⚠ DATA WARNINGS:")
        for w in data_warnings:
            print(f"    - {w}")


# =============================================================================
# CLI entry point
# =============================================================================

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Stock-Algo daily runner")
    parser.add_argument("--screen", action="store_true", help="Force a full weekly screen")
    parser.add_argument("--dry", action="store_true", help="Show signals without executing trades or saving state")
    parser.add_argument("--selftest", action="store_true", help="Run preflight health checks and exit")
    parser.add_argument("--rearm", action="store_true", help="Clear the drawdown kill switch and resume entries")
    args = parser.parse_args()

    if args.selftest:
        sys.exit(1 if selftest() else 0)
    elif args.rearm:
        rearm()
    else:
        run(force_screen=args.screen, dry_run=args.dry)
