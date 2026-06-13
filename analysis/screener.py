# =============================================================================
# analysis/screener.py — Weekly stock scoring and ranking engine
#
# Runs every Sunday. Scores all Nifty 500 stocks on 9 factors.
# Returns a ranked shortlist of top candidates for the coming week.
# =============================================================================

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import numpy as np
import pandas as pd
from config import (
    SCORE_WEIGHTS, SHORTLIST_SIZE, MIN_MARKET_CAP_CR, MIN_AVG_TURNOVER_CR,
    ATR_PCT_MIN, ATR_PCT_MAX, ANTI_SPEC_TURNOVER_PCT, MAX_STOCK_PRICE,
    TOP_SECTORS_COUNT, EARNINGS_BLACKOUT_DAYS
)
from analysis.indicators import (
    price_return, relative_return, high_52w_proximity, volume_ratio,
    max_drawdown, atr_pct, is_golden_cross, is_above_sma, sma
)


# -----------------------------------------------------------------------------
# Hard filter
# -----------------------------------------------------------------------------

def passes_hard_filters(
    symbol: str,
    df: pd.DataFrame,
    fundamentals: dict,
    current_price: float,
) -> tuple[bool, str]:
    """
    Checks all hard filters. A stock must pass ALL of these to be eligible.
    Returns (True, "") if it passes, or (False, reason) if it fails.

    Hard filters:
    1. Price ≤ MAX_STOCK_PRICE
    2. Enough data (200+ days for SMA)
    3. Liquidity: 20-day average turnover ≥ MIN_AVG_TURNOVER_CR
    4. Market cap ≥ MIN_MARKET_CAP_CR (skipped if data unavailable)
    5. ATR% between 1.5%–5% (moves enough but not too wild)
    6. Anti-speculation filter (turnover < 3% of market cap)
    7. Fundamental quality gate (ROE, D/E, earnings growth)
    """
    # 1. Price cap
    if current_price > MAX_STOCK_PRICE:
        return False, f"Price {current_price:.0f} > max {MAX_STOCK_PRICE}"

    # 2. Sufficient history
    if len(df) < 200:
        return False, f"Insufficient data ({len(df)} days)"

    # 3. Liquidity floor: 20-day average daily turnover (1 Cr = ₹1e7)
    avg_turnover = float((df["Close"] * df["Volume"]).tail(20).mean())
    if avg_turnover < MIN_AVG_TURNOVER_CR * 1e7:
        return False, f"Avg turnover ₹{avg_turnover / 1e7:.1f} Cr < {MIN_AVG_TURNOVER_CR} Cr (too illiquid)"

    # 4. Market cap floor (soft — skip if data unavailable)
    market_cap = fundamentals.get("market_cap")
    if market_cap and market_cap > 0 and market_cap < MIN_MARKET_CAP_CR * 1e7:
        return False, f"Market cap ₹{market_cap / 1e7:.0f} Cr < {MIN_MARKET_CAP_CR} Cr"

    # 5. ATR volatility range
    atr = atr_pct(df)
    if atr is None:
        return False, "ATR calculation failed"
    if atr < ATR_PCT_MIN:
        return False, f"ATR {atr:.2%} too low (stock too quiet)"
    if atr > ATR_PCT_MAX:
        return False, f"ATR {atr:.2%} too high (stock too volatile)"

    # 6. Anti-speculation: daily turnover should be < ANTI_SPEC_TURNOVER_PCT of market cap
    if market_cap and market_cap > 0:
        avg_volume = float(df["Volume"].tail(10).mean())
        approx_daily_turnover = avg_volume * current_price
        market_cap_inr = market_cap  # Yahoo Finance returns in native currency
        turnover_ratio = approx_daily_turnover / market_cap_inr if market_cap_inr > 0 else 0
        if turnover_ratio > ANTI_SPEC_TURNOVER_PCT:
            return False, f"Speculation filter: turnover {turnover_ratio:.2%} of mktcap"

    # 7. Fundamental quality gate (soft — skip if data unavailable)
    roe = fundamentals.get("roe")
    de = fundamentals.get("debt_to_equity")
    eg = fundamentals.get("earnings_growth")

    if roe is not None and roe < 0.12:
        return False, f"ROE {roe:.1%} < 12%"
    if de is not None and de > 150:  # yfinance returns D/E as %, so 150 = 1.5x
        return False, f"D/E {de:.1f} > 1.5"
    if eg is not None and eg < 0:
        return False, f"Negative earnings growth {eg:.1%}"

    return True, ""


