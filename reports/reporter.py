# =============================================================================
# reports/reporter.py — Daily terminal report
#
# Prints a clean, colour-coded summary of what to do today:
# - Market regime status
# - EXIT signals (red)
# - BUY signals (green)
# - HOLD positions with trailing stop levels (yellow)
# - Portfolio summary
# =============================================================================

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from datetime import datetime
try:
    from colorama import Fore, Style, init
    init(autoreset=True)
    HAS_COLOR = True
except ImportError:
    HAS_COLOR = False
    class Fore:
        RED = GREEN = YELLOW = CYAN = WHITE = MAGENTA = ""
    class Style:
        BRIGHT = RESET_ALL = ""


def print_header():
    date_str = datetime.now().strftime("%A, %d %B %Y — %H:%M")
    print()
    print(f"{Style.BRIGHT}{'═' * 60}")
    print(f"  📈  STOCK ALGO — DAILY REPORT")
    print(f"  {date_str}")
    print(f"{'═' * 60}{Style.RESET_ALL}")


def print_regime(regime_result: dict):
    print(f"\n{Style.BRIGHT}── MARKET REGIME ──────────────────────────────────{Style.RESET_ALL}")
    status      = regime_result.get("passed", False)
    size_mult   = regime_result.get("regime_size_multiplier", 1.0)
    sector_override = status and size_mult < 1.0

    if sector_override:
        icon  = "🟡 SECTOR OVERRIDE"
        color = Fore.YELLOW
    elif status:
        icon  = "🟢 HEALTHY"
        color = Fore.GREEN
    else:
        icon  = "🔴 CAUTION"
        color = Fore.RED

    vix    = regime_result.get("vix")
    breadth = regime_result.get("breadth_pct", 0)
    print(f"  {color}{Style.BRIGHT}Market: {icon}{Style.RESET_ALL}")
    if vix:
        print(f"  India VIX: {vix:.1f}  |  Breadth: {breadth:.1%} above 200 SMA")
    if sector_override:
        print(f"  {Fore.YELLOW}Sector override active — sizing at {size_mult:.0%} of normal{Style.RESET_ALL}")

    for (check, passed, note) in regime_result.get("details", []):
        mark = f"{Fore.GREEN}✓" if passed else f"{Fore.RED}✗"
        print(f"  {mark} {check}: {note}{Style.RESET_ALL}")

    if not status:
        print(f"\n  {Fore.RED}{Style.BRIGHT}⚠  NO NEW BUYS TODAY — no healthy sectors found{Style.RESET_ALL}")
    elif sector_override:
        print(f"\n  {Fore.YELLOW}{Style.BRIGHT}⚠  SECTOR OVERRIDE — entries allowed at {size_mult:.0%} size only{Style.RESET_ALL}")


def print_exit_signals(exit_signals: list):
    print(f"\n{Style.BRIGHT}── EXIT SIGNALS ────────────────────────────────────{Style.RESET_ALL}")
    if not exit_signals:
        print(f"  {Fore.GREEN}No exits triggered today ✓{Style.RESET_ALL}")
        return
    for sig in exit_signals:
        gain = sig.get("gain_pct", 0)
        gain_str = f"+{gain:.1%}" if gain >= 0 else f"{gain:.1%}"
        print(
            f"  {Fore.RED}{Style.BRIGHT}🔴 SELL  {sig['symbol']:<12}{Style.RESET_ALL}"
            f"  Price: ₹{sig['current_price']:.2f}"
            f"  P&L: {Fore.GREEN if gain >= 0 else Fore.RED}{gain_str}{Style.RESET_ALL}"
            f"  [{sig['exit_reason']}]"
        )


def print_buy_signals(buy_signals: list, regime_result: dict):
    regime_ok   = regime_result.get("passed", False) if isinstance(regime_result, dict) else regime_result
    size_mult   = regime_result.get("regime_size_multiplier", 1.0) if isinstance(regime_result, dict) else 1.0
    print(f"\n{Style.BRIGHT}── BUY SIGNALS ─────────────────────────────────────{Style.RESET_ALL}")
    if not regime_ok:
        print(f"  {Fore.YELLOW}Regime gate FAILED — no healthy sectors found{Style.RESET_ALL}")
        return
    if size_mult < 1.0:
        print(f"  {Fore.YELLOW}Sector override active — sizes at {size_mult:.0%} of normal{Style.RESET_ALL}")
    if not buy_signals:
        print(f"  No buy signals today (waiting for better setups)")
        return
    for sig in buy_signals:
        print(
            f"  {Fore.GREEN}{Style.BRIGHT}🟢 BUY   {sig['symbol']:<12}{Style.RESET_ALL}"
            f"  Limit: ₹{sig['limit_price']:.2f}"
            f"  Stop: ₹{sig['stop_loss']:.2f}"
            f"  Qty: {sig['quantity']}"
        )
        # Show which rules passed/failed
        failed = [(r, n) for r, p, n in sig.get("rules", []) if not p]
        if failed:
            for r, n in failed:
                print(f"    {Fore.YELLOW}⚠ {r}: {n}{Style.RESET_ALL}")


