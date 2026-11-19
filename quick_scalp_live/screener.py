"""Smart-money screener for intraday stock options — Phase 1, display only.

Runs as its own process (``python -m quick_scalp_live screener``, systemd unit
``nifty-quick-scalp-screener``) so it never shares the trading process's GIL, event
loop or Dhan pacing locks. It never places, modifies or cancels an order.

Daily schedule (IST, Monday to Friday):

* **08:35 prepare** — the NSE F&O instrument list; the 30–50 most liquid stock
  futures by open-interest value; each stock's option expiry (rolled to the next month
  inside ``ROLL_DAYS``) and a fixed strike ladder; 20-session volume curves from
  15-minute equity candles; and today's corporate events from NSE's event calendar.
  History calls happen only before 09:10, so they never compete with the bot's own.
* **09:17–15:30 scan** — one batched ``/marketfeed/quote`` call a minute, at second
  ``SCAN_SECOND``, away from N2's +3/+6 s evaluations and the 09:16 prepare. The bot
  itself uses the quote endpoint only for a manual buy's fresh bid.

Each scan scores every stock from −100 (bearish) to +100 (bullish), momentum style,
and logs the scores; a stock that also passes the agreement, liquidity, event and
expiry gates is logged once a day as a pick. Phase 2 will paper-track those picks.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import math
import sqlite3
import time as time_module
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable

import requests

from .record import estimate_costs

from zoneinfo import ZoneInfo

LOG = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

UNIVERSE_SIZE = 40              # the user's choice: 30-50 most liquid
LADDER = 4                      # strikes each side of the opening ATM, fixed for the day
FLOW_STRIKES = 2                # ATM ±2 for options flow
ROLL_DAYS = 3                   # within this many days of expiry, use the next month
SCAN_SECOND = 35
PREP_AT, HISTORY_UNTIL = time(8, 35), time(9, 10)
QUIET_FROM, SCAN_FROM, SCAN_UNTIL = time(9, 15), time(9, 17), time(15, 30)
OR_END = time(9, 30)
WEIGHTS = {"oi": 0.25, "rvol": 0.20, "flow": 0.20, "structure": 0.15, "rs": 0.10, "book": 0.10}
PICK_SCORE, AGREE_MIN, COMPONENT_MIN = 60, 4, 0.15
MAX_SPREAD_PCT, MIN_OPTION_LOTS = 1.0, 10
EVENT_WORDS = ("result", "buyback", "bonus", "split", "merger", "demerger", "fund raising",
               "dividend", "rights")
QUOTE_LIMIT = 1000
NSE_EVENTS_URL = "https://www.nseindia.com/api/event-calendar"
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36",
    "Accept": "application/json", "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/companies-listing/corporate-filings-event-calendar"}


# ---------------------------------------------------------------- pure helpers
def clip(value: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, value))


def sign(value: float) -> int:
    return (value > 0) - (value < 0)


def _f(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def parse_fno(csv_text: str, underlyings: set[str] | None = None) -> tuple[dict, dict]:
    """Stock futures and options from Dhan's NSE_FNO instrument list.

    Returns ``futures[underlying] -> [rows]`` and ``options[underlying] -> [rows]``;
    options are kept only for ``underlyings`` when given (the list is ~80k rows).
    """
    futures: dict[str, list[dict]] = {}
    options: dict[str, list[dict]] = {}
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("﻿")))
    for row in reader:
        kind = row.get("INSTRUMENT")
        if kind not in ("FUTSTK", "OPTSTK"):
            continue
        under = (row.get("UNDERLYING_SYMBOL") or "").strip()
        if not under or under.endswith("NSETEST"):
            continue
        try:
            expiry = date.fromisoformat((row.get("SM_EXPIRY_DATE") or "")[:10])
            lot = int(float(row.get("LOT_SIZE") or 0))
        except ValueError:
            continue
        base = {"security_id": str(row.get("SECURITY_ID")), "underlying": under,
                "underlying_id": str(row.get("UNDERLYING_SECURITY_ID") or ""), "expiry": expiry,
                "lot": lot, "display": row.get("DISPLAY_NAME") or row.get("SYMBOL_NAME") or under}
        if kind == "FUTSTK":
            futures.setdefault(under, []).append(base)
        elif underlyings is None or under in underlyings:
            strike = _f(row.get("STRIKE_PRICE"))
            side = (row.get("OPTION_TYPE") or "").upper()
            if strike and side in ("CE", "PE"):
                options.setdefault(under, []).append(dict(base, strike=strike, side=side))
    return futures, options


def pick_expiry(expiries: Iterable[date], today: date, roll_days: int = ROLL_DAYS) -> date | None:
    """The nearest expiry more than ``roll_days`` away (never expiry day itself)."""
    later = sorted(e for e in set(expiries) if (e - today).days > roll_days)
    return later[0] if later else None


def rank_universe(futures: dict[str, list[dict]], quotes: dict[str, dict], today: date,
                  size: int = UNIVERSE_SIZE) -> list[dict]:
    """Most liquid stocks: the average of two ranks on the chosen-month future — open-interest
    value (OI × price, positions held) and turnover (volume × price, trading activity)."""
    ranked = []
    for under, rows in futures.items():
        expiry = pick_expiry((r["expiry"] for r in rows), today)
        fut = next((r for r in rows if r["expiry"] == expiry), None)
        q = quotes.get(fut["security_id"]) if fut else None
        oi, price, volume = (_f(q.get("oi")), _f(q.get("last_price")), _f(q.get("volume"))) if q else (None, None, None)
        if fut and oi and price:
            ranked.append(dict(fut, oi_value=oi * price, turnover=(volume or 0.0) * price))
    by_oi = {r["security_id"]: i for i, r in enumerate(sorted(ranked, key=lambda r: -r["oi_value"]))}
    by_turnover = {r["security_id"]: i for i, r in enumerate(sorted(ranked, key=lambda r: -r["turnover"]))}
    ranked.sort(key=lambda r: (by_oi[r["security_id"]] + by_turnover[r["security_id"]], by_oi[r["security_id"]]))
    return [dict(r, rank=i + 1) for i, r in enumerate(ranked[:size])]


def build_ladder(option_rows: list[dict], expiry: date, reference: float, width: int = LADDER) -> list[dict]:
    """Strikes ±width around the reference price for one expiry: [{strike, CE, PE}]."""
    by_strike: dict[float, dict] = {}
    for row in option_rows:
        if row["expiry"] == expiry:
            by_strike.setdefault(row["strike"], {"strike": row["strike"]})[row["side"]] = row
    strikes = sorted(s for s, v in by_strike.items() if "CE" in v and "PE" in v)
    if not strikes:
        return []
    atm = min(range(len(strikes)), key=lambda i: abs(strikes[i] - reference))
    return [by_strike[s] for s in strikes[max(0, atm - width): atm + width + 1]]


def parse_events(rows: Any, today: date) -> dict[str, str]:
    """{symbol: purpose} for today's price-moving corporate events (NSE event calendar)."""
    out: dict[str, str] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        raw = str(row.get("date") or "")
        try:
            when = datetime.strptime(raw, "%d-%b-%Y").date()
        except ValueError:
            continue
        purpose = str(row.get("purpose") or "")
        if when == today and any(word in purpose.lower() for word in EVENT_WORDS):
            out[str(row.get("symbol") or "").upper()] = purpose
    return out


