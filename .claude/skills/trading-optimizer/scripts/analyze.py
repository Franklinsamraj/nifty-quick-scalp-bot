#!/usr/bin/env python3
"""Read-only performance and charges analysis of the bot's SQLite store.

Standard library only, so it runs with the server's system python3:

    sudo python3 analyze.py --since 2026-11-01 --mode live
    sudo python3 analyze.py --since 2026-11-01 --sections summary,exits,points --strategy 'INDEX_CONSENSUS$'

The database is opened with ``mode=ro``; nothing is written. Charges are estimated:
brokerage is Rs 20 + 18% GST per *filled order* (counted from order_intents, so partial
exits and ladder rungs are included), plus the turnover-based charges per leg (STT 0.1%
on the sell side, exchange fees, SEBI, stamp duty, GST), the same rates as
``record.estimate_costs``. Dhan's own figure for a day is in /api/status
(dhan_account.estimated_charges) and should agree within a few rupees.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import statistics
from collections import defaultdict
from datetime import datetime

DEFAULT_DB = "/opt/nifty-quick-scalp/runtime/quick_scalp_live.sqlite3"
BROKERAGE_PER_ORDER = 20 * 1.18
ORDER_ROLES = ("ENTRY", "EXIT", "PARTIAL_EXIT", "POSITION_ADD", "PARTIAL_REENTRY")
SECTIONS = ("summary", "daily", "families", "strategies", "points", "exits", "sizes", "hours",
            "tails", "scratch", "reentries", "halves")


def index_of(symbol) -> str:
    return "SENSEX" if str(symbol or "").upper().startswith("SENSEX") else "NIFTY"


def statutory(t) -> float:
    """Turnover-based charges for one round trip (everything except brokerage)."""
    q = t["quantity"] or 0
    buy, sell = (t["entry_price"] or 0) * q, (t["exit_price"] or 0) * q
    rate = 0.000325 if index_of(t["symbol"]) == "SENSEX" else 0.0003503
    exch, sebi = (buy + sell) * rate, (buy + sell) * 0.000001
    return sell * 0.001 + buy * 0.00003 + exch + sebi + 0.18 * (exch + sebi)


def family(sid: str) -> str:
    """Strategy family from the load-bearing id format (see CLAUDE.md)."""
    if sid == "EXISTING" or re.fullmatch(r"NIFTY_QS\d*_EXISTING", sid):
        return "QS Nifty"
    if sid.startswith("SENSEX") and sid.endswith("_EXISTING"):
        return "QS Sensex"
    if sid.endswith("_INDEX_CONSENSUS"):
        return "Sensex ST" if sid.startswith("SENSEX_") else "N2 Nifty"
    return "retired workers"


def reason_group(text) -> str:
    text = re.sub(r"\([^)]*\)", "", str(text or "Unrecorded"))
    text = re.sub(r"(?<![A-Za-z\d])[-+]?\d[\d,.:]*(?![A-Za-z\d])", "#", text)
    return re.sub(r"\s{2,}", " ", text).strip()[:52] or "Unrecorded"


def load(db: str, mode: str, since: str | None, until: str | None, strategy: str | None):
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    where, args = ["status='CLOSED'", "exit_price IS NOT NULL", "entry_price IS NOT NULL"], []
    if mode != "all":
        where.append("lower(execution_mode)=?"); args.append(mode)
    if since:
        where.append("trading_date>=?"); args.append(since)
    if until:
        where.append("trading_date<=?"); args.append(until)
    trades = [dict(r) for r in con.execute(f"SELECT * FROM trades WHERE {' AND '.join(where)} ORDER BY entry_time", args)]
    if strategy:
        rx = re.compile(strategy)
        trades = [t for t in trades if rx.search(str(t["strategy_id"]))]
    owhere, oargs = [f"role IN ({','.join('?' * len(ORDER_ROLES))})", "status IN ('FILLED','TRADED')"], list(ORDER_ROLES)
    if mode != "all":
        owhere.append("lower(execution_mode)=?"); oargs.append(mode)
    orders = defaultdict(int)
    for r in con.execute(f"SELECT substr(created_at,1,10) d, strategy_id, count(*) n FROM order_intents "
                         f"WHERE {' AND '.join(owhere)} GROUP BY 1,2", oargs):
        orders[(r["d"], r["strategy_id"])] += r["n"]
    return trades, orders


def enrich(trades, orders):
    """Per-leg points, statutory charges and an order-count share of brokerage."""
    legs_per = defaultdict(int)
    for t in trades:
        legs_per[(t["trading_date"], t["strategy_id"])] += 1
    for t in trades:
        key = (t["trading_date"], t["strategy_id"])
        n_orders = orders.get(key)
        per_leg_orders = (n_orders / legs_per[key]) if n_orders else 2.0   # fall back to entry + exit
        t["orders"] = per_leg_orders
        t["points"] = t["exit_price"] - t["entry_price"]
        t["gross"] = t["profit_loss"] or 0.0
        t["charges"] = per_leg_orders * BROKERAGE_PER_ORDER + statutory(t)
        t["net"] = t["gross"] - t["charges"]
        t["family"] = family(str(t["strategy_id"]))
    return trades


def agg(ts):
    if not ts:
        return None
    pts = [t["points"] for t in ts]
    wins, losses = [p for p in pts if p > 0], [p for p in pts if p <= 0]
    gross, ch = sum(t["gross"] for t in ts), sum(t["charges"] for t in ts)
    qty = sum(t["quantity"] or 0 for t in ts) / len(ts)
    gain = sum(t["gross"] for t in ts if t["gross"] > 0)
    loss = -sum(t["gross"] for t in ts if t["gross"] < 0)
    return dict(legs=len(ts), days=len({t["trading_date"] for t in ts}), gross=round(gross), charges=round(ch),
                net=round(gross - ch), charges_pct_of_gross=round(ch / gross * 100) if gross > 0 else None,
                charges_per_leg=round(ch / len(ts)), orders_per_leg=round(sum(t["orders"] for t in ts) / len(ts), 2),
                win_pct=round(len(wins) / len(ts) * 100), avg_win_pts=round(statistics.mean(wins), 1) if wins else 0,
                avg_loss_pts=round(statistics.mean(losses), 1) if losses else 0,
                expectancy_pts=round(statistics.mean(pts), 2), avg_qty=round(qty),
                charges_pts_per_leg=round(ch / len(ts) / qty, 2) if qty else None,
                net_expectancy_pts=round(statistics.mean(pts) - (ch / len(ts) / qty if qty else 0), 2),
                profit_factor=round(gain / loss, 2) if loss else None)


def table(rows, cols):
    head = "| " + " | ".join(c for c, _ in cols) + " |"
    sep = "|" + "|".join("---" for _ in cols) + "|"
    body = ["| " + " | ".join(str(fn(r)) for _, fn in cols) + " |" for r in rows]
    return "\n".join([head, sep] + body)


STD = [("legs", lambda r: r["legs"]), ("gross ₹", lambda r: f"{r['gross']:,}"), ("charges ₹", lambda r: f"{r['charges']:,}"),
       ("net ₹", lambda r: f"{r['net']:,}"), ("win %", lambda r: r["win_pct"]),
       ("avg win / loss pts", lambda r: f"{r['avg_win_pts']} / {r['avg_loss_pts']}"),
       ("exp pts gross→net", lambda r: f"{r['expectancy_pts']} → {r['net_expectancy_pts']}"),
       ("cost pts/leg", lambda r: r["charges_pts_per_leg"]), ("PF", lambda r: r["profit_factor"])]


def grouped(trades, keyfn, order=None):
    groups = defaultdict(list)
    for t in trades:
        groups[keyfn(t)].append(t)
    keys = order or sorted(groups, key=lambda k: -len(groups[k]))
    return [(k, agg(groups[k])) for k in keys if groups.get(k)]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--mode", default="live", choices=("live", "paper", "all"))
    ap.add_argument("--since"); ap.add_argument("--until")
    ap.add_argument("--strategy", help="regex on strategy_id, e.g. 'INDEX_CONSENSUS$' or '^SENSEX_'")
    ap.add_argument("--sections", default=",".join(SECTIONS), help="comma list of: " + ", ".join(SECTIONS))
    ap.add_argument("--reentry-minutes", type=float, default=5)
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    a = ap.parse_args()
    trades, orders = load(a.db, a.mode, a.since, a.until, a.strategy)
    trades = enrich(trades, orders)
    want = [s.strip() for s in a.sections.split(",") if s.strip()]
    out: dict = {"filters": vars(a), "legs": len(trades)}
    md: list[str] = [f"# Analysis · {a.mode} · {a.since or 'start'} → {a.until or 'today'}"
                     + (f" · strategy ~ {a.strategy}" if a.strategy else "") + f" · {len(trades)} closed legs"]
    if not trades:
        print(json.dumps(out) if a.json else md[0] + "\n\nNo closed legs for these filters.")
        return

    def section(name, title, rows, cols):
        out[name] = rows
        md.append(f"\n## {title}\n" + table(rows, cols))

    if "summary" in want:
        s = agg(trades)
        out["summary"] = s
        md.append("\n## Summary\n" + "\n".join(f"- **{k.replace('_', ' ')}**: {v}" for k, v in s.items()))
    if "daily" in want:
        rows = [dict(day=k, **v) for k, v in grouped(trades, lambda t: t["trading_date"], sorted({t["trading_date"] for t in trades}))]
        section("daily", "By day", rows, [("day", lambda r: r["day"])] + STD[:4] + [("charges/leg ₹", lambda r: r["charges_per_leg"]), ("orders/leg", lambda r: r["orders_per_leg"])])
    if "families" in want:
        section("families", "By strategy family", [dict(family=k, **v) for k, v in grouped(trades, lambda t: t["family"])],
                [("family", lambda r: r["family"])] + STD + [("avg qty", lambda r: r["avg_qty"])])
    if "strategies" in want:
        rows = [dict(strategy=k, **v) for k, v in grouped(trades, lambda t: t["strategy_id"])][:25]
        section("strategies", "By strategy id (top 25 by legs)", rows, [("strategy", lambda r: r["strategy"])] + STD)
    if "points" in want:
        edges = [(-1e9, -15), (-15, -10), (-10, -5), (-5, 0), (0, 5), (5, 10), (10, 15), (15, 25), (25, 1e9)]
        label = lambda lo, hi: f"{'' if lo < -1e8 else lo} to {'' if hi > 1e8 else hi}".strip()
        rows = []
        for lo, hi in edges:
            v = agg([t for t in trades if lo <= t["points"] < hi])
            if v:
                rows.append(dict(bucket=label(lo, hi), **v))
        section("points", "By points captured per leg", rows,
                [("points", lambda r: r["bucket"]), ("legs", lambda r: r["legs"]), ("gross ₹", lambda r: f"{r['gross']:,}"),
                 ("charges ₹", lambda r: f"{r['charges']:,}"), ("net ₹", lambda r: f"{r['net']:,}"),
                 ("charges % of |gross|", lambda r: round(r["charges"] / abs(r["gross"]) * 100) if r["gross"] else "—")])
    if "exits" in want:
        rows = [dict(reason=k, **v) for k, v in grouped(trades, lambda t: reason_group(t["exit_reason"]))][:15]
        section("exits", "By exit reason (top 15)", rows,
                [("reason", lambda r: r["reason"]), ("legs", lambda r: r["legs"]), ("avg pts", lambda r: r["expectancy_pts"]),
                 ("gross ₹", lambda r: f"{r['gross']:,}"), ("net ₹", lambda r: f"{r['net']:,}"), ("win %", lambda r: r["win_pct"])])
    if "sizes" in want:
        def size(t):
            q = t["quantity"] or 0
            lot = 20 if index_of(t["symbol"]) == "SENSEX" else 65
            n = round(q / lot) if lot else 0
            return f"{index_of(t['symbol'])} {n} lot{'s' if n != 1 else ''}"
        rows = [dict(size=k, **v) for k, v in grouped(trades, size)]
        section("sizes", "By size (charges per leg in option points fall as lots grow)", rows,
                [("size", lambda r: r["size"]), ("legs", lambda r: r["legs"]), ("charges/leg ₹", lambda r: r["charges_per_leg"]),
                 ("cost pts/leg", lambda r: r["charges_pts_per_leg"]), ("exp pts gross→net", lambda r: f"{r['expectancy_pts']} → {r['net_expectancy_pts']}"),
                 ("net ₹", lambda r: f"{r['net']:,}")])
    if "hours" in want:
        hour = lambda t: str(t["entry_time"])[11:13] + ":00"
        rows = [dict(hour=k, **v) for k, v in grouped(trades, hour, sorted({hour(t) for t in trades}))]
        section("hours", "By entry hour", rows, [("hour", lambda r: r["hour"])] + STD[:5])
    if "tails" in want:
        worst = sorted(trades, key=lambda t: t["net"])[:10]
        tail = [t for t in trades if t["points"] < -15]
        out["tails"] = dict(legs_beyond_minus15=len(tail), net=round(sum(t["net"] for t in tail)),
                            worst=[{k: t[k] for k in ("trading_date", "strategy_id", "symbol", "quantity", "points", "net", "exit_reason")} for t in worst])
        md.append(f"\n## Tail losses\n{len(tail)} legs lost more than 15 pts, net ₹{round(sum(t['net'] for t in tail)):,}. Worst 10:\n"
                  + table(worst, [("day", lambda t: t["trading_date"]), ("strategy", lambda t: t["strategy_id"]), ("symbol", lambda t: t["symbol"]),
                                  ("qty", lambda t: t["quantity"]), ("pts", lambda t: round(t["points"], 1)), ("net ₹", lambda t: f"{round(t['net']):,}"),
                                  ("exit", lambda t: reason_group(t["exit_reason"]))]))
    if "scratch" in want:
        sc = [t for t in trades if abs(t["points"]) < 2]
        out["scratch"] = dict(legs=len(sc), gross=round(sum(t["gross"] for t in sc)), charges=round(sum(t["charges"] for t in sc)))
        md.append(f"\n## Scratch legs (|points| < 2)\n{len(sc)} legs: gross ₹{out['scratch']['gross']:,}, charges ₹{out['scratch']['charges']:,} "
                  "— these pay full charges for almost no move.")
    if "reentries" in want:
        by = defaultdict(list)
        for t in trades:
            by[(t["trading_date"], t["strategy_id"])].append(t)
        hits = []
        for ts in by.values():
            for prev, cur in zip(ts, ts[1:]):
                try:
                    gap = (datetime.fromisoformat(cur["entry_time"]) - datetime.fromisoformat(prev["exit_time"])).total_seconds() / 60
                except (TypeError, ValueError):
                    continue
                if prev["gross"] < 0 and 0 <= gap <= a.reentry_minutes:
                    hits.append(cur)
        out["reentries"] = dict(legs=len(hits), net=round(sum(t["net"] for t in hits)), win_pct=round(sum(1 for t in hits if t["gross"] > 0) / len(hits) * 100) if hits else None)
        md.append(f"\n## Re-entries within {a.reentry_minutes:g} min of a losing exit (same strategy)\n"
                  f"{len(hits)} legs, net ₹{out['reentries']['net']:,}, win {out['reentries']['win_pct']}%.")
    if "halves" in want:
        days = sorted({t["trading_date"] for t in trades})
        cut = days[len(days) // 2] if len(days) > 1 else None
        rows = []
        for fam_name, _ in grouped(trades, lambda t: t["family"]):
            older = agg([t for t in trades if t["family"] == fam_name and cut and t["trading_date"] < cut])
            newer = agg([t for t in trades if t["family"] == fam_name and (not cut or t["trading_date"] >= cut)])
            rows.append(dict(family=fam_name, older=older["net"] if older else None, newer=newer["net"] if newer else None,
                             older_legs=older["legs"] if older else 0, newer_legs=newer["legs"] if newer else 0))
        section("halves", f"Older vs newer half of the days (split at {cut}) — is it holding up?", rows,
                [("family", lambda r: r["family"]), ("older net ₹ (legs)", lambda r: f"{r['older']} ({r['older_legs']})"),
                 ("newer net ₹ (legs)", lambda r: f"{r['newer']} ({r['newer_legs']})")])
    print(json.dumps(out, default=str, indent=1) if a.json else "\n".join(md))


if __name__ == "__main__":
    main()
