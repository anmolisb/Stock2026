# =============================================================================
# data/nifty500.py — Fetches and manages the Nifty 500 stock symbol list
#
# NSE provides a downloadable CSV of index constituents. We fetch it fresh
# weekly and cache it locally. The .NS suffix is required for yfinance.
# =============================================================================

import os
import requests
import pandas as pd
from datetime import datetime, timedelta

CACHE_FILE = "data/cache/nifty500_symbols.csv"
CACHE_EXPIRY_DAYS = 1   # Refresh the list daily to catch index reconstitutions

# NSE's official CSV download URL for Nifty 500 constituents
NSE_NIFTY500_URL = (
    "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv"
)

# Fallback: a broad set of well-known Nifty 500 stocks in case NSE download fails.
# This is NOT the full 500 — just a working fallback for development/testing.
# The live NSE fetch will replace this with the real 500.
FALLBACK_SYMBOLS_RAW = [
    "RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK", "HINDUNILVR",
    "BHARTIARTL", "KOTAKBANK", "ITC", "LT", "SBIN", "BAJFINANCE",
    "ASIANPAINT", "AXISBANK", "HCLTECH", "MARUTI", "SUNPHARMA", "TITAN",
    "ULTRACEMCO", "WIPRO", "NESTLEIND", "POWERGRID", "NTPC", "TATAMOTORS",
    "TATASTEEL", "JSWSTEEL", "BAJAJFINSV", "TECHM", "ONGC", "COALINDIA",
    "DRREDDY", "DIVISLAB", "CIPLA", "BRITANNIA", "EICHERMOT", "HINDALCO",
    "GRASIM", "ADANIENT", "ADANIPORTS", "BPCL", "INDUSINDBK", "SHREECEM",
    "VEDL", "TATACONSUM", "APOLLOHOSP", "PIDILITIND", "DMART", "HAVELLS",
    "MUTHOOTFIN", "LUPIN", "AUROPHARMA", "TORNTPHARM", "BIOCON", "MOTHERSON",
    "BALKRISIND", "ASHOKLEY", "HEROMOTOCO", "BAJAJ-AUTO", "M&M", "BOSCHLTD",
    "TVSMOTOR", "MCDOWELL-N", "COLPAL", "DABUR", "MARICO", "EMAMILTD",
    "GODREJCP", "BERGEPAINT", "KANSAINER", "AKZOINDIA", "WHIRLPOOL",
    "VOLTAS", "BLUEDART", "CONCOR", "IRCTC", "INDIGO", "SPICEJET",
    "ZOMATO", "NYKAA", "PAYTM", "POLICYBZR", "DELHIVERY", "CARTRADE",
    "LTIM", "MPHASIS", "LTTS", "PERSISTENT", "COFORGE", "OFSS",
    "TATAELXSI", "KPITTECH", "CYIENT", "NIITTECH", "HEXAWARE",
    "PIIND", "UPL", "COROMANDEL", "CHAMBLFERT", "GNFC", "GSFC",
    "NATIONALUM", "NMDC", "SAIL", "MOIL", "RATNAMANI", "APL",
    "CUMMINSIND", "ABB", "SIEMENS", "BHEL", "THERMAX", "TIINDIA",
    "PAGEIND", "MANYAVAR", "TRENT", "VMART", "SHOPERSTOP",
    "SBILIFE", "HDFCLIFE", "ICICIGI", "STARHEALTH", "GICRE",
    "ANGELONE", "CDSL", "BSE", "MCX", "IIFL", "MOTILALOFS",
    "CHOLAFIN", "BAJAJHLDNG", "M&MFIN", "MANAPPURAM", "SUNDARMFIN",
    "PNBHOUSING", "CANFINHOME", "LICHSGFIN", "RBLBANK", "FEDERALBNK",
    "BANDHANBNK", "IDFCFIRSTB", "AUBANK", "CSBBANK", "KARURVYSYA",
    "IDBI", "PNB", "BANKBARODA", "CANBK", "UNIONBANK", "INDIANB",
]


