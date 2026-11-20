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

from .screener import PickCriteria, ScreenerStore
from .screener_st import ExitConfig, StockSt, TrendBook, hhmm, replay_day, summary

MAX_CONFIGS = 40


def load(store: ScreenerStore, day: date, crit: PickCriteria | None = None):
    """Book, stocks' metadata, picks and the per-minute pick list for a saved day."""
    picks, picked_now = store.pick_timeline(day, crit)
    metas, bars = store.sim_data(day, set(picks))        # only the picked stocks: a small, quick process
    book = TrendBook()
    for key, rows in bars.items():
        book.of(key).merge(rows)
    return book, metas, picks, picked_now


def run(db_path: Path, day: date, configs: list[dict[str, Any]], criteria: dict | None = None) -> dict[str, Any]:
    if not configs or len(configs) > MAX_CONFIGS:
        raise ValueError(f"send 1 to {MAX_CONFIGS} settings")
    parsed = [ExitConfig.from_dict(c) for c in configs]
    crit = PickCriteria.from_dict(criteria) if criteria is not None else None
    store = ScreenerStore(db_path)
    book, metas, picks, picked_now = load(store, day, crit)
    pick_list = sorted(({"symbol": sym, "side": side, "at": hhmm(minute)} for sym, sides in picks.items()
                        for side, minute in sides.items()), key=lambda p: (p["at"], p["symbol"]))
    missing = sorted(sym for sym in picks if sym not in metas)
    if not metas:
        return {"ok": True, "day": day.isoformat(), "available": False, "results": [],
                "picks": pick_list, "missing": missing,
                "detail": "No saved 1-minute bars for this day's picks." if picks else "No stock is picked on this day."}
    results = []
    for cfg in parsed:
        trackers = [StockSt(m["symbol"], m["eq_key"], m["ladder"], int(m["lot"]), cfg)
                    for m in metas.values() if m["symbol"] in picks]       # only picked stocks can trade
        _, trades, skipped = replay_day(day, trackers, book, picks=picks, picked_now=picked_now, keep_frames=False)
        trades.sort(key=lambda t: t["entry_at"])
        results.append({"config": cfg.to_dict(), "summary": summary(trades, skipped, cfg.capital), "trades": trades,
                        "skipped": skipped})
    return {"ok": True, "day": day.isoformat(), "available": True, "stocks": sorted(s for s in metas if s in picks),
            "picks": pick_list, "missing": missing, "criteria": (crit or PickCriteria()).to_dict(), "results": results}


def main() -> None:
    request = json.loads(sys.stdin.read() or "{}")
    try:
        out = run(Path(request["db"]), date.fromisoformat(request["day"]), request.get("configs") or [{}],
                  request.get("criteria"))
    except (KeyError, ValueError) as exc:
        out = {"ok": False, "error": str(exc)}
    sys.stdout.write(json.dumps(out, default=str))


if __name__ == "__main__":
    main()
