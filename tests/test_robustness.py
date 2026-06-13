# =============================================================================
# tests/test_robustness.py — Regression harness for the robustness fixes
#
# Covers:
#   R1. Exit save-order: a sold position must STAY sold (main.run integration)
#   R2. Dry run must not mutate any state on disk
#   R3. Atomic portfolio save + corrupt-file recovery from .bak
#   R4. Corporate-action rebase (split detected via adjusted-history shift)
#   R5. Missing-data escalation for held positions
#   R6. config.validate_config catches broken weights
#   R7. Hard filters enforce turnover + market-cap floors
#   R8. Entry Rule 6 follows TOP_SECTORS_COUNT
#   R9. Fundamentals disk cache (fresh hit, stale fallback on fetch failure)
#   R10. Reporter shortlist prints all columns
#
# Run:  python3 tests/test_robustness.py
# =============================================================================

import sys, os, io, json, shutil, tempfile, contextlib
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import pandas as pd

import config
import main as main_mod
from portfolio import portfolio as pf
from journal import logger as jl
from data import fetcher
from analysis import screener, entry_rules as er
from reports import reporter

RESULTS = []


def record(case_id, desc, passed, detail):
    RESULTS.append((case_id, desc, passed, detail))
    status = "PASS" if passed else "**FAIL**"
    print(f"[{case_id}] {status} — {desc}")
    print(f"        {detail}")


def make_df(closes, volumes=None, end=None):
    n = len(closes)
    end = pd.Timestamp(end or pd.Timestamp.today().normalize())
    # bdate_range(end=<weekend>) drops a day — roll a weekend anchor back to Friday
    if end.weekday() >= 5:
        end = end - pd.offsets.BDay(1)
    idx = pd.bdate_range(end=end, periods=n)
    closes = np.asarray(closes, dtype=float)
    volumes = np.full(n, 100_000.0) if volumes is None else np.asarray(volumes, float)
    return pd.DataFrame(
        {"Open": closes, "High": closes * 1.01, "Low": closes * 0.99,
         "Close": closes, "Volume": volumes},
        index=idx,
    )


def uptrend(n=260, start=100.0, daily=0.002):
    return [start * (1 + daily) ** i for i in range(n)]


# -----------------------------------------------------------------------------
# Shared fixture: temp state files + monkeypatched data layer for main.run()
# -----------------------------------------------------------------------------

SYM = "TESTSYM.NS"


def crashed_stock_df():
    """Uptrend then a slide to -20% below entry — guarantees a hard-stop exit."""
    closes = uptrend(220, 100.0, 0.001)            # drifts to ~124
    closes += list(np.linspace(closes[-1], 80.0, 40))  # slow slide to 80
    return make_df(closes)


def seed_portfolio(path, entry_price=100.0, qty=10, cash=1000.0):
    df = crashed_stock_df()
    portfolio = {
        "cash": cash,
        "total_invested": entry_price * qty,
        "peak_value": cash + entry_price * qty * 1.3,
        "positions": {
            SYM: {
                "symbol": SYM,
                "entry_price": entry_price,
                "entry_date": str(df.index[-60].date()),
                "quantity": qty,
                "stop_loss": entry_price * 0.92,
                "cost_basis": entry_price * qty,
                "highest_close_since_entry": 124.0,
                "trailing_stop_active": False,
                "trailing_stop_price": None,
                "sector": "Nifty IT",
            }
        },
        "created_at": "2025-01-01 00:00",
        "last_updated": "2025-01-01 00:00",
    }
    with open(path, "w") as f:
        json.dump(portfolio, f)
    return portfolio


