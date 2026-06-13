# =============================================================================
# execution/costs.py — NSE delivery (CNC) transaction cost model
#
# Single source of truth for charges and slippage, used by both the paper
# trader and the backtester so simulated P&L matches real contract notes.
# Rates live in config.py (Zerodha schedule by default).
# =============================================================================

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from config import (
    BROKERAGE_PCT, STT_PCT, EXCHANGE_TXN_PCT, SEBI_FEE_PCT,
    STAMP_DUTY_PCT, GST_PCT, DP_CHARGE_PER_SELL, SLIPPAGE_PCT,
)


def buy_charges(price: float, quantity: int) -> float:
    """Total charges on a delivery BUY of `quantity` shares at `price`."""
    turnover = price * quantity
    brokerage = turnover * BROKERAGE_PCT
    stt = turnover * STT_PCT
    exchange = turnover * EXCHANGE_TXN_PCT
    sebi = turnover * SEBI_FEE_PCT
    stamp = turnover * STAMP_DUTY_PCT
    gst = (brokerage + exchange + sebi) * GST_PCT
    return round(brokerage + stt + exchange + sebi + stamp + gst, 2)


def sell_charges(price: float, quantity: int) -> float:
    """Total charges on a delivery SELL, including the flat DP charge."""
    turnover = price * quantity
    brokerage = turnover * BROKERAGE_PCT
    stt = turnover * STT_PCT
    exchange = turnover * EXCHANGE_TXN_PCT
    sebi = turnover * SEBI_FEE_PCT
    gst = (brokerage + exchange + sebi) * GST_PCT
    return round(brokerage + stt + exchange + sebi + gst + DP_CHARGE_PER_SELL, 2)


def sell_fill_price(close_price: float) -> float:
    """
    Simulated sell fill: exit decisions are made at the close, so assume a
    slightly adverse fill (SLIPPAGE_PCT below close). Buys need no extra
    slippage — they fill at the limit price, which already carries the
    ENTRY_PRICE_BUFFER_PCT premium over close.
    """
    return round(close_price * (1 - SLIPPAGE_PCT), 2)


def round_trip_cost_pct(price: float, quantity: int) -> float:
    """Approximate round-trip friction as a fraction of position value."""
    turnover = price * quantity
    if turnover <= 0:
        return 0.0
    total = buy_charges(price, quantity) + sell_charges(price, quantity) + turnover * SLIPPAGE_PCT
    return total / turnover
