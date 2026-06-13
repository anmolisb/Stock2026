# =============================================================================
# execution/kite_trader.py — Zerodha Kite Connect API integration
#
# Kite daily login flow:
# 1. Bot sends Telegram login URL each morning at 8:30 AM IST
# 2. User clicks link → logs in → Kite redirects with ?request_token=XXX
# 3. User copies that token and sends it to the Telegram bot
# 4. complete_login() exchanges it for an access_token (valid until market close)
# 5. All buy/sell orders use that access_token — CNC (delivery) only, no margin
#
# SETUP: pip install kiteconnect
#        export KITE_API_KEY=your_key
#        export KITE_API_SECRET=your_secret
#        Set EXECUTION_MODE = "kite" in config.py when ready to go live
# =============================================================================

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import json
from datetime import datetime
from config import KITE_API_KEY, KITE_API_SECRET, EXECUTION_MODE

TOKEN_FILE = "data/cache/kite_token.json"

# Try to import kiteconnect — graceful fallback if not installed
try:
    from kiteconnect import KiteConnect
    _KITE_AVAILABLE = True
except ImportError:
    _KITE_AVAILABLE = False


def _strip_ns(symbol: str) -> str:
    """TCS.NS → TCS   (Kite uses bare NSE symbols, not Yahoo Finance format)"""
    return symbol.replace(".NS", "")