def get_nifty500_symbols(force_refresh: bool = False) -> list[str]:
    """
    Returns list of Nifty 500 stock symbols with .NS suffix for yfinance.

    Priority:
    1. Fresh NSE download (if cache is stale or force_refresh=True)
    2. Local cached CSV (if fresh enough)
    3. Hardcoded fallback list (if both above fail)

    Args:
        force_refresh: Force a fresh download even if cache is valid

    Returns:
        List of symbols like ["RELIANCE.NS", "TCS.NS", ...]
    """
    os.makedirs("data/cache", exist_ok=True)

    # Use cache if it exists and is fresh enough
    if not force_refresh and _cache_is_fresh():
        print("  [Data] Loading Nifty 500 from cache...")
        return _load_from_cache()

    # Try live NSE download
    print("  [Data] Fetching Nifty 500 constituents from NSE...")
    symbols = _fetch_from_nse()

    if symbols:
        _save_to_cache(symbols)
        print(f"  [Data] ✓ Loaded {len(symbols)} symbols from NSE")
        return symbols

    # Fall back to cached file even if stale
    if os.path.exists(CACHE_FILE):
        print("  [Data] NSE fetch failed — using stale cache")
        return _load_from_cache()

    # Last resort: hardcoded fallback
    print(f"  [Data] ⚠ Using fallback list ({len(FALLBACK_SYMBOLS_RAW)} symbols)")
    return [s + ".NS" for s in FALLBACK_SYMBOLS_RAW]


def _fetch_from_nse() -> list[str]:
    """Downloads the Nifty 500 constituent CSV from NSE archives."""
    headers = {
        # NSE blocks requests without a browser-like User-Agent
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "Referer": "https://www.nseindia.com/",
        "Accept-Language": "en-US,en;q=0.9",
    }

    try:
        # NSE sometimes requires a session cookie — first hit the main page
        session = requests.Session()
        session.get("https://www.nseindia.com", headers=headers, timeout=10)

        response = session.get(NSE_NIFTY500_URL, headers=headers, timeout=15)
        response.raise_for_status()

        # The CSV has columns: Company Name, Industry, Symbol, Series, ISIN Code
        from io import StringIO
        df = pd.read_csv(StringIO(response.text))

        # Column name can vary — look for "Symbol" regardless of case/whitespace
        symbol_col = next(
            (c for c in df.columns if "symbol" in c.lower().strip()),
            None
        )
        if symbol_col is None:
            print("  [Data] Could not find Symbol column in NSE CSV")
            return []

        symbols = [str(s).strip() + ".NS" for s in df[symbol_col].dropna()]
        # Filter out junk: short names, DUMMY placeholders, numeric-only, whitespace
        return [
            s for s in symbols
            if len(s) > 3
            and "DUMMY" not in s.upper()
            and not s.replace(".NS", "").strip().isdigit()
        ]

    except Exception as e:
        print(f"  [Data] NSE fetch error: {e}")
        return []


def _cache_is_fresh() -> bool:
    """Returns True if the cached file exists and is less than CACHE_EXPIRY_DAYS old."""
    if not os.path.exists(CACHE_FILE):
        return False
    modified_time = datetime.fromtimestamp(os.path.getmtime(CACHE_FILE))
    return datetime.now() - modified_time < timedelta(days=CACHE_EXPIRY_DAYS)


def _load_from_cache() -> list[str]:
    """Loads symbols from the local cache CSV."""
    df = pd.read_csv(CACHE_FILE)
    return df["symbol"].tolist()


def _save_to_cache(symbols: list[str]) -> None:
    """Saves the symbol list to local cache CSV."""
    pd.DataFrame({"symbol": symbols}).to_csv(CACHE_FILE, index=False)


if __name__ == "__main__":
    # Quick test: run this file directly to check the symbol fetch
    symbols = get_nifty500_symbols(force_refresh=True)
    print(f"\nTotal symbols loaded: {len(symbols)}")
    print("First 10:", symbols[:10])
