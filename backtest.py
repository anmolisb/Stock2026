#!/usr/bin/env python3
# =============================================================================
# backtest.py — Historical backtester for the stock-algo strategy
#
# Replays the exact same entry/exit rules on past real price data.
# Shows what your P&L, win rate, and drawdown would have been.
#
# Usage:
#   python3 backtest.py                  # Backtest last 1 year
#   python3 backtest.py --years 2        # Backtest last 2 years
#   python3 backtest.py --start 2023-01-01 --end 2024-01-01
#   python3 backtest.py --years 1 --plot # Show equity curve chart
# =============================================================================

import sys
import os
import argparse
from datetime import datetime, timedelta, date

sys.path.insert(0, os.path.dirname(__file__))

import numpy as np
import pandas as pd

from config import (
    TOTAL_CAPITAL, RISK_PER_TRADE_PCT, HARD_STOP_PCT,
    TRAILING_ACTIVATE_PCT, TRAILING_STOP_PCT,
    ENTRY_SMA_FAST, ENTRY_SMA_SLOW, ENTRY_RSI_MIN, ENTRY_RSI_MAX,
    MAX_POSITIONS, MAX_POSITIONS_PER_SECTOR,
    SCORE_WEIGHTS, SHORTLIST_SIZE, TOP_SECTORS_COUNT,
    VIX_FULL_BLOCK, VIX_REDUCE_THRESHOLD, VIX_REDUCE_MULTIPLIER,
    BREADTH_MIN_PCT, REGIME_SMA_PERIOD,
    ATR_PCT_MIN, ATR_PCT_MAX, ANTI_SPEC_TURNOVER_PCT,
    TIME_STOP_DAYS, TIME_STOP_MIN_GAIN_PCT,
    DIP_WARN_EMA_PERIOD, DIP_WARN_EMA_ABOVE_MIN_DAYS,
    DIP_WARN_RSI_DROP_FROM, DIP_WARN_RSI_DROP_TO,
    DIP_WARN_VOLUME_RATIO, DIP_WARN_UNDERPERFORM_DAYS,
    DIP_WARN_UNDERPERFORM_PCT, DIP_WARN_MACD_MIN_POSITIVE_DAYS,
    DIP_WARN_TRIGGER_COUNT,
    SECTOR_INDICES, NIFTY50_SYMBOL,
    EMERGENCY_SINGLE_DAY_DROP, EMERGENCY_VOLUME_SPIKE,
    EMERGENCY_BELOW_200_SMA, EMERGENCY_WARN_THRESHOLD,
    REGIME_EXIT_DAYS, REGIME_REENTRY_DAYS, REGIME_ENTRY_BUFFER_PCT,
)
from data.fetcher import (
    get_bulk_price_data, get_nifty50_data, get_sector_data,
    get_india_vix_history, get_fundamentals,
)
from data.nifty500 import get_nifty500_symbols
from analysis.indicators import sma, compute_market_breadth, is_above_sma
from analysis.screener import (
    rank_sectors, run_weekly_screen, _map_to_sector_index,
)
from analysis.entry_rules import (
    check_regime, check_entry_rules, get_position_size_multiplier,
)
from analysis.exit_rules import check_all_exits
from portfolio.portfolio import circuit_breaker_actions
from execution.costs import buy_charges, sell_charges, sell_fill_price


# =============================================================================
# Backtester core
# =============================================================================