class _PatchedEnv:
    """Redirects portfolio/journal files to a temp dir and stubs main's data layer."""

    def __init__(self):
        self.tmpdir = tempfile.mkdtemp(prefix="stockalgo_test_")
        self.pf_path = os.path.join(self.tmpdir, "portfolio.json")
        self.journal_path = os.path.join(self.tmpdir, "trades.csv")
        self.kill_switch_path = os.path.join(self.tmpdir, "KILL_SWITCH")
        self._saved = {}

    def __enter__(self):
        stock_df = crashed_stock_df()
        nifty_df = make_df(uptrend(260, 20000, 0.001))
        patches = {
            (pf, "PORTFOLIO_FILE"): self.pf_path,
            (jl, "JOURNAL_FILE"): self.journal_path,
            # Isolate the kill switch too — the seeded crashed-stock portfolio
            # trips the flatten breaker, which must NOT touch the real portfolio dir.
            (main_mod, "KILL_SWITCH_FILE"): self.kill_switch_path,
            (main_mod, "get_nifty50_data"): lambda *a, **k: nifty_df,
            (main_mod, "get_india_vix"): lambda *a, **k: 12.0,
            (main_mod, "get_sector_data"): lambda *a, **k: {},
            (main_mod, "get_nifty500_symbols"): lambda *a, **k: [SYM],
            (main_mod, "get_bulk_price_data"): lambda *a, **k: {SYM: stock_df},
            (main_mod, "get_fundamentals"): lambda *a, **k: {},
            (main_mod, "get_next_earnings_date"): lambda *a, **k: None,
        }
        for (obj, name), val in patches.items():
            self._saved[(obj, name)] = getattr(obj, name)
            setattr(obj, name, val)
        return self

    def __exit__(self, *exc):
        for (obj, name), val in self._saved.items():
            setattr(obj, name, val)
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        return False


# =============================================================================
# R1 / R2 — main.run() integration
# =============================================================================

def test_R1_exit_stays_sold():
    """After an exit fires, the position must be GONE from disk and cash credited.
    (Regression: the old flow saved a stale in-memory dict after execute_sell,
    resurrecting the sold position with its proceeds already spent.)"""
    with _PatchedEnv() as env:
        seed_portfolio(env.pf_path)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            main_mod.run(force_screen=False, dry_run=False)
        with open(env.pf_path) as f:
            final = json.load(f)
        sells = [t for t in jl.read_journal() if t["action"] == "SELL"]

    gone = SYM not in final["positions"]
    # Proceeds = slipped fill (80 × 0.999) × 10 − sell charges, credited to the
    # ₹1000 starting cash. Net of friction it lands a little under the ₹1800
    # gross — assert it's credited and within a sane charge band, not exact.
    gross = 1000.0 + 80.0 * 10
    cash_ok = (gross - 30.0) < final["cash"] < gross
    one_sell = len(sells) == 1
    record("R1", "Sold position stays sold; cash credited net of charges; single journal row",
           gone and cash_ok and one_sell,
           f"position_removed={gone}, cash={final['cash']:.2f} (≈1800 gross − charges), sell_rows={len(sells)}")


def test_R2_dry_run_is_read_only():
    """--dry must not execute trades or change portfolio.json / journal."""
    with _PatchedEnv() as env:
        seed_portfolio(env.pf_path)
        with open(env.pf_path) as f:
            before = f.read()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            main_mod.run(force_screen=False, dry_run=True)
        with open(env.pf_path) as f:
            after = f.read()
        journal_exists = os.path.exists(env.journal_path)

    record("R2", "Dry run leaves portfolio.json and journal untouched",
           before == after and not journal_exists,
           f"portfolio_unchanged={before == after}, journal_created={journal_exists}")


# =============================================================================
# R3 — Atomic save + corrupt recovery
# =============================================================================