class KiteTrader:
    """
    Wraps Zerodha Kite Connect API for order execution.

    In paper mode: all methods print what they WOULD do but don't execute.
    In kite mode:  real orders are placed on NSE via CNC (delivery, no leverage).

    Switch mode: set EXECUTION_MODE = "kite" in config.py
    """

    def __init__(self):
        self.kite = None
        self.access_token = None

        if _KITE_AVAILABLE and KITE_API_KEY:
            self.kite = KiteConnect(api_key=KITE_API_KEY)

        self._load_token()

    # -------------------------------------------------------------------------
    # Authentication
    # -------------------------------------------------------------------------

    def get_login_url(self) -> str:
        """
        Returns the Kite OAuth login URL.
        Send this to the user each morning via Telegram.
        User clicks → authenticates → Kite redirects with request_token in URL.

        Redirect URL (set in Kite developer console): https://127.0.0.1/
        The token appears as: https://127.0.0.1/?request_token=XXXX&status=success
        """
        if self.kite:
            return self.kite.login_url()
        api_key = KITE_API_KEY or "YOUR_API_KEY_HERE"
        return f"https://kite.zerodha.com/connect/login?api_key={api_key}&v=3"

    def complete_login(self, request_token: str) -> bool:
        """
        Exchanges the request_token (from Kite's redirect URL) for an access_token.
        Call this once per day when the user pastes the token to Telegram.

        Args:
            request_token: The alphanumeric token from the ?request_token= URL param

        Returns:
            True if authentication succeeded, False otherwise
        """
        if self.kite and KITE_API_SECRET and EXECUTION_MODE == "kite":
            try:
                data = self.kite.generate_session(
                    request_token, api_secret=KITE_API_SECRET
                )
                self.access_token = data["access_token"]
                self.kite.set_access_token(self.access_token)
                self._save_token(self.access_token)
                print(f"  [Kite] ✅ Authenticated successfully")
                return True
            except Exception as e:
                print(f"  [Kite] ❌ Login failed: {e}")
                return False

        # Paper mode: simulate success so the bot flow continues
        print(f"  [Kite] 📝 PAPER MODE: Simulated login with token {request_token[:8]}...")
        self.access_token = "PAPER_TOKEN"
        return True

    def is_authenticated(self) -> bool:
        """Returns True if a valid access token exists for today's session."""
        return self.access_token is not None

    # -------------------------------------------------------------------------
    # Account info
    # -------------------------------------------------------------------------

    def get_wallet_balance(self) -> float | None:
        """
        Returns available cash balance in the Kite equity segment.
        Used for position sizing to avoid going over budget.
        Returns None in paper mode (position sizing uses config.TOTAL_CAPITAL).
        """
        if self.kite and self.access_token and EXECUTION_MODE == "kite":
            try:
                margins = self.kite.margins()
                return float(margins["equity"]["available"]["cash"])
            except Exception as e:
                print(f"  [Kite] ⚠️ Could not fetch margin: {e}")
                return None

        print("  [Kite] 📝 PAPER MODE: Wallet balance check skipped")
        return None

    def get_holdings(self) -> list:
        """
        Returns current holdings from Kite account.
        Useful for reconciling Kite positions with local portfolio.json.
        """
        if self.kite and self.access_token and EXECUTION_MODE == "kite":
            try:
                return self.kite.holdings()
            except Exception as e:
                print(f"  [Kite] ⚠️ Could not fetch holdings: {e}")
                return []

        print("  [Kite] 📝 PAPER MODE: Holdings check skipped")
        return []

    def get_order_status(self, order_id: str) -> dict | None:
        """
        Returns the latest state of an order:
            {"status": "COMPLETE" | "REJECTED" | "CANCELLED" | "OPEN" | ...,
             "average_price": float, "filled_quantity": int}
        None if the order can't be looked up (or in paper mode).
        """
        if self.kite and self.access_token and EXECUTION_MODE == "kite":
            try:
                history = self.kite.order_history(order_id)
                last = history[-1]
                return {
                    "status": last.get("status"),
                    "average_price": float(last.get("average_price") or 0),
                    "filled_quantity": int(last.get("filled_quantity") or 0),
                }
            except Exception as e:
                print(f"  [Kite] ⚠️ Could not fetch order {order_id}: {e}")
                return None
        return None

    # -------------------------------------------------------------------------
    # Reconciliation — local portfolio.json vs broker truth
    # -------------------------------------------------------------------------

    def reconcile(self, portfolio: dict) -> tuple[list[str], bool]:
        """
        Reconciles local state against Kite before any trading decision.
        Mutates `portfolio` in place (caller saves). Returns (notes, ok);
        ok=False means a mismatch needs human eyes — block new entries.

        Two passes:
        1. Pending fills — positions recorded with fill_confirmed=False:
           COMPLETE  → confirm, rebase entry to the actual average fill price
           REJECTED/CANCELLED → remove the position and restore its cash
           OPEN      → leave pending (noted)
        2. Holdings diff — every confirmed local position must exist in Kite
           holdings with a matching quantity. Positions younger than 2 days
           are tolerated (T+1 settlement keeps them out of holdings).
        """
        notes = []
        ok = True

        if not (self.kite and self.access_token and EXECUTION_MODE == "kite"):
            return notes, True  # Paper mode: local state is the only truth

        # ── Pass 1: resolve pending fills ────────────────────────────────────
        for symbol, pos in list(portfolio.get("positions", {}).items()):
            if pos.get("fill_confirmed", True) or not pos.get("order_id"):
                continue
            order = self.get_order_status(pos["order_id"])
            if order is None:
                notes.append(f"{symbol}: order {pos['order_id']} unverifiable — treating as pending")
                ok = False
                continue
            status = (order.get("status") or "").upper()
            if status == "COMPLETE":
                pos["fill_confirmed"] = True
                avg = order.get("average_price") or 0
                if avg > 0 and abs(avg - pos["entry_price"]) > 0.01:
                    diff = (avg - pos["entry_price"]) * pos["quantity"]
                    pos["entry_price"] = avg
                    pos["cost_basis"] = pos.get("cost_basis", 0) + diff
                    portfolio["cash"] -= diff
                    notes.append(f"{symbol}: fill confirmed at ₹{avg:.2f} (entry rebased, cash adjusted ₹{-diff:+.2f})")
                else:
                    notes.append(f"{symbol}: fill confirmed")
            elif status in ("REJECTED", "CANCELLED"):
                portfolio["cash"] += pos.get("cost_basis", pos["entry_price"] * pos["quantity"])
                portfolio["total_invested"] -= pos.get("cost_basis", 0)
                del portfolio["positions"][symbol]
                notes.append(f"{symbol}: order {status} — position removed, cash restored")
            else:
                notes.append(f"{symbol}: order still {status or 'UNKNOWN'} — awaiting fill")

        # ── Pass 2: holdings diff ────────────────────────────────────────────
        try:
            holdings = {h["tradingsymbol"]: int(h.get("quantity", 0) or 0)
                        for h in (self.kite.holdings() or [])}
        except Exception as e:
            print(f"  [Kite] ⚠️ Could not fetch holdings for reconciliation: {e}")
            return notes + ["Holdings unavailable — reconciliation incomplete"], False

        from datetime import timedelta
        recent_cutoff = datetime.now().date() - timedelta(days=2)
        for symbol, pos in portfolio.get("positions", {}).items():
            if not pos.get("fill_confirmed", True):
                continue  # still pending — handled above
            try:
                entry_recent = datetime.strptime(pos["entry_date"][:10], "%Y-%m-%d").date() >= recent_cutoff
            except (ValueError, KeyError):
                entry_recent = False
            broker_qty = holdings.get(_strip_ns(symbol))
            if broker_qty is None:
                if not entry_recent:
                    notes.append(f"{symbol}: held locally but NOT in Kite holdings — investigate")
                    ok = False
            elif broker_qty != pos["quantity"]:
                notes.append(
                    f"{symbol}: quantity mismatch — local {pos['quantity']}, Kite {broker_qty} — investigate"
                )
                ok = False

        return notes, ok

    # -------------------------------------------------------------------------
    # Order execution
    # -------------------------------------------------------------------------

    def execute_buy(self, signal: dict) -> dict:
        """
        Places a CNC (delivery) LIMIT buy order on NSE.
        CNC = Cash aNd Carry = delivery trade, no leverage, no intraday margin.

        Args:
            signal: {
                "symbol":      "TCS" or "TCS.NS"  (both accepted),
                "limit_price": 3507.0,
                "quantity":    1,
                "stop_loss":   3220.0,             (informational only)
            }

        Returns:
            {"status": "PLACED", "order_id": "...", "symbol": "...", ...}
        """
        raw_symbol = signal["symbol"]
        symbol = _strip_ns(raw_symbol)  # Kite wants "TCS" not "TCS.NS"
        price = signal["limit_price"]
        qty = signal["quantity"]

        if self.kite and self.access_token and EXECUTION_MODE == "kite":
            try:
                order_id = self.kite.place_order(
                    variety=self.kite.VARIETY_REGULAR,
                    exchange=self.kite.EXCHANGE_NSE,
                    tradingsymbol=symbol,
                    transaction_type=self.kite.TRANSACTION_TYPE_BUY,
                    quantity=qty,
                    product=self.kite.PRODUCT_CNC,
                    order_type=self.kite.ORDER_TYPE_LIMIT,
                    price=round(price, 2),
                )
                print(f"  [Kite] 🟢 BUY {symbol} × {qty} @ ₹{price:.2f} | Order ID: {order_id}")
                return {
                    "status": "PLACED",
                    "order_id": str(order_id),
                    "symbol": raw_symbol,
                    "price": price,
                    "qty": qty,
                    "mode": "kite",
                }
            except Exception as e:
                print(f"  [Kite] ❌ BUY order failed for {symbol}: {e}")
                return {"status": "FAILED", "error": str(e), "symbol": raw_symbol}

        # Paper mode
        print(f"  [Kite] 📝 PAPER BUY  {symbol} × {qty} @ ₹{price:.2f}")
        return {
            "status": "PAPER_FILLED",
            "symbol": raw_symbol,
            "price": price,
            "qty": qty,
            "mode": "paper",
        }

    def execute_sell(self, symbol: str, quantity: int, price: float, reason: str) -> dict:
        """
        Places a CNC LIMIT sell order on NSE.

        Args:
            symbol:   "TCS" or "TCS.NS"  (both accepted)
            quantity: Number of shares to sell
            price:    Limit price (use last close price)
            reason:   Human-readable exit reason for logging

        Returns:
            {"status": "PLACED", "order_id": "...", ...}
        """
        clean_symbol = _strip_ns(symbol)

        if self.kite and self.access_token and EXECUTION_MODE == "kite":
            try:
                order_id = self.kite.place_order(
                    variety=self.kite.VARIETY_REGULAR,
                    exchange=self.kite.EXCHANGE_NSE,
                    tradingsymbol=clean_symbol,
                    transaction_type=self.kite.TRANSACTION_TYPE_SELL,
                    quantity=quantity,
                    product=self.kite.PRODUCT_CNC,
                    order_type=self.kite.ORDER_TYPE_LIMIT,
                    price=round(price, 2),
                )
                print(f"  [Kite] 🔴 SELL {clean_symbol} × {quantity} @ ₹{price:.2f} | Reason: {reason} | Order ID: {order_id}")
                return {
                    "status": "PLACED",
                    "order_id": str(order_id),
                    "symbol": symbol,
                    "price": price,
                    "qty": quantity,
                    "mode": "kite",
                }
            except Exception as e:
                print(f"  [Kite] ❌ SELL order failed for {clean_symbol}: {e}")
                return {"status": "FAILED", "error": str(e), "symbol": symbol}

        # Paper mode
        print(f"  [Kite] 📝 PAPER SELL {clean_symbol} × {quantity} @ ₹{price:.2f} | Reason: {reason}")
        return {
            "status": "PAPER_FILLED",
            "symbol": symbol,
            "price": price,
            "qty": quantity,
            "mode": "paper",
        }

    # -------------------------------------------------------------------------
    # Token persistence (tokens expire at market close each day)
    # -------------------------------------------------------------------------

    def _save_token(self, token: str) -> None:
        """Saves today's access token to disk so restarts don't need re-auth."""
        os.makedirs(os.path.dirname(TOKEN_FILE), exist_ok=True)
        with open(TOKEN_FILE, "w") as f:
            json.dump({
                "access_token": token,
                "date": datetime.now().strftime("%Y-%m-%d"),
            }, f)

    def _load_token(self) -> None:
        """Loads today's access token if it was saved earlier today."""
        if not os.path.exists(TOKEN_FILE):
            return
        try:
            with open(TOKEN_FILE) as f:
                data = json.load(f)
            if data.get("date") == datetime.now().strftime("%Y-%m-%d"):
                self.access_token = data.get("access_token")
                if self.kite and self.access_token:
                    self.kite.set_access_token(self.access_token)
                    print(f"  [Kite] 🔑 Loaded today's access token from cache")
        except Exception:
            pass  # Stale or corrupt token file — ignore, user will re-login


# Module-level singleton — import this directly in other files
kite_trader = KiteTrader()
