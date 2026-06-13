# =============================================================================
# analysis/exit_rules.py — All 5 exit layers checked daily for every position
#
# Each layer is independent. The first one that triggers → SELL.
# Layer 3 (dip warnings) needs 2 of 5 to trigger in the same week.
# =============================================================================

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pandas as pd
from datetime import datetime, timedelta
from config import (
    HARD_STOP_PCT, TRAILING_ACTIVATE_PCT, TRAILING_STOP_PCT,
    DIP_WARN_EMA_PERIOD, DIP_WARN_EMA_ABOVE_MIN_DAYS,
    DIP_WARN_RSI_DROP_FROM, DIP_WARN_RSI_DROP_TO,
    DIP_WARN_VOLUME_RATIO, DIP_WARN_UNDERPERFORM_DAYS,
    DIP_WARN_UNDERPERFORM_PCT, DIP_WARN_MACD_MIN_POSITIVE_DAYS,
    DIP_WARN_TRIGGER_COUNT, TIME_STOP_DAYS, TIME_STOP_MIN_GAIN_PCT,
    REGIME_EXIT_DAYS,
    EMERGENCY_SINGLE_DAY_DROP, EMERGENCY_VOLUME_SPIKE,
    EMERGENCY_BELOW_200_SMA, EMERGENCY_WARN_THRESHOLD,
)
from analysis.indicators import (
    current_rsi, price_just_crossed_below_ema, down_day_volume_ratio,
    relative_underperformance, macd_just_flipped_negative, sma, is_above_sma,
)


