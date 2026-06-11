# =============================================================================
# journal/logger.py — Trade journal CSV logger
#
# Every buy and sell is logged here permanently.
# This is your trading history — use it to review what worked and what didn't.
# =============================================================================

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import csv
from datetime import datetime
from config import JOURNAL_FILE

JOURNAL_COLUMNS = [
    "timestamp", "action", "symbol", "quantity",
    "entry_price", "exit_price", "fill_price",
    "pnl", "pnl_pct", "exit_reason", "mode",
]


def log_trade(trade: dict) -> None:
    """
    Appends a trade record to the CSV journal.
    Creates the file with headers if it doesn't exist.
    """
    os.makedirs(os.path.dirname(JOURNAL_FILE), exist_ok=True)

    file_exists = os.path.exists(JOURNAL_FILE)
    with open(JOURNAL_FILE, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=JOURNAL_COLUMNS, extrasaction="ignore")
        if not file_exists:
            writer.writeheader()
        writer.writerow({**trade, "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})


def read_journal() -> list[dict]:
    """Reads all trades from the journal CSV."""
    if not os.path.exists(JOURNAL_FILE):
        return []
    with open(JOURNAL_FILE, "r") as f:
        return list(csv.DictReader(f))


def get_stats() -> dict:
    """Returns basic performance stats from the trade journal."""
    trades = [t for t in read_journal() if t["action"] == "SELL" and t["pnl"]]
    if not trades:
        return {"total_trades": 0}

    pnls = [float(t["pnl"]) for t in trades if t["pnl"]]
    pnl_pcts = [float(t["pnl_pct"]) for t in trades if t["pnl_pct"]]
    winners = [p for p in pnls if p > 0]
    losers = [p for p in pnls if p <= 0]

    return {
        "total_trades": len(trades),
        "winners": len(winners),
        "losers": len(losers),
        "win_rate": len(winners) / len(trades) if trades else 0,
        "total_pnl": round(sum(pnls), 2),
        "avg_win": round(sum(winners) / len(winners), 2) if winners else 0,
        "avg_loss": round(sum(losers) / len(losers), 2) if losers else 0,
        "best_trade": round(max(pnl_pcts), 4) if pnl_pcts else 0,
        "worst_trade": round(min(pnl_pcts), 4) if pnl_pcts else 0,
    }
