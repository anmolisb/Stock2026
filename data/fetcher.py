# =============================================================================
# data/fetcher.py — Downloads and caches market data via yfinance
#
# All price data (OHLCV) comes from Yahoo Finance (free, no API key needed).
# We cache aggressively to avoid re-downloading on every run.
# =============================================================================

import io
import json
import os
import sys
import time
import warnings
import numpy as np
import pandas as pd
import yfinance as yf
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, timedelta

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from config import DATA_LOOKBACK_DAYS, DATA_CACHE_DIR, NIFTY50_SYMBOL, INDIA_VIX_SYMBOL

warnings.filterwarnings("ignore")   # Suppress yfinance deprecation noise

# Cache price data for 1 day (refresh each market day)
PRICE_CACHE_HOURS = 20


def get_price_data(symbol: str, days: int = DATA_LOOKBACK_DAYS) -> pd.DataFrame | None:
    """
    Fetches daily OHLCV data for a single symbol.

    Returns a DataFrame with columns: Open, High, Low, Close, Volume
    Index is the date. Returns None if data cannot be fetched.

    Args:
        symbol: Stock symbol with .NS suffix e.g. "RELIANCE.NS"
        days:   How many calendar days of history to fetch

    Example:
        df = get_price_data("TCS.NS")
        print(df.tail())
    """
    cache_path = _price_cache_path(symbol)

    # Use cache only if it's both fresh AND has enough rows for the requested lookback.
    # A cache created with days=30 must NOT be returned when days=500 is requested.
    if _is_cache_fresh(cache_path):
        cached_df = _load_price_cache(cache_path)
        if cached_df is not None:
            # Approximate minimum expected trading days (5 trading days per 7 calendar days, 75% buffer)
            min_expected_rows = int(days * 5 / 7 * 0.75)
            if len(cached_df) >= min_expected_rows:
                return cached_df
            # Cache is fresh but doesn't cover enough history — fall through to re-fetch

    # Download from Yahoo Finance
    end_date = datetime.today()
    start_date = end_date - timedelta(days=days + 30)  # +30 day buffer for weekends/holidays

    try:
        ticker = yf.Ticker(symbol)
        df = ticker.history(start=start_date, end=end_date, auto_adjust=True)

        if df is None or df.empty:
            return None

        # Keep only the columns we need
        df = df[["Open", "High", "Low", "Close", "Volume"]].copy()
        df.index = pd.to_datetime(df.index).tz_localize(None)  # Remove timezone
        df = df.dropna()

        if len(df) < 20:  # Need at least 20 days minimum (indicators enforce their own requirements)
            return None

        _save_price_cache(df, cache_path)
        return df

    except Exception as e:
        # Silently skip bad symbols — many Nifty 500 symbols have NSE/BSE quirks
        return None