def check_all_exits(
    position: dict,
    df: pd.DataFrame,
    nifty_df: pd.DataFrame,
) -> dict:
    """
    Runs all 5 exit layers against a single held position.
    Returns a result dict. If any layer triggers, exit_signal = True.

    Args:
        position: Portfolio position dict, e.g.:
            {
                "symbol": "TCS",
                "entry_price": 3500.0,
                "entry_date": "2024-01-15",
                "quantity": 1,
                "stop_loss": 3220.0,
                "highest_close_since_entry": 3800.0,
                "trailing_stop_active": True,
                "trailing_stop_price": 3344.0,
            }
        df:         Stock OHLCV DataFrame (current)
        nifty_df:   Nifty 50 OHLCV DataFrame (current)

    Returns:
        {
            "exit_signal": True/False,
            "exit_reason": "Layer 1 — Hard stop" (if triggered),
            "layers": {layer_name: {triggered, note}},
            "current_price": float,
            "updated_position": dict  (with trailing stop updated if applicable)
        }
    """
    close = df["Close"]
    current_price = float(close.iloc[-1])
    entry_price = position["entry_price"]
    # Tolerant parse + tz-matched to the price index (handles tz-aware data and
    # non-standard date strings without crashing the whole exit check).
    entry_ts = _comparable_entry_ts(position.get("entry_date"), df.index)
    gain_pct = (current_price - entry_price) / entry_price

    layers = {}
    exit_triggered = False
    exit_reason = None

    # -------------------------------------------------------------------------
    # Layer 0 — Emergency Exit (overrides 5-day minimum hold)
    # Fires on extreme, high-confidence crash signals regardless of how long
    # the position has been held. Normal dip warnings need 5 days; these don't.
    # -------------------------------------------------------------------------
    emergency_triggered, emergency_reason = _check_emergency_exit(df, close, position, nifty_df)
    layers["Layer 0 — Emergency Exit"] = {
        "triggered": emergency_triggered,
        "note": emergency_reason or "No emergency signal",
    }
    if emergency_triggered and not exit_triggered:
        exit_triggered = True
        exit_reason = f"Layer 0 — Emergency: {emergency_reason}"

    # -------------------------------------------------------------------------
    # Layer 1 — Hard stop (immediate exit, no debate)
    # -------------------------------------------------------------------------
    hard_stop_price = entry_price * (1 - HARD_STOP_PCT)
    hard_stop_sma = _get_50sma(close)

    # The 50 SMA is used as a tighter stop ONLY after the first day.
    # On the day of purchase (days_held == 0 or 1) the SMA can be above entry
    # simply because the stock pulled back to a buy zone — using the SMA as a
    # stop on day 0 would exit a position that was just opened correctly.
    days_held_so_far = len(df[df.index > entry_ts])  # strictly AFTER entry bar
    use_sma_stop = hard_stop_sma and days_held_so_far >= 1

    effective_stop = (
        max(hard_stop_price, hard_stop_sma) if use_sma_stop else hard_stop_price
    )

    layer1_triggered = current_price <= effective_stop
    layers["Layer 1 — Hard Stop"] = {
        "triggered": layer1_triggered,
        "note": (
            f"Price {current_price:.1f} ≤ stop {effective_stop:.1f} "
            f"({'8% stop' if effective_stop == hard_stop_price else '50 SMA stop'})"
        ),
    }
    if layer1_triggered and not exit_triggered:
        exit_triggered = True
        exit_reason = "Layer 1 — Hard Stop"

    # -------------------------------------------------------------------------
    # Layer 2 — Trailing stop (only active once trade is up ≥10%)
    # -------------------------------------------------------------------------
    highest_close = position.get("highest_close_since_entry", entry_price)
    highest_close = max(highest_close, current_price)  # Update if new high

    trailing_active = gain_pct >= TRAILING_ACTIVATE_PCT or position.get("trailing_stop_active", False)
    trailing_stop_price = highest_close * (1 - TRAILING_STOP_PCT) if trailing_active else None

    layer2_triggered = trailing_active and current_price <= trailing_stop_price
    layers["Layer 2 — Trailing Stop"] = {
        "triggered": layer2_triggered,
        "note": (
            f"Trailing stop active at {trailing_stop_price:.1f}" if trailing_active
            else f"Not active yet (need +{TRAILING_ACTIVATE_PCT:.0%}, currently {gain_pct:.1%})"
        ),
    }
    if layer2_triggered and not exit_triggered:
        exit_triggered = True
        exit_reason = "Layer 2 — Trailing Stop"

    # -------------------------------------------------------------------------
    # Layer 3 — Dip early warnings (2 of 5 in the same week = exit)
    # Only active after 5 trading days held — avoids exiting stocks that were
    # already in a warning state on the day of purchase.
    # days_held_so_far already computed above (strictly after entry bar).
    # -------------------------------------------------------------------------
    warnings_fired = []

    if days_held_so_far >= 5:
        # Warning 1: Price crossed below 20-day EMA after 10+ days above
        if price_just_crossed_below_ema(close, period=DIP_WARN_EMA_PERIOD,
                                         min_days_above=DIP_WARN_EMA_ABOVE_MIN_DAYS):
            warnings_fired.append(f"Price broke below {DIP_WARN_EMA_PERIOD}-day EMA")

        # Warning 2: RSI dropped below 50 after being above 60
        if current_rsi(close) is not None and _rsi_dropped(close):
            warnings_fired.append("RSI dropped below 50 (was above 60)")

        # Warning 3: Distribution — down-day volume > 1.5× up-day volume
        dv_ratio = down_day_volume_ratio(df)
        if dv_ratio is not None and dv_ratio > DIP_WARN_VOLUME_RATIO:
            warnings_fired.append(f"Distribution: down-vol {dv_ratio:.1f}× up-vol")

        # Warning 4: Relative underperformance vs Nifty
        if relative_underperformance(close, nifty_df["Close"],
                                      days=DIP_WARN_UNDERPERFORM_DAYS,
                                      threshold=DIP_WARN_UNDERPERFORM_PCT):
            warnings_fired.append(f"Underperforming Nifty by >{DIP_WARN_UNDERPERFORM_PCT:.0%} over 10 days")

        # Warning 5: MACD histogram just flipped negative (after 15+ positive days)
        if macd_just_flipped_negative(close, min_positive_days=DIP_WARN_MACD_MIN_POSITIVE_DAYS):
            warnings_fired.append("MACD histogram flipped negative (was positive 15+ days)")

    layer3_triggered = len(warnings_fired) >= DIP_WARN_TRIGGER_COUNT
    layers["Layer 3 — Dip Warnings"] = {
        "triggered": layer3_triggered,
        "warnings_count": len(warnings_fired),
        "warnings": warnings_fired,
        "note": (
            f"Minimum hold period not reached ({days_held_so_far}/5 days)"
            if days_held_so_far < 5
            else f"{len(warnings_fired)}/5 warnings fired (need {DIP_WARN_TRIGGER_COUNT})"
        ),
    }
    if layer3_triggered and not exit_triggered:
        exit_triggered = True
        exit_reason = f"Layer 3 — Dip Warnings ({', '.join(warnings_fired[:2])})"

    # -------------------------------------------------------------------------
    # Layer 4 — Regime exit (Nifty below 200 SMA for N consecutive days)
    #
    # EXEMPTION for sector-override entries: positions opened via the
    # sector-health override were taken DELIBERATELY while Nifty was below its
    # 200 SMA, at half size, accepting that macro headwind. It is self-defeating
    # for the very same "Nifty below 200 SMA" condition to then force them out —
    # that whipsaws every override entry within a day or two. Such positions are
    # instead governed by their own hard stop, trailing stop, dip warnings and
    # the emergency layer. Full-regime entries (entered_via_override is False)
    # still get the macro regime exit. Day-0 is skipped regardless.
    # -------------------------------------------------------------------------
    nifty_close = nifty_df["Close"]
    nifty_sma200 = sma(nifty_close, 200).dropna()
    nifty_aligned = nifty_close.reindex(nifty_sma200.index)
    consecutive_below = int(
        (nifty_aligned < nifty_sma200).tail(REGIME_EXIT_DAYS).all()
    ) if len(nifty_sma200) >= REGIME_EXIT_DAYS else False

    entered_via_override = bool(position.get("entered_via_override", False))
    layer4_triggered = (
        bool(consecutive_below) and days_held_so_far >= 1 and not entered_via_override
    )
    layers["Layer 4 — Regime Exit"] = {
        "triggered": layer4_triggered,
        "note": (
            f"Nifty below 200 SMA for {REGIME_EXIT_DAYS} consecutive days"
            if layer4_triggered
            else ("Exempt — sector-override entry (governed by stock-level stops)"
                  if consecutive_below and entered_via_override
                  else "Skipped — position opened today (sector override entry)"
                  if days_held_so_far < 1 and consecutive_below
                  else "Market regime healthy")
        ),
    }
    if layer4_triggered and not exit_triggered:
        exit_triggered = True
        exit_reason = f"Layer 4 — Regime Exit (Nifty below 200 SMA {REGIME_EXIT_DAYS} days)"

    # -------------------------------------------------------------------------
    # Layer 5 — Time stop (no progress after 45 trading days)
    # -------------------------------------------------------------------------
    # Count trading days since entry
    stock_data_since_entry = df[df.index >= entry_ts]
    trading_days_held = len(stock_data_since_entry)
    time_stop_triggered = (
        trading_days_held >= TIME_STOP_DAYS
        and gain_pct < TIME_STOP_MIN_GAIN_PCT
    )
    layers["Layer 5 — Time Stop"] = {
        "triggered": time_stop_triggered,
        "note": (
            f"Held {trading_days_held} days, gain {gain_pct:.1%} "
            f"(need +{TIME_STOP_MIN_GAIN_PCT:.0%} within {TIME_STOP_DAYS} days)"
        ),
    }
    if time_stop_triggered and not exit_triggered:
        exit_triggered = True
        exit_reason = f"Layer 5 — Time Stop ({trading_days_held} days, only {gain_pct:.1%} gain)"

    # -------------------------------------------------------------------------
    # Update position state (trailing stop, highest close)
    # -------------------------------------------------------------------------
    updated_position = position.copy()
    updated_position["highest_close_since_entry"] = highest_close
    updated_position["trailing_stop_active"] = trailing_active
    updated_position["trailing_stop_price"] = trailing_stop_price
    updated_position["current_price"] = current_price
    updated_position["current_gain_pct"] = gain_pct
    updated_position["trading_days_held"] = trading_days_held

    return {
        "exit_signal": exit_triggered,
        "exit_reason": exit_reason,
        "layers": layers,
        "current_price": current_price,
        "gain_pct": gain_pct,
        "warnings_fired": warnings_fired,
        "updated_position": updated_position,
    }