def print_hold_positions(portfolio_summary: dict):
    print(f"\n{Style.BRIGHT}── OPEN POSITIONS ──────────────────────────────────{Style.RESET_ALL}")
    positions = portfolio_summary.get("positions", [])
    if not positions:
        print(f"  No open positions — fully in cash")
        return
    for pos in positions:
        gain = pos.get("gain_pct", 0)
        gain_str = f"+{gain:.1%}" if gain >= 0 else f"{gain:.1%}"
        trail = pos.get("trailing_stop")
        trail_str = f"Trail: ₹{trail:.2f}" if trail else f"Stop: ₹{pos['stop_loss']:.2f}"
        color = Fore.GREEN if gain >= 0 else Fore.RED
        print(
            f"  {Fore.YELLOW}⏸  HOLD  {pos['symbol']:<12}{Style.RESET_ALL}"
            f"  Entry: ₹{pos['entry']:.2f}"
            f"  Now: ₹{pos['current']:.2f}"
            f"  {color}{gain_str}{Style.RESET_ALL}"
            f"  {trail_str}"
            f"  (since {pos['entry_date']})"
        )


def print_shortlist(shortlist_df):
    """Prints the weekly shortlist (Sundays only)."""
    if shortlist_df is None or shortlist_df.empty:
        return
    print(f"\n{Style.BRIGHT}── WEEKLY SHORTLIST (Top candidates) ───────────────{Style.RESET_ALL}")
    def _has_value(v) -> bool:
        return v is not None and v == v  # filters both None and NaN

    for rank, row in shortlist_df.iterrows():
        ret6 = row.get("return_6m")
        ret3 = row.get("return_3m")
        rs = row.get("rs_vs_nifty_6m")
        line = (
            f"  #{rank:<3} {Fore.CYAN}{row['symbol']:<14}{Style.RESET_ALL}"
            f"  Score: {row['composite_score']:.1f}"
        )
        if _has_value(ret6):
            line += f"  6M: {ret6:+.1%}"
        if _has_value(ret3):
            line += f"  3M: {ret3:+.1%}"
        if _has_value(rs):
            line += f"  vs Nifty: {rs:+.1%}"
        print(line)


def print_portfolio_summary(portfolio_summary: dict):
    print(f"\n{Style.BRIGHT}── PORTFOLIO SUMMARY ───────────────────────────────{Style.RESET_ALL}")
    dd = portfolio_summary.get("drawdown_from_peak", 0)
    dd_color = Fore.RED if dd < -0.05 else (Fore.YELLOW if dd < 0 else Fore.GREEN)
    print(f"  Total Value:   ₹{portfolio_summary['total_value']:.2f}")
    print(f"  Cash:          ₹{portfolio_summary['cash']:.2f}")
    print(f"  Invested:      ₹{portfolio_summary['invested']:.2f}")
    print(f"  Drawdown:      {dd_color}{dd:.1%}{Style.RESET_ALL}  (from peak ₹{portfolio_summary['peak_value']:.2f})")
    print(f"  Positions:     {portfolio_summary['position_count']}")


def print_journal_stats(stats: dict):
    if stats.get("total_trades", 0) == 0:
        return
    print(f"\n{Style.BRIGHT}── TRADE STATS (all time) ──────────────────────────{Style.RESET_ALL}")
    wr = stats.get("win_rate", 0)
    wr_color = Fore.GREEN if wr >= 0.45 else Fore.YELLOW
    print(f"  Trades: {stats['total_trades']}  |  Win rate: {wr_color}{wr:.0%}{Style.RESET_ALL}  |  Total P&L: ₹{stats['total_pnl']:.2f}")
    print(f"  Avg win: ₹{stats['avg_win']:.2f}  |  Avg loss: ₹{stats['avg_loss']:.2f}")


def print_footer(mode: str = "PAPER"):
    print(f"\n{'─' * 60}")
    mode_str = f"{Fore.YELLOW}📝 PAPER TRADING MODE — No real orders placed{Style.RESET_ALL}" \
        if mode == "paper" else f"{Fore.RED}⚡ LIVE MODE — Orders will be placed on Kite{Style.RESET_ALL}"
    print(f"  {mode_str}")
    print(f"{'─' * 60}\n")


def print_full_report(
    regime_result: dict,
    exit_signals: list,
    buy_signals: list,
    portfolio_summary: dict,
    journal_stats: dict,
    shortlist_df=None,
    mode: str = "paper",
    is_sunday: bool = False,
):
    """Master function — prints the complete daily report."""
    print_header()
    print_regime(regime_result)
    if is_sunday and shortlist_df is not None:
        print_shortlist(shortlist_df)
    print_exit_signals(exit_signals)
    print_buy_signals(buy_signals, regime_result)
    print_hold_positions(portfolio_summary)
    print_portfolio_summary(portfolio_summary)
    print_journal_stats(journal_stats)
    print_footer(mode)