def test_R3_corrupt_portfolio_recovery():
    tmpdir = tempfile.mkdtemp(prefix="stockalgo_test_")
    path = os.path.join(tmpdir, "portfolio.json")
    saved = pf.PORTFOLIO_FILE
    pf.PORTFOLIO_FILE = path
    try:
        good = {"cash": 5000.0, "total_invested": 0.0, "peak_value": 5000.0, "positions": {}}
        pf.save_portfolio(dict(good))          # creates file
        pf.save_portfolio(dict(good))          # second save creates .bak
        bak_exists = os.path.exists(path + ".bak")

        with open(path, "w") as f:
            f.write("{ this is not json")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            recovered = pf.load_portfolio()
        recovered_ok = recovered["cash"] == 5000.0

        # No backup at all → must refuse to silently reset
        os.remove(path + ".bak")
        with open(path, "w") as f:
            f.write("{ still not json")
        try:
            pf.load_portfolio()
            refused = False
        except RuntimeError:
            refused = True
    finally:
        pf.PORTFOLIO_FILE = saved
        shutil.rmtree(tmpdir, ignore_errors=True)

    record("R3", "Atomic save keeps .bak; corrupt file recovers; no-backup refuses fresh reset",
           bak_exists and recovered_ok and refused,
           f"bak_exists={bak_exists}, recovered_cash_ok={recovered_ok}, refused_silent_reset={refused}")


# =============================================================================
# R4 — Corporate action rebase
# =============================================================================

def test_R4_split_rebases_position():
    """A 2:1 split halves adjusted history → entry/stop/qty must rebase, not stop out."""
    df = make_df(uptrend(260, 50.0, 0.001))  # post-split price scale (~50s)
    marker_date = str(df.index[-2].date())
    marker_close_pre_split = float(df["Close"].iloc[-2]) * 2  # what we saw before the split

    portfolio = {
        "cash": 0.0, "total_invested": 1000.0, "peak_value": 1300.0,
        "positions": {
            SYM: {
                "symbol": SYM, "entry_price": 100.0, "quantity": 10,
                "stop_loss": 92.0, "cost_basis": 1000.0,
                "highest_close_since_entry": 120.0,
                "trailing_stop_active": True, "trailing_stop_price": 105.6,
                "entry_date": str(df.index[-40].date()), "sector": "Nifty IT",
                "last_seen_close": marker_close_pre_split,
                "last_seen_date": marker_date,
            }
        },
    }
    notes = pf.reconcile_corporate_actions(portfolio, {SYM: df})
    pos = portfolio["positions"][SYM]
    factor_ok = abs(pos["entry_price"] - 50.0) < 0.5
    qty_ok = pos["quantity"] == 20
    stop_ok = abs(pos["stop_loss"] - 46.0) < 0.5
    trail_ok = abs(pos["trailing_stop_price"] - 52.8) < 0.5
    basis_preserved = abs(pos["entry_price"] * pos["quantity"] - 1000.0) < 10.0
    record("R4", "2:1 split rebases entry/stop/trail ×0.5 and doubles qty (cost basis preserved)",
           bool(notes) and factor_ok and qty_ok and stop_ok and trail_ok and basis_preserved,
           f"notes={len(notes)}, entry={pos['entry_price']}, qty={pos['quantity']}, "
           f"stop={pos['stop_loss']}, trail={pos['trailing_stop_price']}")


def test_R4b_small_drift_no_rebase():
    """Sub-threshold drift (rounding/data noise) must NOT trigger a rebase."""
    df = make_df(uptrend(260, 100.0, 0.001))
    marker_date = str(df.index[-2].date())
    marker_close = float(df["Close"].iloc[-2]) * 1.005  # 0.5% noise
    portfolio = {
        "cash": 0.0, "total_invested": 1000.0, "peak_value": 1300.0,
        "positions": {SYM: {
            "symbol": SYM, "entry_price": 100.0, "quantity": 10,
            "stop_loss": 92.0, "cost_basis": 1000.0,
            "highest_close_since_entry": 120.0,
            "trailing_stop_active": False, "trailing_stop_price": None,
            "entry_date": str(df.index[-40].date()), "sector": "Nifty IT",
            "last_seen_close": marker_close, "last_seen_date": marker_date,
        }},
    }
    notes = pf.reconcile_corporate_actions(portfolio, {SYM: df})
    pos = portfolio["positions"][SYM]
    record("R4b", "0.5% history drift below threshold → no rebase",
           not notes and pos["entry_price"] == 100.0 and pos["quantity"] == 10,
           f"notes={notes}, entry={pos['entry_price']}, qty={pos['quantity']}")