# -----------------------------------------------------------------------------
# Private helpers
# -----------------------------------------------------------------------------

def _comparable_entry_ts(entry_date_str, index) -> pd.Timestamp:
    """
    Parse a stored entry_date robustly and return a Timestamp that is safe to
    compare against `index` (the price DataFrame's DatetimeIndex).

    Handles two real-world failure modes found in testing:
      - Non-standard date strings (e.g. "2024-01-15 09:15:00", hand-edited JSON):
        tolerant parse via pd.to_datetime instead of a rigid strptime format.
      - tz-aware price data (some yfinance configs): matches the index's tz so
        the comparison doesn't raise "Cannot compare tz-naive and tz-aware".
    """
    ts = pd.to_datetime(entry_date_str, errors="coerce")
    if ts is None or pd.isna(ts):
        # Unparseable — treat the whole available series as the holding window.
        ts = index[0] if len(index) else pd.Timestamp.now()
    ts = pd.Timestamp(ts).normalize()

    index_tz = getattr(index, "tz", None)
    if index_tz is not None:
        ts = ts.tz_localize(index_tz) if ts.tzinfo is None else ts.tz_convert(index_tz)
    elif ts.tzinfo is not None:
        ts = ts.tz_localize(None)
    return ts


def _get_50sma(close: pd.Series) -> float | None:
    """Returns the current 50-day SMA value."""
    sma_50 = sma(close, 50)
    val = sma_50.iloc[-1]
    return float(val) if not pd.isna(val) else None


