# Stock-Algo — Positional Trading System for Indian Equities

A rule-based, semi-automated stock screener and trading assistant for NSE-listed stocks. Built for positional swing trading (weeks to months), starting with ₹5,000 paper capital, with a clean path to live execution on Zerodha Kite.

---

## Table of Contents

1. [Strategy Overview](#strategy-overview)
2. [Project Structure](#project-structure)
3. [File-by-File Reference](#file-by-file-reference)
4. [How to Run](#how-to-run)
5. [Configuration Guide](#configuration-guide)
6. [Data Sources](#data-sources)
7. [How the Strategy Works](#how-the-strategy-works)
8. [Going Live on Kite](#going-live-on-kite)
9. [Roadmap](#roadmap)

---

## Strategy Overview

**Core approach:** Quality-Momentum + Dual Momentum  
**Universe:** Nifty 500 (NSE)  
**Hold period:** Weeks to months (positional)  
**Capital:** Starts at ₹5,000, scales to any size  
**Execution:** Paper trading now → Zerodha Kite live later

The system runs **two modes**:

| Mode | When | What it does |
|---|---|---|
| **Weekly Screen** | Every Sunday | Scores all 504 Nifty 500 stocks, saves top 10 shortlist |
| **Daily Check** | Every market day | Checks exits for held positions, checks entries from shortlist |

---

## Project Structure

```
stock-algo/
│
├── main.py                     ← Entry point. Run this every day.
├── config.py                   ← ALL parameters in one place
├── requirements.txt            ← Python dependencies
│
├── data/
│   ├── fetcher.py              ← Downloads price + fundamental data (yfinance)
│   └── nifty500.py             ← Fetches/caches the 504 Nifty 500 symbols from NSE
│
├── analysis/
│   ├── indicators.py           ← All technical calculations (RSI, SMA, ATR, MACD, etc.)
│   ├── screener.py             ← Weekly scoring model — ranks stocks 0–100
│   ├── entry_rules.py          ← Checks all 9 entry conditions before a buy
│   └── exit_rules.py           ← Checks all 5 exit layers daily for each position
│
├── portfolio/
│   ├── portfolio.py            ← Portfolio state management (add/remove positions)
│   └── portfolio.json          ← Live state: cash, positions, trailing stops (auto-created)
│
├── execution/
│   ├── paper_trader.py         ← Simulates trades without real money
│   └── kite_trader.py          ← Zerodha Kite API (stubbed — activate when ready)
│
├── reports/
│   └── reporter.py             ← Colour-coded terminal report printed after each run
│
└── journal/
    ├── logger.py               ← Logs every trade to CSV permanently
    └── trades.csv              ← Full trade history with P&L (auto-created)
```

---

## File-by-File Reference

---

### `main.py` — The Daily Runner

**What it does:** Orchestrates the entire system in sequence. This is the only file you ever run directly.

**Flow:**
```
1. Fetch Nifty 50, India VIX, sector indices
2. Fetch price data for all 504 Nifty 500 stocks (cached — fast after first run)
3. Compute market breadth (% of stocks above 200 SMA)
4. Run regime gate check
5. Sunday only: run full weekly screen → save shortlist
   Weekdays: load saved shortlist
6. Check all 5 exit layers for every held position
7. Check all 9 entry rules for shortlisted stocks
8. Execute signals (paper or Kite)
9. Print daily report
```

**CLI flags:**
```bash
python3 main.py           # Normal daily run
python3 main.py --screen  # Force a full weekly screen (any day)
python3 main.py --dry     # Show all signals without executing any trades
```

---

### `config.py` — Central Configuration

**What it does:** Every tunable parameter lives here. Change a value once, it updates everywhere.

**Key sections:**

| Section | Parameters |
|---|---|
| Capital & sizing | `TOTAL_CAPITAL`, `RISK_PER_TRADE_PCT`, `MAX_POSITIONS` |
| Hard filters | `MIN_MARKET_CAP_CR`, `ATR_PCT_MIN/MAX`, `ANTI_SPEC_TURNOVER_PCT` |
| Regime gate | `VIX_FULL_BLOCK`, `VIX_REDUCE_THRESHOLD`, `BREADTH_MIN_PCT` |
| Sector rotation | `TOP_SECTORS_COUNT` |
| Scoring weights | `SCORE_WEIGHTS` dict (must sum to 1.0) |
| Entry rules | `ENTRY_RSI_MIN/MAX`, `ENTRY_SMA_FAST/SLOW` |
| Exit rules | `HARD_STOP_PCT`, `TRAILING_STOP_PCT`, all 5 dip warning thresholds |
| Execution | `EXECUTION_MODE` — `"paper"` or `"kite"` |
| Data | `SECTOR_INDICES`, `NIFTY50_SYMBOL`, cache settings |

**To switch from paper to live:**  
Change `EXECUTION_MODE = "paper"` → `EXECUTION_MODE = "kite"`

---

### `data/nifty500.py` — Symbol List

**What it does:** Downloads the official Nifty 500 constituent list from NSE India and caches it locally for 7 days. Falls back to a hardcoded list if NSE is unreachable.

**Key function:**
```python
get_nifty500_symbols(force_refresh=False) → list[str]
# Returns: ["RELIANCE.NS", "TCS.NS", "INFY.NS", ...]  (504 symbols)
```

**Cache:** `data/cache/nifty500_symbols.csv` — refreshes weekly.

---

### `data/fetcher.py` — Market Data

**What it does:** All data downloading. Uses Yahoo Finance (yfinance) — free, no API key needed. Caches everything locally to avoid re-downloading on every run.

**Key functions:**

| Function | Returns | Use |
|---|---|---|
| `get_price_data(symbol, days)` | DataFrame (OHLCV) | Single stock history |
| `get_bulk_price_data(symbols)` | `{symbol: DataFrame}` | All 504 stocks at once |
| `get_nifty50_data()` | DataFrame | Index data for regime check |
| `get_india_vix()` | float | Current VIX reading |
| `get_sector_data(indices)` | `{name: DataFrame}` | Sector rotation data |
| `get_fundamentals(symbol)` | dict | ROE, D/E, earnings growth |

**Cache:** `data/cache/*.parquet` — one file per symbol, refreshes every 20 hours.

---

### `analysis/indicators.py` — Technical Calculations

**What it does:** Pure mathematical functions. Takes a price Series or DataFrame, returns a number or Series. No side effects — easy to test in isolation.

**Available indicators:**

| Function | Description |
|---|---|
| `sma(series, period)` | Simple Moving Average |
| `ema(series, period)` | Exponential Moving Average |
| `rsi(close, period=14)` | Relative Strength Index (0–100) |
| `current_rsi(close)` | Latest RSI value as a float |
| `atr(df, period=14)` | Average True Range |
| `atr_pct(df)` | ATR as % of current price |
| `macd(close)` | MACD line, signal line, histogram |
| `macd_just_flipped_negative(close)` | Dip warning: MACD histogram flip |
| `price_return(close, days)` | N-day percentage return |
| `relative_return(stock, bench, days)` | Outperformance vs benchmark |
| `high_52w_proximity(close)` | Price / 52-week high (0–1) |
| `max_drawdown(close, days)` | Peak-to-trough decline |
| `volume_ratio(volume)` | 20D avg vol / 50D avg vol |
| `down_day_volume_ratio(df)` | Distribution signal |
| `is_golden_cross(close)` | 50 SMA > 200 SMA? |
| `is_above_sma(close, period)` | Price above N-period SMA? |
| `compute_market_breadth(price_data)` | % of stocks above 200 SMA |
| `price_just_crossed_below_ema(close)` | Dip warning: EMA break |
| `rsi_dropped_below(close)` | Dip warning: RSI drain |
| `relative_underperformance(stock, bench)` | Dip warning: lagging Nifty |
| `days_above_ema(close, period)` | Consecutive days above EMA |

---

### `analysis/screener.py` — Weekly Scoring Engine

**What it does:** Scores every eligible Nifty 500 stock on 9 factors, applies hard filters and sector rotation, returns a ranked top-10 shortlist.

**Process:**
```
1. rank_sectors()      → identify top 3 performing sectors this week
2. passes_hard_filters() → eliminate ineligible stocks
3. score_stock()       → compute composite score (0–100) for each eligible stock
4. run_weekly_screen() → combine everything, return sorted shortlist DataFrame
```

**Hard Filters (must all pass):**
- Price ≤ ₹3,000
- 200+ days of price history available
- ATR/price between 1.5%–5% (not too quiet, not too wild)
- Daily turnover < 3% of market cap (anti-speculation filter)
- ROE > 12%, Debt/Equity < 1.5, positive earnings growth (quality gate)

**Composite Score Weights:**

| Factor | Weight | What it measures |
|---|---|---|
| 6-month return | 18% | Sustained momentum |
| 3-month return | 13% | Recent acceleration |
| Relative strength vs Nifty (6M) | 17% | Outperforming the market |
| Relative strength vs sector (6M) | 8% | Strongest in its sector |
| 52-week high proximity | 10% | Near breakout territory |
| EPS revision (30D) | 10% | Analysts upgrading estimates |
| Volume trend | 10% | Accumulation vs distribution |
| Low drawdown quality | 9% | Resilience of uptrend |
| Fundamental gate | 5% | Quality company binary check |

---

### `analysis/entry_rules.py` — Entry Condition Checker

**What it does:** Checks all 9 conditions before generating a buy signal. All must pass — if even one fails, no buy.

**Regime gate (`check_regime`):**
1. Nifty 50 above its 200-day SMA
2. Market breadth > 50% (more than half of Nifty 500 above their 200 SMA)
3. India VIX < 22

**VIX position size scaling (`get_position_size_multiplier`):**
- VIX < 15 → full size (1.0×)
- VIX 15–22 → reduced size (0.75×)
- VIX > 22 → blocked (0×)

**Stock-level entry rules (`check_entry_rules`):**
1. Stock is in the current weekly shortlist
2. Price > 50-day SMA
3. 50 SMA > 200 SMA (golden cross)
4. RSI between 50–68
5. No earnings announcement in next 7 trading days
6. Stock's sector is in top 3 ranked sectors
7. Sentiment not strongly negative
8. Portfolio drawdown < 10% from peak
9. Under max position limit, sufficient cash available

**PEAD entry (`check_pead_entry`):** Special mid-week entry for stocks that beat earnings and gap up 5%+ on high volume (Post-Earnings Announcement Drift).

---

### `analysis/exit_rules.py` — Exit Layer Checker

**What it does:** Checks all 5 exit layers daily for every held position. First layer that triggers → SELL signal.

**Layer 1 — Hard Stop**
- Exit if price closes 8% below entry, OR below the 50-day SMA — whichever is tighter
- Non-negotiable. No debate.

**Layer 2 — Trailing Stop**
- Activates once trade is up 10% or more
- Trails at 12% below the highest closing price since entry
- Only moves up — never down
- Example: bought ₹1,000 → stock peaks at ₹1,400 → trailing stop locks at ₹1,232

**Layer 3 — Dip Early Warnings (2 of 5 fires = exit)**
| Warning | Signal |
|---|---|
| Price crosses below 20-day EMA (after 10+ days above) | Short-term trend breaking |
| RSI drops below 50 (after being above 60) | Momentum draining |
| Down-day volume > 1.5× up-day volume | Institutional distribution |
| Stock underperforms Nifty by >5% over 10 days | Relative strength breaking |
| MACD histogram flips negative (after 15+ positive days) | Momentum exhaustion |

**Layer 4 — Regime Exit**
- Nifty closes below its 200-day SMA for 3 consecutive days → exit everything
- Resume buying only after Nifty reclaims 200 SMA for 5 consecutive days

**Layer 5 — Time Stop**
- Exit if less than 5% gain after 45 trading days
- Capital should be deployed better elsewhere

---

### `portfolio/portfolio.py` — Portfolio State

**What it does:** Manages the portfolio.json file. All position data lives here.

**Key functions:**

| Function | Description |
|---|---|
| `load_portfolio()` | Reads current state from portfolio.json |
| `save_portfolio(p)` | Writes updated state to portfolio.json |
| `add_position(...)` | Records a new buy, deducts cash |
| `remove_position(...)` | Records a sell, returns trade summary with P&L |
| `update_trailing_stops(p, prices)` | Updates trailing stop levels daily |
| `get_total_value(p, prices)` | Cash + market value of all open positions |
| `get_portfolio_drawdown(p, prices)` | % decline from portfolio's all-time peak |
| `get_positions_by_sector(p)` | Count of holdings per sector |
| `get_summary(p, prices)` | Snapshot dict for the daily report |

**portfolio.json structure:**
```json
{
  "cash": 3550.0,
  "total_invested": 1450.0,
  "peak_value": 5070.0,
  "positions": {
    "INFY": {
      "symbol": "INFY",
      "entry_price": 1450.0,
      "entry_date": "2026-06-09",
      "quantity": 1,
      "stop_loss": 1334.0,
      "cost_basis": 1450.0,
      "highest_close_since_entry": 1520.0,
      "trailing_stop_active": true,
      "trailing_stop_price": 1337.6,
      "sector": "Technology"
    }
  }
}
```

---

### `execution/paper_trader.py` — Paper Trading

**What it does:** Simulates buy and sell orders without real money. Assumes fills at the limit price. Logs every trade to the journal.

**Key functions:**
- `execute_buy(signal, sector)` — records buy, deducts cash from portfolio
- `execute_sell(symbol, exit_price, reason)` — records sell, logs P&L
- `update_prices(current_prices)` — updates trailing stops in portfolio

**Output example:**
```
🟢 BUY  TCS × 1 @ ₹2153.00 | Stop: ₹1980.76 | Cost: ₹2153.00
🔴 SELL TCS × 1 @ ₹2310.00 | P&L: +₹157.00 (+7.3%) | Reason: Layer 2 — Trailing Stop
```

---

### `execution/kite_trader.py` — Zerodha Kite (Stubbed)

**What it does:** Full Zerodha Kite Connect integration, currently stubbed so it prints what it *would* do without placing real orders.

**To activate:**
1. `pip3 install kiteconnect`
2. Set `EXECUTION_MODE = "kite"` in `config.py`
3. Add `KITE_API_KEY` and `KITE_API_SECRET` as environment variables
4. Uncomment the `kiteconnect` import and live implementation blocks

**Daily login flow (Kite's mandatory 2FA):**
```
Each morning before market open:
1. Run: kite_trader.get_login_url()  → sends login URL
2. You authenticate in browser
3. Kite redirects to your server with ?request_token=...
4. Run: kite_trader.complete_login(request_token)
5. Access token stored for the rest of the day
```

**All orders use:**
- Exchange: `NSE`
- Product: `CNC` (delivery — no leverage, no intraday)
- Order type: `LIMIT` (with 0.2% buffer above market price)

---

### `reports/reporter.py` — Terminal Report

**What it does:** Prints the complete daily report with colour coding. Called at the end of every `main.py` run.

**Report sections:**
1. **Market Regime** — VIX, breadth, Nifty SMA check
2. **Weekly Shortlist** — Sundays only, top 10 scored stocks
3. **Exit Signals** — stocks to sell today (red)
4. **Buy Signals** — stocks to buy today (green), or why they were skipped
5. **Open Positions** — held stocks with trailing stop levels (yellow)
6. **Portfolio Summary** — total value, cash, drawdown
7. **Trade Stats** — cumulative win rate, P&L from journal

---

### `journal/logger.py` — Trade Journal

**What it does:** Appends every trade to `journal/trades.csv` permanently.

**CSV columns:** `timestamp, action, symbol, quantity, entry_price, exit_price, fill_price, pnl, pnl_pct, exit_reason, mode`

**Key functions:**
- `log_trade(trade)` — appends one row
- `read_journal()` — returns all trades as list of dicts
- `get_stats()` — computes win rate, avg win/loss, total P&L

---

## How to Run

### First time setup
```bash
cd ~/stock-algo
pip3 install -r requirements.txt
```

### Daily usage
```bash
# Every market day after 3:30 PM IST
python3 main.py

# Every Sunday (forces full screen automatically, but you can also force it any day)
python3 main.py --screen

# Test run without executing any trades
python3 main.py --dry
```

### What happens on first run
1. Downloads and caches Nifty 500 symbol list from NSE (~1 sec)
2. Downloads 1 year of OHLCV for all 504 stocks (~5–10 min first time, <30 sec after caching)
3. Creates `portfolio/portfolio.json` with your starting capital
4. Creates `journal/trades.csv`

---

## Paper Trading & Backtesting

### Paper Trading (forward — starting today)

The system is already in paper mode by default (`EXECUTION_MODE = "paper"` in config.py).

Just run `python3 main.py` every day after market close (3:30 PM IST). The system:
- Fetches **real NSE closing prices** from Yahoo Finance
- Simulates fills at real prices (no fake data)
- Tracks your P&L in `portfolio/portfolio.json` exactly as if real money was involved
- Logs every trade in `journal/trades.csv` with entry, exit, and P&L

Your portfolio.json will show P&L like this after a few weeks:
```json
{
  "cash": 2850.00,
  "total_invested": 2310.00,
  "positions": {
    "INFY": {
      "entry_price": 1540.00,
      "current_gain_pct": 0.067,
      "trailing_stop_price": 1473.20
    }
  }
}
```

### Backtesting (replay 1–2 years of history)

Before trusting the algo going forward, verify it worked historically.

```bash
# Backtest the last 1 year (default)
python3 backtest.py

# Backtest the last 2 years
python3 backtest.py --years 2

# Specific date range
python3 backtest.py --start 2023-01-01 --end 2024-01-01

# With equity curve chart (requires: pip3 install matplotlib)
python3 backtest.py --years 1 --plot

# Custom starting capital
python3 backtest.py --years 1 --capital 50000
```

**What the backtest output looks like:**
```
══════════════════════════════════════════════════════════
  BACKTEST RESULTS
  2025-06-09 → 2026-06-09
══════════════════════════════════════════════════════════

── RETURNS ──────────────────────────
  Starting capital:    ₹  5,000.00
  Final value:         ₹  6,140.00
  Total return:            +22.80%
  CAGR:                    +22.80%
  Nifty 50 return:         +12.40%
  Alpha vs Nifty:          +10.40%

── RISK ──────────────────────────────
  Max drawdown:            -18.20%
  Sharpe ratio:               0.61
  Days in cash:                 87  (34% of time)

── TRADES ────────────────────────────
  Total trades:                 18
  Winners:                      10  (56%)
  Losers:                        8  (44%)
  Avg win:               ₹420.00  (+8.4%)
  Avg loss:             ₹-120.00  (-2.9%)
  Profit factor:               2.1
  Avg hold (days):            31.4

── EXIT REASONS ──────────────────────
  L2:TrailingStop         8 trades  P&L: +₹2,800
  L1:HardStop             6 trades  P&L: -₹820
  L3:DipWarning           3 trades  P&L: +₹240
  L5:TimeStop             1 trade   P&L: -₹60
```

**Important caveats on backtest results:**
- Results do NOT account for STT, brokerage (~0.3–0.5% round trip), or slippage
- Past performance does not guarantee future results
- With ₹5k capital, many positions will be 1 share only — real fills may differ

### Recommended testing sequence

```
Week 1–2:   Run backtest.py --years 1 → validate the strategy historically
Week 3–4:   Run main.py --dry daily → see what signals fire without executing
Month 2–3:  Run main.py daily (paper mode) → build real forward paper track record
Month 4+:   Evaluate results → decide whether to go live on Kite
```

---

## Configuration Guide

Open `config.py` to change any parameter. Most common adjustments:

**Change starting capital:**
```python
TOTAL_CAPITAL = 5000    # Change this to your actual wallet balance
```

**Increase max positions (when capital grows):**
```python
MAX_POSITIONS = 3       # Increase to 8 when capital reaches ₹50k+
MAX_STOCK_PRICE = 3000  # Increase to match larger capital
```

**Make strategy more aggressive (higher risk):**
```python
RISK_PER_TRADE_PCT = 0.015  # Risk 1.5% per trade instead of 1%
HARD_STOP_PCT = 0.10        # Wider stop at 10%
```

**Make strategy more conservative:**
```python
VIX_FULL_BLOCK = 18         # Stop buying at lower fear levels
BREADTH_MIN_PCT = 0.55      # Require 55% breadth instead of 50%
DIP_WARN_TRIGGER_COUNT = 1  # Exit on just 1 dip warning instead of 2
```

---

## Data Sources

| Source | What | Cost | Access |
|---|---|---|---|
| Yahoo Finance (yfinance) | Daily OHLCV, 20+ years, all NSE stocks | Free | `pip3 install yfinance` |
| NSE India website | Nifty 500 constituent list | Free | Auto-downloaded |
| Yahoo Finance (fundamentals) | ROE, D/E, earnings growth | Free | Same library |
| Zerodha Kite Historical API | Higher quality OHLCV, minute data | Free with demat | Activate in Phase 2 |

**Note on fundamentals:** Yahoo Finance fundamental data for Indian stocks can occasionally be stale or missing. For critical decisions, verify on [Screener.in](https://www.screener.in) or [Trendlyne.com](https://www.trendlyne.com).

---

## Going Live on Kite

**Prerequisites:**
1. Zerodha account with Kite Connect API subscription (₹2,000/month or free for personal use under certain conditions — check Zerodha's current terms)
2. Python package: `pip3 install kiteconnect`

**Steps:**
```bash
# 1. Set environment variables (never hardcode credentials)
export KITE_API_KEY=your_api_key_here
export KITE_API_SECRET=your_api_secret_here

# 2. In config.py, change:
EXECUTION_MODE = "kite"

# 3. In execution/kite_trader.py, uncomment:
#    - from kiteconnect import KiteConnect
#    - All "LIVE:" blocks in each method

# 4. Run with daily login flow:
python3 main.py
```

**Daily login (required every day — Kite's mandatory 2FA):**
```
Before 9:15 AM IST:
1. Get login URL from kite_trader.get_login_url()
2. Open URL in browser, complete Zerodha login + TOTP
3. Browser redirects to: http://your-server/?request_token=XXXXX
4. Pass that token to: kite_trader.complete_login("XXXXX")
5. System is now authenticated for the day
```

---

## Roadmap

### ✅ Phase 1 — Rule-Based System (Complete)
- [x] Nifty 500 data pipeline
- [x] 9-factor composite screener
- [x] 9-rule entry system
- [x] 5-layer exit system
- [x] Paper trading simulation
- [x] Zerodha Kite stub
- [x] Trade journal + reporting

### ⬜ Phase 2 — Bot + Live Execution
- [ ] Telegram bot for daily login prompt + signal approval
- [ ] WhatsApp integration (optional)
- [ ] Kite live execution (uncomment stubs in `kite_trader.py`)
- [ ] EPS revision data from Trendlyne API
- [ ] Earnings calendar integration

### ⬜ Phase 3 — ML Layer (Saved as `StockML-approach.md`)
- [ ] LightGBM ranker replacing composite score
- [ ] Walk-forward backtesting framework
- [ ] FinBERT sentiment scoring from news headlines
- [ ] Feature importance analysis

---

## Key Design Decisions

**Why CNC only (no margin)?**  
Leverage amplifies both gains and losses. At ₹5k capital, a leveraged loss could wipe out the account. CNC = you only lose what you put in.

**Why limit orders with 0.2% buffer?**  
Market orders can fill at worse prices in low-liquidity stocks. A limit order 0.2% above the last close almost always fills at open while protecting against bad fills.

**Why not predict prices?**  
Price prediction is largely unsolvable at short horizons. This system ranks stocks by *probability of outperforming Nifty*, not by predicting exact prices — a much more tractable problem.

**Why paper trade first?**  
Three months of paper trading tells you: (1) does the system generate reasonable signals? (2) can you follow the rules without overriding them? (3) what is the realistic friction cost? All three answers change how you deploy real capital.

---

*Strategy reference document: `~/.claude/projects/stock-algo/` — contains the full finalized approach, cross-reference checklist, and StockML parked roadmap.*
