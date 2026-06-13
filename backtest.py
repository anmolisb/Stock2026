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
import json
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
from data.fetcher import get_bulk_price_data, get_nifty50_data, get_sector_data
from data.nifty500 import get_nifty500_symbols
from analysis.indicators import (
    sma, rsi as rsi_series, atr_pct, price_return, relative_return,
    high_52w_proximity, volume_ratio, max_drawdown, is_above_sma,
    is_golden_cross, current_rsi, ema, macd, down_day_volume_ratio,
    price_just_crossed_below_ema, relative_underperformance,
    macd_just_flipped_negative,
)
from analysis.screener import rank_sectors, analyze_sectors, _normalize, passes_hard_filters


# =============================================================================
# Helper: Auto-detect current capital from portfolio
# =============================================================================

def get_current_portfolio_capital() -> float:
    """
    Reads current total capital from portfolio.json (if it exists).
    Falls back to TOTAL_CAPITAL from config if portfolio doesn't exist yet.
    
    This allows backtest to auto-use your actual current capital balance
    instead of hardcoded TOTAL_CAPITAL.
    """
    try:
        from portfolio.capital_manager import get_portfolio_value
        from portfolio.portfolio import load_portfolio
        
        portfolio = load_portfolio()
        stats = get_portfolio_value(portfolio)
        current_capital = stats["total_value"]
        
        return current_capital
    except (FileNotFoundError, ImportError, json.JSONDecodeError, KeyError):
        # Portfolio doesn't exist yet, or import failed
        return TOTAL_CAPITAL


# =============================================================================
# Backtester core
# =============================================================================