def get_bulk_price_data(
    symbols: list[str],
    days: int = DATA_LOOKBACK_DAYS,
    batch_size: int = 50,
    delay_seconds: float = 1.0,
) -> dict[str, pd.DataFrame]:
    """
    Fetches price data for a list of symbols efficiently.

    Downloads in batches to avoid hammering Yahoo Finance's servers.
    Returns a dict mapping symbol → DataFrame.

    Args:
        symbols:        List of .NS symbols
        days:           Days of history
        batch_size:     How many symbols to download per batch
        delay_seconds:  Wait between batches (be polite to Yahoo's servers)

    Example:
        data = get_bulk_price_data(["RELIANCE.NS", "TCS.NS", "INFY.NS"])
    """
    result = {}
    total = len(symbols)
    cached_count = 0

    print(f"  [Data] Fetching price data for {total} symbols...")

    min_expected_rows = int(days * 5 / 7 * 0.75)  # Min rows needed for this request

    # First pass: load whatever is already cached AND has sufficient history
    symbols_to_download = []
    for sym in symbols:
        cache_path = _price_cache_path(sym)
        if _is_cache_fresh(cache_path):
            df = _load_price_cache(cache_path)
            if df is not None and len(df) >= min_expected_rows:
                result[sym] = df
                cached_count += 1
            else:
                symbols_to_download.append(sym)  # Cache exists but not enough history
        else:
            symbols_to_download.append(sym)

    if cached_count > 0:
        print(f"  [Data]   {cached_count} loaded from cache")

    # Second pass: batch download what's missing
    if symbols_to_download:
        print(f"  [Data]   {len(symbols_to_download)} to download from Yahoo Finance...")
        end_date = datetime.today()
        start_date = end_date - timedelta(days=days + 30)

        for i in range(0, len(symbols_to_download), batch_size):
            batch = symbols_to_download[i:i + batch_size]
            batch_num = (i // batch_size) + 1
            total_batches = (len(symbols_to_download) + batch_size - 1) // batch_size
            print(f"  [Data]   Batch {batch_num}/{total_batches} ({len(batch)} symbols)...")

            try:
                # Suppress yfinance's noisy "possibly delisted" stdout/stderr messages
                _sink = io.StringIO()
                with redirect_stdout(_sink), redirect_stderr(_sink):
                    raw = yf.download(
                        tickers=batch,
                        start=start_date,
                        end=end_date,
                        auto_adjust=True,
                        progress=False,
                        group_by="ticker",
                    )

                for sym in batch:
                    try:
                        if len(batch) == 1:
                            # Single symbol returns flat DataFrame
                            df = raw[["Open", "High", "Low", "Close", "Volume"]].copy()
                        else:
                            # Multiple symbols returns MultiIndex — extract one
                            df = raw[sym][["Open", "High", "Low", "Close", "Volume"]].copy()

                        df.index = pd.to_datetime(df.index).tz_localize(None)
                        df = df.dropna()

                        if len(df) >= 50:
                            _save_price_cache(df, _price_cache_path(sym))
                            result[sym] = df

                    except (KeyError, Exception):
                        pass  # Symbol not found in batch response — skip silently

            except Exception as e:
                print(f"  [Data]   Batch download error: {e}")

            # Polite delay between batches
            if i + batch_size < len(symbols_to_download):
                time.sleep(delay_seconds)

    print(f"  [Data] ✓ Price data ready for {len(result)}/{total} symbols")
    return result


def get_nifty50_data(days: int = DATA_LOOKBACK_DAYS) -> pd.DataFrame | None:
    """
    Fetches Nifty 50 index data — used for regime gate and relative strength calculations.
    """
    return get_price_data(NIFTY50_SYMBOL, days)


def get_india_vix(days: int = 30) -> float | None:
    """
    Returns the most recent India VIX value.
    VIX > 22 = fear elevated, reduce/halt new entries.
    """
    df = get_price_data(INDIA_VIX_SYMBOL, days)
    if df is not None and not df.empty:
        return round(float(df["Close"].iloc[-1]), 2)
    return None


def get_india_vix_history(days: int = DATA_LOOKBACK_DAYS) -> pd.DataFrame | None:
    """
    Returns the full India VIX OHLCV history (for backtests that need a
    point-in-time VIX on each simulated day). get_india_vix() returns just
    the latest value for live runs.
    """
    return get_price_data(INDIA_VIX_SYMBOL, days)


def get_sector_data(sector_indices: dict[str, str], days: int = DATA_LOOKBACK_DAYS) -> dict[str, pd.DataFrame]:
    """
    Fetches price data for all sector indices.

    Args:
        sector_indices: Dict of {sector_name: yfinance_symbol} from config.py

    Returns:
        Dict of {sector_name: DataFrame}
    """
    result = {}
    for name, symbol in sector_indices.items():
        df = get_price_data(symbol, days)
        if df is not None:
            result[name] = df
    return result


# Fundamentals change slowly — refresh weekly. Per-call .info requests are the
# slowest, most rate-limited part of yfinance, so cache to disk per symbol.
FUNDAMENTALS_CACHE_DAYS = 7

_EMPTY_FUNDAMENTALS = {
    "roe": None,
    "debt_to_equity": None,
    "earnings_growth": None,
    "pe_ratio": None,
    "market_cap": None,
    "sector": None,
    "industry": None,
}


def get_fundamentals(symbol: str, force_refresh: bool = False) -> dict:
    """
    Fetches basic fundamental data for a stock via yfinance, with a 7-day
    disk cache. Used for the quality gate (ROE, D/E, earnings growth), the
    market-cap filter, and sector mapping.

    Cache behaviour:
    - Fresh cache (≤ FUNDAMENTALS_CACHE_DAYS old) → returned without a network call
    - force_refresh=True (Sunday full screen) → always re-fetches
    - Fetch fails or returns nothing → falls back to a stale cache if one
      exists, else returns the all-None dict

    Note: yfinance fundamentals may be delayed or incomplete for some Indian
    stocks. Manual verification on Screener.in is recommended for final decisions.
    """
    cache_path = _funda_cache_path(symbol)
    cached = _load_funda_cache(cache_path)

    if cached is not None and not force_refresh:
        data, age_days = cached
        if age_days <= FUNDAMENTALS_CACHE_DAYS:
            return data

    try:
        info = yf.Ticker(symbol).info
        data = {
            "roe": info.get("returnOnEquity"),             # e.g. 0.18 = 18%
            "debt_to_equity": info.get("debtToEquity"),    # e.g. 0.5 = 50%
            "earnings_growth": info.get("earningsGrowth"), # YoY EPS growth
            "pe_ratio": info.get("trailingPE"),
            "market_cap": info.get("marketCap"),
            "sector": info.get("sector"),
            "industry": info.get("industry"),
        }
        if any(v is not None for v in data.values()):
            _save_funda_cache(data, cache_path)
            return data
    except Exception:
        pass

    # Fetch failed or came back empty — a stale cache beats nothing
    if cached is not None:
        return cached[0]
    return dict(_EMPTY_FUNDAMENTALS)


# Earnings dates move around; re-check every few days.
EARNINGS_CACHE_DAYS = 3


def get_next_earnings_date(symbol: str, force_refresh: bool = False) -> str | None:
    """
    Returns the next scheduled earnings date as "YYYY-MM-DD", or None if
    unknown. Cached on disk for EARNINGS_CACHE_DAYS (None results too, so a
    symbol without data isn't re-fetched every run).

    Source is yfinance's calendar, which is best-effort for NSE stocks —
    callers must treat None as "unknown", not "no earnings soon".
    """
    cache_path = _funda_cache_path(symbol).replace(".json", "_earnings.json")
    cached = _load_funda_cache(cache_path)
    if cached is not None and not force_refresh:
        data, age_days = cached
        if age_days <= EARNINGS_CACHE_DAYS:
            return data.get("next_earnings")

    try:
        cal = yf.Ticker(symbol).calendar
        dates = []
        if isinstance(cal, dict):
            dates = cal.get("Earnings Date") or []
        elif cal is not None and hasattr(cal, "loc") and "Earnings Date" in getattr(cal, "index", []):
            dates = list(cal.loc["Earnings Date"])
        today = datetime.now().date()
        future = sorted(
            d for d in (pd.Timestamp(x).date() for x in dates if x is not None)
            if d >= today
        )
        result = future[0].isoformat() if future else None
        _save_funda_cache({"next_earnings": result}, cache_path)
        return result
    except Exception:
        if cached is not None:
            return cached[0].get("next_earnings")
        return None


def is_earnings_blackout(next_earnings: str | None, blackout_trading_days: int) -> bool:
    """
    True if `next_earnings` (ISO date) falls within the next
    `blackout_trading_days` trading days. Unknown date → False (rule is
    best-effort; the screen's quality gates still apply).
    """
    if not next_earnings:
        return False
    try:
        earnings_date = pd.Timestamp(next_earnings).date()
    except (ValueError, TypeError):
        return False
    today = datetime.now().date()
    if earnings_date < today:
        return False
    trading_days_until = int(np.busday_count(today.isoformat(), earnings_date.isoformat()))
    return trading_days_until <= blackout_trading_days


# -----------------------------------------------------------------------------
# Private helpers
# -----------------------------------------------------------------------------

def _price_cache_path(symbol: str) -> str:
    """Returns the local cache file path for a symbol."""
    os.makedirs(DATA_CACHE_DIR, exist_ok=True)
    # Replace ^ and . so filenames are valid on all OS
    safe_name = symbol.replace("^", "IDX_").replace(".", "_")
    return os.path.join(DATA_CACHE_DIR, f"{safe_name}.parquet")


def _funda_cache_path(symbol: str) -> str:
    """Returns the local fundamentals cache file path for a symbol."""
    funda_dir = os.path.join(DATA_CACHE_DIR, "fundamentals")
    os.makedirs(funda_dir, exist_ok=True)
    safe_name = symbol.replace("^", "IDX_").replace(".", "_")
    return os.path.join(funda_dir, f"{safe_name}.json")


def _save_funda_cache(data: dict, cache_path: str) -> None:
    with open(cache_path, "w") as f:
        json.dump(data, f)


def _load_funda_cache(cache_path: str) -> tuple[dict, float] | None:
    """Returns (data, age_in_days) or None if no readable cache exists."""
    if not os.path.exists(cache_path):
        return None
    try:
        with open(cache_path) as f:
            data = json.load(f)
        age = datetime.now() - datetime.fromtimestamp(os.path.getmtime(cache_path))
        return data, age.total_seconds() / 86400
    except Exception:
        return None


def _is_cache_fresh(cache_path: str) -> bool:
    """Returns True if cache file exists and was written in the last PRICE_CACHE_HOURS."""
    if not os.path.exists(cache_path):
        return False
    modified_time = datetime.fromtimestamp(os.path.getmtime(cache_path))
    return datetime.now() - modified_time < timedelta(hours=PRICE_CACHE_HOURS)


def _save_price_cache(df: pd.DataFrame, cache_path: str) -> None:
    """Saves a DataFrame to a local Parquet file (fast, compressed)."""
    df.to_parquet(cache_path)


def _load_price_cache(cache_path: str) -> pd.DataFrame | None:
    """Loads a DataFrame from a local Parquet cache file."""
    try:
        return pd.read_parquet(cache_path)
    except Exception:
        return None


if __name__ == "__main__":
    # Quick test — run this file directly to verify data fetching works
    print("Testing data fetcher...\n")

    print("1. Fetching Nifty 50...")
    nifty = get_nifty50_data(days=30)
    if nifty is not None:
        print(f"   ✓ Nifty 50: {len(nifty)} days | Latest close: {nifty['Close'].iloc[-1]:.0f}")
    else:
        print("   ✗ Failed to fetch Nifty 50")

    print("\n2. Fetching India VIX...")
    vix = get_india_vix()
    print(f"   ✓ India VIX: {vix}" if vix else "   ✗ Failed to fetch VIX")

    print("\n3. Fetching single stock (TCS)...")
    tcs = get_price_data("TCS.NS", days=60)
    if tcs is not None:
        print(f"   ✓ TCS: {len(tcs)} days | Latest close: {tcs['Close'].iloc[-1]:.0f}")
    else:
        print("   ✗ Failed to fetch TCS")

    print("\n4. Fetching fundamentals (RELIANCE)...")
    funda = get_fundamentals("RELIANCE.NS")
    print(f"   ROE: {funda['roe']} | D/E: {funda['debt_to_equity']} | Sector: {funda['sector']}")

    print("\nData fetcher test complete.")