def _rsi_dropped(close: pd.Series) -> bool:
    """Checks if RSI just dropped below 50 after being above 60."""
    from analysis.indicators import rsi
    rsi_vals = rsi(close, 14).dropna()
    if len(rsi_vals) < 5:
        return False
    current = float(rsi_vals.iloc[-1])
    if current >= DIP_WARN_RSI_DROP_TO:
        return False
    # Was above DIP_WARN_RSI_DROP_FROM in the last 10 days?
    return bool((rsi_vals.tail(10) > DIP_WARN_RSI_DROP_FROM).any())


def _check_emergency_exit(
    df: pd.DataFrame,
    close: pd.Series,
    position: dict,
    nifty_df: pd.DataFrame,
) -> tuple[bool, str | None]:
    """
    Checks for extreme crash signals that override the 5-day minimum hold.
    Returns (True, reason_string) if emergency exit is warranted.

    Four triggers — any ONE fires the exit:

    1. Single-day price drop ≥ 5%
       A stock falling 5%+ in one session signals a gap-down, earnings disaster,
       or news event. Holding through this risks doubling the loss.

    2. Price breaks below the 200-day SMA
       The 200 SMA is the structural trend line. Breaking it is not noise —
       it means the stock's long-term uptrend is compromised.

    3. Today's volume ≥ 5× the 20-day average on a red day
       Institutional panic selling. When big players dump at 5× normal volume,
       retail holders are the last ones out. Exit immediately.

    4. 3 or more of the 5 dip warnings fire simultaneously within 5 days
       If the stock was already in bad shape when bought (which shouldn't happen
       but can due to data timing), 3+ warnings firing together is not noise.
    """
    if len(close) < 2:
        return False, None

    current_price = float(close.iloc[-1])
    prev_price = float(close.iloc[-2])

    # --- Signal 1: Single-day crash ≥ 5% ---
    single_day_drop = (current_price - prev_price) / prev_price
    if single_day_drop <= -EMERGENCY_SINGLE_DAY_DROP:
        return True, f"Single-day crash {single_day_drop:.1%} (threshold: -{EMERGENCY_SINGLE_DAY_DROP:.0%})"

    # --- Signal 2: Price breaks below 200-day SMA ---
    if EMERGENCY_BELOW_200_SMA and len(close) >= 200:
        sma_200 = sma(close, 200).iloc[-1]
        if not pd.isna(sma_200) and current_price < float(sma_200):
            # Only trigger if price just crossed below (was above yesterday)
            prev_sma_200 = sma(close, 200).iloc[-2]
            if not pd.isna(prev_sma_200) and prev_price >= float(prev_sma_200):
                return True, f"Price broke below 200-day SMA (₹{float(sma_200):.1f})"

    # --- Signal 3: Panic volume on a red day ---
    if len(df) >= 21:
        today_vol = float(df["Volume"].iloc[-1])
        avg_vol_20 = float(df["Volume"].iloc[-21:-1].mean())
        is_red_day = current_price < prev_price
        if is_red_day and avg_vol_20 > 0 and (today_vol / avg_vol_20) >= EMERGENCY_VOLUME_SPIKE:
            vol_ratio = today_vol / avg_vol_20
            return True, f"Panic selling: volume {vol_ratio:.1f}× avg on red day"

    # --- Signal 4: 3+ dip warnings firing within 5 days ---
    # Requires at least 2 trading days held — prevents firing on a position
    # that was opened into a stock already showing pre-existing weakness.
    entry_ts_local = _comparable_entry_ts(position.get("entry_date"), close.index)
    days_held_signal4 = len(close[close.index > entry_ts_local])
    if days_held_signal4 >= 2:
        warn_count = 0
        if price_just_crossed_below_ema(close, DIP_WARN_EMA_PERIOD, DIP_WARN_EMA_ABOVE_MIN_DAYS):
            warn_count += 1
        if _rsi_dropped(close):
            warn_count += 1
        dv = down_day_volume_ratio(df)
        if dv and dv > DIP_WARN_VOLUME_RATIO:
            warn_count += 1
        if relative_underperformance(close, nifty_df["Close"],
                                      DIP_WARN_UNDERPERFORM_DAYS, DIP_WARN_UNDERPERFORM_PCT):
            warn_count += 1
        if macd_just_flipped_negative(close, DIP_WARN_MACD_MIN_POSITIVE_DAYS):
            warn_count += 1
        if warn_count >= EMERGENCY_WARN_THRESHOLD:
            return True, f"Cascade: {warn_count}/5 dip warnings fired simultaneously"

    return False, None
