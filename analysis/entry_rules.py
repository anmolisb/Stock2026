# =============================================================================
# analysis/entry_rules.py — All 9 entry condition checks
#
# Each check returns True/False with a plain-English reason.
# A stock must pass ALL rules before a buy signal is generated.
# =============================================================================

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pandas as pd
from config import (
    ENTRY_SMA_FAST, ENTRY_SMA_SLOW, ENTRY_RSI_MIN, ENTRY_RSI_MAX,
    EARNINGS_BLACKOUT_DAYS, PEAD_MIN_GAP_UP_PCT,
    VIX_FULL_BLOCK, VIX_REDUCE_THRESHOLD, VIX_REDUCE_MULTIPLIER,
    REGIME_SMA_PERIOD, BREADTH_MIN_PCT, REGIME_EXIT_DAYS,
    REGIME_REENTRY_DAYS, REGIME_ENTRY_BUFFER_PCT,
    TOTAL_CAPITAL, RISK_PER_TRADE_PCT, HARD_STOP_PCT,
    ENTRY_PRICE_BUFFER_PCT, MAX_POSITIONS, MAX_POSITIONS_PER_SECTOR,
    PORTFOLIO_DRAWDOWN_HALT, MAX_POSITION_PCT, MAX_TRADE_RISK_PCT,
    SECTOR_HEALTH_THRESHOLD, SECTOR_OVERRIDE_SIZE_PCT, TOP_SECTORS_COUNT,
)
from analysis.indicators import (
    is_above_sma, is_golden_cross, current_rsi, sma
)


# -----------------------------------------------------------------------------
# Regime gate (market-level checks)
# -----------------------------------------------------------------------------

def _nifty_cleared_for_entry(
    nifty_df: pd.DataFrame,
    sector_data: dict | None = None,
) -> tuple[bool, str, float]:
    """
    Two-stage Nifty filter for new entries, with sector-health override.

    Returns (allowed: bool, note: str, size_multiplier: float)

    ── Stage 1 — Broad market gate ──────────────────────────────────────────
    BLOCK:    Nifty is more than REGIME_ENTRY_BUFFER_PCT (0.5%) below 200 SMA.
    RE-ENTRY: Once recovered, must stay above for REGIME_REENTRY_DAYS (5) days.

    ── Stage 2 — Sector-health override ─────────────────────────────────────
    When the broad gate is CLOSED, scan all sector indices for health:
      Each sector scores 0-100 on 4 indicators:
        1. Momentum      — 3M return rank-normalised across sectors
        2. Structure     — above 200 SMA / golden-cross / neither
        3. Relative str  — 3M outperformance vs Nifty (scaled ±20pp → 0-100)
        4. Consistency   — % of last 20 days above 50 SMA

    If ANY sector scores ≥ SECTOR_HEALTH_THRESHOLD (60):
      → entries allowed for stocks IN THAT SECTOR ONLY
      → size_multiplier = SECTOR_OVERRIDE_SIZE_PCT (0.50) to respect macro headwind

    If NO sector clears the threshold → fully blocked (multiplier 0.0).
    """
    close = nifty_df["Close"]
    sma_200 = sma(close, 200).dropna()

    if len(sma_200) == 0:
        return False, "Insufficient data for 200 SMA", 0.0

    current_price = float(close.iloc[-1])
    current_sma   = float(sma_200.iloc[-1])
    gap_pct       = (current_price - current_sma) / current_sma

    broad_gate_open = False

    if gap_pct >= -REGIME_ENTRY_BUFFER_PCT:
        # Check re-entry streak
        close_aligned = close.reindex(sma_200.index)
        above  = close_aligned > sma_200 * (1 - REGIME_ENTRY_BUFFER_PCT)
        streak = 0
        for val in reversed(above.values):
            if val: streak += 1
            else:   break

        if streak >= REGIME_REENTRY_DAYS:
            broad_gate_open = True

    if broad_gate_open:
        return True, f"Nifty {gap_pct:+.2%} above 200 SMA ✓", 1.0

    # ── Broad gate is closed — check sector health override ──────────────────
    if sector_data:
        from analysis.screener import analyze_sectors
        sector_scores = analyze_sectors(sector_data, nifty_df)
        healthy = {n: s for n, s in sector_scores.items() if s["healthy"]}

        if healthy:
            names = ", ".join(
                f"{n} ({s['score']:.0f})" for n, s in
                sorted(healthy.items(), key=lambda x: -x[1]["score"])
            )
            return (
                True,
                f"Broad gate CLOSED (Nifty {gap_pct:+.2%} below 200 SMA) — "
                f"SECTOR OVERRIDE: {len(healthy)} healthy sector(s): {names}. "
                f"Entries at {SECTOR_OVERRIDE_SIZE_PCT:.0%} size only.",
                SECTOR_OVERRIDE_SIZE_PCT,
            )
        else:
            # Build a short summary of best sector scores for context
            if sector_scores:
                best = max(sector_scores.items(), key=lambda x: x[1]["score"])
                sector_note = (
                    f"Best sector: {best[0]} (score {best[1]['score']:.0f}/"
                    f"{SECTOR_HEALTH_THRESHOLD} threshold)"
                )
            else:
                sector_note = "No sector data available"
            return (
                False,
                f"Nifty {gap_pct:+.2%} below 200 SMA. No healthy sectors. {sector_note}",
                0.0,
            )

    # No sector data passed — fall back to original hard block
    return (
        False,
        f"Nifty {gap_pct:+.2%} below 200 SMA "
        f"(blocked when >{REGIME_ENTRY_BUFFER_PCT:.1%} below)",
        0.0,
    )


