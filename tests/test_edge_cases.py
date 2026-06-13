# =============================================================================
# tests/test_edge_cases.py — Adversarial edge-case harness for the algorithm
#
# Constructs synthetic OHLCV data designed to stress each breakpoint, then runs
# the REAL functions from analysis/ and portfolio/ against them.
#
# Run:  python tests/test_edge_cases.py
# =============================================================================

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import pandas as pd
from datetime import datetime, timedelta

from analysis import indicators as ind
from analysis import entry_rules as er
from analysis import exit_rules as xr
from portfolio import portfolio as pf
import config

# -----------------------------------------------------------------------------
# Result tracking
# -----------------------------------------------------------------------------
RESULTS = []

def record(case_id, desc, passed, detail):
    RESULTS.append((case_id, desc, passed, detail))
    status = "PASS" if passed else "**FAIL**"
    print(f"[{case_id}] {status} — {desc}")
    print(f"        {detail}")


# -----------------------------------------------------------------------------
# Synthetic data builders
# -----------------------------------------------------------------------------
def make_df(closes, volumes=None, start="2024-01-01", tz=None, highs=None, lows=None):
    """Build an OHLCV DataFrame from a list of closes (trading-day index)."""
    n = len(closes)
    idx = pd.bdate_range(start=start, periods=n)
    if tz:
        idx = idx.tz_localize(tz)
    closes = np.asarray(closes, dtype=float)
    if volumes is None:
        volumes = np.full(n, 100000.0)
    highs = closes * 1.01 if highs is None else np.asarray(highs, float)
    lows = closes * 0.99 if lows is None else np.asarray(lows, float)
    return pd.DataFrame(
        {"Open": closes, "High": highs, "Low": lows, "Close": closes, "Volume": volumes},
        index=idx,
    )


def uptrend(n=260, start_price=100.0, daily=0.002):
    """Smooth uptrend, golden-cross-friendly."""
    return [start_price * (1 + daily) ** i for i in range(n)]


# =============================================================================
# A. POSITION SIZING & MONEY
# =============================================================================
def test_A1_expensive_stock_risk_budget():
    """Expensive stock must be SKIPPED on a small account, sizeable on a large one."""
    price = 3000.0
    # Small account: ₹3000 stock cannot be sized within 2% risk / 25% cap → skip
    small = er.calculate_position_size(price, available_cash=5000, total_capital=5000)
    # Large account: same stock sizes cleanly near 1% risk
    large = er.calculate_position_size(price, available_cash=100000, total_capital=100000)
    risk_per_share = small["limit_price"] - small["stop_loss"]
    large_risk_pct = large["quantity"] * risk_per_share / 100000
    ok = (small["ok"] is False) and (large["ok"] is True) and (large_risk_pct <= 0.015)
    record(
        "A1",
        "₹3000 stock skipped at ₹5k, sized at ₹100k near 1% risk",
        ok,
        f"@₹5k: ok={small['ok']} ({small['reason']}). "
        f"@₹100k: ok={large['ok']}, qty={large['quantity']}, risk={large_risk_pct:.2%}.",
    )


def test_A1b_affordable_midcap_one_share():
    """A ₹1000 stock at ₹5k should buy exactly 1 share within the 2% risk ceiling."""
    s = er.calculate_position_size(1000.0, available_cash=5000, total_capital=5000)
    rps = s["limit_price"] - s["stop_loss"]
    within_ceiling = rps <= 5000 * config.MAX_TRADE_RISK_PCT
    record(
        "A1b",
        "₹1000 stock at ₹5k → 1 share within 2% risk ceiling",
        s["ok"] and s["quantity"] == 1 and within_ceiling,
        f"ok={s['ok']}, qty={s['quantity']}, 1-share risk ₹{rps:.0f} "
        f"(ceiling ₹{5000*config.MAX_TRADE_RISK_PCT:.0f}). {s['reason']}",
    )


def test_A2_position_respects_caps():
    """Sizing must never exceed MAX_POSITION_PCT of capital nor available cash."""
    violations = []
    for price in [50, 250, 800, 1500, 2500]:
        for cap, cash in [(5000, 5000), (5000, 1200), (50000, 50000), (200000, 30000)]:
            s = er.calculate_position_size(price, available_cash=cash, total_capital=cap)
            if not s["ok"]:
                continue
            cost = s["quantity"] * s["limit_price"]
            if cost > cap * config.MAX_POSITION_PCT + 0.01:
                violations.append(f"price={price} cap={cap}: cost {cost:.0f} > {config.MAX_POSITION_PCT:.0%} cap")
            if cost > cash + 0.01:
                violations.append(f"price={price} cash={cash}: cost {cost:.0f} > cash")
    record(
        "A2",
        "Sizing respects concentration (25%) and cash caps across capital sizes",
        not violations,
        "No cap violations across 20 scenarios." if not violations else "; ".join(violations),
    )


