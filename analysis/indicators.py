# =============================================================================
# analysis/indicators.py — All technical indicator calculations
#
# Pure functions: take a DataFrame, return a number or Series.
# No side effects. Easy to test individually.
# =============================================================================

import numpy as np
import pandas as pd


# -----------------------------------------------------------------------------
# Trend indicators
# -----------------------------------------------------------------------------

def sma(series: pd.Series, period: int) -> pd.Series:
    """Simple Moving Average — average of last N closing prices."""
    return series.rolling(window=period, min_periods=period).mean()


def ema(series: pd.Series, period: int) -> pd.Series:
    """Exponential Moving Average — like SMA but recent prices weigh more."""
    return series.ewm(span=period, adjust=False, min_periods=period).mean()


def is_golden_cross(close: pd.Series, fast: int = 50, slow: int = 200) -> bool:
    """
    Returns True if the fast SMA is above the slow SMA (uptrend confirmed).
    This is called a 'Golden Cross' — the short-term average has crossed above
    the long-term average, signalling a healthy bull trend.
    """
    if len(close) < slow:
        return False
    sma_fast = sma(close, fast)
    sma_slow = sma(close, slow)
    if sma_fast.isna().iloc[-1] or sma_slow.isna().iloc[-1]:
        return False
    return float(sma_fast.iloc[-1]) > float(sma_slow.iloc[-1])


def price_vs_sma(close: pd.Series, period: int) -> float | None:
    """
    Returns how far the current price is from its SMA as a percentage.
    Positive = above SMA (bullish). Negative = below SMA (bearish).
    E.g. 0.05 means price is 5% above the SMA.
    """
    if len(close) < period:
        return None
    sma_val = sma(close, period).iloc[-1]
    if pd.isna(sma_val) or sma_val == 0:
        return None
    return (float(close.iloc[-1]) - float(sma_val)) / float(sma_val)


def is_above_sma(close: pd.Series, period: int) -> bool:
    """Returns True if the latest price is above its N-period SMA."""
    pct = price_vs_sma(close, period)
    return pct is not None and pct > 0


# -----------------------------------------------------------------------------
# Momentum indicators
# -----------------------------------------------------------------------------