# =============================================================================
# R5 — Missing-data escalation
# =============================================================================

def test_R5_missing_data_escalates():
    nifty_df = make_df(uptrend(260, 20000, 0.001))
    portfolio = {
        "cash": 0.0, "positions": {SYM: {
            "symbol": SYM, "entry_price": 100.0, "quantity": 10,
            "stop_loss": 92.0, "cost_basis": 1000.0,
            "highest_close_since_entry": 100.0,
            "trailing_stop_active": False, "trailing_stop_price": None,
            "entry_date": "2025-01-01", "sector": "Nifty IT",
        }},
    }
    buf = io.StringIO()
    warnings_by_run = []
    with contextlib.redirect_stdout(buf):
        for _ in range(3):
            _, warnings = main_mod.check_position_exits(portfolio, {}, nifty_df)
            warnings_by_run.append(warnings)
    counter = portfolio["positions"][SYM].get("data_missing_runs")
    escalated = any("MANUAL REVIEW" in w for w in warnings_by_run[-1])
    early_quiet = not any("MANUAL REVIEW" in w for w in warnings_by_run[0])
    record("R5", "Held position without data warns each run, escalates to MANUAL REVIEW after 3",
           counter == 3 and escalated and early_quiet,
           f"counter={counter}, escalated_on_run3={escalated}, no_escalation_on_run1={early_quiet}")


# =============================================================================
# R6 — Config validation
# =============================================================================

def test_R6_config_validation():
    config.validate_config()  # current config must be valid (raises otherwise)
    saved = config.SCORE_WEIGHTS
    config.SCORE_WEIGHTS = {**saved, "return_6m": saved["return_6m"] + 0.10}
    try:
        config.validate_config()
        caught = False
    except ValueError:
        caught = True
    finally:
        config.SCORE_WEIGHTS = saved
    record("R6", "validate_config passes on real config, rejects broken weights",
           caught, f"broken_weights_caught={caught}")


# =============================================================================
# R7 — Liquidity & market-cap hard filters
# =============================================================================

def test_R7_liquidity_and_mktcap_filters():
    healthy = make_df(uptrend(260, 100.0, 0.002), volumes=np.full(260, 5_000_000))
    illiquid = make_df(uptrend(260, 100.0, 0.002), volumes=np.full(260, 1_000))

    ok_liquid, _ = screener.passes_hard_filters("LIQ", healthy, {"market_cap": 5_000 * 1e7}, 100.0)
    ok_illiquid, reason_illiq = screener.passes_hard_filters("ILLIQ", illiquid, {"market_cap": 5_000 * 1e7}, 100.0)
    ok_small, reason_small = screener.passes_hard_filters("SMALL", healthy, {"market_cap": 500 * 1e7}, 100.0)

    # ATR may legitimately fail the synthetic series — only assert the new filters
    illiq_blocked = not ok_illiquid and "turnover" in reason_illiq.lower()
    small_blocked = not ok_small and "market cap" in reason_small.lower()
    record("R7", "Turnover floor and market-cap floor are enforced",
           illiq_blocked and small_blocked,
           f"illiquid: '{reason_illiq}' | small-cap: '{reason_small}'")


# =============================================================================
# R8 — Entry Rule 6 follows TOP_SECTORS_COUNT
# =============================================================================

def test_R8_sector_rule_uses_config():
    df = make_df(uptrend(260, 100.0, 0.002))
    nifty = make_df(uptrend(260, 20000, 0.001))

    def sector_rule(res):
        for name, passed, _ in res["rules"]:
            if name.startswith("Sector in top"):
                return name, passed
        return None, None

    res_at = er.check_entry_rules("S", df, nifty, sector_rank=config.TOP_SECTORS_COUNT,
                                  in_shortlist=True, wallet_balance=100000, total_capital=100000,
                                  current_positions=[])
    res_over = er.check_entry_rules("S", df, nifty, sector_rank=config.TOP_SECTORS_COUNT + 1,
                                    in_shortlist=True, wallet_balance=100000, total_capital=100000,
                                    current_positions=[])
    name_at, pass_at = sector_rule(res_at)
    _, pass_over = sector_rule(res_over)
    label_ok = str(config.TOP_SECTORS_COUNT) in (name_at or "")
    record("R8", f"Sector rule passes at rank {config.TOP_SECTORS_COUNT}, fails at {config.TOP_SECTORS_COUNT + 1}, label from config",
           pass_at is True and pass_over is False and label_ok,
           f"at_rank={pass_at}, over_rank={pass_over}, label='{name_at}'")


