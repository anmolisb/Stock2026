# =============================================================================
# config.py — Central configuration for the stock-algo trading system
# All tunable parameters live here. Change a value here, it updates everywhere.
# =============================================================================

import os

# -----------------------------------------------------------------------------
# CAPITAL & POSITION SIZING
# -----------------------------------------------------------------------------

TOTAL_CAPITAL = 5000            # Seed capital for portfolio initialisation ONLY.
                                # NOT used as a live sizing corpus — sizing always reads
                                # the live portfolio balance (cash + open positions) at
                                # runtime via get_total_value(load_portfolio()).
RISK_PER_TRADE_PCT = 0.01       # Risk 1% of capital per trade (= ₹500 at ₹50k)
MAX_POSITIONS = 8               # Max stocks held simultaneously
MAX_POSITIONS_PER_SECTOR = 2    # Never more than 2 stocks from the same sector
MAX_STOCK_PRICE = 3000          # Only buy stocks priced ≤ ₹3,000
PORTFOLIO_DRAWDOWN_HALT = 0.10  # Halt all new entries if portfolio is down 10% from peak

# Position-sizing safety rails (scale automatically with capital — see calculate_position_size)
MAX_POSITION_PCT = 0.25         # No single position may exceed 25% of total capital
MAX_TRADE_RISK_PCT = 0.02       # Hard ceiling: never risk more than 2% of capital on one trade
                                # (a stock too pricey to size within this for the current account
                                #  is SKIPPED rather than force-bought as 1 over-risked share)

# -----------------------------------------------------------------------------
# UNIVERSE & HARD FILTERS
# -----------------------------------------------------------------------------

MIN_MARKET_CAP_CR = 2000        # Minimum market cap in Crores (₹2,000 Cr = mid-cap floor)
MIN_AVG_TURNOVER_CR = 10        # Minimum 20-day average daily turnover in Crores
ATR_PCT_MIN = 0.015             # ATR/price must be > 1.5% (stock must actually move)
ATR_PCT_MAX = 0.05              # ATR/price must be < 5% (not too volatile/noisy)
ANTI_SPEC_TURNOVER_PCT = 0.03   # Daily turnover < 3% of market cap (anti-speculation filter)
EARNINGS_BLACKOUT_DAYS = 7      # Don't buy within 7 trading days of results announcement

# -----------------------------------------------------------------------------
# REGIME GATE (market health checks)
# -----------------------------------------------------------------------------

REGIME_SMA_PERIOD = 200         # Nifty 50 must be above its 200-day SMA
BREADTH_MIN_PCT = 0.50          # >50% of Nifty 500 must be above their 200-day SMA
VIX_FULL_BLOCK = 22             # VIX above this → no new entries at all
VIX_REDUCE_THRESHOLD = 15       # VIX above this (but below 22) → reduce position size
VIX_REDUCE_MULTIPLIER = 0.75    # Position size multiplier when VIX is 15–22
REGIME_EXIT_DAYS = 3            # Nifty below 200 SMA for this many consecutive days → exit all
REGIME_REENTRY_DAYS = 5         # Nifty must be above 200 SMA for this many consecutive days before re-entering
REGIME_ENTRY_BUFFER_PCT = 0.005 # Only block entries if Nifty is >0.5% BELOW 200 SMA (filters noise)

# -----------------------------------------------------------------------------
# SECTOR ROTATION
# -----------------------------------------------------------------------------

TOP_SECTORS_COUNT = 3           # Only buy stocks from top N ranked sectors (by 3M return)

# Sector-health regime override
# When the broad Nifty regime gate is CLOSED (market below 200 SMA), the algo
# will still allow entries in sectors that score above SECTOR_HEALTH_THRESHOLD.
# These entries are taken at a reduced size (SECTOR_OVERRIDE_SIZE_PCT × normal size)
# to respect the macro headwind while not missing isolated sector uptrends.
#
# Scoring: 4 equal-weight components, each 0-100
#   1. Momentum      — 3M return ranked across sectors (rank-normalised)
#   2. Structure     — above 200 SMA (+100), golden cross only (+50), neither (0)
#   3. Relative str  — 3M outperformance vs Nifty, scaled from ±20pp → 0-100
#   4. Consistency   — % of last 20 days the sector closed above its 50 SMA
SECTOR_HEALTH_THRESHOLD  = 60   # Score (0-100) a sector must reach to be "healthy"
SECTOR_OVERRIDE_SIZE_PCT = 0.50 # When market gate closed, size at 50% of normal