# -----------------------------------------------------------------------------
# Composite scoring
# -----------------------------------------------------------------------------

def score_stock(
    symbol: str,
    df: pd.DataFrame,
    nifty_df: pd.DataFrame,
    sector_df: pd.DataFrame | None,
    eps_revised_up: bool = False,
) -> dict:
    """
    Scores a single stock on all 9 factors. Returns a dict with raw scores
    and a final composite score (0–100).

    Args:
        symbol:         Stock symbol
        df:             Stock OHLCV DataFrame
        nifty_df:       Nifty 50 OHLCV DataFrame (for relative strength)
        sector_df:      Sector index OHLCV DataFrame (for sector-relative strength)
        eps_revised_up: Whether EPS estimate has been revised up in last 30 days
    """
    close = df["Close"]
    nifty_close = nifty_df["Close"]
    sector_close = sector_df["Close"] if sector_df is not None else None

    scores = {}

    # --- 1. 6-month return (126 trading days) ---
    ret_6m = price_return(close, 126)
    scores["return_6m"] = _normalize(ret_6m, low=-0.30, high=0.50)

    # --- 2. 3-month return (63 trading days) ---
    ret_3m = price_return(close, 63)
    scores["return_3m"] = _normalize(ret_3m, low=-0.20, high=0.40)

    # --- 3. Relative strength vs Nifty 50 (6M) ---
    rs_nifty = relative_return(close, nifty_close, 126)
    scores["rs_vs_nifty"] = _normalize(rs_nifty, low=-0.20, high=0.30)

    # --- 4. Relative strength vs own sector (6M) ---
    if sector_close is not None:
        rs_sector = relative_return(close, sector_close, 126)
        scores["rs_vs_sector"] = _normalize(rs_sector, low=-0.20, high=0.30)
    else:
        scores["rs_vs_sector"] = 0.5  # Neutral if sector data unavailable

    # --- 5. 52-week high proximity ---
    prox = high_52w_proximity(close)
    scores["high_52w_proximity"] = _normalize(prox, low=0.60, high=1.00)

    # --- 6. EPS revision signal ---
    # Binary: 1.0 if revised up, 0.3 if unknown, 0.0 if revised down
    scores["eps_revision"] = 1.0 if eps_revised_up else 0.3

    # --- 7. Volume trend (accumulation) ---
    vol_r = volume_ratio(df["Volume"])
    scores["volume_trend"] = _normalize(vol_r, low=0.70, high=1.50)

    # --- 8. Low drawdown quality (inverse: lower drawdown = higher score) ---
    dd = max_drawdown(close, 126)
    # dd is negative (e.g. -0.25 = 25% drawdown). Invert: less negative = better.
    scores["low_drawdown"] = _normalize(dd, low=-0.60, high=-0.05) if dd is not None else 0.5

    # --- 9. Fundamental gate (binary pass/fail already applied upstream) ---
    # If a stock reaches scoring, it passed fundamentals → give full score
    scores["fundamental_gate"] = 1.0

    # --- Composite score ---
    total = 0.0
    weights = SCORE_WEIGHTS
    for key, weight in weights.items():
        total += scores.get(key, 0.5) * weight

    return {
        "symbol": symbol,
        "composite_score": round(total * 100, 2),
        "scores": scores,
        "return_6m": ret_6m,
        "return_3m": ret_3m,
        "rs_vs_nifty_6m": rs_nifty,
        "high_52w_proximity": prox,
        "volume_ratio": vol_r,
        "max_drawdown_6m": dd,
        "current_price": float(close.iloc[-1]),
    }


# -----------------------------------------------------------------------------
# Sector rotation
# -----------------------------------------------------------------------------

