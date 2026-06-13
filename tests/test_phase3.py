# =============================================================================
# tests/test_phase3.py — Regression harness for the Phase 3 features
#
# Covers:
#   P1.  Transaction cost model — buy/sell charges + slippage are sane
#   P2.  Paper buy/sell deduct charges; P&L is net of friction
#   P3.  Circuit breaker stages (none/halt/derisk/flatten) + weakest-first
#   P4.  Kill switch engage / detect / re-arm round trip
#   P5.  Drawdown-lockout deadlock fix (rebase_peak_if_flat)
#   P6.  Earnings blackout window logic
#   P7.  Layer-4 regime exit EXEMPTS sector-override entries
#   P8.  Self-test returns 0 on a healthy paper setup (network-free probe)
#   P9.  Sizing leaves charge headroom (buy never rejected for cash)
#   P10. Backtester wiring — metrics + corporate-action rebase
#
# Run:  python3 tests/test_phase3.py
# =============================================================================

import sys, os, io, json, shutil, tempfile, contextlib
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import pandas as pd

import config
from execution import costs
from portfolio import portfolio as pf
from analysis import entry_rules as er, exit_rules as xr
from data import fetcher

RESULTS = []


def record(case_id, desc, passed, detail):
    RESULTS.append((case_id, desc, passed, detail))
    print(f"[{case_id}] {'PASS' if passed else '**FAIL**'} — {desc}")
    print(f"        {detail}")


def make_df(closes, volumes=None, end=None):
    n = len(closes)
    end = pd.Timestamp(end or pd.Timestamp.today().normalize())
    if end.weekday() >= 5:
        end = end - pd.offsets.BDay(1)
    idx = pd.bdate_range(end=end, periods=n)
    closes = np.asarray(closes, float)
    volumes = np.full(n, 1e5) if volumes is None else np.asarray(volumes, float)
    return pd.DataFrame(
        {"Open": closes, "High": closes * 1.01, "Low": closes * 0.99,
         "Close": closes, "Volume": volumes}, index=idx)


def uptrend(n=260, start=100.0, daily=0.002):
    return [start * (1 + daily) ** i for i in range(n)]


# -----------------------------------------------------------------------------
# P1 — Cost model
# -----------------------------------------------------------------------------

def test_P1_cost_model():
    buy = costs.buy_charges(100.0, 10)      # ₹1000 turnover
    sell = costs.sell_charges(100.0, 10)
    fill = costs.sell_fill_price(100.0)
    # STT alone is 0.1% = ₹1 each side; sell adds the ₹15.93 DP charge.
    buy_ok = 0.5 < buy < 5.0                 # small on ₹1000
    sell_ok = sell > buy and sell > config.DP_CHARGE_PER_SELL  # DP charge dominates
    fill_ok = fill < 100.0 and fill >= 100.0 * (1 - config.SLIPPAGE_PCT) - 0.01
    rt = costs.round_trip_cost_pct(100.0, 10)
    record("P1", "Buy/sell charges + slippage are sane (DP charge on sell, slippage on fill)",
           buy_ok and sell_ok and fill_ok and rt > 0,
           f"buy=₹{buy:.2f}, sell=₹{sell:.2f}, fill=₹{fill:.2f}, round_trip={rt:.2%}")


# -----------------------------------------------------------------------------
# P2 — Paper trader applies charges, P&L net
# -----------------------------------------------------------------------------

def test_P2_paper_charges_net_pnl():
    from journal import logger as jl
    from execution import paper_trader as pt
    tmpdir = tempfile.mkdtemp(prefix="p3_")
    saved_pf, saved_jl = pf.PORTFOLIO_FILE, jl.JOURNAL_FILE
    pf.PORTFOLIO_FILE = os.path.join(tmpdir, "portfolio.json")
    jl.JOURNAL_FILE = os.path.join(tmpdir, "trades.csv")
    try:
        p = {"cash": 100000.0, "total_invested": 0.0, "peak_value": 100000.0, "positions": {}}
        pf.save_portfolio(p)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            buy = pt.execute_buy({"symbol": "X.NS", "limit_price": 100.0,
                                  "quantity": 10, "stop_loss": 92.0})
            sell = pt.execute_sell("X.NS", 110.0, "test exit")
        # Buy cost includes charges; sell proceeds net of charges + slippage
        buy_charged = buy["cost"] > 100.0 * 10
        # Gross gain 10% but net P&L < gross because of round-trip friction
        gross = (110.0 - 100.0) * 10
        net_lower = sell["pnl"] < gross
        record("P2", "Paper buy adds charges to cost; sell P&L is net of friction",
               buy_charged and net_lower and "charges" in sell,
               f"buy_cost=₹{buy['cost']:.2f} (>1000), net_pnl=₹{sell['pnl']:.2f} (<gross ₹{gross:.0f})")
    finally:
        pf.PORTFOLIO_FILE, jl.JOURNAL_FILE = saved_pf, saved_jl
        shutil.rmtree(tmpdir, ignore_errors=True)