# -----------------------------------------------------------------------------
# COMPOSITE SCORING WEIGHTS (must sum to 1.0)
# -----------------------------------------------------------------------------

SCORE_WEIGHTS = {
    "return_6m":            0.18,   # 6-month price return (sustained momentum)
    "return_3m":            0.13,   # 3-month price return (recent acceleration)
    "rs_vs_nifty":          0.17,   # Relative strength vs Nifty 50 (6M)
    "rs_vs_sector":         0.08,   # Relative strength vs own sector (6M)
    "high_52w_proximity":   0.10,   # Price / 52-week high (closer = breakout candidate)
    "eps_revision":         0.10,   # EPS estimate revised upward in last 30 days
    "volume_trend":         0.10,   # 20D avg volume / 50D avg volume
    "low_drawdown":         0.09,   # Inverse of max drawdown over 6M (lower DD = better)
    "fundamental_gate":     0.05,   # Binary pass/fail: ROE, D/E, earnings growth
}

SHORTLIST_SIZE = 10             # Score all eligible stocks, keep top N each Sunday

# -----------------------------------------------------------------------------
# ENTRY RULES
# -----------------------------------------------------------------------------

ENTRY_SMA_FAST = 50             # Price must be above this SMA
ENTRY_SMA_SLOW = 200            # Fast SMA must be above slow SMA (golden cross)
ENTRY_RSI_MIN = 50              # RSI must be above this (momentum present)
ENTRY_RSI_MAX = 68              # RSI must be below this (not overbought)
ENTRY_PRICE_BUFFER_PCT = 0.002  # Buy limit = market price + 0.2% (avoid missing fills)

# Post-Earnings Drift (PEAD) entry
PEAD_MIN_GAP_UP_PCT = 0.05      # Stock must gap up ≥5% on earnings day to qualify

# -----------------------------------------------------------------------------
# EXIT RULES
# -----------------------------------------------------------------------------

# Layer 1 — Hard stop
HARD_STOP_PCT = 0.08            # Exit if price drops 8% below entry

# Layer 2 — Trailing stop
TRAILING_ACTIVATE_PCT = 0.10    # Activate trailing stop once trade is up 10%
TRAILING_STOP_PCT = 0.12        # Trail at 12% below the highest closing price since entry

# Layer 0 — Emergency Exit (overrides 5-day minimum hold — extreme signals only)
EMERGENCY_SINGLE_DAY_DROP = 0.05    # Single day drop ≥5% = gap-down/crash event
EMERGENCY_VOLUME_SPIKE = 5.0        # Today's volume ≥5× 20-day avg on a red day = panic selling
EMERGENCY_BELOW_200_SMA = True      # Price breaks below 200-day SMA = structural breakdown
EMERGENCY_WARN_THRESHOLD = 3        # If 3+ of 5 dip warnings fire within 5 days = not noise

# Layer 3 — Dip early warning (exit if 2 of 5 trigger in same week)
DIP_WARN_EMA_PERIOD = 20        # Price must fall below this EMA (after being above it 10+ days)
DIP_WARN_EMA_ABOVE_MIN_DAYS = 10
DIP_WARN_RSI_DROP_FROM = 60     # RSI must drop below 50 after being above this
DIP_WARN_RSI_DROP_TO = 50
DIP_WARN_VOLUME_RATIO = 1.5     # Down-day volume / up-day volume > this = distribution
DIP_WARN_UNDERPERFORM_DAYS = 10 # Lookback for relative underperformance
DIP_WARN_UNDERPERFORM_PCT = 0.05  # Stock underperforms Nifty by >5% over this period
DIP_WARN_MACD_MIN_POSITIVE_DAYS = 15  # MACD must flip after being positive this long
DIP_WARN_TRIGGER_COUNT = 2      # How many warnings must fire to trigger exit

# Layer 5 — Time stop
TIME_STOP_DAYS = 45             # Exit if no 5% gain after this many trading days
TIME_STOP_MIN_GAIN_PCT = 0.05

