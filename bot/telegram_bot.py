#!/usr/bin/env python3
# =============================================================================
# bot/telegram_bot.py — Telegram bot for the stock-algo trading system
#
# Every day at 3:45 PM IST the bot runs the full analysis automatically,
# sends you exit/entry signals with Approve/Skip buttons, and executes
# the trades you confirm — in paper mode or live via Zerodha Kite.
#
# COMMANDS:
#   /start      — Status overview
#   /login      — Get Kite daily login URL
#   /run        — Manually trigger today's analysis
#   /portfolio  — Open positions + unrealized P&L
#   /report     — Market regime, VIX, shortlist
#   /stats      — All-time trade journal stats
#   /setcash    — [PAPER ONLY] Update wallet cash for testing
#
# SCHEDULED (IST):
#   08:30 AM    — Kite login reminder (kite mode only, if not yet authenticated)
#   09:00 AM    — Morning briefing: positions, P&L, danger-zone warnings
#   Every 30min — Intraday stop monitor (market hours 9:15–3:30 only)
#                 Checks: hard stop breach, crash ≥5%, broke below 200 SMA
#   03:45 PM    — Full EOD analysis: exits + entry signals
#
# USAGE:
#   python3 bot/telegram_bot.py
#
# SETUP: See README.md → "Telegram Bot Setup" section
# =============================================================================

import sys
import os
import asyncio
import logging
import uuid
from datetime import datetime, time as dtime

import pandas as pd

import pytz

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

from config import (
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_CHAT_ID,
    EXECUTION_MODE,
    MAX_POSITIONS,
    TOTAL_CAPITAL,
    HARD_STOP_PCT,
    RISK_PER_TRADE_PCT,
    VIX_FULL_BLOCK,
    VIX_REDUCE_THRESHOLD,
    VIX_REDUCE_MULTIPLIER,
    ENTRY_SMA_FAST,
    ENTRY_SMA_SLOW,
    ENTRY_RSI_MIN,
    ENTRY_RSI_MAX,
    MAX_STOCK_PRICE,
    SHORTLIST_SIZE,
    MAX_POSITIONS_PER_SECTOR,
    PORTFOLIO_DRAWDOWN_HALT,
)
from data.fetcher import get_price_data, get_nifty50_data, get_india_vix, get_fundamentals
from analysis.exit_rules import check_all_exits
from analysis.indicators import is_above_sma, is_golden_cross, current_rsi
from analysis.entry_rules import (
    calculate_position_size,
    _nifty_cleared_for_entry,
    get_position_size_multiplier,
)
from analysis.screener import _map_to_sector_index
from portfolio.portfolio import (
    load_portfolio,
    save_portfolio,
    add_position,
    remove_position,
    get_total_value,
    get_portfolio_drawdown,
    get_positions_by_sector,
)
from execution.kite_trader import KiteTrader
from execution.paper_trader import (
    execute_buy as paper_buy,
    execute_sell as paper_sell,
)
from journal.logger import log_trade, get_stats

IST = pytz.timezone("Asia/Kolkata")

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ── Global Kite trader ─────────────────────────────────────────────────────────
_kite = KiteTrader()


# =============================================================================
# Security
# =============================================================================

async def _guard(update: Update) -> bool:
    """Returns True if message is from the configured owner chat. Silently blocks others."""
    chat_id = str(update.effective_chat.id)
    if chat_id != str(TELEGRAM_CHAT_ID):
        await update.message.reply_text("⛔ Unauthorized.")
        return False
    return True


# =============================================================================
# Utility helpers
# =============================================================================

def _mode_label() -> str:
    return "🔴 LIVE (Kite)" if EXECUTION_MODE == "kite" else "📝 Paper"


def _strip_ns(symbol: str) -> str:
    return symbol.replace(".NS", "")


def _fmt_pnl(amount: float, pct: float) -> str:
    sign = "+" if amount >= 0 else ""
    return f"{sign}₹{amount:,.2f} ({sign}{pct:.1%})"


def _portfolio_total(portfolio: dict) -> float:
    """Returns portfolio cash value (entry prices for open positions)."""
    return portfolio["cash"] + sum(
        p["entry_price"] * p["quantity"]
        for p in portfolio["positions"].values()
    )


def _save_signal(ctx: ContextTypes.DEFAULT_TYPE, signal: dict) -> str:
    """Stores signal in bot_data, returns short UUID key for callback data."""
    key = str(uuid.uuid4())[:8]
    if "signals" not in ctx.application.bot_data:
        ctx.application.bot_data["signals"] = {}
    ctx.application.bot_data["signals"][key] = signal
    return key


def _pop_signal(ctx: ContextTypes.DEFAULT_TYPE, key: str) -> dict | None:
    return ctx.application.bot_data.get("signals", {}).pop(key, None)


# =============================================================================
# /start
# =============================================================================

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await _guard(update):
        return

    portfolio = load_portfolio()
    positions = portfolio.get("positions", {})
    total = _portfolio_total(portfolio)
    kite_status = "✅ Authenticated" if _kite.is_authenticated() else "⚠️ Not logged in today"

    text = (
        "🤖 <b>Stock-Algo Bot</b> is running!\n\n"
        f"Mode: {_mode_label()}\n"
        f"Kite: {kite_status}\n"
        f"Positions: {len(positions)}/{MAX_POSITIONS}\n"
        f"Portfolio: ₹{total:,.2f}\n\n"
        "<b>Commands:</b>\n"
        "/run — Run analysis now\n"
        "/portfolio — Positions &amp; P&amp;L\n"
        "/report — Market status\n"
        "/stats — Trade journal stats\n"
        "/login — Kite daily login\n"
        + ("/setcash — Update wallet cash (paper testing)" if EXECUTION_MODE != "kite" else "")
    )
    await update.message.reply_text(text, parse_mode="HTML")


# =============================================================================
# /login
# =============================================================================