# -----------------------------------------------------------------------------
# P3 — Circuit breaker stages
# -----------------------------------------------------------------------------

def _portfolio_with_drawdown(dd_pct):
    """Build a 4-position portfolio sitting dd_pct below peak, varied gains."""
    peak = 100000.0
    cur_value = peak * (1 + dd_pct)  # dd_pct negative
    # 4 positions; current_prices give them different gains for weakest-first test
    positions = {}
    prices = {}
    for i, (sym, gain) in enumerate([("A", -0.20), ("B", -0.05), ("C", 0.05), ("D", 0.15)]):
        entry = 100.0
        positions[sym] = {"symbol": sym, "entry_price": entry, "quantity": 10,
                          "cost_basis": 1000.0, "sector": "X"}
        prices[sym] = entry * (1 + gain)
    pos_value = sum(prices[s] * 10 for s in positions)
    cash = cur_value - pos_value
    p = {"cash": cash, "positions": positions, "peak_value": peak,
         "total_invested": 4000.0}
    return p, prices


def test_P3_circuit_breaker_stages():
    none_p, none_px = _portfolio_with_drawdown(-0.05)
    halt_p, halt_px = _portfolio_with_drawdown(-0.12)
    derisk_p, derisk_px = _portfolio_with_drawdown(-0.16)
    flat_p, flat_px = _portfolio_with_drawdown(-0.22)

    s_none = pf.circuit_breaker_actions(none_p, none_px)["stage"]
    s_halt = pf.circuit_breaker_actions(halt_p, halt_px)["stage"]
    cb_derisk = pf.circuit_breaker_actions(derisk_p, derisk_px)
    cb_flat = pf.circuit_breaker_actions(flat_p, flat_px)

    # Derisk exits the weakest HALF (2 of 4), weakest first (A=-20%, B=-5%)
    derisk_ok = cb_derisk["stage"] == "derisk" and cb_derisk["to_exit"][:2] == ["A", "B"]
    flat_ok = cb_flat["stage"] == "flatten" and len(cb_flat["to_exit"]) == 4
    record("P3", "Breaker escalates none→halt→derisk(weakest half)→flatten(all)",
           s_none == "none" and s_halt == "halt" and derisk_ok and flat_ok,
           f"-5%={s_none}, -12%={s_halt}, -16%={cb_derisk['stage']}/exit={cb_derisk['to_exit']}, "
           f"-22%={cb_flat['stage']}/exit={len(cb_flat['to_exit'])}")


# -----------------------------------------------------------------------------
# P4 — Kill switch round trip
# -----------------------------------------------------------------------------

def test_P4_kill_switch_roundtrip():
    import main as main_mod
    tmpdir = tempfile.mkdtemp(prefix="p3_")
    saved = config.KILL_SWITCH_FILE
    main_mod.KILL_SWITCH_FILE = config.KILL_SWITCH_FILE = os.path.join(tmpdir, "KILL_SWITCH")
    try:
        before = main_mod.kill_switch_engaged()
        main_mod.engage_kill_switch("test drawdown")
        engaged = main_mod.kill_switch_engaged()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            main_mod.rearm()
        after = main_mod.kill_switch_engaged()
        record("P4", "Kill switch engage → detected → rearm clears it",
               not before and engaged and not after,
               f"before={before}, engaged={engaged}, after_rearm={after}")
    finally:
        config.KILL_SWITCH_FILE = main_mod.KILL_SWITCH_FILE = saved
        shutil.rmtree(tmpdir, ignore_errors=True)


# -----------------------------------------------------------------------------
# P5 — Drawdown-lockout deadlock fix
# -----------------------------------------------------------------------------