# =============================================================================
# R9 — Fundamentals disk cache
# =============================================================================

def test_R9_fundamentals_cache():
    tmpdir = tempfile.mkdtemp(prefix="stockalgo_test_")
    saved_dir, saved_yf = fetcher.DATA_CACHE_DIR, fetcher.yf
    calls = {"n": 0}

    class StubTicker:
        def __init__(self, symbol):
            calls["n"] += 1
            self.info = {"returnOnEquity": 0.22, "marketCap": 9e10, "sector": "Technology"}

    class FailTicker:
        def __init__(self, symbol):
            calls["n"] += 1
            raise ConnectionError("network down")

    class StubYF:
        Ticker = StubTicker

    class FailYF:
        Ticker = FailTicker

    try:
        fetcher.DATA_CACHE_DIR = tmpdir
        fetcher.yf = StubYF
        first = fetcher.get_fundamentals("CACHED.NS")          # network fetch + cache write
        fetcher.yf = FailYF
        second = fetcher.get_fundamentals("CACHED.NS")          # fresh cache → no network
        calls_after_second = calls["n"]
        stale = fetcher.get_fundamentals("CACHED.NS", force_refresh=True)  # fetch fails → stale fallback
        missing = fetcher.get_fundamentals("NEVER.NS")          # no cache, fetch fails → all-None
    finally:
        fetcher.DATA_CACHE_DIR, fetcher.yf = saved_dir, saved_yf
        shutil.rmtree(tmpdir, ignore_errors=True)

    cache_hit = calls_after_second == 1 and second["roe"] == 0.22
    stale_ok = stale["roe"] == 0.22
    missing_ok = all(v is None for v in missing.values())
    record("R9", "Fundamentals: cache hit avoids network; stale cache survives fetch failure",
           first["roe"] == 0.22 and cache_hit and stale_ok and missing_ok,
           f"network_calls_after_cache_hit={calls_after_second} (expected 1), "
           f"stale_fallback={stale_ok}, empty_on_unknown={missing_ok}")


# =============================================================================
# R10 — Reporter shortlist shows every column
# =============================================================================

def test_R10_shortlist_prints_all_columns():
    df = pd.DataFrame([{
        "symbol": "TESTSYM.NS", "composite_score": 77.7,
        "return_6m": 0.25, "return_3m": 0.10, "rs_vs_nifty_6m": 0.08,
    }])
    df.index = [1]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        reporter.print_shortlist(df)
    out = buf.getvalue()
    has_all = all(tag in out for tag in ("6M:", "3M:", "vs Nifty:", "Score: 77.7"))
    record("R10", "Shortlist line includes 6M, 3M and vs-Nifty columns",
           has_all, f"output={out.strip()!r}")


# =============================================================================
# Runner
# =============================================================================

def run_all():
    print("=" * 78)
    print("ROBUSTNESS REGRESSION HARNESS")
    print("=" * 78)
    tests = [
        test_R1_exit_stays_sold, test_R2_dry_run_is_read_only,
        test_R3_corrupt_portfolio_recovery,
        test_R4_split_rebases_position, test_R4b_small_drift_no_rebase,
        test_R5_missing_data_escalates, test_R6_config_validation,
        test_R7_liquidity_and_mktcap_filters, test_R8_sector_rule_uses_config,
        test_R9_fundamentals_cache, test_R10_shortlist_prints_all_columns,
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