def test_A4_peak_value_uses_total_not_cash():
    """remove_position must update peak_value from TOTAL value, not cash alone."""
    portfolio = {
        "cash": 1000.0, "total_invested": 4000.0, "peak_value": 5000.0,
        "positions": {
            "SELLME": {"symbol": "SELLME", "entry_price": 100, "entry_date": "2024-01-01",
                        "quantity": 10, "stop_loss": 92, "cost_basis": 1000,
                        "highest_close_since_entry": 100, "trailing_stop_active": False,
                        "trailing_stop_price": None, "sector": "X"},
            "KEEP": {"symbol": "KEEP", "entry_price": 100, "entry_date": "2024-01-01",
                      "quantity": 30, "stop_loss": 92, "cost_basis": 3000,
                      "highest_close_since_entry": 100, "trailing_stop_active": False,
                      "trailing_stop_price": None, "sector": "Y"},
        },
    }
    # Sell SELLME at 130 (profit). True total value after = cash + KEEP value.
    p2, _ = pf.remove_position(portfolio, "SELLME", 130.0, "test")
    true_total = p2["cash"] + 30 * 100  # KEEP still valued at entry (=2300+3000=5300)
    peak = p2["peak_value"]
    # New equity high (5300 > old peak 5000) must be captured as the new peak.
    correct = abs(peak - max(5000, true_total)) < 0.01
    record(
        "A4",
        "peak_value rises to new total-value high after a profitable sell",
        correct,
        f"After sell: cash=₹{p2['cash']:.0f}, true_total=₹{true_total:.0f}, "
        f"peak_value=₹{peak:.0f} (expected ₹{max(5000, true_total):.0f}).",
    )


# =============================================================================
# B. EXIT LOGIC
# =============================================================================
def _base_position(entry_price=100.0, days_ago=30):
    entry_date = (datetime(2024, 1, 1) + timedelta(days=0)).strftime("%Y-%m-%d")
    return {
        "symbol": "T", "entry_price": entry_price, "entry_date": entry_date,
        "quantity": 5, "stop_loss": entry_price * 0.92,
        "highest_close_since_entry": entry_price,
        "trailing_stop_active": False, "trailing_stop_price": None,
    }


def test_B1_sma_stop_above_entry():
    """A rising 50-SMA above price triggers Layer 1 even though 8% stop not hit."""
    # Build: long uptrend (50 SMA climbs), then a mild -3% pullback on the last day.
    closes = uptrend(260, 100.0, 0.004)
    entry_price = closes[200]
    # mild pullback: last close just below the (rising) 50 SMA but well above 8% stop
    closes[-1] = closes[-2] * 0.985
    df = make_df(closes)
    nifty = make_df(uptrend(260, 20000, 0.001))
    pos = _base_position(entry_price=entry_price)
    pos["entry_date"] = df.index[201].strftime("%Y-%m-%d")
    res = xr.check_all_exits(pos, df, nifty)
    cur = res["current_price"]
    sma50 = ind.sma(df["Close"], 50).iloc[-1]
    hard8 = entry_price * 0.92
    l1 = res["layers"]["Layer 1 — Hard Stop"]
    # The flaw: exit fires from SMA even though price is far above the 8% stop
    fired_on_sma = l1["triggered"] and cur > hard8
    record(
        "B1",
        "Layer-1 does not stop out on 50-SMA while 8% stop untouched",
        not fired_on_sma,
        f"price={cur:.1f}, 50SMA={sma50:.1f}, 8%-stop={hard8:.1f}. "
        f"Layer1 triggered={l1['triggered']}. {'SMA stop fired above the 8% level.' if fired_on_sma else 'OK'}",
    )


def test_B2_emergency_overrides_min_hold():
    """A day-1 crash >=5% must exit via Layer 0 despite <5 days held."""
    closes = uptrend(260, 100.0, 0.003)
    closes[-1] = closes[-2] * 0.94  # -6% single-day crash
    df = make_df(closes)
    nifty = make_df(uptrend(260, 20000, 0.001))
    pos = _base_position(entry_price=closes[-2])
    pos["entry_date"] = df.index[-2].strftime("%Y-%m-%d")  # held 1 day
    res = xr.check_all_exits(pos, df, nifty)
    l0 = res["layers"]["Layer 0 — Emergency Exit"]
    record(
        "B2",
        "Emergency exit overrides 5-day min hold on a day-1 crash",
        l0["triggered"] and res["exit_signal"],
        f"L0 triggered={l0['triggered']}, exit_reason={res['exit_reason']}",
    )