def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """
    Relative Strength Index (0–100).
    Above 70 = overbought (stock has run too far too fast).
    Below 30 = oversold (stock has fallen too far).
    We want 50–68 for entry: momentum present but not exhausted.
    """
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = (-delta).clip(lower=0)
    avg_gain = gain.ewm(com=period - 1, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(com=period - 1, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    return 100 - (100 / (1 + rs))


def current_rsi(close: pd.Series, period: int = 14) -> float | None:
    """Returns the most recent RSI value as a float."""
    r = rsi(close, period)
    val = r.iloc[-1]
    return float(val) if not pd.isna(val) else None


def price_return(close: pd.Series, days: int) -> float | None:
    """
    Returns the percentage price return over the last N trading days.
    E.g. 0.15 means +15% return.
    """
    if len(close) < days + 1:
        return None
    start = float(close.iloc[-(days + 1)])
    end = float(close.iloc[-1])
    if start == 0:
        return None
    return (end - start) / start


def relative_return(stock_close: pd.Series, bench_close: pd.Series, days: int) -> float | None:
    """
    How much has a stock outperformed (or underperformed) a benchmark over N days?
    Positive = stock beat the benchmark. Negative = stock lagged.
    E.g. 0.08 means stock returned 8% more than Nifty 50.
    """
    stock_ret = price_return(stock_close, days)
    bench_ret = price_return(bench_close, days)
    if stock_ret is None or bench_ret is None:
        return None
    return stock_ret - bench_ret


# -----------------------------------------------------------------------------
# Volatility indicators
# -----------------------------------------------------------------------------

def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    Average True Range — measures how much a stock typically moves each day.
    High ATR = volatile stock. Low ATR = quiet stock.
    We want ATR/price between 1.5%–5%.
    """
    high = df["High"]
    low = df["Low"]
    prev_close = df["Close"].shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs(),
    ], axis=1).max(axis=1)
    return tr.ewm(span=period, adjust=False, min_periods=period).mean()


def atr_pct(df: pd.DataFrame, period: int = 14) -> float | None:
    """
    ATR as a percentage of current price.
    E.g. 0.02 = stock moves about 2% per day on average.
    """
    if len(df) < period + 1:
        return None
    atr_val = atr(df, period).iloc[-1]
    price = float(df["Close"].iloc[-1])
    if pd.isna(atr_val) or price == 0:
        return None
    return float(atr_val) / price


# -----------------------------------------------------------------------------
# Volume indicators
# -----------------------------------------------------------------------------

def volume_ratio(volume: pd.Series, fast: int = 20, slow: int = 50) -> float | None:
    """
    20-day average volume divided by 50-day average volume.
    > 1.0 = volume is picking up (accumulation — people are buying more).
    < 1.0 = volume is declining (distribution — selling).
    """
    if len(volume) < slow:
        return None
    fast_avg = float(volume.tail(fast).mean())
    slow_avg = float(volume.tail(slow).mean())
    if slow_avg == 0:
        return None
    return fast_avg / slow_avg


def down_day_volume_ratio(df: pd.DataFrame, window: int = 20) -> float | None:
    """
    Ratio of average volume on down days vs up days over the last N days.
    > 1.5 = more volume when selling = institutional distribution = warning sign.
    """
    # Use window+1 rows so the first bar in the window has a valid prior close,
    # then drop the leading NaN. Otherwise the first bar's shift(1) is NaN and it
    # gets silently bucketed as a "down day", contaminating the ratio.
    recent = df.tail(window + 1).copy()
    direction = recent["Close"] > recent["Close"].shift(1)
    recent = recent.iloc[1:]            # drop the bar whose prior close is unknown
    direction = direction.iloc[1:]
    up_vol = recent.loc[direction, "Volume"].mean()
    down_vol = recent.loc[~direction, "Volume"].mean()
    if pd.isna(up_vol) or up_vol == 0 or pd.isna(down_vol):
        return None
    return float(down_vol) / float(up_vol)


# -----------------------------------------------------------------------------
# MACD
# -----------------------------------------------------------------------------

def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.DataFrame:
    """
    MACD (Moving Average Convergence Divergence).
    Returns DataFrame with columns: macd_line, signal_line, histogram.
    Histogram positive = upward momentum. Flip to negative = momentum fading.
    """
    ema_fast = ema(close, fast)
    ema_slow = ema(close, slow)
    macd_line = ema_fast - ema_slow
    signal_line = macd_line.ewm(span=signal, adjust=False, min_periods=signal).mean()
    histogram = macd_line - signal_line
    return pd.DataFrame({
        "macd_line": macd_line,
        "signal_line": signal_line,
        "histogram": histogram,
    })


def macd_histogram_days_positive(close: pd.Series) -> int:
    """
    Returns how many consecutive days the MACD histogram has been positive.
    Used for dip warning Layer 3: if histogram flips negative after 15+ positive days
    → momentum is genuinely exhausted, not just a blip.
    """
    hist = macd(close)["histogram"]
    hist = hist.dropna()
    if hist.empty or float(hist.iloc[-1]) >= 0:
        # If currently positive or empty, count is fine (no flip yet)
        count = 0
        for val in reversed(hist.values):
            if val > 0:
                count += 1
            else:
                break
        return count
    # Currently negative — count how many consecutive positive days before the flip
    flipped_recently = False
    count = 0
    for val in reversed(hist.values[:-1]):  # Skip last (already negative)
        if val > 0:
            count += 1
            flipped_recently = True
        else:
            break
    return count if flipped_recently else 0


def macd_just_flipped_negative(close: pd.Series, min_positive_days: int = 15) -> bool:
    """
    Returns True if MACD histogram just flipped from positive to negative,
    AND was positive for at least min_positive_days beforehand.
    This is a genuine momentum exhaustion signal.
    """
    hist = macd(close)["histogram"].dropna()
    if len(hist) < 2:
        return False
    prev = float(hist.iloc[-2])
    curr = float(hist.iloc[-1])
    if not (prev > 0 and curr <= 0):
        return False  # No flip
    return macd_histogram_days_positive(close) >= min_positive_days


# -----------------------------------------------------------------------------
# 52-week high proximity
# -----------------------------------------------------------------------------

def high_52w_proximity(close: pd.Series) -> float | None:
    """
    How close is the current price to its 52-week high?
    1.0 = AT the 52-week high (breaking out — very bullish).
    0.8 = 20% below the 52-week high (range-bound).
    We want stocks above 0.85 — near highs, not at them yet.
    """
    trading_days_in_year = 252
    if len(close) < 20:
        return None
    lookback = min(len(close), trading_days_in_year)
    high_52 = float(close.tail(lookback).max())
    current = float(close.iloc[-1])
    if high_52 == 0:
        return None
    return current / high_52


# -----------------------------------------------------------------------------
# Drawdown
# -----------------------------------------------------------------------------

def max_drawdown(close: pd.Series, days: int = 126) -> float | None:
    """
    Maximum peak-to-trough decline over the last N trading days (default ~6 months).
    -0.20 = stock fell 20% from its peak at some point in this period.
    We want stocks with lower max drawdown (more resilient).
    """
    if len(close) < 20:
        return None
    window = close.tail(days)
    roll_max = window.cummax()
    drawdown = (window - roll_max) / roll_max
    return float(drawdown.min())  # Returns a negative number


# -----------------------------------------------------------------------------
# Market breadth
# -----------------------------------------------------------------------------

def compute_market_breadth(price_data: dict[str, pd.DataFrame], sma_period: int = 200) -> float:
    """
    Percentage of stocks in the universe that are above their N-period SMA.
    > 0.5 = most stocks are in uptrends (healthy market).
    < 0.5 = most stocks are in downtrends (be cautious).

    Args:
        price_data: Dict of {symbol: OHLCV DataFrame}
        sma_period: SMA period to check against (default 200)

    Returns:
        Float 0.0–1.0 (e.g. 0.62 = 62% of stocks above their 200 SMA)
    """
    above = 0
    total = 0
    for sym, df in price_data.items():
        if df is None or len(df) < sma_period:
            continue
        total += 1
        if is_above_sma(df["Close"], sma_period):
            above += 1
    return above / total if total > 0 else 0.0


# -----------------------------------------------------------------------------
# EMA-based dip warning
# -----------------------------------------------------------------------------

def days_above_ema(close: pd.Series, period: int = 20) -> int:
    """
    Returns how many consecutive days the price has been above its EMA.
    Used for dip warning: if price falls below EMA after 10+ days above it
    → the short-term trend has broken.
    """
    ema_vals = ema(close, period).dropna()
    close_aligned = close.reindex(ema_vals.index)
    above = close_aligned > ema_vals
    count = 0
    for val in reversed(above.values):
        if val:
            count += 1
        else:
            break
    return count


def price_just_crossed_below_ema(close: pd.Series, period: int = 20, min_days_above: int = 10) -> bool:
    """
    Returns True if price just crossed below its EMA, AND was above it for
    at least min_days_above days before that. Signals short-term trend break.
    """
    ema_vals = ema(close, period).dropna()
    if len(ema_vals) < 2:
        return False
    close_aligned = close.reindex(ema_vals.index)
    curr_above = float(close_aligned.iloc[-1]) > float(ema_vals.iloc[-1])
    if curr_above:
        return False  # Still above — no cross
    # Count how many consecutive days were above before today
    above_streak = 0
    for c, e in zip(reversed(close_aligned.values[:-1]), reversed(ema_vals.values[:-1])):
        if c > e:
            above_streak += 1
        else:
            break
    return above_streak >= min_days_above


# -----------------------------------------------------------------------------
# RSI drop detection
# -----------------------------------------------------------------------------

def rsi_dropped_below(close: pd.Series, drop_to: float = 50, from_above: float = 60,
                       period: int = 14) -> bool:
    """
    Returns True if RSI just dropped below drop_to, AND was above from_above recently.
    Signal: buying energy is draining away.
    """
    rsi_vals = rsi(close, period).dropna()
    if len(rsi_vals) < 5:
        return False
    current = float(rsi_vals.iloc[-1])
    if current >= drop_to:
        return False  # Not dropped yet
    # Check if RSI was above 'from_above' in the last 10 days
    recent = rsi_vals.tail(10)
    return bool((recent > from_above).any())


# -----------------------------------------------------------------------------
# Relative underperformance
# -----------------------------------------------------------------------------

def relative_underperformance(stock_close: pd.Series, bench_close: pd.Series,
                                days: int = 10, threshold: float = 0.05) -> bool:
    """
    Returns True if the stock has underperformed the benchmark by more than
    'threshold' over the last 'days' trading days.
    E.g. Nifty up 2%, stock down 3% = underperformance of 5% → True.
    """
    rel = relative_return(stock_close, bench_close, days)
    if rel is None:
        return False
    return rel < -threshold