class Backtester:
    def __init__(self, start_date: str, end_date: str, capital: float = TOTAL_CAPITAL):
        self.start_date = pd.Timestamp(start_date)
        self.end_date = pd.Timestamp(end_date)
        self.initial_capital = capital

        # Portfolio state — positions use the SAME schema as live portfolio.json
        # so the real check_all_exits / circuit breaker operate on them directly.
        self.cash = capital
        self.positions = {}     # {symbol: portfolio-format position dict}
        self.peak_value = capital
        self.kill_switch = False
        self._sector_rank_map = {}

        # Trade log
        self.trades = []
        self.daily_values = []  # For equity curve

        # Data (loaded once, sliced per simulation day)
        self.price_data = {}
        self.nifty_df = None
        self.sector_data = {}
        self.vix_df = None
        self.fundamentals = {}

        print(f"\n{'='*60}")
        print(f"  BACKTEST: {start_date} → {end_date}")
        print(f"  Capital: ₹{capital:,.0f}")
        print(f"{'='*60}")

    # -------------------------------------------------------------------------
    # Small state helpers (let the real strategy functions operate on us)
    # -------------------------------------------------------------------------

    def _vix_on(self, sim_date) -> float | None:
        """Latest VIX close at or before sim_date, or None if unavailable."""
        if self.vix_df is None or self.vix_df.empty:
            return None
        sl = self.vix_df[self.vix_df.index <= sim_date]
        return float(sl["Close"].iloc[-1]) if len(sl) else None

    def _portfolio_view(self, current_prices: dict) -> dict:
        """A portfolio.json-shaped dict so circuit_breaker_actions can read us."""
        return {
            "cash": self.cash,
            "positions": self.positions,
            "peak_value": self.peak_value,
            "total_invested": sum(p.get("cost_basis", 0) for p in self.positions.values()),
        }

    def _positions_by_sector(self) -> dict[str, int]:
        counts = {}
        for p in self.positions.values():
            s = p.get("sector", "Unknown")
            counts[s] = counts.get(s, 0) + 1
        return counts

    # NSE circuit limits cap genuine single-day moves near ±20%. A drop beyond
    # this in the (already adjusted) close series is a corporate-action artifact
    # — a demerger or large special dividend — not a tradeable crash.
    CORP_ACTION_DROP = 0.35

    def _rebase_corporate_actions(self, price_slice, current_prices):
        """
        Mirrors live reconcile_corporate_actions for the backtest: when a held
        position's close drops beyond CORP_ACTION_DROP in a single day, rebase
        its entry/stop/cost basis by the same factor (and quantity inversely)
        so the simulated P&L isn't poisoned by a phantom -65% 'loss'. Without a
        corporate-actions feed this threshold is the best available proxy.
        """
        for symbol, pos in self.positions.items():
            df = price_slice.get(symbol)
            if df is None or len(df) < 2:
                continue
            today = float(df["Close"].iloc[-1])
            prev = float(df["Close"].iloc[-2])
            if prev <= 0:
                continue
            day_ret = (today - prev) / prev
            if day_ret <= -self.CORP_ACTION_DROP:
                factor = today / prev
                pos["entry_price"] = round(pos["entry_price"] * factor, 2)
                pos["stop_loss"] = round(pos["stop_loss"] * factor, 2)
                pos["cost_basis"] = round(pos.get("cost_basis", 0) * factor, 2)
                pos["highest_close_since_entry"] = round(
                    pos.get("highest_close_since_entry", today) * factor, 2)
                if pos.get("trailing_stop_price"):
                    pos["trailing_stop_price"] = round(pos["trailing_stop_price"] * factor, 2)
                new_qty = max(1, int(round(pos["quantity"] / factor)))
                pos["quantity"] = new_qty
                print(f"  [Backtest] Corporate action on {symbol} "
                      f"({day_ret:.0%} adj. move) — position rebased ×{factor:.3f}")

    # -------------------------------------------------------------------------
    # Data loading
    # -------------------------------------------------------------------------

    def load_data(self):
        """Loads all historical price data needed for the backtest period."""
        # The fetcher anchors downloads to TODAY, so size the window from today
        # back past the warm-up start (start_date − 300d for the 200 SMA). Sizing
        # from end_date would leave historical windows short of warm-up history
        # and yield an empty universe early in the backtest.
        fetch_start = self.start_date - timedelta(days=300)
        days_total = (pd.Timestamp.today().normalize() - fetch_start).days

        print(f"\n[Loading data] Fetching {days_total} days of history...")

        self.nifty_df = get_nifty50_data(days=days_total)
        self.sector_data = get_sector_data(SECTOR_INDICES, days=days_total)
        self.vix_df = get_india_vix_history(days=days_total)

        symbols = get_nifty500_symbols()
        print(f"[Loading data] Fetching price data for {len(symbols)} stocks...")
        self.price_data = get_bulk_price_data(symbols, days=days_total)

        # Filter to only symbols with sufficient data
        self.price_data = {
            sym: df for sym, df in self.price_data.items()
            if df is not None and len(df) >= 220
        }
        print(f"[Loading data] ✓ {len(self.price_data)} stocks with sufficient history")

        # Fundamentals: yfinance only exposes CURRENT fundamentals, so the
        # market-cap / ROE / D/E gate carries mild lookahead bias in a backtest.
        # We accept it (documented) — these are slow-moving and the gate is
        # coarse. Liquidity, ATR and all price-based factors are point-in-time.
        print(f"[Loading data] Fetching current fundamentals for {len(self.price_data)} stocks "
              f"(disk-cached; mild lookahead on the fundamental gate)...")
        self.fundamentals = {sym: get_fundamentals(sym) for sym in self.price_data}

    # -------------------------------------------------------------------------
    # Simulation
    # -------------------------------------------------------------------------

    def reset_state(self):
        """Resets portfolio/trade state so the same loaded data can be re-run
        over a different window (used by walk-forward)."""
        self.cash = self.initial_capital
        self.positions = {}
        self.peak_value = self.initial_capital
        self.kill_switch = False
        self._sector_rank_map = {}
        self.trades = []
        self.daily_values = []

    def run(self, quiet: bool = False, skip_load: bool = False):
        """
        Main backtest loop — simulates each trading day in sequence.
        quiet:     skip the verbose report, just return compute_metrics()
        skip_load: reuse already-loaded data (walk-forward preloads once)
        """
        if not skip_load:
            self.load_data()

        # Get all trading days in the backtest range
        if self.nifty_df is None:
            print("ERROR: Could not load Nifty 50 data")
            return None

        trading_days = self.nifty_df.index[
            (self.nifty_df.index >= self.start_date) &
            (self.nifty_df.index <= self.end_date)
        ]

        if not quiet:
            print(f"\n[Backtest] Simulating {len(trading_days)} trading days...\n")

        shortlist = []
        last_screen_week = None

        for sim_date in trading_days:
            # Slice all data up to sim_date (no lookahead — critical!)
            nifty_slice = self.nifty_df[self.nifty_df.index <= sim_date]
            price_slice = {
                sym: df[df.index <= sim_date]
                for sym, df in self.price_data.items()
                if len(df[df.index <= sim_date]) >= 220
            }
            sector_slice = {
                name: df[df.index <= sim_date]
                for name, df in self.sector_data.items()
                if df is not None and len(df[df.index <= sim_date]) > 63
            }

            current_prices = {
                sym: float(df["Close"].iloc[-1])
                for sym, df in price_slice.items()
            }

            # Point-in-time VIX (None if unavailable → real gate treats as caution)
            vix = self._vix_on(sim_date)

            # Weekly screen — runs once per ISO week, using the REAL screener
            week_num = sim_date.isocalendar()[1]
            if week_num != last_screen_week:
                shortlist = self._run_screen(price_slice, nifty_slice, sector_slice)
                last_screen_week = week_num
                ranked = rank_sectors(sector_slice)
                self._sector_rank_map = {n: i + 1 for i, n in enumerate(ranked)}

            # Regime gate — REAL check_regime (Nifty 200SMA + breadth + VIX + sector override)
            breadth_pct = compute_market_breadth(price_slice)
            regime_result = check_regime(nifty_slice, vix, breadth_pct, sector_data=sector_slice)
            regime_ok = regime_result["passed"]
            regime_size_mult = regime_result.get("regime_size_multiplier", 1.0)

            # Rebase any held position through a corporate action before stops
            # see an artificial -65% 'crash' (mirrors live reconciliation).
            self._rebase_corporate_actions(price_slice, current_prices)

            # If we're fully in cash, reset the drawdown high-water mark so a
            # past drawdown can't lock out entries forever (see rebase_peak_if_flat).
            if not self.positions and self.cash < self.peak_value:
                self.peak_value = self.cash

            # ── Circuit breaker (staged drawdown response) ──────────────────
            cb = circuit_breaker_actions(self._portfolio_view(current_prices), current_prices)
            cb_blocks_entries = cb["stage"] != "none"
            for symbol in cb["to_exit"]:
                df_s = price_slice.get(symbol)
                if df_s is not None and not df_s.empty:
                    self._execute_sell(symbol, float(df_s["Close"].iloc[-1]),
                                       f"CircuitBreaker:{cb['stage']}", sim_date)
            if cb["stage"] == "flatten":
                self.kill_switch = True
            if self.kill_switch:
                cb_blocks_entries = True

            # ── Exit checks — REAL check_all_exits per held position ────────
            for symbol in list(self.positions.keys()):
                df_s = price_slice.get(symbol)
                if df_s is None or df_s.empty:
                    continue
                result = check_all_exits(self.positions[symbol], df_s, nifty_slice)
                # Persist trailing-stop / highest-close state between days
                self.positions[symbol] = result["updated_position"]
                if result["exit_signal"]:
                    self._execute_sell(symbol, result["current_price"],
                                       result["exit_reason"], sim_date)

            # ── Entry checks — REAL check_entry_rules ───────────────────────
            vix_mult = get_position_size_multiplier(vix)
            combined_mult = vix_mult * regime_size_mult
            entered_today = False
            if regime_ok and not cb_blocks_entries and len(self.positions) < MAX_POSITIONS:
                positions_by_sector = self._positions_by_sector()
                total_capital = self.cash + sum(
                    current_prices.get(s, p["entry_price"]) * p["quantity"]
                    for s, p in self.positions.items()
                )
                for sym in shortlist:
                    if entered_today:
                        break  # one new position per day, matching live main.py
                    if sym in self.positions or sym not in price_slice:
                        continue
                    df_s = price_slice[sym]
                    funda = self.fundamentals.get(sym, {})
                    sector_name = _map_to_sector_index(funda.get("sector"), set()) or "Unknown"
                    if positions_by_sector.get(sector_name, 0) >= MAX_POSITIONS_PER_SECTOR:
                        continue
                    sector_rank = self._sector_rank_map.get(sector_name, 99)

                    entry = check_entry_rules(
                        symbol=sym, df=df_s, nifty_df=nifty_slice,
                        sector_rank=sector_rank, in_shortlist=True,
                        wallet_balance=self.cash,
                        current_positions=list(self.positions.keys()),
                        portfolio_drawdown=cb["drawdown"],
                        total_capital=total_capital,
                        size_multiplier=combined_mult,
                    )
                    if entry["buy_signal"]:
                        self._execute_buy(sym, entry, sector_name, sim_date,
                                          entered_via_override=(regime_size_mult < 1.0))
                        entered_today = True

            # Record daily portfolio value
            total = self.cash + sum(
                current_prices.get(sym, p["entry_price"]) * p["quantity"]
                for sym, p in self.positions.items()
            )
            self.peak_value = max(self.peak_value, total)
            drawdown = (total - self.peak_value) / self.peak_value
            self.daily_values.append({
                "date": sim_date,
                "portfolio_value": total,
                "cash": self.cash,
                "positions": len(self.positions),
                "drawdown": drawdown,
            })

        # Close all remaining open positions at end of backtest
        for sym in list(self.positions.keys()):
            df_s = self.price_data.get(sym)
            if df_s is not None and not df_s.empty:
                final_price = float(df_s[df_s.index <= self.end_date]["Close"].iloc[-1])
                self._execute_sell(sym, final_price, "Backtest end", self.end_date)

        if quiet:
            return self.compute_metrics()
        self._print_results()
        return self.compute_metrics()

    # -------------------------------------------------------------------------
    # Metrics (single source of truth for both the report and walk-forward)
    # -------------------------------------------------------------------------

    def compute_metrics(self) -> dict:
        """Headline performance metrics for the simulated window."""
        if not self.daily_values:
            return {"return": 0.0, "cagr": 0.0, "max_dd": 0.0, "sharpe": 0.0,
                    "trades": 0, "win_rate": 0.0, "alpha": 0.0, "final_value": self.initial_capital}
        dv = pd.DataFrame(self.daily_values).set_index("date")
        final_value = dv["portfolio_value"].iloc[-1]
        total_return = (final_value - self.initial_capital) / self.initial_capital
        years = max((self.end_date - self.start_date).days / 365.25, 1e-9)
        cagr = (final_value / self.initial_capital) ** (1 / years) - 1
        max_dd = dv["drawdown"].min()
        rets = dv["portfolio_value"].pct_change().dropna()
        sharpe = (rets.mean() / rets.std() * (252 ** 0.5)) if rets.std() > 0 else 0.0

        nifty_win = self.nifty_df[(self.nifty_df.index >= self.start_date) &
                                  (self.nifty_df.index <= self.end_date)]["Close"]
        nifty_ret = (nifty_win.iloc[-1] - nifty_win.iloc[0]) / nifty_win.iloc[0] if len(nifty_win) else 0.0

        trades_df = pd.DataFrame(self.trades) if self.trades else pd.DataFrame()
        win_rate = (len(trades_df[trades_df["pnl"] > 0]) / len(trades_df)) if len(trades_df) else 0.0
        return {
            "return": total_return, "cagr": cagr, "max_dd": max_dd, "sharpe": sharpe,
            "trades": len(trades_df), "win_rate": win_rate,
            "alpha": total_return - nifty_ret, "nifty_return": nifty_ret,
            "final_value": final_value,
        }

    # -------------------------------------------------------------------------
    # Strategy logic (mirrors main.py but operates on sliced historical data)
    # -------------------------------------------------------------------------

    def _run_screen(self, price_slice, nifty_slice, sector_slice) -> list[str]:
        """
        Weekly shortlist via the REAL screener (analysis/screener.run_weekly_screen).
        Same hard filters (price cap, liquidity, market cap, ATR, anti-speculation,
        fundamental gate), same composite scoring, same sector rotation as live.
        """
        funda_slice = {sym: self.fundamentals.get(sym, {}) for sym in price_slice}
        shortlist_df = run_weekly_screen(
            price_data=price_slice,
            nifty_df=nifty_slice,
            sector_data=sector_slice,
            fundamentals=funda_slice,
        )
        if shortlist_df is None or shortlist_df.empty:
            return []
        return shortlist_df["symbol"].tolist()

    # -------------------------------------------------------------------------
    # Order execution (with real NSE transaction costs + slippage)
    # -------------------------------------------------------------------------

    def _execute_buy(self, symbol: str, entry: dict, sector: str, sim_date,
                     entered_via_override: bool = False):
        """
        Records a simulated buy using the sizing decided by check_entry_rules.
        Applies buy-side charges into the cost basis so P&L is net of friction.
        """
        price = entry["limit_price"]
        quantity = entry["quantity"]
        stop = entry["stop_loss"]
        charges = buy_charges(price, quantity)
        cost = price * quantity + charges

        if cost > self.cash:
            return

        self.cash -= cost
        self.positions[symbol] = {
            "symbol": symbol,
            "entry_price": price,
            "entry_date": str(sim_date.date()),
            "quantity": quantity,
            "stop_loss": stop,
            "cost_basis": cost,
            "highest_close_since_entry": price,
            "trailing_stop_active": False,
            "trailing_stop_price": None,
            "sector": sector,
            "entered_via_override": entered_via_override,
            "last_seen_close": price,
            "last_seen_date": str(sim_date.date()),
        }

    def _execute_sell(self, symbol: str, price: float, reason: str, sim_date):
        """Records a simulated sell at a slightly adverse fill, net of charges."""
        if symbol not in self.positions:
            return
        pos = self.positions[symbol]
        fill_price = sell_fill_price(price)
        charges = sell_charges(fill_price, pos["quantity"])
        proceeds = fill_price * pos["quantity"] - charges
        cost_basis = pos.get("cost_basis", pos["entry_price"] * pos["quantity"])
        pnl = proceeds - cost_basis
        pnl_pct = pnl / cost_basis if cost_basis else 0.0

        self.cash += proceeds
        del self.positions[symbol]

        entry_date = pd.Timestamp(pos["entry_date"])
        hold_days = (sim_date - entry_date).days

        self.trades.append({
            "symbol": symbol,
            "entry_date": pos["entry_date"],
            "exit_date": str(sim_date.date()),
            "entry_price": pos["entry_price"],
            "exit_price": fill_price,
            "quantity": pos["quantity"],
            "charges": round(charges + 0, 2),
            "pnl": round(pnl, 2),
            "pnl_pct": round(pnl_pct, 4),
            "hold_days": hold_days,
            "exit_reason": reason,
        })


    # -------------------------------------------------------------------------
    # Results
    # -------------------------------------------------------------------------

    def _print_results(self):
        """Prints a comprehensive backtest performance report."""
        if not self.daily_values:
            print("No data to report.")
            return

        dv = pd.DataFrame(self.daily_values).set_index("date")
        trades_df = pd.DataFrame(self.trades) if self.trades else pd.DataFrame()

        final_value = dv["portfolio_value"].iloc[-1]
        total_return = (final_value - self.initial_capital) / self.initial_capital
        days_total = (self.end_date - self.start_date).days
        years = days_total / 365.25
        cagr = (final_value / self.initial_capital) ** (1 / years) - 1 if years > 0 else 0
        max_dd = dv["drawdown"].min()

        # Nifty comparison
        nifty_start = self.nifty_df[self.nifty_df.index >= self.start_date]["Close"].iloc[0]
        nifty_end = self.nifty_df[self.nifty_df.index <= self.end_date]["Close"].iloc[-1]
        nifty_return = (nifty_end - nifty_start) / nifty_start

        sep = "=" * 60

        print(f"\n{sep}")
        print(f"  BACKTEST RESULTS")
        print(f"  {str(self.start_date.date())} → {str(self.end_date.date())}")
        print(sep)

        print(f"\n── RETURNS ──────────────────────────────────────────")
        print(f"  Starting capital:    ₹{self.initial_capital:>10,.2f}")
        print(f"  Final value:         ₹{final_value:>10,.2f}")
        print(f"  Total return:         {total_return:>+10.2%}")
        print(f"  CAGR:                 {cagr:>+10.2%}")
        print(f"  Nifty 50 return:      {nifty_return:>+10.2%}  (benchmark)")
        print(f"  Alpha vs Nifty:       {total_return - nifty_return:>+10.2%}")

        print(f"\n── RISK ──────────────────────────────────────────────")
        print(f"  Max drawdown:         {max_dd:>+10.2%}")
        pnl_series = dv["portfolio_value"].pct_change().dropna()
        sharpe = (pnl_series.mean() / pnl_series.std() * (252 ** 0.5)) if pnl_series.std() > 0 else 0
        print(f"  Sharpe ratio:         {sharpe:>10.2f}  (>0.5 is good)")
        print(f"  Days in cash:         {int((dv['positions'] == 0).sum()):>10}  "
              f"({(dv['positions'] == 0).mean():.0%} of time)")

        if not trades_df.empty:
            winners = trades_df[trades_df["pnl"] > 0]
            losers = trades_df[trades_df["pnl"] <= 0]
            win_rate = len(winners) / len(trades_df) if len(trades_df) > 0 else 0

            print(f"\n── TRADES ────────────────────────────────────────────")
            print(f"  Total trades:         {len(trades_df):>10}")
            print(f"  Winners:              {len(winners):>10}  ({win_rate:.0%})")
            print(f"  Losers:               {len(losers):>10}  ({1-win_rate:.0%})")
            print(f"  Avg win:              ₹{winners['pnl'].mean():>9,.2f}  "
                  f"({winners['pnl_pct'].mean():+.1%})" if not winners.empty else "  Avg win:              ₹0")
            print(f"  Avg loss:             ₹{losers['pnl'].mean():>9,.2f}  "
                  f"({losers['pnl_pct'].mean():+.1%})" if not losers.empty else "  Avg loss:             ₹0")
            if not winners.empty and not losers.empty:
                profit_factor = abs(winners["pnl"].sum() / losers["pnl"].sum()) if losers["pnl"].sum() != 0 else 0
                print(f"  Profit factor:        {profit_factor:>10.2f}  (>1.5 is good)")
            print(f"  Avg hold (days):      {trades_df['hold_days'].mean():>10.1f}")
            print(f"  Best trade:           {trades_df['pnl_pct'].max():>+10.1%}  "
                  f"({trades_df.loc[trades_df['pnl_pct'].idxmax(), 'symbol']})")
            print(f"  Worst trade:          {trades_df['pnl_pct'].min():>+10.1%}  "
                  f"({trades_df.loc[trades_df['pnl_pct'].idxmin(), 'symbol']})")

            # Exit reason breakdown
            print(f"\n── EXIT REASONS ──────────────────────────────────────")
            exit_counts = trades_df["exit_reason"].value_counts()
            for reason, count in exit_counts.items():
                pnl_for_reason = trades_df[trades_df["exit_reason"] == reason]["pnl"].sum()
                sign = "+" if pnl_for_reason >= 0 else ""
                print(f"  {reason:<30} {count:>3} trades  P&L: {sign}₹{pnl_for_reason:,.0f}")

            # Top 5 trades
            print(f"\n── TOP 5 WINNING TRADES ──────────────────────────────")
            top5 = trades_df.nlargest(5, "pnl_pct")
            for _, t in top5.iterrows():
                print(f"  {t['symbol']:<14} {t['pnl_pct']:>+7.1%}  "
                      f"₹{t['entry_price']:.0f}→₹{t['exit_price']:.0f}  "
                      f"{t['hold_days']}d  [{t['exit_reason']}]")

            print(f"\n── TOP 5 LOSING TRADES ───────────────────────────────")
            bot5 = trades_df.nsmallest(5, "pnl_pct")
            for _, t in bot5.iterrows():
                print(f"  {t['symbol']:<14} {t['pnl_pct']:>+7.1%}  "
                      f"₹{t['entry_price']:.0f}→₹{t['exit_price']:.0f}  "
                      f"{t['hold_days']}d  [{t['exit_reason']}]")

            # Monthly P&L table
            print(f"\n── MONTHLY P&L ───────────────────────────────────────")
            dv_monthly = dv["portfolio_value"].resample("ME").last()
            dv_monthly_ret = dv_monthly.pct_change().dropna()
            for period, ret in dv_monthly_ret.items():
                bar = "█" * int(abs(ret) * 200)
                sign = "+" if ret >= 0 else ""
                color_open = "" if ret >= 0 else ""
                print(f"  {period.strftime('%b %Y')}  {sign}{ret:>6.2%}  {bar[:20]}")

        print(f"\n── EQUITY CURVE (text) ───────────────────────────────")
        _print_text_equity_curve(dv["portfolio_value"], self.initial_capital)

        print(f"\n{sep}")
        print(f"  Run 'python3 backtest.py --plot' to see the equity curve chart")
        print(f"  Trade log saved to: backtest_trades.csv")
        print(sep)

        # Save trade log
        if not trades_df.empty:
            trades_df.to_csv("backtest_trades.csv", index=False)