def analyze_sectors(
    sector_data: dict[str, pd.DataFrame],
    nifty_df: pd.DataFrame | None = None,
) -> dict[str, dict]:
    """
    Scores every sector on 4 independent indicators and returns a rich dict:

        {
          "Nifty IT": {
              "score":       78.5,          # 0-100 composite
              "healthy":     True,           # score >= SECTOR_HEALTH_THRESHOLD
              "return_3m":   0.042,
              "above_200":   True,           # sector index above its 200 SMA
              "golden_cross":True,           # sector 50 SMA > 200 SMA
              "rs_vs_nifty": 0.031,          # 3M outperformance vs Nifty
              "trend_consistency": 0.65,     # fraction of last 20 days above 50 SMA
          },
          ...
        }

    Scoring breakdown (each component 0-100, equal weight):
      1. Momentum      — 3-month return ranked across all sectors (best=100, worst=0)
      2. Structure     — above 200 SMA (100) or below (0)
      3. Relative str  — 3M return vs Nifty 50 (positive RS = >50, scaled ±20pp → 0-100)
      4. Consistency   — fraction of last 20 days the sector closed above its 50 SMA
                         (measures trend smoothness, not just endpoint)

    A sector is "healthy" if its composite score ≥ SECTOR_HEALTH_THRESHOLD (config).
    The broad market regime gate being closed does NOT prevent healthy sectors from
    receiving entries — those entries are taken at reduced size (SECTOR_OVERRIDE_SIZE_PCT).
    """
    from config import SECTOR_HEALTH_THRESHOLD

    raw: dict[str, dict] = {}

    for name, df in sector_data.items():
        if df is None or len(df) < 200:
            continue
        close = df["Close"]

        # --- Indicator 1: 3-month return ---
        r3m = price_return(close, 63)

        # --- Indicator 2: Structure — above/below 200 SMA ---
        sma200 = sma(close, 200)
        above_200 = bool(close.iloc[-1] > sma200.iloc[-1]) if len(sma200.dropna()) > 0 else False

        # --- Indicator 3: Golden cross (50 SMA > 200 SMA) ---
        gc = is_golden_cross(close, 50, 200)

        # --- Indicator 4: Relative strength vs Nifty (3M) ---
        rs = None
        if nifty_df is not None and len(nifty_df) > 63:
            rs = relative_return(close, nifty_df["Close"], 63)

        # --- Indicator 5: Trend consistency (% of last 20 days above 50 SMA) ---
        sma50 = sma(close, 50)
        last20_close = close.iloc[-20:]
        last20_sma50 = sma50.iloc[-20:]
        consistency = float((last20_close > last20_sma50).mean()) if len(last20_close) == 20 else 0.5

        raw[name] = {
            "return_3m":          r3m if r3m is not None else 0.0,
            "above_200":          above_200,
            "golden_cross":       gc,
            "rs_vs_nifty":        rs if rs is not None else 0.0,
            "trend_consistency":  consistency,
        }

    if not raw:
        return {}

    # --- Normalize momentum (rank-based 0-100 across sectors) ---
    returns_list = [(n, v["return_3m"]) for n, v in raw.items()]
    returns_list.sort(key=lambda x: x[1])
    n = len(returns_list)
    momentum_score = {name: (i / (n - 1) * 100) if n > 1 else 50
                      for i, (name, _) in enumerate(returns_list)}

    # --- Normalize relative strength (±20pp range → 0-100) ---
    def scale_rs(rs: float) -> float:
        return max(0.0, min(100.0, (rs + 0.20) / 0.40 * 100))

    result = {}
    for name, v in raw.items():
        s_momentum    = momentum_score[name]
        s_structure   = 100.0 if v["above_200"] else (50.0 if v["golden_cross"] else 0.0)
        s_rs          = scale_rs(v["rs_vs_nifty"])
        s_consistency = v["trend_consistency"] * 100.0

        composite = (s_momentum + s_structure + s_rs + s_consistency) / 4.0

        result[name] = {
            "score":              round(composite, 1),
            "healthy":            composite >= SECTOR_HEALTH_THRESHOLD,
            "return_3m":          v["return_3m"],
            "above_200":          v["above_200"],
            "golden_cross":       v["golden_cross"],
            "rs_vs_nifty":        v["rs_vs_nifty"],
            "trend_consistency":  v["trend_consistency"],
        }

    return result


def rank_sectors(sector_data: dict[str, pd.DataFrame], days: int = 63) -> list[str]:
    """
    Ranks all sectors by their 3-month return. Returns list of sector names
    from best to worst. Kept for backward compatibility — callers that only
    need an ordered list can use this; callers that need health scores should
    use analyze_sectors() directly.
    """
    returns = {}
    for name, df in sector_data.items():
        if df is not None and len(df) > days:
            ret = price_return(df["Close"], days)
            if ret is not None:
                returns[name] = ret

    return sorted(returns.keys(), key=lambda x: returns[x], reverse=True)


# -----------------------------------------------------------------------------
# Full weekly screen
# -----------------------------------------------------------------------------