def check_regime(
    nifty_df: pd.DataFrame,
    vix: float | None,
    breadth_pct: float,
    sector_data: dict | None = None,
) -> dict:
    """
    Checks if the overall market is healthy enough to open new positions.
    Returns a result dict: {passed: bool, details: list of (check, pass, note)}

    Three components:
    1. Nifty 50 regime filter (with 0.5% noise buffer + 5-day re-entry confirmation)
    2. Market breadth > 50% of Nifty 500 above their 200 SMA
    3. India VIX below 22

    Why two-stage for Nifty?
    - BLOCKING: Only trigger when Nifty is meaningfully below 200 SMA (>0.5%), not
      on noise dips that recover within a day or two.
    - RE-ENTRY: Once Nifty recovers, require 5 consecutive days above before buying.
      This prevents deploying capital into false-start recoveries that fade back down.
    """
    details = []
    all_pass = True
    regime_size_multiplier = 1.0  # May be reduced by sector-override path

    # 1. Nifty 50 — two-stage filter (with sector-health override)
    nifty_ok, nifty_note, regime_size_multiplier = _nifty_cleared_for_entry(
        nifty_df, sector_data=sector_data
    )
    details.append(("Nifty 50 regime", nifty_ok, nifty_note))
    if not nifty_ok:
        all_pass = False

    # 2. Market breadth — relaxed to a WARNING when sector override is active
    #    (breadth being low is already priced into the 50% sector-override size)
    breadth_ok = breadth_pct >= BREADTH_MIN_PCT
    if not breadth_ok and nifty_ok and regime_size_multiplier < 1.0:
        # Sector override active → breadth gate becomes advisory, not blocking
        details.append((
            f"Market breadth > {BREADTH_MIN_PCT:.0%}",
            True,   # Don't block — sector override already halves size
            f"⚠ {breadth_pct:.1%} of Nifty 500 above 200 SMA (advisory — sector override active)",
        ))
    else:
        details.append((
            f"Market breadth > {BREADTH_MIN_PCT:.0%}",
            breadth_ok,
            f"{breadth_pct:.1%} of Nifty 500 above 200 SMA",
        ))
        if not breadth_ok:
            all_pass = False

    # 3. India VIX — always hard gate regardless of sector override
    if vix is not None:
        vix_ok = vix < VIX_FULL_BLOCK
        details.append((
            f"India VIX < {VIX_FULL_BLOCK}",
            vix_ok,
            f"VIX = {vix}",
        ))
        if not vix_ok:
            all_pass = False
    else:
        details.append(("India VIX", True, "VIX data unavailable — proceeding with caution"))

    return {
        "passed": all_pass,
        "details": details,
        "vix": vix,
        "breadth_pct": breadth_pct,
        "regime_size_multiplier": regime_size_multiplier,  # 1.0 = full, 0.5 = sector override
    }