def _print_text_equity_curve(portfolio_series: pd.Series, initial: float):
    """Prints a simple ASCII equity curve in the terminal."""
    monthly = portfolio_series.resample("ME").last()
    if monthly.empty:
        return
    max_val = monthly.max()
    min_val = min(monthly.min(), initial)
    range_val = max_val - min_val if max_val != min_val else 1

    for dt, val in monthly.items():
        bar_len = int(((val - min_val) / range_val) * 40)
        bar = "▓" * bar_len
        diff_pct = (val - initial) / initial
        sign = "+" if diff_pct >= 0 else ""
        print(f"  {dt.strftime('%b %y')} ₹{val:>8,.0f}  {sign}{diff_pct:.1%}  {bar}")


def plot_equity_curve(backtester: Backtester):
    """Plots the equity curve vs Nifty 50 using matplotlib."""
    try:
        import matplotlib.pyplot as plt
        import matplotlib.dates as mdates
    except ImportError:
        print("Install matplotlib to see the chart: pip3 install matplotlib")
        return

    dv = pd.DataFrame(backtester.daily_values).set_index("date")
    portfolio_normalised = dv["portfolio_value"] / backtester.initial_capital * 100

    nifty = backtester.nifty_df[
        (backtester.nifty_df.index >= backtester.start_date) &
        (backtester.nifty_df.index <= backtester.end_date)
    ]["Close"]
    nifty_normalised = nifty / nifty.iloc[0] * 100

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(14, 8), gridspec_kw={"height_ratios": [3, 1]})
    fig.suptitle("Stock-Algo Backtest — Portfolio vs Nifty 50", fontsize=14, fontweight="bold")

    # Equity curve
    ax1.plot(portfolio_normalised.index, portfolio_normalised.values,
             color="#00b894", linewidth=2, label="Stock-Algo")
    ax1.plot(nifty_normalised.index, nifty_normalised.values,
             color="#0984e3", linewidth=1.5, linestyle="--", alpha=0.8, label="Nifty 50")
    ax1.axhline(y=100, color="gray", linewidth=0.8, linestyle=":")
    ax1.fill_between(portfolio_normalised.index, 100, portfolio_normalised.values,
                     where=(portfolio_normalised.values >= 100), alpha=0.1, color="#00b894")
    ax1.fill_between(portfolio_normalised.index, 100, portfolio_normalised.values,
                     where=(portfolio_normalised.values < 100), alpha=0.1, color="#d63031")
    ax1.set_ylabel("Portfolio Value (indexed to 100)")
    ax1.legend(loc="upper left")
    ax1.grid(True, alpha=0.3)
    ax1.xaxis.set_major_formatter(mdates.DateFormatter("%b '%y"))

    # Drawdown
    drawdown = dv["drawdown"] * 100
    ax2.fill_between(drawdown.index, 0, drawdown.values, color="#d63031", alpha=0.6)
    ax2.set_ylabel("Drawdown (%)")
    ax2.set_ylim(drawdown.min() * 1.2, 5)
    ax2.grid(True, alpha=0.3)
    ax2.xaxis.set_major_formatter(mdates.DateFormatter("%b '%y"))

    plt.tight_layout()
    plt.savefig("backtest_equity_curve.png", dpi=150, bbox_inches="tight")
    print("\n  Chart saved: backtest_equity_curve.png")
    plt.show()