def run_weekly_screen(
    price_data: dict[str, pd.DataFrame],
    nifty_df: pd.DataFrame,
    sector_data: dict[str, pd.DataFrame],
    fundamentals: dict[str, dict],
    sector_map: dict[str, str] | None = None,
    eps_revisions: dict[str, bool] | None = None,
) -> pd.DataFrame:
    """
    Main weekly screening function. Runs every Sunday.

    Steps:
    1. Rank sectors, identify top N
    2. For each stock: apply hard filters
    3. Score remaining stocks
    4. Return top SHORTLIST_SIZE ranked stocks

    Args:
        price_data:     {symbol: OHLCV DataFrame} for all Nifty 500 stocks
        nifty_df:       Nifty 50 index DataFrame
        sector_data:    {sector_name: OHLCV DataFrame} for each sector index
        fundamentals:   {symbol: fundamentals dict}
        sector_map:     {symbol: sector_name} — which sector each stock belongs to
        eps_revisions:  {symbol: True/False} — was EPS revised up recently?

    Returns:
        DataFrame with top N stocks sorted by composite_score descending
    """
    print("\n  [Screener] Starting weekly screen...")

    # Step 1: Sector ranking
    ranked_sectors = rank_sectors(sector_data)
    top_sectors = set(ranked_sectors[:TOP_SECTORS_COUNT])
    print(f"  [Screener] Top {TOP_SECTORS_COUNT} sectors: {', '.join(top_sectors)}")

    results = []
    filtered_count = 0
    sector_filtered = 0

    for symbol, df in price_data.items():
        if df is None or df.empty:
            continue

        current_price = float(df["Close"].iloc[-1])
        funda = fundamentals.get(symbol, {})

        # Hard filter
        passed, reason = passes_hard_filters(symbol, df, funda, current_price)
        if not passed:
            filtered_count += 1
            continue

        # Sector filter: only keep stocks in top N sectors
        stock_sector = funda.get("sector") or (sector_map or {}).get(symbol)
        sector_for_this_stock = _map_to_sector_index(stock_sector, top_sectors)
        if top_sectors and sector_for_this_stock not in top_sectors:
            sector_filtered += 1
            continue

        # Get sector DataFrame for relative strength calculation
        sector_df = sector_data.get(sector_for_this_stock) if sector_for_this_stock else None

        # EPS revision signal
        eps_up = (eps_revisions or {}).get(symbol, False)

        # Score the stock
        score_result = score_stock(symbol, df, nifty_df, sector_df, eps_up)
        results.append(score_result)

    print(f"  [Screener] {filtered_count} stocks filtered by hard rules")
    print(f"  [Screener] {sector_filtered} stocks filtered by sector rotation")
    print(f"  [Screener] {len(results)} stocks scored")

    if not results:
        print("  [Screener] ⚠ No stocks passed all filters!")
        return pd.DataFrame()

    df_results = pd.DataFrame(results)
    df_results = df_results.sort_values("composite_score", ascending=False)
    shortlist = df_results.head(SHORTLIST_SIZE).reset_index(drop=True)
    shortlist.index += 1  # Rank starts at 1

    print(f"  [Screener] ✓ Shortlist of {len(shortlist)} candidates ready")
    return shortlist


# -----------------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------------

def _normalize(value: float | None, low: float, high: float) -> float:
    """
    Scales a raw value to a 0–1 score.
    Values at or below 'low' → 0. Values at or above 'high' → 1. Linear in between.
    Returns 0.5 (neutral) if value is None.
    """
    if value is None or np.isnan(value):
        return 0.5
    if high == low:
        return 0.5
    return max(0.0, min(1.0, (value - low) / (high - low)))


def _map_to_sector_index(stock_sector: str | None, top_sectors: set) -> str | None:
    """
    Maps a stock's Yahoo Finance sector name to a sector index name.
    Yahoo Finance uses generic names like "Technology" — we map to NSE sector names.
    """
    if stock_sector is None:
        return None

    # Rough mapping — extend as needed
    mapping = {
        "Technology": "Nifty IT",
        "Financial Services": "Nifty Bank",
        "Healthcare": "Nifty Pharma",
        "Consumer Cyclical": "Nifty Auto",
        "Consumer Defensive": "Nifty FMCG",
        "Basic Materials": "Nifty Metal",
        "Real Estate": "Nifty Realty",
        "Energy": "Nifty Energy",
        "Industrials": "Nifty Infra",
        "Utilities": "Nifty Infra",
        "Communication Services": "Nifty IT",
    }
    return mapping.get(stock_sector)