def check_regime_exit(nifty_df: pd.DataFrame, consecutive_days: int = REGIME_EXIT_DAYS) -> bool:
    """
    Returns True if Nifty has closed below its 200-day SMA for
    REGIME_EXIT_DAYS consecutive days → trigger full portfolio exit.
    """
    close = nifty_df["Close"]
    sma_200 = sma(close, 200).dropna()
    if len(sma_200) < consecutive_days:
        return False
    close_aligned = close.reindex(sma_200.index)
    below = close_aligned < sma_200
    return bool(below.tail(consecutive_days).all())


def get_position_size_multiplier(vix: float | None) -> float:
    """
    Returns a multiplier for position size based on VIX level.
    Full size in calm markets, reduced in elevated fear.

    VIX < 15  → 1.0x (full size)
    VIX 15–22 → 0.75x (reduce)
    VIX > 22  → 0.0x (blocked — regime gate handles this)
    """
    if vix is None:
        return 1.0
    if vix >= VIX_FULL_BLOCK:
        return 0.0
    if vix >= VIX_REDUCE_THRESHOLD:
        return VIX_REDUCE_MULTIPLIER
    return 1.0


# -----------------------------------------------------------------------------
# Position sizing — single source of truth, scales from ₹5k to large accounts
# -----------------------------------------------------------------------------

def calculate_position_size(
    price: float,
    available_cash: float,
    total_capital: float | None = None,
    size_multiplier: float = 1.0,
) -> dict:
    """
    Risk-based position sizing that scales with account size.

    Returns dict:
        {quantity, limit_price, stop_loss, ok, reason}

    Algorithm:
      1. risk_target   = total_capital * RISK_PER_TRADE_PCT * size_multiplier  (e.g. 1%)
      2. stop          = HARD_STOP_PCT below entry; risk_per_share = limit - stop
      3. quantity      = floor(risk_target / risk_per_share)
      4. Cap quantity by:
           - concentration: position value ≤ total_capital * MAX_POSITION_PCT
           - affordability: position value ≤ available_cash
      5. If quantity rounds to 0 (one share already risks more than the target),
         allow a SINGLE share only if that share's risk ≤ total_capital *
         MAX_TRADE_RISK_PCT AND it fits the concentration + cash caps. Otherwise
         SKIP (ok=False) — the stock is simply too expensive/risky for the current
         account. This is what prevents a ₹3,000 stock from eating 60% of a ₹5k
         wallet and risking ~5% instead of 1%. As capital grows, the same stock
         naturally becomes sizeable again with no code change.
    """
    if total_capital is None:
        # Auto-derive from live portfolio: cash + mark-to-market of all open positions
        from portfolio.portfolio import load_portfolio, get_total_value
        _pf = load_portfolio()
        total_capital = get_total_value(_pf)

    limit_price = round(price * (1 + ENTRY_PRICE_BUFFER_PCT), 2)
    stop_loss = round(price * (1 - HARD_STOP_PCT), 2)
    risk_per_share = limit_price - stop_loss

    if risk_per_share <= 0:
        return {"quantity": 0, "limit_price": limit_price, "stop_loss": stop_loss,
                "ok": False, "reason": "Invalid stop (risk_per_share ≤ 0)"}

    risk_target = total_capital * RISK_PER_TRADE_PCT * size_multiplier
    max_position_value = total_capital * MAX_POSITION_PCT

    qty = int(risk_target / risk_per_share)
    # Concentration + affordability caps. The cash cap keeps ~0.3% headroom so
    # transaction charges (STT, stamp duty, etc.) never push cost above cash.
    cash_per_share = limit_price * 1.003
    qty = min(qty, int(max_position_value / limit_price), int(available_cash / cash_per_share))

    if qty < 1:
        # Sizing wants a single share — permit only within the hard safety rails.
        affordable = cash_per_share <= available_cash
        within_concentration = limit_price <= max_position_value
        within_risk_ceiling = risk_per_share <= total_capital * MAX_TRADE_RISK_PCT
        if affordable and within_concentration and within_risk_ceiling:
            qty = 1
        else:
            why = []
            if not within_risk_ceiling:
                why.append(
                    f"1-share risk ₹{risk_per_share:.0f} > "
                    f"{MAX_TRADE_RISK_PCT:.0%} cap (₹{total_capital * MAX_TRADE_RISK_PCT:.0f})"
                )
            if not within_concentration:
                why.append(
                    f"₹{limit_price:.0f} > {MAX_POSITION_PCT:.0%} position cap "
                    f"(₹{max_position_value:.0f})"
                )
            if not affordable:
                why.append(f"₹{limit_price:.0f} > available cash ₹{available_cash:.0f}")
            return {"quantity": 0, "limit_price": limit_price, "stop_loss": stop_loss,
                    "ok": False, "reason": "Too large for current capital — " + "; ".join(why)}

    return {
        "quantity": qty,
        "limit_price": limit_price,
        "stop_loss": stop_loss,
        "ok": True,
        "reason": (
            f"{qty} share(s) · risk ₹{qty * risk_per_share:.0f} "
            f"({qty * risk_per_share / total_capital:.1%} of capital) · "
            f"cost ₹{qty * limit_price:.0f} ({qty * limit_price / total_capital:.0%})"
        ),
    }