# =============================================================================
# Walk-forward validation
# =============================================================================

def run_walk_forward(start_date, end_date, capital, window_months=6, step_months=3):
    """
    Rolling out-of-sample robustness check. This strategy fits no parameters,
    so "walk-forward" here means: replay it over a series of consecutive
    windows and report the distribution of outcomes — a single good (or bad)
    period proves little; consistency across windows is what matters.

    Data is loaded ONCE for the whole span, then each window is simulated by
    resetting portfolio state and slicing (no re-download, no lookahead).
    """
    from dateutil.relativedelta import relativedelta  # provided by python-dateutil
    span_start = pd.Timestamp(start_date)
    span_end = pd.Timestamp(end_date)

    bt = Backtester(str(span_start.date()), str(span_end.date()), capital)
    bt.load_data()

    windows = []
    win_start = span_start
    while True:
        win_end = win_start + relativedelta(months=window_months)
        if win_end > span_end:
            win_end = span_end
        windows.append((win_start, win_end))
        if win_end >= span_end:
            break
        win_start = win_start + relativedelta(months=step_months)

    print(f"\n{'='*72}")
    print(f"  WALK-FORWARD — {len(windows)} windows of {window_months}m, step {step_months}m")
    print(f"{'='*72}")
    header = f"  {'Window':<24} {'Return':>9} {'Nifty':>8} {'Alpha':>8} {'MaxDD':>8} {'Sharpe':>7} {'Trades':>7} {'Win%':>6}"
    print(header)
    print("  " + "-" * (len(header) - 2))

    import io, contextlib
    results = []
    for (ws, we) in windows:
        bt.start_date, bt.end_date = ws, we
        bt.reset_state()
        # Silence the per-week screener chatter; keep only the summary row.
        with contextlib.redirect_stdout(io.StringIO()):
            m = bt.run(quiet=True, skip_load=True)
        results.append(m)
        print(f"  {str(ws.date())}→{str(we.date())}  "
              f"{m['return']:>+8.1%} {m['nifty_return']:>+7.1%} {m['alpha']:>+7.1%} "
              f"{m['max_dd']:>+7.1%} {m['sharpe']:>7.2f} {m['trades']:>7} {m['win_rate']:>5.0%}")

    rets = [r["return"] for r in results]
    alphas = [r["alpha"] for r in results]
    print("  " + "-" * (len(header) - 2))
    pos = sum(1 for r in rets if r > 0)
    beat = sum(1 for a in alphas if a > 0)
    import statistics
    print(f"  Windows profitable:    {pos}/{len(rets)}")
    print(f"  Windows beating Nifty: {beat}/{len(rets)}")
    print(f"  Median return: {statistics.median(rets):+.1%}  |  Median alpha: {statistics.median(alphas):+.1%}")
    print(f"  Best: {max(rets):+.1%}  |  Worst: {min(rets):+.1%}")
    print(f"{'='*72}")
    print("  Consistency across windows matters more than any single number.")
    return results