async def cmd_login(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await _guard(update):
        return

    url = _kite.get_login_url()
    text = (
        "🔑 *Kite Daily Login*\n\n"
        f"1\\. [Click here to log in to Kite]({url})\n\n"
        "2\\. After logging in, Kite redirects to a URL like:\n"
        "`https://127\\.0\\.0\\.1/?request\\_token=XXXXXXXX&status=success`\n\n"
        "3\\. Copy just the token value \\(after `request\\_token=`, before `&`\\) "
        "and send it here\\."
    )
    await update.message.reply_text(text, parse_mode="MarkdownV2", disable_web_page_preview=True)


# =============================================================================
# /portfolio
# =============================================================================

async def cmd_portfolio(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await _guard(update):
        return

    portfolio = load_portfolio()
    positions = portfolio.get("positions", {})

    if not positions:
        await update.message.reply_text(
            "📭 No open positions\\.\n\nRun /run to check for entry signals\\.",
            parse_mode="MarkdownV2",
        )
        return

    await update.message.reply_text("⏳ Fetching current prices\\.\\.\\.", parse_mode="MarkdownV2")

    lines = ["*📊 Open Positions*\n"]
    total_pnl = 0.0

    for sym, pos in positions.items():
        df = await asyncio.to_thread(get_price_data, sym, 60)
        entry = pos["entry_price"]
        qty = pos["quantity"]
        _entry_dt = pd.to_datetime(pos.get("entry_date"), errors="coerce")
        held = (datetime.now() - _entry_dt.to_pydatetime().replace(tzinfo=None)).days if not pd.isna(_entry_dt) else 0

        if df is not None and not df.empty:
            current = float(df["Close"].iloc[-1])
        else:
            current = entry  # Fallback to entry if data unavailable

        pnl = (current - entry) * qty
        pnl_pct = (current - entry) / entry
        total_pnl += pnl
        emoji = "🟢" if pnl >= 0 else "🔴"

        trail = pos.get("trailing_stop_price")
        stop_info = f"Trail: ₹{trail:.0f}" if trail else f"Stop: ₹{pos.get('stop_loss', 0):.0f}"

        lines.append(
            f"{emoji} *{_strip_ns(sym)}*\n"
            f"  ₹{entry:.2f} → ₹{current:.2f} | {_fmt_pnl(pnl, pnl_pct)}\n"
            f"  Qty: {qty} | Held: {held}d | {stop_info}"
        )

    sign = "+" if total_pnl >= 0 else ""
    lines.append(f"\n*Total unrealized P&L: {sign}₹{total_pnl:,.2f}*")

    await update.message.reply_text("\n\n".join(lines), parse_mode="Markdown")


# =============================================================================
# /report
# =============================================================================

async def cmd_report(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await _guard(update):
        return

    await update.message.reply_text("⏳ Fetching market data...")

    from data.fetcher import get_sector_data
    from config import SECTOR_INDICES
    nifty_df    = await asyncio.to_thread(get_nifty50_data, 365)
    vix         = await asyncio.to_thread(get_india_vix)
    sector_data = await asyncio.to_thread(get_sector_data, SECTOR_INDICES)

    # Nifty + sector-health regime status (uses the full gate, not raw SMA check)
    nifty_info = "❓ Data unavailable"
    regime_ok  = False
    regime_mult = 0.0
    sector_override_info = ""
    if nifty_df is not None and len(nifty_df) >= 200:
        nifty_close = float(nifty_df["Close"].iloc[-1])
        regime_ok, regime_note, regime_mult = _nifty_cleared_for_entry(nifty_df, sector_data)
        if regime_ok and regime_mult == 1.0:
            nifty_info = f"✅ {nifty_close:,.0f} (above 200 SMA — full entries)"
        elif regime_ok and regime_mult < 1.0:
            nifty_info = f"⚠️ {nifty_close:,.0f} (below 200 SMA — sector override)"
            # Show which sectors are healthy
            from analysis.screener import analyze_sectors
            scores = analyze_sectors(sector_data, nifty_df)
            healthy = sorted(
                [(n, s["score"]) for n, s in scores.items() if s["healthy"]],
                key=lambda x: -x[1]
            )
            if healthy:
                sector_override_info = (
                    "\n<b>Healthy sectors:</b> "
                    + ", ".join(f"{n.replace('Nifty ', '')} ({sc:.0f})" for n, sc in healthy)
                    + f"\n<i>Entries at {regime_mult:.0%} size only</i>"
                )
        else:
            nifty_info = f"🔴 {nifty_close:,.0f} (below 200 SMA — no healthy sectors)"

    # VIX status
    vix_info = "❓ Unavailable"
    if vix is not None:
        if vix < VIX_REDUCE_THRESHOLD:
            vix_info = f"✅ {vix:.1f} (calm — full size)"
        elif vix < VIX_FULL_BLOCK:
            vix_info = f"⚠️ {vix:.1f} (elevated — 75% size)"
        else:
            vix_info = f"🚫 {vix:.1f} (HIGH — no new entries)"

    entries_ok = regime_ok and (vix is None or vix < VIX_FULL_BLOCK)

    # Shortlist cache
    shortlist_path = "data/cache/shortlist.txt"
    shortlist_text = "<i>No shortlist cached — run /run</i>"
    if os.path.exists(shortlist_path):
        with open(shortlist_path) as f:
            syms = [s.strip() for s in f if s.strip()]
        shortlist_text = ", ".join(_strip_ns(s) for s in syms) if syms else "<i>Empty</i>"

    portfolio = load_portfolio()
    positions = portfolio.get("positions", {})
    total = _portfolio_total(portfolio)
    now_str = datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")

    text = (
        f"📈 <b>Market Report — {now_str}</b>\n\n"
        f"<b>Nifty 50:</b> {nifty_info}\n"
        f"<b>India VIX:</b> {vix_info}\n"
        f"<b>New entries:</b> {'✅ Allowed' if entries_ok else '🚫 Blocked'}"
        + (f" ({regime_mult:.0%} size)" if entries_ok and regime_mult < 1.0 else "")
        + sector_override_info + "\n\n"
        f"<b>Positions:</b> {len(positions)}/{MAX_POSITIONS}\n"
        f"<b>Portfolio:</b> ₹{total:,.2f}\n\n"
        f"<b>Weekly shortlist:</b>\n{shortlist_text}"
    )
    await update.message.reply_text(text, parse_mode="HTML")


# =============================================================================
# /setcash  — TESTING ONLY: manually update wallet cash balance
# =============================================================================

async def cmd_setcash(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """
    ⚠️  PAPER-MODE TESTING HELPER — update the portfolio cash balance directly.

    Usage:
        /setcash 50000      → set cash to ₹50,000
        /setcash +10000     → add ₹10,000 to current cash
        /setcash -5000      → deduct ₹5,000 from current cash

    In Kite (live) mode this command is blocked — the live balance is synced
    automatically from your Zerodha account at the start of each /run.
    """
    if not await _guard(update):
        return

    if EXECUTION_MODE == "kite":
        await update.message.reply_text(
            "⛔ <b>/setcash is disabled in live (Kite) mode.</b>\n\n"
            "Your cash balance is fetched automatically from Zerodha before each analysis run.",
            parse_mode="HTML",
        )
        return

    args = ctx.args
    if not args:
        portfolio = load_portfolio()
        total = get_total_value(portfolio)
        await update.message.reply_text(
            f"💰 <b>Current wallet balance</b>\n\n"
            f"Cash:       ₹{portfolio['cash']:,.2f}\n"
            f"Invested:   ₹{portfolio.get('total_invested', 0):,.2f}\n"
            f"Total equity: ₹{total:,.2f}\n\n"
            f"<i>Usage: /setcash 50000  or  /setcash +10000  or  /setcash -5000</i>",
            parse_mode="HTML",
        )
        return

    raw = args[0].strip()
    portfolio = load_portfolio()
    old_cash = portfolio["cash"]

    try:
        if raw.startswith("+"):
            new_cash = old_cash + float(raw[1:])
            action = f"added ₹{float(raw[1:]):,.2f}"
        elif raw.startswith("-"):
            new_cash = old_cash - float(raw[1:])
            action = f"deducted ₹{float(raw[1:]):,.2f}"
        else:
            new_cash = float(raw)
            action = f"set to ₹{new_cash:,.2f}"
    except ValueError:
        await update.message.reply_text(
            "❌ Invalid amount. Examples:\n"
            "  /setcash 50000\n  /setcash +10000\n  /setcash -5000",
        )
        return

    if new_cash < 0:
        await update.message.reply_text(f"❌ Cash can't go negative (current: ₹{old_cash:,.2f}).")
        return

    portfolio["cash"] = round(new_cash, 2)
    # Bump peak_value if total equity has grown (so drawdown calc stays clean)
    total_new = get_total_value(portfolio)
    if total_new > portfolio.get("peak_value", 0):
        portfolio["peak_value"] = total_new
    save_portfolio(portfolio)

    await update.message.reply_text(
        f"✅ <b>Cash balance updated</b>\n\n"
        f"Before:  ₹{old_cash:,.2f}\n"
        f"Change:  {action}\n"
        f"After:   ₹{new_cash:,.2f}\n\n"
        f"<i>Sizing will use this as the corpus on the next /run.</i>",
        parse_mode="HTML",
    )


# =============================================================================
# /stats
# =============================================================================

async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await _guard(update):
        return

    s = get_stats()
    if not s or s.get("total_trades", 0) == 0:
        await update.message.reply_text(
            "📭 No completed trades yet\\. Run the bot for a few weeks first\\.",
            parse_mode="MarkdownV2",
        )
        return

    win_rate = s.get("win_rate", 0)
    text = (
        f"*📊 Trade Journal Stats*\n\n"
        f"Total trades: {s['total_trades']}\n"
        f"Win rate: {win_rate:.0%}\n"
        f"Winners: {s['winners']} | Losers: {s['losers']}\n"
        f"Total P&L: ₹{s['total_pnl']:,.2f}\n"
        f"Avg win: ₹{s['avg_win']:,.2f}\n"
        f"Avg loss: ₹{s['avg_loss']:,.2f}\n"
        f"Best trade: {s['best_trade']:+.1%}\n"
        f"Worst trade: {s['worst_trade']:+.1%}"
    )
    await update.message.reply_text(text, parse_mode="Markdown")


# =============================================================================
# /run — Manual trigger
# =============================================================================

async def cmd_run(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await _guard(update):
        return
    await update.message.reply_text(
        "⏳ *Analysis starting\\.\\.\\.*", parse_mode="MarkdownV2"
    )
    await _run_analysis(ctx, chat_id=update.effective_chat.id)


# =============================================================================
# Plain text handler — detects Kite request_token paste
# =============================================================================

async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await _guard(update):
        return

    text = update.message.text.strip()

    # Kite request_tokens are alphanumeric, typically 32 chars
    # They arrive when the user copies from the redirect URL after login
    if len(text) >= 20 and text.isalnum() and text == text.upper() or (
        len(text) >= 20 and text.replace("_", "").isalnum()
    ):
        await update.message.reply_text("🔄 Exchanging token with Kite...")
        ok = await asyncio.to_thread(_kite.complete_login, text)
        if ok:
            await update.message.reply_text(
                "✅ *Kite authenticated\\!* You're logged in for today's session\\.\n\n"
                "Analysis will auto\\-run at 3:45 PM IST, or run /run now\\.",
                parse_mode="MarkdownV2",
            )
        else:
            await update.message.reply_text(
                "❌ Authentication failed\\. The token may be expired or incorrect\\.\n"
                "Try /login again to get a fresh login URL\\.",
                parse_mode="MarkdownV2",
            )
        return

    await update.message.reply_text(
        "❓ Unrecognised message\\.\n\n"
        "/run — Analyse now\n"
        "/portfolio — Positions\n"
        "/report — Market status\n"
        "/login — Kite login",
        parse_mode="MarkdownV2",
    )


# =============================================================================
# Inline button callback handler
# =============================================================================

async def handle_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if str(query.from_user.id) != str(TELEGRAM_CHAT_ID):
        await query.edit_message_text("⛔ Unauthorized.")
        return

    # Callback data format: "action:signal_key"
    # action = "sell" | "buy" | "skip_sell" | "skip_buy"
    parts = query.data.split(":", 1)
    if len(parts) != 2:
        await query.edit_message_text("⚠️ Invalid callback data.")
        return

    action, key = parts
    signal = _pop_signal(ctx, key)

    if signal is None:
        await query.edit_message_text("⏰ This signal has expired or was already actioned.")
        return

    sym = signal["symbol"]

    if action == "skip_sell":
        await query.edit_message_text(f"⏭ Skipped SELL for {_strip_ns(sym)}.")
        return

    if action == "skip_buy":
        await query.edit_message_text(f"⏭ Skipped BUY for {_strip_ns(sym)}.")
        return

    if action == "sell":
        price = signal["price"]
        qty = signal["qty"]
        reason = signal["reason"]

        await query.edit_message_text(f"⏳ Placing SELL order for {_strip_ns(sym)}...")
        result = await asyncio.to_thread(_do_sell, sym, qty, price, reason)

        pnl = signal.get("pnl", 0)
        pnl_pct = signal.get("pnl_pct", 0)
        status = result.get("status", "done")
        order_id = result.get("order_id", "")
        order_note = f"\nOrder ID: `{order_id}`" if order_id else ""

        await query.edit_message_text(
            f"✅ *SELL executed — {_strip_ns(sym)}*\n\n"
            f"₹{price:.2f} × {qty} shares\n"
            f"P&L: {_fmt_pnl(pnl, pnl_pct)}\n"
            f"Reason: {reason}\n"
            f"Status: {status}{order_note}",
            parse_mode="Markdown",
        )
        return

    if action == "buy":
        price = signal["price"]
        qty = signal["qty"]
        sector = signal.get("sector", "Unknown")

        await query.edit_message_text(f"⏳ Placing BUY order for {_strip_ns(sym)}...")
        result = await asyncio.to_thread(_do_buy, sym, price, qty, sector)

        status = result.get("status", "done")
        order_id = result.get("order_id", "")
        order_note = f"\nOrder ID: `{order_id}`" if order_id else ""

        await query.edit_message_text(
            f"✅ *BUY executed — {_strip_ns(sym)}*\n\n"
            f"₹{price:.2f} × {qty} shares\n"
            f"Cost: ₹{price * qty:,.2f}\n"
            f"Stop: ₹{price * (1 - HARD_STOP_PCT):.2f}\n"
            f"Status: {status}{order_note}",
            parse_mode="Markdown",
        )
        return

    await query.edit_message_text("⚠️ Unknown action.")


# =============================================================================
# Trade execution — wrappers that handle paper vs kite mode
# =============================================================================

def _do_sell(symbol: str, quantity: int, price: float, reason: str) -> dict:
    """Execute a sell in paper or kite mode, then update portfolio + log."""
    if EXECUTION_MODE == "kite":
        result = _kite.execute_sell(symbol, quantity, price, reason)
        # Update local portfolio regardless of kite result (track state)
        portfolio = load_portfolio()
        pos = portfolio["positions"].get(symbol)
        portfolio, trade_summary = remove_position(portfolio, symbol, price, reason)
        save_portfolio(portfolio)
        if pos:
            log_trade({
                "action": "SELL",
                "symbol": symbol,
                "quantity": quantity,
                "entry_price": pos["entry_price"],
                "exit_price": price,
                "fill_price": price,
                "pnl": trade_summary.get("pnl", 0),
                "pnl_pct": trade_summary.get("pnl_pct", 0),
                "exit_reason": reason,
                "mode": "kite",
            })
        return result
    else:
        # paper_trader handles portfolio update + logging internally
        return paper_sell(symbol, price, reason)


def _do_buy(symbol: str, price: float, quantity: int, sector: str = "Unknown") -> dict:
    """Execute a buy in paper or kite mode, then update portfolio + log."""
    stop_loss = price * (1 - HARD_STOP_PCT)

    if EXECUTION_MODE == "kite":
        signal = {
            "symbol": symbol.replace(".NS", ""),  # Kite format
            "limit_price": price,
            "quantity": quantity,
            "stop_loss": stop_loss,
        }
        result = _kite.execute_buy(signal)
        # Update local portfolio for tracking
        portfolio = load_portfolio()
        portfolio = add_position(portfolio, symbol, price, quantity, stop_loss, sector)
        save_portfolio(portfolio)
        log_trade({
            "action": "BUY",
            "symbol": symbol,
            "quantity": quantity,
            "entry_price": price,
            "exit_price": None,
            "fill_price": price,
            "pnl": None,
            "pnl_pct": None,
            "exit_reason": None,
            "mode": "kite",
        })
        return result
    else:
        # paper_trader handles portfolio update + logging internally
        signal = {
            "symbol": symbol,
            "limit_price": price,
            "quantity": quantity,
            "stop_loss": stop_loss,
        }
        return paper_buy(signal, sector=sector)


# =============================================================================
# Core analysis runner — called by /run and the 3:45 PM scheduler
# =============================================================================

async def _run_analysis(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int | str = None):
    """
    Runs the full algo analysis and sends exit/entry signals to Telegram
    with inline Approve/Skip buttons for each one.

    Flow:
      1. Fetch Nifty + VIX data
      2. Check all exit layers for each open position → send signals
      3. Check entry conditions for shortlisted stocks → send signals
      4. Send summary
    """
    chat_id = chat_id or TELEGRAM_CHAT_ID

    async def send(text, **kwargs):
        return await ctx.bot.send_message(chat_id=chat_id, text=text, **kwargs)

    now_str = datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")
    await send(f"🔍 *Analysis — {now_str}*\nMode: {_mode_label()}", parse_mode="Markdown")

    # ── 1. Fetch market data ───────────────────────────────────────────────────
    from data.fetcher import get_sector_data
    from config import SECTOR_INDICES
    nifty_df    = await asyncio.to_thread(get_nifty50_data, 365)
    vix         = await asyncio.to_thread(get_india_vix)
    sector_data = await asyncio.to_thread(get_sector_data, SECTOR_INDICES)

    if nifty_df is None:
        await send("❌ Could not fetch Nifty 50 data. Try again in a few minutes.")
        return

    # ── 2. Exit checks for all open positions ──────────────────────────────────
    portfolio = load_portfolio()

    # In Kite (live) mode: sync cash from Zerodha before every run so sizing
    # always reflects the real available balance, not a stale cached value.
    if EXECUTION_MODE == "kite":
        live_cash = await asyncio.to_thread(_kite.get_wallet_balance)
        if live_cash is not None:
            old_cash = portfolio["cash"]
            portfolio["cash"] = round(live_cash, 2)
            # Bump peak if equity grew (top-up / profits credited)
            total_live = get_total_value(portfolio)
            if total_live > portfolio.get("peak_value", 0):
                portfolio["peak_value"] = total_live
            save_portfolio(portfolio)
            if abs(live_cash - old_cash) > 1:   # Only log if meaningfully different
                await send(
                    f"💰 Cash synced from Zerodha: ₹{live_cash:,.2f} "
                    f"(was ₹{old_cash:,.2f})"
                )
        else:
            await send(
                f"⚠️ Could not fetch live cash balance from Zerodha — "
                f"using last cached value (₹{portfolio['cash']:,.2f})."
            )

    positions = dict(portfolio.get("positions", {}))  # Copy to avoid mutation during iteration
    exit_signals_sent = 0

    for sym, pos in positions.items():
        df = await asyncio.to_thread(get_price_data, sym, 365)
        if df is None or df.empty:
            logger.warning(f"No data for {sym} — skipping exit check")
            continue

        result = check_all_exits(pos, df, nifty_df)

        # Always persist updated trailing stop state even when not exiting
        portfolio["positions"][sym].update({
            "highest_close_since_entry": result["updated_position"]["highest_close_since_entry"],
            "trailing_stop_active": result["updated_position"]["trailing_stop_active"],
            "trailing_stop_price": result["updated_position"]["trailing_stop_price"],
        })

        if result["exit_signal"]:
            exit_signals_sent += 1
            current_price = result["current_price"]
            gain_pct = result["gain_pct"]
            qty = pos["quantity"]
            reason = result["exit_reason"]
            entry = pos["entry_price"]
            pnl = (current_price - entry) * qty
            _entry_dt = pd.to_datetime(pos.get("entry_date"), errors="coerce")
            held = (datetime.now() - _entry_dt.to_pydatetime().replace(tzinfo=None)).days if not pd.isna(_entry_dt) else 0
            pnl_emoji = "🟢" if pnl >= 0 else "🔴"

            # Store full signal, pass only key to callback
            key = _save_signal(ctx, {
                "symbol": sym,
                "price": current_price,
                "qty": qty,
                "reason": reason,
                "pnl": pnl,
                "pnl_pct": gain_pct,
            })

            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Confirm Sell", callback_data=f"sell:{key}"),
                InlineKeyboardButton("❌ Skip", callback_data=f"skip_sell:{key}"),
            ]])

            msg = (
                f"🔴 *EXIT SIGNAL — {_strip_ns(sym)}*\n\n"
                f"Entry: ₹{entry:.2f}  →  Now: ₹{current_price:.2f}\n"
                f"{pnl_emoji} P&L: {_fmt_pnl(pnl, gain_pct)}\n"
                f"📋 Reason: `{reason}`\n"
                f"📅 Held: {held} days | Qty: {qty}"
            )
            await ctx.bot.send_message(
                chat_id=chat_id,
                text=msg,
                parse_mode="Markdown",
                reply_markup=keyboard,
            )

    # Save portfolio with updated trailing stops
    save_portfolio(portfolio)

    if exit_signals_sent == 0:
        await send(f"✅ *Exit check:* No exits triggered for {len(positions)} position(s).", parse_mode="Markdown")

    # ── 3. Entry checks ────────────────────────────────────────────────────────
    # Two-stage regime filter + sector-health override:
    # If broad market is closed but ≥1 sector scores ≥ SECTOR_HEALTH_THRESHOLD,
    # entries are allowed in those sectors at SECTOR_OVERRIDE_SIZE_PCT of normal size.
    regime_ok, regime_note, regime_size_mult = _nifty_cleared_for_entry(
        nifty_df, sector_data=sector_data
    )
    entry_signals_sent = 0

    # Portfolio-level safety gates that previously only existed in main.py
    current_prices_for_dd = {s: p["entry_price"] for s, p in portfolio.get("positions", {}).items()}
    portfolio_drawdown = get_portfolio_drawdown(portfolio, current_prices_for_dd)
    drawdown_halt = portfolio_drawdown <= -PORTFOLIO_DRAWDOWN_HALT

    if not regime_ok:
        await send(
            f"⚠️ *Regime gate CLOSED* — {regime_note}\n"
            "No healthy sectors found. No new entries.",
            parse_mode="Markdown",
        )
    elif drawdown_halt:
        await send(
            f"⛔ *Drawdown halt* — portfolio is {portfolio_drawdown:.1%} from peak "
            f"(limit {PORTFOLIO_DRAWDOWN_HALT:.0%}). No new entries until recovery.",
            parse_mode="Markdown",
        )
    elif vix is not None and vix >= VIX_FULL_BLOCK:
        await send(
            f"⚠️ *VIX = {vix:.1f}* — Too high (≥{VIX_FULL_BLOCK}). No new entries.",
            parse_mode="Markdown",
        )
    elif len(portfolio.get("positions", {})) >= MAX_POSITIONS:
        await send(
            f"ℹ️ Portfolio is full ({len(portfolio['positions'])}/{MAX_POSITIONS} positions). "
            "No new entries until a position exits.",
            parse_mode="Markdown",
        )
    else:
        # Combined size multiplier: VIX × regime (sector-override may halve it again)
        size_multiplier = get_position_size_multiplier(vix) * regime_size_mult
        if regime_size_mult < 1.0:
            await send(
                f"⚠️ *Sector override active* — {regime_note}\n"
                f"Sizing at {regime_size_mult:.0%} of normal.",
                parse_mode="Markdown",
            )

        # Capital base for risk sizing = total portfolio value (scales as it grows)
        total_capital = get_total_value(portfolio, current_prices_for_dd)
        positions_by_sector = get_positions_by_sector(portfolio)

        # Load shortlist from cache (written by the weekly screen in main.py)
        shortlist_path = "data/cache/shortlist.txt"
        shortlist = []
        if os.path.exists(shortlist_path):
            with open(shortlist_path) as f:
                shortlist = [s.strip() for s in f if s.strip()]

        if not shortlist:
            await send(
                "ℹ️ Shortlist cache is empty. Run `python3 main.py --screen` to generate it.",
                parse_mode="Markdown",
            )
        else:
            available_cash = portfolio["cash"]

            for sym in shortlist:
                if sym in portfolio.get("positions", {}):
                    continue
                if len(portfolio.get("positions", {})) + entry_signals_sent >= MAX_POSITIONS:
                    break

                df = await asyncio.to_thread(get_price_data, sym, 365)
                if df is None or len(df) < 200:
                    continue

                close = df["Close"]
                price = float(close.iloc[-1])

                if price > MAX_STOCK_PRICE:
                    continue

                # Entry conditions: above 50 SMA, golden cross, RSI in range
                if not is_above_sma(close, ENTRY_SMA_FAST):
                    continue
                if not is_golden_cross(close, ENTRY_SMA_FAST, ENTRY_SMA_SLOW):
                    continue
                rsi_val = current_rsi(close)
                if rsi_val is None or not (ENTRY_RSI_MIN <= rsi_val <= ENTRY_RSI_MAX):
                    continue

                # Sector concentration cap (max MAX_POSITIONS_PER_SECTOR per sector)
                funda = await asyncio.to_thread(get_fundamentals, sym)
                sector_name = _map_to_sector_index((funda or {}).get("sector"), set()) or "Unknown"
                if positions_by_sector.get(sector_name, 0) >= MAX_POSITIONS_PER_SECTOR:
                    continue

                # Risk-based sizing — single source of truth, scales with capital.
                # Skips stocks too pricey/risky to size within the rails (no
                # force-buying 1 over-risked share on a small account).
                sizing = calculate_position_size(
                    price=price,
                    available_cash=available_cash,
                    total_capital=total_capital,
                    size_multiplier=size_multiplier,
                )
                if not sizing["ok"]:
                    continue
                qty = sizing["quantity"]
                cost = qty * sizing["limit_price"]
                stop = sizing["stop_loss"]

                entry_signals_sent += 1
                vix_note = f" _({size_multiplier:.0%} size — VIX/regime scaled)_" if size_multiplier < 1.0 else ""

                key = _save_signal(ctx, {
                    "symbol": sym,
                    "price": price,
                    "qty": qty,
                    "sector": sector_name,
                })

                keyboard = InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Buy", callback_data=f"buy:{key}"),
                    InlineKeyboardButton("❌ Skip", callback_data=f"skip_buy:{key}"),
                ]])

                msg = (
                    f"🟢 *BUY SIGNAL — {_strip_ns(sym)}*{vix_note}\n\n"
                    f"Price: ₹{price:.2f}  |  Qty: {qty} shares\n"
                    f"Cost: ₹{cost:,.2f}  |  Stop: ₹{stop:.2f}\n"
                    f"RSI: {rsi_val:.1f}"
                )
                await ctx.bot.send_message(
                    chat_id=chat_id,
                    text=msg,
                    parse_mode="Markdown",
                    reply_markup=keyboard,
                )

    # ── 4. Summary ─────────────────────────────────────────────────────────────
    portfolio = load_portfolio()  # Reload after any potential sells
    total = _portfolio_total(portfolio)
    n_pos = len(portfolio.get("positions", {}))

    await send(
        f"📋 *Analysis complete*\n\n"
        f"Exit signals: {exit_signals_sent}\n"
        f"Entry signals: {entry_signals_sent}\n"
        f"Positions: {n_pos}/{MAX_POSITIONS}\n"
        f"Portfolio: ₹{total:,.2f}\n"
        f"Regime: {'✅ Healthy' if regime_ok else '🔴 Bearish'}"
        + (f"\nVIX: {vix:.1f}" if vix else ""),
        parse_mode="Markdown",
    )