def test_P5_rebase_peak_if_flat():
    # Fully in cash, down 15% from a stale peak → must rebase so entries unlock
    p = {"cash": 8500.0, "positions": {}, "peak_value": 10000.0, "total_invested": 0.0}
    dd_before = pf.get_portfolio_drawdown(p, {})
    rebased = pf.rebase_peak_if_flat(p, {})
    dd_after = pf.get_portfolio_drawdown(p, {})
    # With a position held, it must NOT rebase
    p2 = {"cash": 0.0, "peak_value": 10000.0, "total_invested": 1000.0,
          "positions": {"A": {"symbol": "A", "entry_price": 100.0, "quantity": 85,
                              "cost_basis": 8500.0}}}
    rebased2 = pf.rebase_peak_if_flat(p2, {"A": 100.0})
    record("P5", "Flat-in-cash rebases drawdown peak (unlocks entries); held positions don't",
           rebased and abs(dd_before + 0.15) < 1e-9 and abs(dd_after) < 1e-9 and not rebased2,
           f"dd_before={dd_before:.1%} → dd_after={dd_after:.1%}, rebased_when_flat={rebased}, "
           f"rebased_when_holding={rebased2}")


# -----------------------------------------------------------------------------
# P6 — Earnings blackout
# -----------------------------------------------------------------------------

def test_P6_earnings_blackout():
    today = pd.Timestamp.today().normalize()
    soon = (today + pd.offsets.BDay(3)).date().isoformat()
    far = (today + pd.offsets.BDay(30)).date().isoformat()
    past = (today - pd.offsets.BDay(5)).date().isoformat()
    blackout = config.EARNINGS_BLACKOUT_DAYS
    s = fetcher.is_earnings_blackout(soon, blackout)
    f = fetcher.is_earnings_blackout(far, blackout)
    p = fetcher.is_earnings_blackout(past, blackout)
    u = fetcher.is_earnings_blackout(None, blackout)
    record("P6", "Earnings within blackout window blocks; far/past/unknown do not",
           s and not f and not p and not u,
           f"in_3d={s}, in_30d={f}, past={p}, unknown={u} (window={blackout}d)")


# -----------------------------------------------------------------------------
# P7 — Layer 4 exempts sector-override entries
# -----------------------------------------------------------------------------

def test_P7_layer4_exempts_override():
    # Nifty below its 200 SMA for many days → Layer 4 condition active
    nifty = make_df([20000 - i * 10 for i in range(260)])
    stock = make_df(uptrend(260, 100.0, 0.001))  # healthy stock
    base = {"symbol": "S", "entry_price": 100.0, "quantity": 10, "stop_loss": 80.0,
            "cost_basis": 1000.0, "entry_date": str(stock.index[-30].date()),
            "highest_close_since_entry": 110.0, "trailing_stop_active": False,
            "trailing_stop_price": None, "sector": "X"}
    normal = dict(base, entered_via_override=False)
    override = dict(base, entered_via_override=True)

    r_norm = xr.check_all_exits(normal, stock, nifty)
    r_over = xr.check_all_exits(override, stock, nifty)
    norm_l4 = r_norm["layers"]["Layer 4 — Regime Exit"]["triggered"]
    over_l4 = r_over["layers"]["Layer 4 — Regime Exit"]["triggered"]
    record("P7", "Layer 4 regime exit fires for normal entries, EXEMPTS sector-override entries",
           norm_l4 is True and over_l4 is False,
           f"normal_entry_L4={norm_l4}, override_entry_L4={over_l4}")


# -----------------------------------------------------------------------------
# P8 — Self-test passes on a healthy paper setup
# -----------------------------------------------------------------------------

def test_P8_selftest_paper_healthy():
    import main as main_mod
    from journal import logger as jl
    tmpdir = tempfile.mkdtemp(prefix="p3_")
    saved_pf, saved_jl, saved_ks = pf.PORTFOLIO_FILE, jl.JOURNAL_FILE, config.KILL_SWITCH_FILE
    pf.PORTFOLIO_FILE = os.path.join(tmpdir, "portfolio.json")
    jl.JOURNAL_FILE = os.path.join(tmpdir, "trades.csv")
    main_mod.KILL_SWITCH_FILE = config.KILL_SWITCH_FILE = os.path.join(tmpdir, "KILL_SWITCH")
    # Stub the network checks so this stays offline + deterministic
    saved_nifty, saved_syms = main_mod.get_nifty50_data, main_mod.get_nifty500_symbols
    main_mod.get_nifty50_data = lambda *a, **k: make_df(uptrend(30, 20000, 0.001))
    main_mod.get_nifty500_symbols = lambda *a, **k: ["A.NS"] * 60
    try:
        pf.save_portfolio({"cash": 5000.0, "total_invested": 0.0,
                           "peak_value": 5000.0, "positions": {}})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            failures = main_mod.selftest()
        record("P8", "Self-test reports 0 failures on a healthy paper setup",
               failures == 0, f"failures={failures}")
    finally:
        pf.PORTFOLIO_FILE, jl.JOURNAL_FILE = saved_pf, saved_jl
        config.KILL_SWITCH_FILE = main_mod.KILL_SWITCH_FILE = saved_ks
        main_mod.get_nifty50_data, main_mod.get_nifty500_symbols = saved_nifty, saved_syms
        shutil.rmtree(tmpdir, ignore_errors=True)