# =============================================================================
# CLI entry point
# =============================================================================

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Backtest the stock-algo strategy on historical data")
    parser.add_argument("--years", type=float, default=1.0,
                        help="Number of years to backtest (default: 1)")
    parser.add_argument("--start", type=str, help="Start date YYYY-MM-DD (overrides --years)")
    parser.add_argument("--end", type=str, help="End date YYYY-MM-DD (default: today)")
    parser.add_argument("--capital", type=float, default=TOTAL_CAPITAL,
                        help=f"Starting capital in INR (default: {TOTAL_CAPITAL})")
    parser.add_argument("--plot", action="store_true",
                        help="Show equity curve chart (requires matplotlib)")
    parser.add_argument("--walkforward", action="store_true",
                        help="Rolling out-of-sample robustness analysis")
    parser.add_argument("--window-months", type=int, default=6,
                        help="Walk-forward window length in months (default: 6)")
    parser.add_argument("--step-months", type=int, default=3,
                        help="Walk-forward step between windows in months (default: 3)")
    args = parser.parse_args()

    end_date = args.end or datetime.today().strftime("%Y-%m-%d")
    if args.start:
        start_date = args.start
    else:
        start_dt = datetime.today() - timedelta(days=int(args.years * 365.25))
        start_date = start_dt.strftime("%Y-%m-%d")

    if args.walkforward:
        run_walk_forward(start_date, end_date, args.capital,
                         window_months=args.window_months, step_months=args.step_months)
    else:
        bt = Backtester(start_date=start_date, end_date=end_date, capital=args.capital)
        bt.run()
        if args.plot:
            plot_equity_curve(bt)