# =============================================================================
# Scheduled jobs
# =============================================================================

async def _job_login_reminder(ctx: ContextTypes.DEFAULT_TYPE):
    """08:30 AM IST: Remind user to log in to Kite (only in kite mode)."""
    if EXECUTION_MODE != "kite":
        return
    if _kite.is_authenticated():
        return
    url = _kite.get_login_url()
    await ctx.bot.send_message(
        chat_id=TELEGRAM_CHAT_ID,
        text=(
            f"🌅 *Good morning\\!* Time to authorize Kite for today\\.\n\n"
            f"[Tap here to log in]({url})\n\n"
            f"After logging in, copy the `request\\_token` from the redirect URL "
            f"and send it here\\."
        ),
        parse_mode="MarkdownV2",
        disable_web_page_preview=True,
    )


# =============================================================================
# Scheduled job: 9:00 AM IST — Morning briefing
# =============================================================================

async def _job_morning_briefing(ctx: ContextTypes.DEFAULT_TYPE):
    """
    9:00 AM IST daily briefing:
      • Open positions with last-close P&L
      • Regime status (Nifty, VIX)
      • Stocks within 2% of their stop-loss (danger zone warning)
      • Stocks that hit a new highest-close (trailing stop tightening)
    """
    portfolio = load_portfolio()
    positions = portfolio.get("positions", {})
    now_str   = datetime.now(IST).strftime("%d %b %Y")

    # ── Regime snapshot (use cached EOD data — no fresh download needed) ──────
    nifty_df = await asyncio.to_thread(get_nifty50_data, 365)
    vix      = await asyncio.to_thread(get_india_vix)

    regime_line = "❓ No data"
    if nifty_df is not None:
        nifty_close = float(nifty_df["Close"].iloc[-1])
        from analysis.indicators import sma as _sma
        s200 = float(_sma(nifty_df["Close"], 200).iloc[-1])
        gap  = (nifty_close - s200) / s200
        regime_line = (
            f"✅ {nifty_close:,.0f} ({gap:+.1%} vs 200 SMA)"
            if gap >= 0 else
            f"🔴 {nifty_close:,.0f} ({gap:+.1%} vs 200 SMA)"
        )
    vix_line = f"VIX: {vix:.1f}" if vix else "VIX: unavailable"

    lines = [
        f"🌅 <b>Morning Briefing — {now_str}</b>",
        "",
        f"<b>Nifty 50:</b> {regime_line}",
        f"<b>{vix_line}</b>",
        "",
    ]

    if not positions:
        lines.append("📭 No open positions — fully in cash.")
    else:
        lines.append(f"<b>Open positions ({len(positions)}):</b>")
        danger_zone = []   # within 2% of stop
        new_highs   = []   # closed at new highest-close yesterday

        for sym, pos in positions.items():
            df = await asyncio.to_thread(get_price_data, sym, 10)
            entry = pos["entry_price"]
            qty   = pos["quantity"]
            stop  = pos.get("trailing_stop_price") or pos.get("stop_loss", entry * (1 - HARD_STOP_PCT))

            if df is not None and not df.empty:
                last_close = float(df["Close"].iloc[-1])
            else:
                last_close = entry

            pnl     = (last_close - entry) * qty
            pnl_pct = (last_close - entry) / entry
            emoji   = "🟢" if pnl >= 0 else "🔴"
            sign    = "+" if pnl >= 0 else ""

            lines.append(
                f"  {emoji} <b>{_strip_ns(sym)}</b>  "
                f"₹{last_close:,.2f}  {sign}{pnl_pct:.1%}  (₹{entry:.2f} entry)"
            )

            # Danger zone: price within 2% above the stop
            if last_close > 0 and (last_close - stop) / last_close <= 0.02:
                danger_zone.append(f"{_strip_ns(sym)} (stop ₹{stop:.2f}, now ₹{last_close:.2f})")

            # New high: last close > previous highest_close
            prev_high = pos.get("highest_close_since_entry", entry)
            if last_close > prev_high * 1.001:   # 0.1% buffer to avoid noise
                new_highs.append(f"{_strip_ns(sym)} (new high ₹{last_close:.2f})")

        if danger_zone:
            lines.append("")
            lines.append(f"⚠️ <b>Danger zone (within 2% of stop):</b>")
            for d in danger_zone:
                lines.append(f"  • {d}")

        if new_highs:
            lines.append("")
            lines.append(f"📈 <b>New highs yesterday (trailing stop tightened):</b>")
            for h in new_highs:
                lines.append(f"  • {h}")

    lines.append("")
    lines.append("<i>Full analysis runs at 3:45 PM IST.</i>")

    await ctx.bot.send_message(
        chat_id=TELEGRAM_CHAT_ID,
        text="\n".join(lines),
        parse_mode="HTML",
    )


