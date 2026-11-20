"""Exit simulator for the screener's Supertrend paper strategy.

Re-runs a saved day of picked stocks through the same engine (``screener_st``) with
different exit settings: lots, target / stop / breakeven in points, rupees per lot or % of
the capital deployed, partial booking at the target, the 15m-adaptive trail on or off,
re-entry after a target while the stock is still a pick, and the cap on open positions.

It reads only ``runtime/screener.sqlite3`` (the picked stocks' 1-minute bars, ladders, picks
and scans) and never places an order. The dashboard runs it as a separate low-priority
process (``python -m quick_scalp_live.screener_sim`` with a JSON request on stdin), so a
simulation never holds the trading process's interpreter.
"""
from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

from .screener import ScreenerStore
from .screener_st import ExitConfig, StockSt, TrendBook, replay_day, summary

MAX_CONFIGS = 40


def load(store: ScreenerStore, day: date):
    """Book, trackers' metadata, picks and the per-minute pick list for a saved day."""
    metas, bars = store.sim_data(day)
    book = TrendBook()
    for key, rows in bars.items():
        book.of(key).merge(rows)
    return book, metas, store.pick_minutes(day), store.picked_now_lookup(day)


def run(db_path: Path, day: date, configs: list[dict[str, Any]]) -> dict[str, Any]:
    if not configs or len(configs) > MAX_CONFIGS:
        raise ValueError(f"send 1 to {MAX_CONFIGS} settings")
    parsed = [ExitConfig.from_dict(c) for c in configs]
    store = ScreenerStore(db_path)
    book, metas, picks, picked_now = load(store, day)
    if not metas:
        return {"ok": True, "day": day.isoformat(), "available": False, "results": [],
                "detail": "No picked stock has saved 1-minute bars for this day."}
    results = []
    for cfg in parsed:
        trackers = [StockSt(m["symbol"], m["eq_key"], m["ladder"], int(m["lot"]), cfg) for m in metas.values()]
        _, trades, skipped = replay_day(day, trackers, book, picks=picks, picked_now=picked_now, keep_frames=False)
        trades.sort(key=lambda t: t["entry_at"])
        results.append({"config": cfg.to_dict(), "summary": summary(trades, skipped), "trades": trades,
                        "skipped": skipped})
    return {"ok": True, "day": day.isoformat(), "available": True, "stocks": sorted(metas), "results": results}


def main() -> None:
    request = json.loads(sys.stdin.read() or "{}")
    try:
        out = run(Path(request["db"]), date.fromisoformat(request["day"]), request.get("configs") or [{}])
    except (KeyError, ValueError) as exc:
        out = {"ok": False, "error": str(exc)}
    sys.stdout.write(json.dumps(out, default=str))


if __name__ == "__main__":
    main()