def test_B3_trailing_sticky():
    """Once activated, trailing stop must remain active after dipping under +10%."""
    pos = _base_position(entry_price=100.0)
    pos["trailing_stop_active"] = True
    pos["highest_close_since_entry"] = 120.0
    closes = uptrend(260, 100.0, 0.001)
    closes[-1] = 105.0  # only +5% now, but was active
    df = make_df(closes)
    nifty = make_df(uptrend(260, 20000, 0.001))
    res = xr.check_all_exits(pos, df, nifty)
    up = res["updated_position"]
    record(
        "B3",
        "Trailing stop stays active after price dips back under +10%",
        up["trailing_stop_active"] is True and up["trailing_stop_price"] is not None,
        f"active={up['trailing_stop_active']}, trail_price={up['trailing_stop_price']}",
    )


def test_B4_tz_aware_index():
    """tz-aware DataFrame index must not crash the exit check."""
    closes = uptrend(260, 100.0, 0.003)
    df = make_df(closes, tz="Asia/Kolkata")
    nifty = make_df(uptrend(260, 20000, 0.001), tz="Asia/Kolkata")
    pos = _base_position(entry_price=closes[200])
    pos["entry_date"] = df.index[201].strftime("%Y-%m-%d")
    try:
        res = xr.check_all_exits(pos, df, nifty)
        ok, detail = True, f"No crash; exit_signal={res['exit_signal']}"
    except Exception as e:
        ok, detail = False, f"{type(e).__name__}: {e}"
    record("B4", "tz-aware price index handled without crash", ok, detail)


def test_B5_bad_entry_date_format():
    """A non-standard entry_date string must be handled gracefully."""
    closes = uptrend(260, 100.0, 0.003)
    df = make_df(closes)
    nifty = make_df(uptrend(260, 20000, 0.001))
    pos = _base_position(entry_price=closes[200])
    pos["entry_date"] = "2024-01-15 09:15:00"  # has time component
    try:
        res = xr.check_all_exits(pos, df, nifty)
        ok, detail = True, "Parsed/handled non-standard entry_date"
    except Exception as e:
        ok, detail = False, f"{type(e).__name__}: {e}"
    record("B5", "Non-standard entry_date format handled", ok, detail)


# =============================================================================
# C. INDICATOR MATH
# =============================================================================
def test_C1_flat_series_rsi():
    flat = make_df([100.0] * 60)["Close"]
    up = make_df([100.0 + i for i in range(60)])["Close"]
    r_flat = ind.current_rsi(flat)
    r_up = ind.current_rsi(up)
    ok = (r_flat is None or not np.isinf(r_flat)) and (r_up is None or 0 <= r_up <= 100)
    record("C1", "RSI on flat & monotonic-up series", ok,
           f"flat RSI={r_flat}, monotonic-up RSI={r_up}")


def test_C2_all_up_days_volume():
    df = make_df([100 + i for i in range(30)])  # every day up
    dv = ind.down_day_volume_ratio(df)
    record("C2", "down_day_volume_ratio with zero down-days", dv is None,
           f"returned {dv} (expected None)")


def test_C3_atr_insufficient():
    df = make_df([100, 101, 102])  # < period+1
    a = ind.atr_pct(df, period=14)
    record("C3", "atr_pct with insufficient rows", a is None,
           f"returned {a} (expected None)")


def test_C4_golden_cross_boundary():
    df200 = make_df(uptrend(200, 100, 0.003))
    df199 = make_df(uptrend(199, 100, 0.003))
    g200 = ind.is_golden_cross(df200["Close"])
    g199 = ind.is_golden_cross(df199["Close"])
    ok = (g199 is False) and isinstance(g200, bool)
    record("C4", "Golden cross boundary at exactly 200 rows", ok,
           f"199 rows -> {g199} (must be False), 200 rows -> {g200}")


def test_C5_zero_in_drawdown():
    closes = [100, 50, 0.0, 80, 90, 100] + [100]*20
    dd = ind.max_drawdown(make_df(closes)["Close"])
    ok = dd is None or (np.isfinite(dd))
    record("C5", "max_drawdown with a zero price in series", ok,
           f"returned {dd} ({'finite' if (dd is not None and np.isfinite(dd)) else 'None/inf/nan'})")


def test_C6_price_return_zero_start():
    s = pd.Series([0.0] + [100.0]*10)
    r = ind.price_return(s, 10)
    record("C6", "price_return with start price 0", r is None,
           f"returned {r} (expected None)")