# =============================================================================
# Scheduled job: Every 30 min during market hours — Intraday stop monitor
# =============================================================================

# Tracks which stop-alerts were already sent today (reset at midnight)
_intraday_alerts_sent: set[str] = set()
_intraday_alerts_date: str = ""


async def _job_intraday_monitor(ctx: ContextTypes.DEFAULT_TYPE):
    """
    Runs every 30 minutes during NSE market hours (9:15 AM – 3:30 PM IST).
    Checks ONLY the three intraday-relevant exit signals:

      1. Hard stop      — intraday price dropped ≥8% below entry
      2. Crash signal   — intraday drop ≥5% from previous close
      3. Below 200 SMA  — price broke below 200-day SMA intraday

    Uses yfinance 5-minute bars for the current day so we catch intraday
    breaches that would not show up in end-of-day data.

    Does NOT replace the 3:45 PM full analysis — it's a safety net only.
    Each alert is sent at most ONCE per symbol per day.
    """
    global _intraday_alerts_sent, _intraday_alerts_date

    now_ist  = datetime.now(IST)
    today    = now_ist.strftime("%Y-%m-%d")
    hour_min = now_ist.hour * 60 + now_ist.minute

    # Only run during market hours 9:15 – 15:30 IST
    if not (9 * 60 + 15 <= hour_min <= 15 * 60 + 30):
        return

    # Reset sent-set at start of each new trading day
    if today != _intraday_alerts_date:
        _intraday_alerts_sent = set()
        _intraday_alerts_date = today

    portfolio = load_portfolio()
    positions = portfolio.get("positions", {})
    if not positions:
        return

    # Fetch Nifty EOD for 200 SMA benchmark (cached — fast)
    nifty_df = await asyncio.to_thread(get_nifty50_data, 365)

    for sym, pos in positions.items():
        if sym in _intraday_alerts_sent:
            continue  # Already alerted today — don't spam

        entry  = pos["entry_price"]
        stop   = pos.get("trailing_stop_price") or pos.get("stop_loss", entry * (1 - HARD_STOP_PCT))
        qty    = pos["quantity"]

        # Fetch today's intraday bars (5-minute)
        try:
            import yfinance as yf
            ticker = yf.Ticker(sym)
            intra  = ticker.history(period="1d", interval="5m")
        except Exception:
            continue

        if intra is None or intra.empty:
            continue

        current_price = float(intra["Close"].iloc[-1])
        prev_close    = float(intra["Open"].iloc[0])   # Today's open ≈ yesterday's close

        triggered = None

        # 1. Hard stop / trailing stop breach
        if current_price <= stop:
            triggered = f"🛑 STOP HIT — {_strip_ns(sym)} at ₹{current_price:.2f} (stop ₹{stop:.2f})"

        # 2. Single-day crash ≥5%
        elif prev_close > 0 and (current_price - prev_close) / prev_close <= -EMERGENCY_SINGLE_DAY_DROP:
            drop = (current_price - prev_close) / prev_close
            triggered = f"💥 CRASH ALERT — {_strip_ns(sym)} down {drop:.1%} intraday (₹{current_price:.2f})"

        # 3. Broke below 200 SMA intraday (using EOD 200 SMA level)
        elif nifty_df is not None:
            stock_eod = await asyncio.to_thread(get_price_data, sym, 365)
            if stock_eod is not None and len(stock_eod) >= 200:
                from analysis.indicators import sma as _sma
                sma200_val = float(_sma(stock_eod["Close"], 200).iloc[-1])
                if current_price < sma200_val and entry >= sma200_val:
                    triggered = (
                        f"📉 BELOW 200 SMA — {_strip_ns(sym)} at ₹{current_price:.2f} "
                        f"(200 SMA: ₹{sma200_val:.2f})"
                    )

        if triggered:
            _intraday_alerts_sent.add(sym)
            pnl     = (current_price - entry) * qty
            pnl_pct = (current_price - entry) / entry
            pnl_str = f"{'+'if pnl >= 0 else ''}{pnl_pct:.1%} (₹{pnl:+,.0f})"
            time_str = now_ist.strftime("%I:%M %p IST")

            key = _save_signal(ctx, {
                "symbol": sym,
                "price":  current_price,
                "qty":    qty,
                "reason": triggered,
                "pnl":    pnl,
                "pnl_pct": pnl_pct,
            })
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Sell Now",  callback_data=f"sell:{key}"),
                InlineKeyboardButton("❌ Ignore",    callback_data=f"skip_sell:{key}"),
            ]])

            await ctx.bot.send_message(
                chat_id=TELEGRAM_CHAT_ID,
                text=(
                    f"⚡ <b>INTRADAY ALERT — {time_str}</b>\n\n"
                    f"{triggered}\n\n"
                    f"Entry: ₹{entry:.2f}  |  P&L: {pnl_str}\n"
                    f"Qty: {qty}  |  Value: ₹{current_price * qty:,.0f}\n\n"
                    f"<i>Tap Sell Now to exit immediately, or Ignore to wait for EOD analysis.</i>"
                ),
                parse_mode="HTML",
                reply_markup=keyboard,
            )