# -----------------------------------------------------------------------------
# Individual entry checks
# -----------------------------------------------------------------------------

def check_entry_rules(
    symbol: str,
    df: pd.DataFrame,
    nifty_df: pd.DataFrame,
    sector_rank: int,
    in_shortlist: bool,
    has_earnings_soon: bool = False,
    sentiment_strongly_negative: bool = False,
    wallet_balance: float | None = None,
    current_positions: list = None,
    current_positions_by_sector: dict = None,
    portfolio_drawdown: float = 0.0,
    total_capital: float | None = None,
    size_multiplier: float = 1.0,
) -> dict:
    """
    Checks all 9 entry rules for a stock. Returns full result with per-rule
    pass/fail and a final buy signal.

    Args:
        symbol:                     Stock symbol
        df:                         Stock OHLCV DataFrame
        nifty_df:                   Nifty 50 DataFrame
        sector_rank:                1-based rank of this stock's sector (1 = best)
        in_shortlist:               Is this stock in the top-10 weekly shortlist?
        has_earnings_soon:          Results announced within next 7 trading days?
        sentiment_strongly_negative: Is news sentiment very negative recently?
        wallet_balance:             Available cash in wallet
        current_positions:          List of currently held symbols
        current_positions_by_sector: {sector: count} of current holdings
        portfolio_drawdown:         Current drawdown from portfolio peak (negative float)

    Returns:
        {
            "buy_signal": True/False,
            "symbol": "...",
            "limit_price": ...,   # entry price to use
            "stop_loss": ...,     # initial stop-loss price
            "quantity": ...,      # number of shares to buy
            "rules": [...]        # list of (rule_name, passed, note)
        }
    """
    close = df["Close"]
    current_price = float(close.iloc[-1])
    current_positions = current_positions or []
    current_positions_by_sector = current_positions_by_sector or {}
    if total_capital is None or wallet_balance is None:
        from portfolio.portfolio import load_portfolio, get_total_value
        _pf = load_portfolio()
        if total_capital is None:
            total_capital = get_total_value(_pf)
        if wallet_balance is None:
            wallet_balance = _pf.get("cash", total_capital)

    rules = []
    all_pass = True

    def check(name: str, passed: bool, note: str = ""):
        nonlocal all_pass
        if not passed:
            all_pass = False
        rules.append((name, passed, note))

    # Rule 1: Must be in top-10 shortlist
    check("In weekly shortlist", in_shortlist,
          "Passed screener" if in_shortlist else "Not in top-10 — skip")

    # Rule 2: Price above 50-day SMA
    above_50 = is_above_sma(close, ENTRY_SMA_FAST)
    check(f"Price > {ENTRY_SMA_FAST}-day SMA", above_50,
          f"Price {current_price:.1f}")

    # Rule 3: Golden cross (50 SMA > 200 SMA)
    golden = is_golden_cross(close, ENTRY_SMA_FAST, ENTRY_SMA_SLOW)
    check(f"{ENTRY_SMA_FAST} SMA > {ENTRY_SMA_SLOW} SMA (Golden Cross)", golden)

    # Rule 4: RSI in range
    rsi_val = current_rsi(close)
    rsi_ok = rsi_val is not None and ENTRY_RSI_MIN <= rsi_val <= ENTRY_RSI_MAX
    check(f"RSI between {ENTRY_RSI_MIN}–{ENTRY_RSI_MAX}",
          rsi_ok, f"RSI = {rsi_val:.1f}" if rsi_val else "RSI unavailable")

    # Rule 5: No earnings blackout
    check("No earnings in next 7 days", not has_earnings_soon,
          "Earnings soon — skip" if has_earnings_soon else "Clear of earnings")

    # Rule 6: Top N sectors only
    sector_ok = sector_rank <= TOP_SECTORS_COUNT
    check(f"Sector in top {TOP_SECTORS_COUNT}", sector_ok,
          f"Sector rank #{sector_rank}")

    # Rule 7: Not strongly negative sentiment
    check("Sentiment not strongly negative", not sentiment_strongly_negative,
          "Sentiment warning" if sentiment_strongly_negative else "Sentiment OK")

    # Rule 8: Portfolio not in drawdown halt
    drawdown_ok = portfolio_drawdown > -PORTFOLIO_DRAWDOWN_HALT
    check(f"Portfolio drawdown < {PORTFOLIO_DRAWDOWN_HALT:.0%}",
          drawdown_ok, f"Portfolio drawdown: {portfolio_drawdown:.1%}")

    # Rule 9: Position limits
    not_already_held = symbol not in current_positions
    check("Not already holding this stock", not_already_held)

    position_count_ok = len(current_positions) < MAX_POSITIONS
    check(f"Under max {MAX_POSITIONS} positions", position_count_ok,
          f"Currently holding {len(current_positions)}")

    # Rule 10: Sector concentration
    # (we get symbol's sector from fundamentals in main.py and pass via sector_rank)
    # simplified here — checked in main orchestrator

    # Rule 11: Position can be sized safely within the risk + concentration rails.
    # This replaces the old "can I afford one share?" check with a real,
    # capital-scaling sizing decision (skips stocks too pricey/risky to size).
    sizing = calculate_position_size(
        price=current_price,
        available_cash=wallet_balance,
        total_capital=total_capital,
        size_multiplier=size_multiplier,
    )
    check("Position sizable within risk limits", sizing["ok"], sizing["reason"])

    # --- Calculate order details if all rules pass ---
    limit_price = None
    stop_loss = None
    quantity = None

    if all_pass:
        limit_price = sizing["limit_price"]
        stop_loss = sizing["stop_loss"]
        quantity = sizing["quantity"]

    return {
        "buy_signal": all_pass,
        "symbol": symbol,
        "limit_price": limit_price,
        "stop_loss": stop_loss,
        "quantity": quantity,
        "current_price": current_price,
        "rules": rules,
    }