# -----------------------------------------------------------------------------
# P9 — Sizing leaves charge headroom
# -----------------------------------------------------------------------------

def test_P9_sizing_charge_headroom():
    # Price just under full cash: sizing must leave room for charges, so the
    # subsequent buy_charges() never pushes cost above available cash.
    price = 99.0
    cash = 100.0
    sizing = er.calculate_position_size(price, available_cash=cash,
                                        total_capital=100000.0, size_multiplier=1.0)
    if sizing["ok"]:
        cost = sizing["quantity"] * sizing["limit_price"] + costs.buy_charges(
            sizing["limit_price"], sizing["quantity"])
        fits = cost <= cash
    else:
        fits = True  # skipped is also safe
    record("P9", "Position sizing leaves headroom so charges never overdraw cash",
           fits, f"ok={sizing['ok']}, qty={sizing['quantity']}, "
                 f"cost+charges vs cash={cash}")


# -----------------------------------------------------------------------------
# P10 — Backtester wiring
# -----------------------------------------------------------------------------

def test_P10_backtester_metrics_and_ca():
    import backtest as bt_mod
    bt = bt_mod.Backtester("2025-01-01", "2025-06-01", capital=5000.0)
    # Empty run → metrics are well-formed defaults (no crash)
    m = bt.compute_metrics()
    metrics_ok = m["trades"] == 0 and m["final_value"] == 5000.0

    # Corporate-action rebase: a -65% adjusted single-day move rebases, not stops
    df = make_df(uptrend(40, 100.0, 0.001))
    closes = list(df["Close"])
    closes[-1] = closes[-2] * 0.35   # 2.86:1 split artifact
    df = make_df(closes)
    bt.positions = {"Z.NS": {"symbol": "Z.NS", "entry_price": 100.0, "quantity": 10,
                             "stop_loss": 92.0, "cost_basis": 1000.0,
                             "highest_close_since_entry": 110.0,
                             "trailing_stop_price": None,
                             "entry_date": str(df.index[-20].date())}}
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        bt._rebase_corporate_actions({"Z.NS": df}, {"Z.NS": float(df["Close"].iloc[-1])})
    pos = bt.positions["Z.NS"]
    rebased = pos["entry_price"] < 50.0 and pos["quantity"] > 20
    record("P10", "Backtester metrics well-formed; corporate-action artifact rebased not stopped",
           metrics_ok and rebased,
           f"empty_metrics_ok={metrics_ok}, rebased_entry=₹{pos['entry_price']:.2f}, qty={pos['quantity']}")


def run_all():
    print("=" * 78)
    print("PHASE 3 REGRESSION HARNESS")
    print("=" * 78)
    tests = [
        test_P1_cost_model, test_P2_paper_charges_net_pnl, test_P3_circuit_breaker_stages,
        test_P4_kill_switch_roundtrip, test_P5_rebase_peak_if_flat, test_P6_earnings_blackout,
        test_P7_layer4_exempts_override, test_P8_selftest_paper_healthy,
        test_P9_sizing_charge_headroom, test_P10_backtester_metrics_and_ca,
    ]
    for t in tests:
        try:
            t()
        except Exception as e:
            import traceback
            record(t.__name__, t.__doc__ or t.__name__, False,
                   f"HARNESS CRASH: {type(e).__name__}: {e}\n{traceback.format_exc()}")
    print("\n" + "=" * 78)
    fails = [r for r in RESULTS if not r[2]]
    for cid, desc, passed, _ in RESULTS:
        print(f"  {'PASS' if passed else 'FAIL'}  [{cid}] {desc}")
    print(f"\n  {len(RESULTS) - len(fails)}/{len(RESULTS)} passed, {len(fails)} flagged issue(s).")
    return len(fails)


if __name__ == "__main__":
    sys.exit(1 if run_all() else 0)