async def _job_analysis(ctx: ContextTypes.DEFAULT_TYPE):
    """03:45 PM IST: Auto-run full analysis."""
    await ctx.bot.send_message(
        chat_id=TELEGRAM_CHAT_ID,
        text="🕒 *3:45 PM — Daily analysis starting automatically\\.\\.\\.*",
        parse_mode="MarkdownV2",
    )
    await _run_analysis(ctx, chat_id=TELEGRAM_CHAT_ID)


# =============================================================================
# Entry point
# =============================================================================

def main():
    if not TELEGRAM_BOT_TOKEN:
        print(
            "\n❌  TELEGRAM_BOT_TOKEN is not set.\n"
            "    Create a bot via @BotFather on Telegram, then:\n"
            "    export TELEGRAM_BOT_TOKEN=your_token_here\n"
        )
        sys.exit(1)

    if not TELEGRAM_CHAT_ID:
        print(
            "\n❌  TELEGRAM_CHAT_ID is not set.\n"
            "    Message @userinfobot on Telegram to get your chat ID, then:\n"
            "    export TELEGRAM_CHAT_ID=your_chat_id_here\n"
        )
        sys.exit(1)

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    # ── Register command handlers ──────────────────────────────────────────────
    app.add_handler(CommandHandler("start",     cmd_start))
    app.add_handler(CommandHandler("login",     cmd_login))
    app.add_handler(CommandHandler("run",       cmd_run))
    app.add_handler(CommandHandler("portfolio", cmd_portfolio))
    app.add_handler(CommandHandler("report",    cmd_report))
    app.add_handler(CommandHandler("stats",     cmd_stats))
    app.add_handler(CommandHandler("setcash",   cmd_setcash))

    # ── Inline button callbacks ────────────────────────────────────────────────
    app.add_handler(CallbackQueryHandler(handle_callback))

    # ── Plain text (for Kite request_token paste) ──────────────────────────────
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    # ── Scheduled jobs ─────────────────────────────────────────────────────────
    jq = app.job_queue

    # Daily fixed-time jobs
    jq.run_daily(_job_login_reminder,    time=dtime(hour=8,  minute=30, tzinfo=IST))
    jq.run_daily(_job_morning_briefing,  time=dtime(hour=9,  minute=0,  tzinfo=IST))
    jq.run_daily(_job_analysis,          time=dtime(hour=15, minute=45, tzinfo=IST))

    # Intraday stop monitor — every 30 min; the job itself checks if inside market hours
    jq.run_repeating(_job_intraday_monitor, interval=1800, first=60)  # 1800s = 30 min

    print(
        "\n🤖 Stock-Algo Telegram bot started\n"
        f"   Mode:      {_mode_label()}\n"
        f"   Chat ID:   {TELEGRAM_CHAT_ID}\n"
        "   Schedule:  08:30 Kite reminder | 09:00 morning brief | "
        "every 30min intraday stops | 15:45 EOD analysis\n"
        "   Press Ctrl+C to stop.\n"
    )

    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