def volume_curve(candles: list[tuple[datetime, float]], sessions: int = 20) -> list[float]:
    """Average cumulative volume at the end of each 15-minute bucket (09:15 = bucket 0)."""
    by_day: dict[date, list[float]] = {}
    for stamp, volume in candles:
        bucket = ((stamp.hour * 60 + stamp.minute) - (9 * 60 + 15)) // 15
        if 0 <= bucket < 25:
            day = by_day.setdefault(stamp.date(), [0.0] * 25)
            day[bucket] += volume
    days = sorted(by_day)[-sessions:]
    if not days:
        return []
    curves = []
    for d in days:
        cum, running = [], 0.0
        for v in by_day[d]:
            running += v
            cum.append(running)
        curves.append(cum)
    return [sum(c[i] for c in curves) / len(curves) for i in range(25)]


def expected_volume(curve: list[float], at: datetime) -> float | None:
    """Baseline cumulative volume at a moment, interpolated inside its 15-minute bucket."""
    if not curve:
        return None
    minutes = (at.hour * 60 + at.minute + at.second / 60) - (9 * 60 + 15)
    if minutes <= 0:
        return None
    bucket = min(24, int(minutes // 15))
    start = curve[bucket - 1] if bucket else 0.0
    frac = min(1.0, (minutes - bucket * 15) / 15)
    return start + (curve[bucket] - start) * frac


def classify_oi(price_change_pct: float, oi_change_pct: float) -> tuple[str, float]:
    """Futures price/OI pattern, momentum weighting: build-ups count double."""
    if abs(price_change_pct) < 0.1 or abs(oi_change_pct) < 0.5:
        return "neutral", 0.0
    strength = min(1.0, abs(oi_change_pct) / 3.0)
    if price_change_pct > 0:
        return ("long build-up", strength) if oi_change_pct > 0 else ("short covering", 0.5 * strength)
    return ("short build-up", -strength) if oi_change_pct > 0 else ("long unwinding", -0.5 * strength)


def book(q: dict | None) -> tuple[float | None, float | None]:
    """Best bid and ask from a quote's depth."""
    depth = (q or {}).get("depth") or {}
    try:
        bid = _f(depth["buy"][0]["price"])
        ask = _f(depth["sell"][0]["price"])
    except (KeyError, IndexError, TypeError):
        return None, None
    return (bid if bid and bid > 0 else None), (ask if ask and ask > 0 else None)


def combine(components: dict[str, float]) -> tuple[int, str | None, int]:
    """Weighted score (−100…+100), direction (CE/PE at ±PICK_SCORE) and agreement count."""
    score = round(100 * sum(WEIGHTS[k] * components.get(k, 0.0) for k in WEIGHTS))
    direction = "CE" if score >= PICK_SCORE else "PE" if score <= -PICK_SCORE else None
    agree = sum(1 for k in WEIGHTS if abs(components.get(k, 0.0)) >= COMPONENT_MIN
                and sign(components[k]) == sign(score)) if score else 0
    return score, direction, agree


def _fresh(stamp: Any, now: datetime, seconds: float = 300) -> bool:
    """A Dhan last_trade_time ('19/11/2026 15:29:59') within ``seconds`` of now."""
    try:
        when = datetime.strptime(str(stamp), "%d/%m/%Y %H:%M:%S").replace(tzinfo=IST)
    except ValueError:
        return False
    return abs((when - now).total_seconds()) < seconds


def charges_points(premium: float, lot: int) -> float | None:
    if not premium or not lot:
        return None
    cost = estimate_costs({"entry": premium, "exit": premium, "quantity": lot, "index": "NIFTY"})
    return round(cost / lot, 2)


@dataclass
class StockState:
    symbol: str
    rank: int
    fut: dict
    eq_id: str
    expiry: date
    ladder: list[dict]
    curve: list[float] = field(default_factory=list)
    oi_ref: float | None = None
    opt_oi_ref: dict[str, float] = field(default_factory=dict)
    history: deque = field(default_factory=lambda: deque(maxlen=20))   # (when, fut price, fut oi)
    or_high: float | None = None
    or_low: float | None = None


def evaluate(st: StockState, quotes: dict[str, dict[str, dict]], nifty: dict | None, now: datetime,
             event: str | None) -> dict:
    """Score one stock from a scan's quotes. Pure apart from updating st's references."""
    fno, eq = quotes.get("NSE_FNO", {}), quotes.get("NSE_EQ", {})
    fq, eqq = fno.get(st.fut["security_id"]), eq.get(st.eq_id)
    if not fq or not eqq:
        return {"symbol": st.symbol, "rank": st.rank, "error": "no quote"}
    price, prev = _f(eqq.get("last_price")), _f((eqq.get("ohlc") or {}).get("close"))
    open_ = _f((eqq.get("ohlc") or {}).get("open"))
    fprice, fprev, foi = _f(fq.get("last_price")), _f((fq.get("ohlc") or {}).get("close")), _f(fq.get("oi"))
    comps: dict[str, float] = {k: 0.0 for k in WEIGHTS}
    notes: dict[str, Any] = {}
    # 1. futures OI build-up: today against the reference OI, and the last 15 minutes
    if st.oi_ref is None and foi:
        st.oi_ref = foi
    if fprice and fprev and foi and st.oi_ref:
        day_label, day_v = classify_oi((fprice / fprev - 1) * 100, (foi / st.oi_ref - 1) * 100)
        old = next((h for h in reversed(st.history) if (now - h[0]).total_seconds() >= 14 * 60), None)
        short_v = classify_oi((fprice / old[1] - 1) * 100, (foi / old[2] - 1) * 100)[1] if old and old[1] and old[2] else 0.0
        comps["oi"] = clip(0.6 * day_v + 0.4 * short_v)
        notes.update(oi_label=day_label, oi_chg_pct=round((foi / st.oi_ref - 1) * 100, 2))
    if fprice and foi:
        st.history.append((now, fprice, foi))
    # 2. relative volume, directed by price against VWAP
    vwap = _f(eqq.get("average_price"))
    exp = expected_volume(st.curve, now)
    vol = _f(eqq.get("volume"))
    rvol = (vol / exp) if vol and exp else None
    if rvol is not None and price and vwap:
        strength = 0.0 if rvol < 1.5 else min(1.0, 0.5 + (rvol - 1.5) / 3)
        comps["rvol"] = strength * sign(price - vwap)
    notes["rvol"] = round(rvol, 2) if rvol is not None else None
    # 3. options flow at ATM ±2: put OI added against call OI added, and call share of volume
    ref_price = price or fprice          # strikes are set against the cash price
    if st.ladder and ref_price:
        atm = min(range(len(st.ladder)), key=lambda i: abs(st.ladder[i]["strike"] - ref_price))
        near = st.ladder[max(0, atm - FLOW_STRIKES): atm + FLOW_STRIKES + 1]
        added = {"CE": 0.0, "PE": 0.0}
        volume = {"CE": 0.0, "PE": 0.0}
        for rung in near:
            for side in ("CE", "PE"):
                row = rung.get(side)
                q = fno.get(row["security_id"]) if row else None
                oi = _f(q.get("oi")) if q else None
                if oi is None:
                    continue
                ref = st.opt_oi_ref.setdefault(row["security_id"], oi)
                added[side] += oi - ref
                volume[side] += _f(q.get("volume")) or 0.0
        total_added = abs(added["CE"]) + abs(added["PE"])
        flow = (added["PE"] - added["CE"]) / total_added if total_added else 0.0
        vol_total = volume["CE"] + volume["PE"]
        call_share = (volume["CE"] / vol_total - 0.5) * 2 if vol_total else 0.0
        comps["flow"] = clip(0.6 * flow + 0.4 * call_share)
        notes.update(ce_oi_added=round(added["CE"]), pe_oi_added=round(added["PE"]),
                     call_volume_share=round(volume["CE"] / vol_total, 2) if vol_total else None)
    # 4. structure: VWAP and the 09:15–09:30 opening range
    high, low = _f((eqq.get("ohlc") or {}).get("high")), _f((eqq.get("ohlc") or {}).get("low"))
    if st.or_high is None and now.time() >= OR_END and high and low:
        st.or_high, st.or_low = high, low
    vw = clip(((price / vwap - 1) * 100) / 0.5) if price and vwap else 0.0
    orb = 0.0
    if st.or_high and st.or_low and price and now.time() >= OR_END:
        orb = 1.0 if price > st.or_high else -1.0 if price < st.or_low else 0.0
    comps["structure"] = clip(0.5 * vw + 0.5 * orb)
    notes.update(vwap_pct=round((price / vwap - 1) * 100, 2) if price and vwap else None, or_break=orb,
                 or_high=st.or_high, or_low=st.or_low)
    # 5. relative strength against Nifty since the open
    n_price, n_open = (_f((nifty or {}).get("last_price")), _f(((nifty or {}).get("ohlc") or {}).get("open")))
    if price and open_ and n_price and n_open:
        diff = (price / open_ - 1) * 100 - (n_price / n_open - 1) * 100
        comps["rs"] = clip(diff / 1.0)
        notes["rs_pct"] = round(diff, 2)
    # 6. order-book tilt on the future
    bq, sq = _f(fq.get("buy_quantity")), _f(fq.get("sell_quantity"))
    if bq is not None and sq is not None and bq + sq > 0:
        comps["book"] = clip((bq - sq) / (bq + sq))
    score, direction, agree = combine(comps)
    # contract for the direction the score leans to, and the gates
    lean = "CE" if score >= 0 else "PE"
    contract = None
    if st.ladder and ref_price:
        rung = min(st.ladder, key=lambda r: abs(r["strike"] - ref_price))
        row = rung.get(lean)
        q = fno.get(row["security_id"]) if row else None
        bid, ask = book(q)
        mid = (bid + ask) / 2 if bid and ask else None
        opt_volume = _f((q or {}).get("volume")) or 0.0
        contract = {"security_id": row["security_id"] if row else None, "display": row["display"] if row else None,
                    "strike": rung["strike"], "side": lean, "lot": row["lot"] if row else st.fut["lot"],
                    "bid": bid, "ask": ask, "ltp": _f((q or {}).get("last_price")),
                    "spread_pct": round((ask - bid) / mid * 100, 2) if mid else None,
                    "lots_traded": round(opt_volume / row["lot"]) if row and row["lot"] else None}
        if ask and contract["lot"]:
            contract["lot_cost"] = round(ask * contract["lot"])
            contract["charges_pts"] = charges_points(ask, contract["lot"])
    gate = None
    if event:
        gate = f"event: {event}"
    elif direction is None:
        gate = f"score {score:+d}, needs ±{PICK_SCORE}"
    elif agree < AGREE_MIN:
        gate = f"agreement {agree}/6, needs {AGREE_MIN}"
    elif not contract or contract.get("spread_pct") is None:
        gate = "no two-sided quote"
    elif contract["spread_pct"] > MAX_SPREAD_PCT:
        gate = f"spread {contract['spread_pct']}% of premium"
    elif (contract.get("lots_traded") or 0) < MIN_OPTION_LOTS:
        gate = f"thin: {contract.get('lots_traded') or 0} lots traded"
    return {"symbol": st.symbol, "rank": st.rank, "score": score, "direction": direction, "lean": lean,
            "agree": agree, "components": {k: round(v, 3) for k, v in comps.items()}, "notes": notes,
            "price": price, "change_pct": round((price / prev - 1) * 100, 2) if price and prev else None,
            "contract": contract, "gate": gate, "pick": gate is None, "event": event,
            "expiry": st.expiry.isoformat(), "lot": st.fut["lot"]}


# ---------------------------------------------------------------- storage
SCHEMA = """
CREATE TABLE IF NOT EXISTS status (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS universe (trading_date TEXT, symbol TEXT, rank INTEGER, data TEXT, PRIMARY KEY (trading_date, symbol));
CREATE TABLE IF NOT EXISTS scores (ts TEXT, trading_date TEXT, symbol TEXT, score INTEGER, direction TEXT,
  agree INTEGER, pick INTEGER, data TEXT, PRIMARY KEY (trading_date, ts, symbol));
CREATE INDEX IF NOT EXISTS scores_symbol ON scores(trading_date, symbol, ts);
CREATE TABLE IF NOT EXISTS picks (trading_date TEXT, symbol TEXT, direction TEXT, first_at TEXT, score INTEGER,
  data TEXT, PRIMARY KEY (trading_date, symbol, direction));
CREATE TABLE IF NOT EXISTS oi_log (trading_date TEXT, security_id TEXT, first_oi REAL, last_oi REAL,
  PRIMARY KEY (trading_date, security_id));
"""


class ScreenerStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(SCHEMA)

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        return db

    def set_status(self, key: str, value: Any) -> None:
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO status VALUES (?,?,?)",
                       (key, json.dumps(value, default=str), datetime.now(IST).isoformat()))

    def save_universe(self, day: date, rows: list[dict]) -> None:
        with self._db() as db:
            db.execute("DELETE FROM universe WHERE trading_date=?", (day.isoformat(),))
            db.executemany("INSERT INTO universe VALUES (?,?,?,?)",
                           [(day.isoformat(), r["symbol"], r["rank"], json.dumps(r, default=str)) for r in rows])

    def save_scan(self, day: date, at: datetime, results: list[dict]) -> list[dict]:
        """Write a scan's scores; return the picks that are new today."""
        new_picks = []
        with self._db() as db:
            db.executemany("INSERT OR REPLACE INTO scores VALUES (?,?,?,?,?,?,?,?)", [
                (at.isoformat(), day.isoformat(), r["symbol"], r.get("score"), r.get("direction"), r.get("agree"),
                 1 if r.get("pick") else 0, json.dumps(r, default=str)) for r in results])
            for r in results:
                if r.get("pick"):
                    cur = db.execute("INSERT OR IGNORE INTO picks VALUES (?,?,?,?,?,?)",
                                     (day.isoformat(), r["symbol"], r["direction"], at.isoformat(), r["score"],
                                      json.dumps(r, default=str)))
                    if cur.rowcount:
                        new_picks.append(r)
        return new_picks

    def save_oi(self, day: date, values: dict[str, float]) -> None:
        """First and latest OI seen per contract per day (restart-safe references)."""
        with self._db() as db:
            db.executemany("INSERT INTO oi_log VALUES (?,?,?,?) ON CONFLICT(trading_date, security_id) "
                           "DO UPDATE SET last_oi=excluded.last_oi",
                           [(day.isoformat(), sid, oi, oi) for sid, oi in values.items()])

    def oi_refs(self, day: date) -> dict[str, float]:
        """Reference OI per contract: the previous session's close, else the first seen today."""
        with self._db() as db:
            prev = db.execute("SELECT max(trading_date) FROM oi_log WHERE trading_date<?", (day.isoformat(),)).fetchone()[0]
            refs = {sid: oi for sid, oi in db.execute(
                "SELECT security_id, first_oi FROM oi_log WHERE trading_date=?", (day.isoformat(),))}
            if prev:
                refs.update({sid: oi for sid, oi in db.execute(
                    "SELECT security_id, last_oi FROM oi_log WHERE trading_date=?", (prev,))})
            return refs

    def prune(self, keep_days: int = 45) -> None:
        cut = (datetime.now(IST).date() - timedelta(days=keep_days)).isoformat()
        with self._db() as db:
            for table in ("scores", "universe", "picks", "oi_log"):
                db.execute(f"DELETE FROM {table} WHERE trading_date<?", (cut,))


def read_screener(path: Path, symbol: str | None = None) -> dict[str, Any]:
    """Dashboard side: the latest scan, today's picks and status (read-only)."""
    path = Path(path)
    if not path.exists():
        return {"ok": True, "available": False, "rows": [], "picks": [], "status": {}}
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    try:
        status = {}
        for key, value, updated in db.execute("SELECT key, value, updated_at FROM status"):
            parsed = json.loads(value)
            status[key] = dict(parsed, updated_at=updated) if isinstance(parsed, dict) else parsed
        last = db.execute("SELECT trading_date, max(ts) FROM scores WHERE trading_date=(SELECT max(trading_date) FROM scores)").fetchone()
        day, ts = (last or (None, None))
        rows = [json.loads(d) for (d,) in db.execute(
            "SELECT data FROM scores WHERE trading_date=? AND ts=? ORDER BY abs(score) DESC", (day, ts))] if ts else []
        picks = [dict(json.loads(d), first_at=f) for f, d in db.execute(
            "SELECT first_at, data FROM picks WHERE trading_date=? ORDER BY first_at", (day,))] if day else []
        history = []
        if symbol and day:
            history = [dict(json.loads(d), ts=t) for t, d in db.execute(
                "SELECT ts, data FROM scores WHERE trading_date=? AND symbol=? ORDER BY ts", (day, symbol))]
        return {"ok": True, "available": True, "trading_date": day, "scan_at": ts, "rows": rows,
                "picks": picks, "status": status, "history": history,
                "rules": {"weights": WEIGHTS, "pick_score": PICK_SCORE, "agree_min": AGREE_MIN,
                          "max_spread_pct": MAX_SPREAD_PCT, "min_option_lots": MIN_OPTION_LOTS,
                          "universe": UNIVERSE_SIZE, "scan_second": SCAN_SECOND}}
    finally:
        db.close()


# ---------------------------------------------------------------- service
class Screener:
    def __init__(self, settings, store: ScreenerStore, *, http: Any = requests, sleep: Callable = time_module.sleep,
                 clock: Callable[[], datetime] | None = None):
        self.settings, self.store, self.http, self.sleep = settings, store, http, sleep
        self.clock = clock or (lambda: datetime.now(IST))
        self.token_path = Path(settings.state_database).parent / "dhan_access_token"
        self._token, self._token_mtime = getattr(settings, "access_token", "") or "", None
        self.stocks: dict[str, StockState] = {}
        self.prepared_for: date | None = None
        self.last_scan_minute: datetime | None = None
        self.events: dict[str, str] = {}

    # -- Dhan access (its own session: no shared pacing with the trading process)
    def _token_now(self) -> str:
        try:
            mtime = self.token_path.stat().st_mtime
            if mtime != self._token_mtime:
                token = self.token_path.read_text(encoding="utf-8").strip()
                if len(token) >= 20:
                    self._token, self._token_mtime = token, mtime
        except OSError:
            pass
        return self._token

    def _dhan(self, method: str, path: str, payload: dict | None = None, timeout: float = 15) -> Any:
        headers = {"access-token": self._token_now(), "client-id": self.settings.client_id,
                   "Accept": "application/json", "Content-Type": "application/json"}
        url = f"{self.settings.api_base_url}{path}"
        for attempt in range(2):
            resp = self.http.request(method, url, headers=headers, json=payload, timeout=timeout)
            if resp.status_code == 429 and attempt == 0:
                self.sleep(2.0)
                continue
            if resp.status_code >= 400:
                raise RuntimeError(f"Dhan {path} returned {resp.status_code}")
            return resp.json() if method != "GET" or "json" in resp.headers.get("content-type", "") else resp.text
        raise RuntimeError(f"Dhan {path} stayed rate limited")

    def quote(self, by_segment: dict[str, list[str]]) -> dict[str, dict[str, dict]]:
        payload = {seg: [int(x) for x in ids] for seg, ids in by_segment.items() if ids}
        if sum(len(v) for v in payload.values()) > QUOTE_LIMIT:
            raise ValueError("quote request over 1000 instruments")
        body = self._dhan("POST", "/marketfeed/quote", payload)
        data = body.get("data", {}) if isinstance(body, dict) else {}
        return {seg: {str(k): v for k, v in (rows or {}).items()} for seg, rows in data.items()}

    # -- daily preparation
    def fetch_events(self, today: date) -> tuple[dict[str, str], str]:
        manual = Path(self.settings.state_database).parent / "screener_events.txt"
        events: dict[str, str] = {}
        source = "NSE event calendar"
        try:
            d = today.strftime("%d-%m-%Y")
            resp = self.http.get(NSE_EVENTS_URL, params={"index": "equities", "from_date": d, "to_date": d},
                                 headers=BROWSER_HEADERS, timeout=15)
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code}")
            events = parse_events(resp.json(), today)
        except Exception as exc:  # the manual list still applies
            source = f"NSE event calendar unavailable ({exc}); manual list only"
        try:
            for line in manual.read_text(encoding="utf-8").splitlines():
                parts = line.strip().split(None, 1)
                if parts and not parts[0].startswith("#"):
                    events.setdefault(parts[0].upper(), parts[1] if len(parts) > 1 else "manual skip")
        except OSError:
            pass
        return events, source

    def prepare(self, now: datetime) -> None:
        today = now.date()
        text = self._dhan("GET", "/instrument/NSE_FNO", timeout=60)
        futures, _ = parse_fno(text if isinstance(text, str) else "")
        chosen = {u: next((r for r in rows if r["expiry"] == pick_expiry((x["expiry"] for x in rows), today)), None)
                  for u, rows in futures.items()}
        fut_ids = [r["security_id"] for r in chosen.values() if r]
        quotes: dict[str, dict] = {}
        for i in range(0, len(fut_ids), QUOTE_LIMIT):
            quotes.update(self.quote({"NSE_FNO": fut_ids[i:i + QUOTE_LIMIT]}).get("NSE_FNO", {}))
            self.sleep(1.1)
        universe = rank_universe(futures, quotes, today)
        _, options = parse_fno(text, {u["underlying"] for u in universe})
        del text
        refs = self.store.oi_refs(today)
        stocks: dict[str, StockState] = {}
        rows_out = []
        for u in universe:
            under = u["underlying"]
            q = quotes.get(u["security_id"], {})
            reference = _f(q.get("last_price")) or _f((q.get("ohlc") or {}).get("close")) or 0.0
            expiry = pick_expiry((o["expiry"] for o in options.get(under, [])), today)
            ladder = build_ladder(options.get(under, []), expiry, reference) if expiry else []
            st = StockState(symbol=under, rank=u["rank"], fut=u, eq_id=u["underlying_id"], expiry=expiry or u["expiry"],
                            ladder=ladder, oi_ref=refs.get(u["security_id"]))
            st.opt_oi_ref = {r[s]["security_id"]: refs[r[s]["security_id"]] for r in ladder for s in ("CE", "PE")
                             if r[s]["security_id"] in refs}
            stocks[under] = st
            rows_out.append({"symbol": under, "rank": u["rank"], "fut_id": u["security_id"], "eq_id": u["underlying_id"],
                             "lot": u["lot"], "expiry": st.expiry, "oi_value_cr": round(u["oi_value"] / 1e7),
                             "ladder": [r["strike"] for r in ladder]})
        if now.time() < HISTORY_UNTIL:        # history only before the session; never during it
            for st in stocks.values():
                st.curve = self._volume_curve(st.eq_id, now)
                self.sleep(1.5)
        self.events, source = self.fetch_events(today)
        self.stocks, self.prepared_for = stocks, today
        self.store.save_universe(today, rows_out)
        self.store.prune()
        self.store.set_status("prepare", {"ok": True, "at": now.isoformat(), "universe": len(stocks),
                                          "with_volume_baseline": sum(1 for s in stocks.values() if s.curve),
                                          "events": self.events, "events_source": source,
                                          "fno_stocks": len(futures)})
        LOG.info("screener prepared: %d stocks, %d events", len(stocks), len(self.events))

    def _volume_curve(self, eq_id: str, now: datetime) -> list[float]:
        start = (now - timedelta(days=35)).strftime("%Y-%m-%d 09:00:00")
        end = (now - timedelta(days=1)).strftime("%Y-%m-%d 15:30:00")
        try:
            body = self._dhan("POST", "/charts/intraday", {
                "securityId": eq_id, "exchangeSegment": "NSE_EQ", "instrument": "EQUITY", "interval": "15",
                "oi": False, "fromDate": start, "toDate": end})
        except Exception as exc:
            LOG.warning("screener volume history failed for %s: %s", eq_id, exc)
            return []
        raw = body.get("data", body) if isinstance(body, dict) else {}
        stamps, volumes = raw.get("timestamp") or [], raw.get("volume") or []
        return volume_curve([(datetime.fromtimestamp(float(t), IST), float(v)) for t, v in zip(stamps, volumes)])

    # -- scanning
    def scan(self, now: datetime) -> list[dict]:
        fno: list[str] = []
        for st in self.stocks.values():
            fno.append(st.fut["security_id"])
            fno += [r[s]["security_id"] for r in st.ladder for s in ("CE", "PE")]
        started = time_module.monotonic()
        quotes = self.quote({"NSE_FNO": fno, "NSE_EQ": [s.eq_id for s in self.stocks.values()], "IDX_I": ["13"]})
        elapsed = time_module.monotonic() - started
        nifty = quotes.get("IDX_I", {}).get("13")
        stamps = [q.get("last_trade_time") for q in [nifty or {}] + list(quotes.get("NSE_FNO", {}).values())[:60]]
        live = any(_fresh(stamp, now) for stamp in stamps)
        if not live:
            self.store.set_status("scan", {"ok": True, "at": now.isoformat(), "market": "closed",
                                           "detail": "Nifty is not trading (holiday or outside the session)"})
            return []
        results = [evaluate(st, quotes, nifty, now, self.events.get(st.symbol)) for st in self.stocks.values()]
        new = self.store.save_scan(now.date(), now, results)
        fno_q = quotes.get("NSE_FNO", {})
        self.store.save_oi(now.date(), {sid: _f(q.get("oi")) for sid, q in fno_q.items() if _f(q.get("oi")) is not None})
        self.store.set_status("scan", {"ok": True, "at": now.isoformat(), "market": "open",
                                       "instruments": len(fno) + len(self.stocks) + 1, "seconds": round(elapsed, 2),
                                       "scored": sum(1 for r in results if "score" in r), "picks_new": len(new)})
        return results

    def tick(self) -> None:
        """One pass of the schedule; called about once a second."""
        now = self.clock()
        if now.weekday() >= 5:
            return
        t = now.time()
        if self.prepared_for != now.date() and t >= PREP_AT and t < SCAN_UNTIL:
            try:
                self.prepare(now)
            except Exception as exc:
                LOG.exception("screener prepare failed")
                self.store.set_status("prepare", {"ok": False, "at": now.isoformat(), "error": str(exc)})
                self.prepared_for = None
                self.sleep(60)
            return
        if not self.stocks or not (SCAN_FROM <= t < SCAN_UNTIL) or now.second < SCAN_SECOND:
            return
        minute = now.replace(second=0, microsecond=0)
        if self.last_scan_minute == minute:
            return
        self.last_scan_minute = minute
        try:
            self.scan(now)
        except Exception as exc:
            LOG.warning("screener scan failed: %s", exc)
            self.store.set_status("scan", {"ok": False, "at": now.isoformat(), "error": str(exc)})

    def run_forever(self) -> None:
        LOG.info("screener started (display only; no orders)")
        self.store.set_status("service", {"started_at": self.clock().isoformat(), "phase": 1})
        while True:
            try:
                self.tick()
            except Exception:
                LOG.exception("screener tick failed")
            self.sleep(1.0)


def main(config: str) -> None:
    from .config import load_settings
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = load_settings(config, mode="paper")
    store = ScreenerStore(Path(settings.state_database).parent / "screener.sqlite3")
    Screener(settings, store).run_forever()
