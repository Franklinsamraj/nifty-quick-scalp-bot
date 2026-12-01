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

from .screener import PickCriteria, ScreenerStore, load_sectors, universe_for
from .screener_st import ExitConfig, StockSt, TrendBook, capital_needed, hhmm, peak_capital, replay_day, summary

MAX_CONFIGS = 40


def load(store: ScreenerStore, day: date, crit: PickCriteria | None = None, extra: set[str] | None = None):
    """Book, stocks' metadata, picks and the per-minute pick list for a saved day. ``extra`` adds
    stocks to load the bars of (a ranked universe's)."""
    picks, picked_now = store.pick_timeline(day, crit)
    metas, bars = store.sim_data(day, set(picks) | (extra or set()))   # only these stocks: a small, quick process
    book = TrendBook()
    for key, rows in bars.items():
        book.of(key).merge(rows)
    return book, metas, picks, picked_now


def _replay(day: date, cfg: ExitConfig, metas, book, picks, picked_now, limit_capital: bool = True, futures=None,
            sector=None, banned=None):
    trackers = [StockSt(m["symbol"], m["eq_key"], m["ladder"], int(m["lot"]), cfg)
                for m in metas.values() if m["symbol"] in picks]       # only picked stocks can trade
    _, trades, skipped = replay_day(day, trackers, book, picks=picks, picked_now=picked_now, keep_frames=False,
                                    limit_capital=limit_capital, futures=futures, sector=sector, banned=banned)
    trades.sort(key=lambda t: t["entry_at"])
    return trades, skipped


def every_signal(day: date, cfg: ExitConfig, skipped: list[dict], metas, book, picks, picked_now,
                 futures=None, sector=None, banned=None) -> dict[str, Any] | None:
    """What going live would need to take the signals the capital pool turned away.

    Re-runs the day with the same settings, sized from the same capital, but taking every signal
    (the open-position limit stays). None when the pool skipped nothing.
    """
    short = [s for s in skipped if str(s.get("why", "")).startswith("needs ")]
    if not cfg.capital or not short:
        return None
    trades, skipped_all = _replay(day, cfg, metas, book, picks, picked_now, limit_capital=False, futures=futures,
                                  sector=sector, banned=banned)
    closed = [t for t in trades if t.get("exit_at")]
    return {"available": True, "skipped_for_capital": len(short), "trades": len(closed),
            "pnl": round(sum(t.get("pnl") or 0 for t in closed), 2),
            "capital_peak": peak_capital(trades) if trades else None,
            "capital_needed": capital_needed(trades) if trades else None,
            "skipped": len(skipped_all)}


def run(db_path: Path, day: date, configs: list[dict[str, Any]], criteria: dict | None = None,
        uncapped: bool = False) -> dict[str, Any]:
    """Replay ``configs`` on a saved day. ``uncapped`` adds, for each config whose capital pool
    skipped signals, the same day re-run without the pool (``every_signal``)."""
    if not configs or len(configs) > MAX_CONFIGS:
        raise ValueError(f"send 1 to {MAX_CONFIGS} settings")
    parsed = [ExitConfig.from_dict(c) for c in configs]
    crit = PickCriteria.from_dict(criteria) if criteria is not None else None
    store = ScreenerStore(db_path)
    scans = store.rank_scans(day) if any(c.universe != "picks" for c in parsed) else []
    ranked: set[str] = set()
    for c in parsed:
        if c.universe != "picks":
            ranked |= set(universe_for(c, {}, None, scans)[0])
    book, metas, picks, picked_now = load(store, day, crit, extra=ranked)
    futures = store.futures_lookup(day, set(picks) | ranked)
    sector = store.sector_lookup(day, load_sectors(Path(db_path).parent)) if any(c.sector_top for c in parsed) else None
    banned = store.ban_list(day)
    pick_list = sorted(({"symbol": sym, "side": side, "at": hhmm(minute)} for sym, sides in picks.items()
                        for side, minute in sides.items()), key=lambda p: (p["at"], p["symbol"]))
    missing = sorted(sym for sym in picks if sym not in metas)
    if not metas and not ranked:
        return {"ok": True, "day": day.isoformat(), "available": False, "results": [],
                "picks": pick_list, "missing": missing,
                "detail": "No saved 1-minute bars for this day's picks." if picks else "No stock is picked on this day."}
    results = []
    for cfg in parsed:
        c_picks, c_now = universe_for(cfg, picks, picked_now, scans)
        trades, skipped = _replay(day, cfg, metas, book, c_picks, c_now, futures=futures, sector=sector, banned=banned)
        result = {"config": cfg.to_dict(), "summary": summary(trades, skipped, cfg.capital), "trades": trades,
                  "skipped": skipped}
        if cfg.universe != "picks":
            result["universe"] = {"stocks": len(c_picks), "with_bars": sum(1 for s in c_picks if s in metas)}
        if uncapped:
            result["every_signal"] = every_signal(day, cfg, skipped, metas, book, c_picks, c_now, futures, sector, banned)
        results.append(result)
    return {"ok": True, "day": day.isoformat(), "available": True, "ban": sorted(banned), "stocks": sorted(s for s in metas if s in picks),
            "picks": pick_list, "missing": missing, "criteria": (crit or PickCriteria()).to_dict(), "results": results}


def main() -> None:
    request = json.loads(sys.stdin.read() or "{}")
    try:
        out = run(Path(request["db"]), date.fromisoformat(request["day"]), request.get("configs") or [{}],
                  request.get("criteria"), bool(request.get("uncapped")))
    except (KeyError, ValueError) as exc:
        out = {"ok": False, "error": str(exc)}
    sys.stdout.write(json.dumps(out, default=str))


if __name__ == "__main__":
    main()