class Backtester:
    def __init__(self, start_date: str, end_date: str, capital: float = TOTAL_CAPITAL):
        self.start_date = pd.Timestamp(start_date)
        self.end_date = pd.Timestamp(end_date)
        self.initial_capital = capital

        # Portfolio state
        self.cash = capital
        self.positions = {}     # {symbol: position_dict}
        self.peak_value = capital

        # Trade log
        self.trades = []
        self.daily_values = []  # For equity curve

        # Data (loaded once, sliced per simulation day)
        self.price_data = {}
        self.nifty_df = None
        self.sector_data = {}

        print(f"\n{'='*60}")
        print(f"  BACKTEST: {start_date} → {end_date}")
        print(f"  Capital: ₹{capital:,.0f}")
        print(f"{'='*60}")

    # -------------------------------------------------------------------------
    # Data loading
    # -------------------------------------------------------------------------

    def load_data(self):
        """Loads all historical price data needed for the backtest period."""
        # Add 300-day buffer before start for indicator warm-up (200 SMA needs 200 days)
        fetch_start = self.start_date - timedelta(days=300)
        days_total = (self.end_date - fetch_start).days

        print(f"\n[Loading data] Fetching {days_total} days of history...")

        self.nifty_df = get_nifty50_data(days=days_total)
        self.sector_data = get_sector_data(SECTOR_INDICES, days=days_total)

        symbols = get_nifty500_symbols()
        print(f"[Loading data] Fetching price data for {len(symbols)} stocks...")
        self.price_data = get_bulk_price_data(symbols, days=days_total)

        # Filter to only symbols with sufficient data
        self.price_data = {
            sym: df for sym, df in self.price_data.items()
            if df is not None and len(df) >= 220
        }
        print(f"[Loading data] ✓ {len(self.price_data)} stocks with sufficient history")

    # -------------------------------------------------------------------------
    # Simulation
    # -------------------------------------------------------------------------

    def run(self):
        """Main backtest loop — simulates each trading day in sequence."""
        self.load_data()

        # Get all trading days in the backtest range
        if self.nifty_df is None:
            print("ERROR: Could not load Nifty 50 data")
            return

        trading_days = self.nifty_df.index[
            (self.nifty_df.index >= self.start_date) &
            (self.nifty_df.index <= self.end_date)
        ]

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

            # Weekly screen (run on Mondays or first day of each week)
            week_num = sim_date.isocalendar()[1]
            if week_num != last_screen_week:
                shortlist = self._run_screen(price_slice, nifty_slice, sector_slice, sim_date)
                last_screen_week = week_num

            # Regime gate (returns allowed + size multiplier for sector-override path)
            regime_ok, regime_size_mult = self._check_regime(nifty_slice, price_slice, sector_slice)

            # Exit checks
            for symbol in list(self.positions.keys()):
                df_s = price_slice.get(symbol)
                if df_s is None or df_s.empty:
                    continue
                exit_result = self._check_exits(symbol, df_s, nifty_slice, sim_date)
                if exit_result["exit"]:
                    self._execute_sell(
                        symbol, float(df_s["Close"].iloc[-1]),
                        exit_result["reason"], sim_date
                    )

            # Entry checks (only if regime gate passed)
            if regime_ok and len(self.positions) < MAX_POSITIONS:
                for sym in shortlist:
                    if sym in self.positions or sym not in price_slice:
                        continue
                    df_s = price_slice[sym]
                    if self._check_entry(sym, df_s, nifty_slice, regime_size_mult):
                        price = float(df_s["Close"].iloc[-1])
                        self._execute_buy(sym, price, sim_date, regime_size_mult)
                        if len(self.positions) >= MAX_POSITIONS:
                            break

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

        self._print_results()

    # -------------------------------------------------------------------------
    # Strategy logic (mirrors main.py but operates on sliced historical data)
    # -------------------------------------------------------------------------

    def _run_screen(self, price_slice, nifty_slice, sector_slice, sim_date) -> list[str]:
        """Runs weekly screen, returns shortlist of top symbols."""
        ranked = rank_sectors(sector_slice)
        top_sectors = set(ranked[:TOP_SECTORS_COUNT])

        scores = []
        for sym, df in price_slice.items():
            if len(df) < 220:
                continue
            price = float(df["Close"].iloc[-1])
            if price > 3000:
                continue

            # Quick quality pass
            atr = atr_pct(df)
            if atr is None or not (ATR_PCT_MIN <= atr <= ATR_PCT_MAX):
                continue

            # Score
            close = df["Close"]
            nifty_close = nifty_slice["Close"]
            r6 = price_return(close, 126)
            r3 = price_return(close, 63)
            rs = relative_return(close, nifty_close, 126)
            prox = high_52w_proximity(close)
            vr = volume_ratio(df["Volume"])
            dd = max_drawdown(close, 126)

            score = (
                _normalize(r6, -0.30, 0.50) * SCORE_WEIGHTS["return_6m"] +
                _normalize(r3, -0.20, 0.40) * SCORE_WEIGHTS["return_3m"] +
                _normalize(rs, -0.20, 0.30) * SCORE_WEIGHTS["rs_vs_nifty"] +
                _normalize(prox, 0.60, 1.00) * SCORE_WEIGHTS["high_52w_proximity"] +
                _normalize(vr, 0.70, 1.50) * SCORE_WEIGHTS["volume_trend"] +
                _normalize(dd, -0.60, -0.05) * SCORE_WEIGHTS["low_drawdown"] +
                0.5 * (SCORE_WEIGHTS["rs_vs_sector"] + SCORE_WEIGHTS["eps_revision"] +
                       SCORE_WEIGHTS["fundamental_gate"])
            )
            scores.append((sym, score))

        scores.sort(key=lambda x: x[1], reverse=True)
        return [sym for sym, _ in scores[:SHORTLIST_SIZE]]

    def _check_regime(self, nifty_slice, price_slice, sector_slice=None) -> tuple[bool, float]:
        """
        Returns (allowed: bool, size_multiplier: float).

        Mirrors analysis/entry_rules._nifty_cleared_for_entry:
        1. Block if Nifty is >0.5% below 200 SMA (ignores noise dips)
        2. Re-entry requires REGIME_REENTRY_DAYS consecutive days above
        3. Sector-health override: if broad gate is closed but ≥1 sector
           scores ≥ SECTOR_HEALTH_THRESHOLD, allow entries at 50% size.
        """
        if len(nifty_slice) < 200:
            return False, 0.0

        close = nifty_slice["Close"]
        sma_200 = sma(close, 200).dropna()
        if len(sma_200) == 0:
            return False, 0.0

        current_price = float(close.iloc[-1])
        current_sma   = float(sma_200.iloc[-1])
        gap_pct = (current_price - current_sma) / current_sma

        broad_gate_open = False
        if gap_pct >= -REGIME_ENTRY_BUFFER_PCT:
            close_aligned = close.reindex(sma_200.index)
            above = close_aligned > sma_200 * (1 - REGIME_ENTRY_BUFFER_PCT)
            streak = sum(1 for _ in (
                v for v in reversed(above.values) if v
            ) for _ in [None] if True)
            # Re-count properly
            streak = 0
            for val in reversed(above.values):
                if val: streak += 1
                else:   break
            if streak >= REGIME_REENTRY_DAYS:
                broad_gate_open = True

        if broad_gate_open:
            # Breadth check (advisory only — doesn't hard-block in sector-override mode)
            above_count = sum(
                1 for df in price_slice.values()
                if df is not None and len(df) >= 200 and is_above_sma(df["Close"], 200)
            )
            total = len(price_slice)
            if total > 0 and (above_count / total) < BREADTH_MIN_PCT:
                return False, 0.0
            return True, 1.0

        # Broad gate closed — check sector health override
        if sector_slice:
            sector_scores = analyze_sectors(sector_slice, nifty_slice)
            from config import SECTOR_HEALTH_THRESHOLD, SECTOR_OVERRIDE_SIZE_PCT
            healthy = [n for n, s in sector_scores.items() if s["healthy"]]
            if healthy:
                return True, SECTOR_OVERRIDE_SIZE_PCT

        return False, 0.0

    def _check_entry(self, symbol: str, df: pd.DataFrame, nifty_slice: pd.DataFrame, size_mult: float = 1.0) -> bool:
        """Returns True if all entry conditions are met."""
        close = df["Close"]
        if len(close) < 200:
            return False

        # Price > 50 SMA
        if not is_above_sma(close, ENTRY_SMA_FAST):
            return False

        # Golden cross
        if not is_golden_cross(close, ENTRY_SMA_FAST, ENTRY_SMA_SLOW):
            return False

        # RSI in range
        rsi_val = current_rsi(close)
        if rsi_val is None or not (ENTRY_RSI_MIN <= rsi_val <= ENTRY_RSI_MAX):
            return False

        # Sufficient cash
        price = float(close.iloc[-1])
        if self.cash < price:
            return False

        return True

    def _check_exits(self, symbol: str, df: pd.DataFrame, nifty_slice: pd.DataFrame,
                     sim_date) -> dict:
        """Checks all 5 exit layers. Returns {exit: bool, reason: str}."""
        pos = self.positions[symbol]
        close = df["Close"]
        current_price = float(close.iloc[-1])
        entry_price = pos["entry_price"]
        gain_pct = (current_price - entry_price) / entry_price

        # Layer 0: Emergency exit (overrides 5-day minimum hold)
        if len(close) >= 2:
            prev_price = float(close.iloc[-2])
            # Signal 1: Single-day crash ≥5%
            single_day_drop = (current_price - prev_price) / prev_price
            if single_day_drop <= -EMERGENCY_SINGLE_DAY_DROP:
                return {"exit": True, "reason": f"L0:Emergency(crash{single_day_drop:.1%})"}

            # Signal 2: Price just broke below 200-day SMA
            if EMERGENCY_BELOW_200_SMA and len(close) >= 200:
                sma200 = sma(close, 200)
                sma200_val = sma200.iloc[-1]
                sma200_prev = sma200.iloc[-2]
                if (not pd.isna(sma200_val) and not pd.isna(sma200_prev)
                        and current_price < float(sma200_val)
                        and prev_price >= float(sma200_prev)):
                    return {"exit": True, "reason": f"L0:Emergency(below200SMA)"}

            # Signal 3: Panic volume on a red day
            if len(df) >= 21:
                today_vol = float(df["Volume"].iloc[-1])
                avg_vol_20 = float(df["Volume"].iloc[-21:-1].mean())
                if (current_price < prev_price and avg_vol_20 > 0
                        and (today_vol / avg_vol_20) >= EMERGENCY_VOLUME_SPIKE):
                    vol_ratio_val = today_vol / avg_vol_20
                    return {"exit": True, "reason": f"L0:Emergency(panic{vol_ratio_val:.1f}xvol)"}

            # Signal 4: Cascade — 3+ of 5 dip warnings fire (no 5-day guard)
            warn_count = 0
            if price_just_crossed_below_ema(close, DIP_WARN_EMA_PERIOD, DIP_WARN_EMA_ABOVE_MIN_DAYS):
                warn_count += 1
            rsi_v = current_rsi(close)
            if rsi_v is not None and rsi_v < DIP_WARN_RSI_DROP_TO:
                rsi_vals = rsi_series(close, 14).dropna()
                if len(rsi_vals) >= 10 and (rsi_vals.tail(10) > DIP_WARN_RSI_DROP_FROM).any():
                    warn_count += 1
            dv = down_day_volume_ratio(df)
            if dv and dv > DIP_WARN_VOLUME_RATIO:
                warn_count += 1
            if relative_underperformance(close, nifty_slice["Close"],
                                         DIP_WARN_UNDERPERFORM_DAYS, DIP_WARN_UNDERPERFORM_PCT):
                warn_count += 1
            if macd_just_flipped_negative(close, DIP_WARN_MACD_MIN_POSITIVE_DAYS):
                warn_count += 1
            if warn_count >= EMERGENCY_WARN_THRESHOLD:
                return {"exit": True, "reason": f"L0:Emergency(cascade{warn_count}/5)"}

        # Layer 1: Hard stop
        hard_stop = entry_price * (1 - HARD_STOP_PCT)
        sma50_val = sma(close, 50).iloc[-1]
        effective_stop = max(hard_stop, float(sma50_val)) if not pd.isna(sma50_val) else hard_stop
        if current_price <= effective_stop:
            return {"exit": True, "reason": "L1:HardStop"}

        # Layer 2: Trailing stop
        highest = max(pos.get("highest_close", entry_price), current_price)
        pos["highest_close"] = highest
        if gain_pct >= TRAILING_ACTIVATE_PCT:
            pos["trailing_active"] = True
        if pos.get("trailing_active"):
            trail = highest * (1 - TRAILING_STOP_PCT)
            old_trail = pos.get("trail_price") or 0.0   # None-safe default
            pos["trail_price"] = max(trail, old_trail)
            if current_price <= pos["trail_price"]:
                return {"exit": True, "reason": "L2:TrailingStop"}

        # Layer 3: Dip warnings (2 of 5)
        # Only check after 5 trading days held — prevents buying into a stock
        # that was already in a warning state and exiting the same/next day.
        entry_date_ts = pd.Timestamp(pos["entry_date"])
        days_held = len(df[df.index >= entry_date_ts])

        if days_held >= 5:
            warnings = 0
            if price_just_crossed_below_ema(close, DIP_WARN_EMA_PERIOD, DIP_WARN_EMA_ABOVE_MIN_DAYS):
                warnings += 1
            rsi_val = current_rsi(close)
            if rsi_val and rsi_val < DIP_WARN_RSI_DROP_TO:
                rsi_vals = rsi_series(close, 14).dropna()
                if len(rsi_vals) >= 10 and (rsi_vals.tail(10) > DIP_WARN_RSI_DROP_FROM).any():
                    warnings += 1
            dv = down_day_volume_ratio(df)
            if dv and dv > DIP_WARN_VOLUME_RATIO:
                warnings += 1
            if relative_underperformance(close, nifty_slice["Close"],
                                         DIP_WARN_UNDERPERFORM_DAYS, DIP_WARN_UNDERPERFORM_PCT):
                warnings += 1
            if macd_just_flipped_negative(close, DIP_WARN_MACD_MIN_POSITIVE_DAYS):
                warnings += 1
            if warnings >= DIP_WARN_TRIGGER_COUNT:
                return {"exit": True, "reason": f"L3:DipWarning({warnings}/5)"}

        # Layer 4: Regime exit
        nifty_close = nifty_slice["Close"]
        nifty_sma200 = sma(nifty_close, 200).dropna()
        nifty_aligned = nifty_close.reindex(nifty_sma200.index)
        if len(nifty_sma200) >= REGIME_EXIT_DAYS and (nifty_aligned < nifty_sma200).tail(REGIME_EXIT_DAYS).all():
            return {"exit": True, "reason": "L4:RegimeExit"}

        # Layer 5: Time stop
        entry_date = pd.Timestamp(pos["entry_date"])
        df_since_entry = df[df.index >= entry_date]
        days_held = len(df_since_entry)
        if days_held >= TIME_STOP_DAYS and gain_pct < TIME_STOP_MIN_GAIN_PCT:
            return {"exit": True, "reason": f"L5:TimeStop({days_held}d,{gain_pct:.1%})"}

        return {"exit": False, "reason": ""}

    # -------------------------------------------------------------------------
    # Order execution
    # -------------------------------------------------------------------------

    def _execute_buy(self, symbol: str, price: float, sim_date, size_mult: float = 1.0):
        """Records a simulated buy. size_mult < 1.0 when sector-override path is active."""
        stop = price * (1 - HARD_STOP_PCT)
        risk_per_share = price - stop
        risk_amount = self.cash * RISK_PER_TRADE_PCT * size_mult
        quantity = max(1, int(risk_amount / risk_per_share)) if risk_per_share > 0 else 1
        cost = price * quantity

        if cost > self.cash:
            return

        self.cash -= cost
        self.positions[symbol] = {
            "symbol": symbol,
            "entry_price": price,
            "entry_date": str(sim_date.date()),
            "quantity": quantity,
            "cost": cost,
            "highest_close": price,
            "trailing_active": False,
            "trail_price": None,
        }

    def _execute_sell(self, symbol: str, price: float, reason: str, sim_date):
        """Records a simulated sell."""
        if symbol not in self.positions:
            return
        pos = self.positions[symbol]
        proceeds = price * pos["quantity"]
        pnl = proceeds - pos["cost"]
        pnl_pct = pnl / pos["cost"]

        self.cash += proceeds
        del self.positions[symbol]

        entry_date = pd.Timestamp(pos["entry_date"])
        hold_days = (sim_date - entry_date).days

        self.trades.append({
            "symbol": symbol,
            "entry_date": pos["entry_date"],
            "exit_date": str(sim_date.date()),
            "entry_price": pos["entry_price"],
            "exit_price": price,
            "quantity": pos["quantity"],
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
# CLI entry point
# =============================================================================

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Backtest the stock-algo strategy on historical data")
    parser.add_argument("--years", type=float, default=1.0,
                        help="Number of years to backtest (default: 1)")
    parser.add_argument("--start", type=str, help="Start date YYYY-MM-DD (overrides --years)")
    parser.add_argument("--end", type=str, help="End date YYYY-MM-DD (default: today)")
    parser.add_argument("--capital", type=float, default=None,
                        help=f"Starting capital in INR (default: auto-detect from portfolio, fallback {TOTAL_CAPITAL})")
    parser.add_argument("--plot", action="store_true",
                        help="Show equity curve chart (requires matplotlib)")
    args = parser.parse_args()

    end_date = args.end or datetime.today().strftime("%Y-%m-%d")
    if args.start:
        start_date = args.start
    else:
        start_dt = datetime.today() - timedelta(days=int(args.years * 365.25))
        start_date = start_dt.strftime("%Y-%m-%d")

    # Use provided capital, or auto-detect from portfolio
    capital = args.capital if args.capital is not None else get_current_portfolio_capital()

    bt = Backtester(start_date=start_date, end_date=end_date, capital=capital)
    bt.run()

    if args.plot:
        plot_equity_curve(bt)