# -----------------------------------------------------------------------------
# CIRCUIT BREAKER (staged portfolio-level drawdown response)
# -----------------------------------------------------------------------------
# Stage 1: PORTFOLIO_DRAWDOWN_HALT (above) blocks new entries at -10%.
# Stage 2: exit the weakest half of open positions (ranked by current gain).
# Stage 3: exit everything and write a KILL_SWITCH file — no entries until you
#          manually re-arm with `python3 main.py --rearm`.

DRAWDOWN_DERISK = 0.15          # Stage 2 trigger: -15% from peak
DRAWDOWN_FLATTEN = 0.20         # Stage 3 trigger: -20% from peak
KILL_SWITCH_FILE = "portfolio/KILL_SWITCH"

# -----------------------------------------------------------------------------
# TRANSACTION COSTS — NSE delivery (CNC), Zerodha fee schedule
# -----------------------------------------------------------------------------
# Applied to paper fills and the backtest so simulated P&L matches what the
# broker would actually deduct. Verify against your contract notes if you
# change brokers.

BROKERAGE_PCT = 0.0             # Zerodha CNC delivery brokerage = ₹0
STT_PCT = 0.001                 # Securities Transaction Tax: 0.1% on buy AND sell
EXCHANGE_TXN_PCT = 0.0000297    # NSE transaction charge: 0.00297%
SEBI_FEE_PCT = 0.000001         # SEBI turnover fee: ₹10 per crore
STAMP_DUTY_PCT = 0.00015        # Stamp duty: 0.015%, buy side only
GST_PCT = 0.18                  # GST on (brokerage + exchange + SEBI fees)
DP_CHARGE_PER_SELL = 15.93      # Depository charge per scrip per sell day (CDSL + Zerodha)
SLIPPAGE_PCT = 0.001            # Assumed adverse fill vs close on sells (0.1%)

# -----------------------------------------------------------------------------
# EXECUTION MODE
# -----------------------------------------------------------------------------

# Set to "paper" to simulate trades without real money
# Set to "kite" to execute via Zerodha Kite API (requires login token)
EXECUTION_MODE = "paper"        # "paper" | "kite"

# Kite API credentials (only needed when EXECUTION_MODE = "kite")
# Never hardcode real credentials — load from environment variables instead
KITE_API_KEY = os.environ.get("KITE_API_KEY", "")
KITE_API_SECRET = os.environ.get("KITE_API_SECRET", "")

# Telegram bot (for alerts + approval-based execution)
# Get your bot token from @BotFather on Telegram
# Get your chat ID by messaging @userinfobot on Telegram
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# -----------------------------------------------------------------------------
# DATA SETTINGS
# -----------------------------------------------------------------------------

DATA_LOOKBACK_DAYS = 365        # How many days of price history to fetch (1 year)
DATA_CACHE_DIR = "data/cache"   # Where to cache downloaded data locally

# NSE sector indices tracked for sector rotation
SECTOR_INDICES = {
    "Nifty Bank":        "^NSEBANK",
    "Nifty IT":          "^CNXIT",
    "Nifty Pharma":      "^CNXPHARMA",
    "Nifty Auto":        "^CNXAUTO",
    "Nifty FMCG":        "^CNXFMCG",
    "Nifty Metal":       "^CNXMETAL",
    "Nifty Realty":      "^CNXREALTY",
    "Nifty Energy":      "^CNXENERGY",
    "Nifty Infra":       "^CNXINFRA",
    "Nifty MNC":         "^CNXMNC",
}

NIFTY50_SYMBOL = "^NSEI"        # Nifty 50 index symbol for yfinance
INDIA_VIX_SYMBOL = "^INDIAVIX"  # India VIX symbol for yfinance

# -----------------------------------------------------------------------------
# REPORTING
# -----------------------------------------------------------------------------

JOURNAL_FILE = "journal/trades.csv"
PORTFOLIO_FILE = "portfolio/portfolio.json"
REPORT_DATE_FORMAT = "%Y-%m-%d"


# -----------------------------------------------------------------------------
# VALIDATION
# -----------------------------------------------------------------------------