# -----------------------------------------------------------------------------
# Post-Earnings Drift (PEAD) opportunity check
# -----------------------------------------------------------------------------

def check_pead_entry(
    symbol: str,
    df: pd.DataFrame,
    just_reported_earnings: bool,
    beat_estimates: bool,
) -> dict:
    """
    Checks if a Post-Earnings Drift entry opportunity exists.

    Conditions:
    - Company just reported earnings (yesterday or today)
    - Beat analyst estimates
    - Gapped up ≥5% on result day with above-average volume

    PEAD is a well-documented anomaly: stocks that beat earnings and gap up
    continue drifting upward for 30–60 days as the market slowly re-prices.
    """
    if not just_reported_earnings or not beat_estimates:
        return {"pead_signal": False, "reason": "No recent earnings beat"}

    close = df["Close"]
    volume = df["Volume"]

    # Gap up on earnings day = yesterday's price vs today's price
    if len(close) < 2:
        return {"pead_signal": False, "reason": "Insufficient data"}

    gap_up = (float(close.iloc[-1]) - float(close.iloc[-2])) / float(close.iloc[-2])
    avg_volume = float(volume.tail(20).mean())
    today_volume = float(volume.iloc[-1])
    high_volume = today_volume > avg_volume * 1.3  # 30% above average

    if gap_up >= PEAD_MIN_GAP_UP_PCT and high_volume:
        return {
            "pead_signal": True,
            "gap_up_pct": gap_up,
            "volume_vs_avg": today_volume / avg_volume,
            "reason": f"Beat estimates, gapped up {gap_up:.1%} on high volume",
        }

    return {
        "pead_signal": False,
        "gap_up_pct": gap_up,
        "reason": f"Gap {gap_up:.1%} insufficient or volume not elevated",
    }