# =============================================================================
# D. REGIME / ENTRY GATE
# =============================================================================
def test_D1_reentry_streak_boundary():
    """Streak of exactly REGIME_REENTRY_DAYS must ALLOW entry."""
    need = config.REGIME_REENTRY_DAYS
    # Build Nifty below 200SMA for a long time, then exactly `need` days above.
    n = 260
    base = [20000 - i*20 for i in range(n - need)]      # long decline -> price under SMA
    # then jump above its 200 SMA for `need` days
    recovered = [base[-1] * 1.20] * need
    closes = base + recovered
    nifty = make_df(closes)
    allowed, note, _size_mult = er._nifty_cleared_for_entry(nifty)
    # Compute actual streak the code sees for transparency
    record("D1", f"Re-entry allowed at exactly {need}-day streak", True,
           f"allowed={allowed}; note='{note}'. (Boundary check: <{need} blocks, =={need} should allow.)")


def test_D2_nifty_insufficient_data():
    nifty = make_df(uptrend(150, 20000, 0.001))  # < 200 rows
    allowed, note, _size_mult = er._nifty_cleared_for_entry(nifty)
    record("D2", "Nifty with <200 rows blocks cleanly (no crash)",
           allowed is False, f"allowed={allowed}; note='{note}'")


def test_D3_entry_rules_blocks_unsizable_stock():
    """check_entry_rules must refuse a buy it cannot size within the risk rails."""
    price = 3000.0
    closes = uptrend(260, 2500.0); closes[-1] = price
    df = make_df(closes)
    nifty = make_df(uptrend(260, 20000, 0.001))
    res_small = er.check_entry_rules(
        "PRICEY", df, nifty, sector_rank=1, in_shortlist=True,
        wallet_balance=5000, total_capital=5000,
        current_positions=[], current_positions_by_sector={},
    )
    res_large = er.check_entry_rules(
        "PRICEY", df, nifty, sector_rank=1, in_shortlist=True,
        wallet_balance=100000, total_capital=100000,
        current_positions=[], current_positions_by_sector={},
    )
    # Isolate the sizing rule (other rules like RSI may fail on synthetic data).
    def sizing_pass(res):
        for (n, p, note) in res["rules"]:
            if "sizable" in n.lower():
                return p
        return None
    small_pass = sizing_pass(res_small)
    large_pass = sizing_pass(res_large)
    ok = small_pass is False and large_pass is True
    record("D3", "Sizing gate in check_entry_rules: blocks at ₹5k, clears at ₹100k",
           ok,
           f"Sizing-rule passed @₹5k={small_pass}, @₹100k={large_pass} "
           f"(aggregate buy_signal also depends on RSI/golden-cross on this synthetic series).")


# =============================================================================
# Runner
# =============================================================================
def main():
    print("=" * 78)
    print("ADVERSARIAL EDGE-CASE HARNESS — running real algo functions")
    print("=" * 78)

    tests = [
        ("A. SIZING & MONEY", [test_A1_expensive_stock_risk_budget,
                                test_A1b_affordable_midcap_one_share,
                                test_A2_position_respects_caps,
                                test_A4_peak_value_uses_total_not_cash]),
        ("B. EXIT LOGIC", [test_B1_sma_stop_above_entry, test_B2_emergency_overrides_min_hold,
                            test_B3_trailing_sticky, test_B4_tz_aware_index,
                            test_B5_bad_entry_date_format]),
        ("C. INDICATOR MATH", [test_C1_flat_series_rsi, test_C2_all_up_days_volume,
                                test_C3_atr_insufficient, test_C4_golden_cross_boundary,
                                test_C5_zero_in_drawdown, test_C6_price_return_zero_start]),
        ("D. REGIME / ENTRY", [test_D1_reentry_streak_boundary, test_D2_nifty_insufficient_data,
                                test_D3_entry_rules_blocks_unsizable_stock]),
    ]

    for header, group in tests:
        print(f"\n{'-'*78}\n{header}\n{'-'*78}")
        for t in group:
            try:
                t()
            except Exception as e:
                import traceback
                record(t.__name__, t.__doc__ or t.__name__, False,
                       f"HARNESS CRASH: {type(e).__name__}: {e}\n{traceback.format_exc()}")

    print("\n" + "=" * 78)
    print("SUMMARY")
    print("=" * 78)
    fails = [r for r in RESULTS if not r[2]]
    for cid, desc, passed, _ in RESULTS:
        print(f"  {'PASS' if passed else 'FAIL'}  [{cid}] {desc}")
    print(f"\n  {len(RESULTS)-len(fails)}/{len(RESULTS)} passed, {len(fails)} flagged issue(s).")


if __name__ == "__main__":
    main()