def validate_config() -> None:
    """
    Sanity-checks all tunable parameters. Called at startup by main.py.
    Raises ValueError listing every violation — a typo in this file silently
    distorts every downstream sizing and entry/exit decision, so fail loudly.
    """
    errors = []

    weight_sum = sum(SCORE_WEIGHTS.values())
    if abs(weight_sum - 1.0) > 1e-6:
        errors.append(f"SCORE_WEIGHTS must sum to 1.0 (currently {weight_sum:.4f})")

    fractions = {
        "RISK_PER_TRADE_PCT": RISK_PER_TRADE_PCT,
        "MAX_POSITION_PCT": MAX_POSITION_PCT,
        "MAX_TRADE_RISK_PCT": MAX_TRADE_RISK_PCT,
        "PORTFOLIO_DRAWDOWN_HALT": PORTFOLIO_DRAWDOWN_HALT,
        "HARD_STOP_PCT": HARD_STOP_PCT,
        "TRAILING_ACTIVATE_PCT": TRAILING_ACTIVATE_PCT,
        "TRAILING_STOP_PCT": TRAILING_STOP_PCT,
        "ATR_PCT_MIN": ATR_PCT_MIN,
        "ATR_PCT_MAX": ATR_PCT_MAX,
        "BREADTH_MIN_PCT": BREADTH_MIN_PCT,
        "SECTOR_OVERRIDE_SIZE_PCT": SECTOR_OVERRIDE_SIZE_PCT,
        "ENTRY_PRICE_BUFFER_PCT": ENTRY_PRICE_BUFFER_PCT,
        "TIME_STOP_MIN_GAIN_PCT": TIME_STOP_MIN_GAIN_PCT,
    }
    for name, val in fractions.items():
        if not (0 < val < 1):
            errors.append(f"{name} must be a fraction strictly between 0 and 1 (currently {val})")

    if ATR_PCT_MIN >= ATR_PCT_MAX:
        errors.append(f"ATR_PCT_MIN ({ATR_PCT_MIN}) must be < ATR_PCT_MAX ({ATR_PCT_MAX})")
    if ENTRY_RSI_MIN >= ENTRY_RSI_MAX:
        errors.append(f"ENTRY_RSI_MIN ({ENTRY_RSI_MIN}) must be < ENTRY_RSI_MAX ({ENTRY_RSI_MAX})")
    if VIX_REDUCE_THRESHOLD >= VIX_FULL_BLOCK:
        errors.append(f"VIX_REDUCE_THRESHOLD ({VIX_REDUCE_THRESHOLD}) must be < VIX_FULL_BLOCK ({VIX_FULL_BLOCK})")
    if not (PORTFOLIO_DRAWDOWN_HALT < DRAWDOWN_DERISK < DRAWDOWN_FLATTEN < 1):
        errors.append(
            f"Circuit breaker stages must escalate: HALT ({PORTFOLIO_DRAWDOWN_HALT}) "
            f"< DERISK ({DRAWDOWN_DERISK}) < FLATTEN ({DRAWDOWN_FLATTEN}) < 1"
        )
    for name, val in {"STT_PCT": STT_PCT, "SLIPPAGE_PCT": SLIPPAGE_PCT,
                      "STAMP_DUTY_PCT": STAMP_DUTY_PCT}.items():
        if not (0 <= val < 0.05):
            errors.append(f"{name} looks wrong (currently {val}) — expected a small fraction < 0.05")
    if RISK_PER_TRADE_PCT > MAX_TRADE_RISK_PCT:
        errors.append(f"RISK_PER_TRADE_PCT ({RISK_PER_TRADE_PCT}) must be ≤ MAX_TRADE_RISK_PCT ({MAX_TRADE_RISK_PCT})")
    if TOTAL_CAPITAL <= 0:
        errors.append(f"TOTAL_CAPITAL must be positive (currently {TOTAL_CAPITAL})")
    for name, val in {"MAX_POSITIONS": MAX_POSITIONS,
                      "MAX_POSITIONS_PER_SECTOR": MAX_POSITIONS_PER_SECTOR,
                      "SHORTLIST_SIZE": SHORTLIST_SIZE,
                      "TOP_SECTORS_COUNT": TOP_SECTORS_COUNT,
                      "TIME_STOP_DAYS": TIME_STOP_DAYS}.items():
        if val < 1:
            errors.append(f"{name} must be ≥ 1 (currently {val})")
    if EXECUTION_MODE not in ("paper", "kite"):
        errors.append(f'EXECUTION_MODE must be "paper" or "kite" (currently "{EXECUTION_MODE}")')

    if errors:
        raise ValueError("Invalid config.py:\n  - " + "\n  - ".join(errors))
