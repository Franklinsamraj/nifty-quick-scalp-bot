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

**Supertrend strategy (paper).** The screener also runs N2's staged Supertrend (21,1)
entry on every stock (``screener_st``): stock 15m, 5m and 3m aligned, then the ATM CE/PE
pair on 1m. Its 1-minute candles come from the screener's **own** Dhan market-data
WebSocket (ticker mode, the 40 stocks and their strike ladders), never the bot's. Warm-up
history (1m) is fetched one call at a time, at least ``WARM_GAP`` seconds apart and,
during the session, only at seconds 10-29 and 40-57, away from the bot's +3/+6 s checks
and the scan. Every minute's state and every paper trade are saved, so a day can be
replayed; ``rebuild`` recreates a past day from Dhan history.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import math
import sqlite3
import struct
import threading
import time as time_module
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable

import requests

from .marketdata import MinuteCandleBuilder
from .models import Tick

from .record import estimate_costs
from .screener_st import (OPTION_WARMUP_BARS, RULES as ST_RULES, ExitConfig, StockSt, TrendBook, atm_strikes_used,
                          bar_rows, capital_free, history_rows, step_order,
                          mkey, replay_day, summary as st_summary)

from zoneinfo import ZoneInfo

LOG = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

UNIVERSE_SIZE: int | None = None  # every F&O stock with a quoted future (was the 40 most liquid)
CANDIDATE_SCORE = 40              # stocks reaching this |score| keep their bars for the simulator
LADDER = 4                      # strikes each side of the opening ATM, fixed for the day
FLOW_STRIKES = 2                # ATM ±2 for options flow
ROLL_DAYS = 3                   # within this many days of expiry, use the next month
SCAN_SECOND = 35
PREP_AT, HISTORY_UNTIL = time(8, 15), time(9, 10)   # early: warm-up for every F&O stock
QUIET_FROM, SCAN_FROM, SCAN_UNTIL = time(9, 15), time(9, 17), time(15, 30)
OR_END = time(9, 30)
WEIGHTS = {"oi": 0.25, "rvol": 0.20, "flow": 0.20, "structure": 0.15, "rs": 0.10, "book": 0.10}
PICK_SCORE, AGREE_MIN, COMPONENT_MIN = 60, 4, 0.15
MAX_SPREAD_PCT, MIN_OPTION_LOTS = 1.0, 10
EVENT_WORDS = ("result", "buyback", "bonus", "split", "merger", "demerger", "fund raising",
               "dividend", "rights")
QUOTE_LIMIT = 1000
ST_SECOND = 3                   # the Supertrend check runs at +3 s, like N2
ST_CONFIG_FILE = "screener_st_config.json"   # exit settings applied from the simulator
ST_FROM, ST_UNTIL = time(9, 16), time(15, 31)
WARM_GAP = 1.5                  # seconds between warm-up history calls
EQ_WARM_DAYS, OPTION_WARM_DAYS = 5, 4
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
                  size: int | None = UNIVERSE_SIZE) -> list[dict]:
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
    return [dict(r, rank=i + 1) for i, r in enumerate(ranked[:size] if size else ranked)]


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


@dataclass
class PickCriteria:
    """The smart-money pick gates, adjustable in the simulator (defaults are the live screener's)."""
    pick_score: float = PICK_SCORE
    agree_min: int = AGREE_MIN
    component_min: float = COMPONENT_MIN
    max_spread_pct: float = MAX_SPREAD_PCT
    min_option_lots: int = MIN_OPTION_LOTS
    skip_events: bool = True
    weights: dict = field(default_factory=lambda: dict(WEIGHTS))

    @classmethod
    def from_dict(cls, raw: dict | None) -> "PickCriteria":
        raw = dict(raw or {})
        unknown = set(raw) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError("unknown pick criteria: " + ", ".join(sorted(unknown)))
        weights = dict(WEIGHTS)
        for key, value in dict(raw.pop("weights", None) or {}).items():
            if key not in WEIGHTS:
                raise ValueError(f"unknown weight {key}")
            weights[key] = float(value)
            if not 0 <= weights[key] <= 1:
                raise ValueError("each weight must be 0 to 1")
        crit = cls(**raw, weights=weights)
        crit.pick_score, crit.agree_min = float(crit.pick_score), int(crit.agree_min)
        crit.component_min, crit.max_spread_pct = float(crit.component_min), float(crit.max_spread_pct)
        crit.min_option_lots, crit.skip_events = int(crit.min_option_lots), bool(crit.skip_events)
        if not 1 <= crit.pick_score <= 100:
            raise ValueError("pick score must be 1 to 100")
        if not 0 <= crit.agree_min <= 6:
            raise ValueError("agreeing components must be 0 to 6")
        if not 0 <= crit.component_min <= 1:
            raise ValueError("component strength must be 0 to 1")
        if crit.max_spread_pct <= 0 or crit.min_option_lots < 0:
            raise ValueError("spread must be above 0 and lots traded 0 or more")
        if sum(weights.values()) <= 0:
            raise ValueError("at least one weight must be above 0")
        return crit

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


def repick(row: dict, crit: PickCriteria) -> str | None:
    """The direction a saved scan row is a pick in under ``crit`` (None if it is not one)."""
    comps = row.get("components")
    if not isinstance(comps, dict):
        return None
    score = round(100 * sum(crit.weights.get(k, 0.0) * float(comps.get(k) or 0.0) for k in WEIGHTS))
    direction = "CE" if score >= crit.pick_score else "PE" if score <= -crit.pick_score else None
    if direction is None or (crit.skip_events and row.get("event")):
        return None
    agree = sum(1 for k in WEIGHTS if abs(float(comps.get(k) or 0.0)) >= crit.component_min
                and sign(float(comps.get(k) or 0.0)) == sign(score))
    contract = row.get("contract") or {}
    if agree < crit.agree_min or contract.get("side") != direction:   # no saved quote for the other side
        return None
    spread, lots = contract.get("spread_pct"), contract.get("lots_traded") or 0
    if spread is None or spread > crit.max_spread_pct or lots < crit.min_option_lots:
        return None
    return direction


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
    reference: float | None = None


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
CREATE TABLE IF NOT EXISTS st_states (trading_date TEXT, ts TEXT, symbol TEXT, data TEXT,
  PRIMARY KEY (trading_date, ts, symbol));
CREATE TABLE IF NOT EXISTS st_bars (trading_date TEXT, key TEXT, minute INTEGER, o REAL, h REAL, l REAL,
  c REAL, PRIMARY KEY (trading_date, key, minute));
CREATE TABLE IF NOT EXISTS st_meta (trading_date TEXT, symbol TEXT, data TEXT, PRIMARY KEY (trading_date, symbol));
CREATE TABLE IF NOT EXISTS st_trades (trading_date TEXT, symbol TEXT, entry_at TEXT, side TEXT, exit_at TEXT,
  pnl REAL, source TEXT, data TEXT, PRIMARY KEY (trading_date, symbol, entry_at));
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

    def save_st(self, day: date, ts: str, states: list[dict], events: list[dict], source: str = "live") -> None:
        """One minute of Supertrend states, and the paper entries/exits it made."""
        with self._db() as db:
            db.executemany("INSERT OR REPLACE INTO st_states VALUES (?,?,?,?)",
                           [(day.isoformat(), ts, s["symbol"], json.dumps(s, default=str)) for s in states])
            for ev in events:
                if ev["type"] in ("entry", "partial", "exit"):
                    self._put_trade(db, day, {k: v for k, v in ev.items() if k != "type"}, source)

    @staticmethod
    def _put_trade(db: sqlite3.Connection, day: date, trade: dict, source: str) -> None:
        row = db.execute("SELECT data FROM st_trades WHERE trading_date=? AND symbol=? AND entry_at=?",
                         (day.isoformat(), trade["symbol"], trade["entry_at"])).fetchone()
        merged = dict(json.loads(row[0]) if row else {}, **trade)
        db.execute("INSERT OR REPLACE INTO st_trades VALUES (?,?,?,?,?,?,?,?)",
                   (day.isoformat(), merged["symbol"], merged["entry_at"], merged["side"], merged.get("exit_at"),
                    merged.get("pnl"), source, json.dumps(merged, default=str)))

    def replace_st_day(self, day: date, frames: list[tuple[str, list[dict]]], trades: list[dict], source: str) -> None:
        """A rebuilt day replaces whatever Supertrend rows that day had."""
        with self._db() as db:
            db.execute("DELETE FROM st_states WHERE trading_date=?", (day.isoformat(),))
            db.execute("DELETE FROM st_trades WHERE trading_date=?", (day.isoformat(),))
            db.execute("DELETE FROM st_bars WHERE trading_date=?", (day.isoformat(),))
            db.execute("DELETE FROM st_meta WHERE trading_date=?", (day.isoformat(),))
            db.executemany("INSERT INTO st_states VALUES (?,?,?,?)",
                           [(day.isoformat(), ts, s["symbol"], json.dumps(dict(s, source=source), default=str))
                            for ts, states in frames for s in states])
            for trade in trades:
                self._put_trade(db, day, trade, source)

    def save_st_bars(self, day: date, key: str, rows: list[tuple]) -> None:
        """1-minute bars (minute epoch, o, h, l, c) of a picked stock or its options, for the simulator."""
        if rows:
            with self._db() as db:
                db.executemany("INSERT OR REPLACE INTO st_bars VALUES (?,?,?,?,?,?,?)",
                               [(day.isoformat(), key, *row) for row in rows])

    def save_st_bars_many(self, day: date, rows: list[tuple]) -> None:
        """(key, minute, o, h, l, c) rows for any keys, in one transaction."""
        if rows:
            with self._db() as db:
                db.executemany("INSERT OR REPLACE INTO st_bars VALUES (?,?,?,?,?,?,?)",
                               [(day.isoformat(), *row) for row in rows])

    def candidates(self, day: date, min_score: float) -> set[str]:
        """Stocks whose |score| reached ``min_score`` at some scan of the day, or that were picked."""
        with self._db() as db:
            return {s for (s,) in db.execute(
                "SELECT DISTINCT symbol FROM scores WHERE trading_date=? AND (abs(score)>=? OR pick=1)",
                (day.isoformat(), min_score))}

    def save_st_meta(self, day: date, symbol: str, meta: dict) -> None:
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO st_meta VALUES (?,?,?)", (day.isoformat(), symbol, json.dumps(meta, default=str)))

    def sim_data(self, day: date, symbols: set[str] | None = None) -> tuple[dict[str, dict], dict[str, list[tuple]]]:
        """The simulator's inputs: {symbol: meta} and {key: [(minute, o, h, l, c)]}, for ``symbols``
        only when given (the simulator loads just the picked stocks, to stay small)."""
        with self._db() as db:
            metas = {s: json.loads(d) for s, d in db.execute(
                "SELECT symbol, data FROM st_meta WHERE trading_date=?", (day.isoformat(),))
                     if symbols is None or s in symbols}
            keys = []
            for m in metas.values():
                keys.append(m["eq_key"])
                keys += [f"FNO:{r[s]['security_id']}" for r in m["ladder"] for s in ("CE", "PE") if r.get(s)]
            bars: dict[str, list[tuple]] = {}
            for i in range(0, len(keys), 500):
                part = keys[i:i + 500]
                for key, minute, o, h, l, c in db.execute(
                        f"SELECT key, minute, o, h, l, c FROM st_bars WHERE trading_date=? AND key IN ({','.join('?' * len(part))}) "
                        "ORDER BY key, minute", (day.isoformat(), *part)):
                    bars.setdefault(key, []).append((minute, o, h, l, c))
            return metas, bars

    def st_trades(self, day: date) -> list[dict]:
        with self._db() as db:
            return [json.loads(d) for (d,) in db.execute(
                "SELECT data FROM st_trades WHERE trading_date=? ORDER BY entry_at", (day.isoformat(),))]

    def open_st_trades(self, day: date) -> list[dict]:
        with self._db() as db:
            return [json.loads(d) for (d,) in db.execute(
                "SELECT data FROM st_trades WHERE trading_date=? AND exit_at IS NULL", (day.isoformat(),))]

    def picked_now_lookup(self, day: date):
        """(symbol, minute) -> the directions the stock passed every pick gate in at the latest scan before it."""
        from bisect import bisect_right
        scans: dict[str, tuple[list[int], list[set]]] = {}
        with self._db() as db:
            for ts, symbol, pick, direction in db.execute(
                    "SELECT ts, symbol, pick, direction FROM scores WHERE trading_date=? ORDER BY ts", (day.isoformat(),)):
                minutes, sides = scans.setdefault(symbol, ([], []))
                minutes.append(mkey(datetime.fromisoformat(ts)))
                sides.append({direction} if pick and direction else set())

        def lookup(symbol: str, at: int) -> set[str]:
            minutes, sides = scans.get(symbol, ([], []))
            i = bisect_right(minutes, at - 1) - 1
            return sides[i] if i >= 0 else set()
        return lookup

    def pick_timeline(self, day: date, crit: PickCriteria | None = None):
        """({symbol: {direction: first pick minute}}, (symbol, minute) -> directions picked now).

        ``crit`` None uses the picks the screener made; criteria re-derive them from the saved scans.
        """
        if crit is None:
            return self.pick_minutes(day), self.picked_now_lookup(day)
        from bisect import bisect_right
        first: dict[str, dict[str, int]] = {}
        scans: dict[str, tuple[list[int], list[set]]] = {}
        with self._db() as db:
            for ts, symbol, data in db.execute(
                    "SELECT ts, symbol, data FROM scores WHERE trading_date=? ORDER BY ts", (day.isoformat(),)):
                minute = mkey(datetime.fromisoformat(ts))
                side = repick(json.loads(data), crit)
                minutes, sides = scans.setdefault(symbol, ([], []))
                minutes.append(minute)
                sides.append({side} if side else set())
                if side:
                    first.setdefault(symbol, {}).setdefault(side, minute)

        def lookup(symbol: str, at: int) -> set[str]:
            minutes, sides = scans.get(symbol, ([], []))
            i = bisect_right(minutes, at - 1) - 1
            return sides[i] if i >= 0 else set()
        return first, lookup

    def pick_minutes(self, day: date) -> dict[str, dict[str, int]]:
        """{symbol: {direction: minute of the first pick}} for a day."""
        with self._db() as db:
            out: dict[str, dict[str, int]] = {}
            for symbol, direction, first_at in db.execute(
                    "SELECT symbol, direction, first_at FROM picks WHERE trading_date=?", (day.isoformat(),)):
                if direction in ("CE", "PE"):
                    out.setdefault(symbol, {})[direction] = mkey(datetime.fromisoformat(first_at))
            return out

    def universe_rows(self, day: date | None = None) -> tuple[str | None, list[dict]]:
        """The universe saved for ``day``, else the latest one saved: (its date, rows by rank)."""
        with self._db() as db:
            found = day and db.execute("SELECT 1 FROM universe WHERE trading_date=? LIMIT 1",
                                       (day.isoformat(),)).fetchone()
            which = day.isoformat() if found else db.execute("SELECT max(trading_date) FROM universe").fetchone()[0]
            return which, [json.loads(d) for (d,) in db.execute(
                "SELECT data FROM universe WHERE trading_date=? ORDER BY rank", (which,))] if which else []

    def prune(self, keep_days: int = 20, keep_st_days: int = 10) -> None:
        today = datetime.now(IST).date()
        cut = (today - timedelta(days=keep_days)).isoformat()
        with self._db() as db:
            for table in ("scores", "universe", "picks", "oi_log", "st_trades"):
                db.execute(f"DELETE FROM {table} WHERE trading_date<?", (cut,))
            for table in ("st_states", "st_bars", "st_meta"):
                db.execute(f"DELETE FROM {table} WHERE trading_date<?", ((today - timedelta(days=keep_st_days)).isoformat(),))


def _next_minute(at: str) -> str:
    hh, mm = (int(x) for x in at.split(":"))
    total = hh * 60 + mm + 1
    return f"{total // 60:02d}:{total % 60:02d}"


def read_screener(path: Path, symbol: str | None = None, day: str | None = None,
                  at: str | None = None) -> dict[str, Any]:
    """Dashboard side (read-only): one day's scan, picks and Supertrend state as of a minute.

    ``day`` defaults to the latest day saved and ``at`` (HH:MM) to its latest minute, so the
    defaults are the live view; any earlier minute replays what the screener showed then.
    """
    path = Path(path)
    empty = {"ok": True, "available": False, "rows": [], "picks": [], "status": {}, "days": [], "timeline": [],
             "st": {"rows": [], "trades": [], "summary": st_summary([]), "rules": ST_RULES}}
    if day is not None:
        date.fromisoformat(day)                 # ValueError for a bad date
    if at is not None and not (len(at) == 5 and at[2] == ":" and at.replace(":", "").isdigit()
                               and int(at[:2]) < 24 and int(at[3:]) < 60):
        raise ValueError("at must be HH:MM")
    if not path.exists():
        return empty
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    try:
        status = {}
        for key, value, updated in db.execute("SELECT key, value, updated_at FROM status"):
            parsed = json.loads(value)
            status[key] = dict(parsed, updated_at=updated) if isinstance(parsed, dict) else parsed
        has_st = db.execute("SELECT name FROM sqlite_master WHERE name='st_states'").fetchone() is not None
        days = [d for (d,) in db.execute(
            "SELECT trading_date FROM scores GROUP BY trading_date" +
            (" UNION SELECT trading_date FROM st_states GROUP BY trading_date" if has_st else "") +
            " ORDER BY 1 DESC LIMIT 10")]
        if not days:
            return dict(empty, available=True, status=status)
        day = day or days[0]
        minutes = {m for (m,) in db.execute("SELECT DISTINCT substr(ts, 12, 5) FROM scores WHERE trading_date=?", (day,))}
        if has_st:
            minutes |= {m for (m,) in db.execute(
                "SELECT DISTINCT substr(ts, 12, 5) FROM st_states WHERE trading_date=?", (day,))}
        timeline = sorted(minutes)
        live = at is None
        at = at or (timeline[-1] if timeline else "15:30")
        bound = f"{day}T{_next_minute(at)}"
        ts = db.execute("SELECT max(ts) FROM scores WHERE trading_date=? AND ts<?", (day, bound)).fetchone()[0]
        rows = [json.loads(d) for (d,) in db.execute(
            "SELECT data FROM scores WHERE trading_date=? AND ts=? ORDER BY abs(score) DESC", (day, ts))] if ts else []
        picks = [dict(json.loads(d), first_at=f) for f, d in db.execute(
            "SELECT first_at, data FROM picks WHERE trading_date=? AND first_at<? ORDER BY first_at", (day, bound))]
        history = []
        if symbol:
            history = [dict(json.loads(d), ts=t) for t, d in db.execute(
                "SELECT ts, data FROM scores WHERE trading_date=? AND symbol=? AND ts<? ORDER BY ts", (day, symbol, bound))]
        st = {"rows": [], "trades": [], "at": None, "source": None}
        if has_st:
            st_ts = db.execute("SELECT max(ts) FROM st_states WHERE trading_date=? AND ts<?", (day, bound)).fetchone()[0]
            st["at"] = st_ts
            st["rows"] = [json.loads(d) for (d,) in db.execute(
                "SELECT data FROM st_states WHERE trading_date=? AND ts=? ORDER BY symbol", (day, st_ts))] if st_ts else []
            marks = {r["symbol"]: (r.get("pos") or {}).get("mark") for r in st["rows"]}
            for source, d in db.execute("SELECT source, data FROM st_trades WHERE trading_date=? AND entry_at<? "
                                        "ORDER BY entry_at", (day, bound)):
                trade = json.loads(d)
                st["source"] = source
                if trade.get("exit_at") and trade["exit_at"] >= bound:        # still open at this minute
                    trade = {k: v for k, v in trade.items() if k not in ("exit_at", "exit", "reason", "pts", "charges", "pnl")}
                if not trade.get("exit_at"):
                    trade["mark"] = marks.get(trade["symbol"])
                st["trades"].append(trade)
            if st["source"] is None and st["rows"]:
                st["source"] = st["rows"][0].get("source", "live")
        st["summary"] = st_summary(st["trades"])
        st["rules"] = ST_RULES
        return {"ok": True, "available": True, "trading_date": day, "scan_at": ts, "rows": rows,
                "picks": picks, "status": status, "history": history, "days": days, "timeline": timeline,
                "at": at, "live": live and day == days[0], "st": st,
                "rules": {"weights": WEIGHTS, "pick_score": PICK_SCORE, "agree_min": AGREE_MIN,
                          "max_spread_pct": MAX_SPREAD_PCT, "min_option_lots": MIN_OPTION_LOTS,
                          "universe": UNIVERSE_SIZE or "all", "candidate_score": CANDIDATE_SCORE,
                          "scan_second": SCAN_SECOND}}
    finally:
        db.close()


# ---------------------------------------------------------------- the screener's own market feed
SEGMENT_KEYS = {0: "IDX", 1: "EQ", 2: "FNO", 8: "BFNO"}


def parse_ticker_packets(data: bytes) -> list[tuple[str, datetime, float]]:
    """Dhan ticker packets (code 2) as (segment-qualified key, last trade time, price)."""
    from .marketdata import _parse_dhan_epoch
    out = []
    offset = 0
    while offset + 8 <= len(data):
        code, length = data[offset], struct.unpack_from("<H", data, offset + 1)[0]
        if length < 8 or offset + length > len(data):
            break
        if code == 2 and length >= 16:
            segment = SEGMENT_KEYS.get(data[offset + 3])
            sid = struct.unpack_from("<I", data, offset + 4)[0]
            price = float(struct.unpack_from("<f", data, offset + 8)[0])
            epoch = struct.unpack_from("<I", data, offset + 12)[0]
            if segment and math.isfinite(price) and price > 0:
                out.append((f"{segment}:{sid}", _parse_dhan_epoch(epoch), price))
        offset += length
    return out


class NullFeed:
    """No market data (tests, one-off rebuilds)."""
    connected, connected_at, error = False, None, None

    def replace(self, instruments) -> None:
        self.instruments = list(instruments)

    def start(self) -> None:
        pass

    def reconnect(self) -> None:
        pass


class ScreenerFeed:
    """The screener's own reconnecting Dhan market-data WebSocket, in ticker mode.

    Its thread only appends (key, time, price) to the screener's deque; it shares nothing
    with the trading process. Subscriptions go 100 instruments per message (Dhan's limit).
    """

    def __init__(self, url: Callable[[], str], on_tick: Callable[[tuple], None]):
        self.url, self.on_tick = url, on_tick
        self.instruments: list[tuple[str, str]] = []
        self.connected, self.connected_at, self.last_tick_at, self.error = False, None, None, None
        self._socket = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def replace(self, instruments: list[tuple[str, str]]) -> None:
        self.instruments = list(instruments)
        self.reconnect()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="screener-feed", daemon=True)
        self._thread.start()

    def reconnect(self) -> None:
        socket = self._socket
        if socket is not None:
            try:
                socket.close()
            except Exception:
                pass

    def stop(self) -> None:
        self._stop.set()
        self.reconnect()

    def _run(self) -> None:
        import websocket
        delay = 2.0
        while not self._stop.is_set():
            if not self.instruments:
                if self._stop.wait(5):
                    break
                continue

            def opened(ws):
                self.connected, self.connected_at, self.error = True, datetime.now(IST), None
                items = list(self.instruments)
                for i in range(0, len(items), 100):
                    chunk = items[i:i + 100]
                    ws.send(json.dumps({"RequestCode": 15, "InstrumentCount": len(chunk),
                                        "InstrumentList": [{"ExchangeSegment": seg, "SecurityId": sid}
                                                           for seg, sid in chunk]}))

            def message(_ws, data):
                nonlocal delay
                if isinstance(data, (bytes, bytearray)):
                    ticks = parse_ticker_packets(bytes(data))
                    if ticks:
                        delay, self.last_tick_at = 2.0, time_module.time()
                    for tick in ticks:
                        self.on_tick(tick)

            def failed(_ws, error):
                nonlocal delay
                self.error = str(error)
                if "429" in self.error:
                    delay = max(delay, 60.0)

            def closed(_ws, *_args):
                self.connected = False

            app = websocket.WebSocketApp(self.url(), on_open=opened, on_message=message, on_error=failed,
                                         on_close=closed)
            self._socket = app
            try:
                app.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as exc:  # pragma: no cover - network boundary
                self.error = str(exc)
            self.connected = False
            if self._stop.wait(delay):
                break
            delay = min(300.0, delay * 2)


# ---------------------------------------------------------------- service
class Screener:
    def __init__(self, settings, store: ScreenerStore, *, http: Any = requests, sleep: Callable = time_module.sleep,
                 clock: Callable[[], datetime] | None = None, feed_factory: Callable | None = None,
                 monotonic: Callable[[], float] = time_module.monotonic):
        self.settings, self.store, self.http, self.sleep = settings, store, http, sleep
        self.clock = clock or (lambda: datetime.now(IST))
        self.monotonic = monotonic
        # Supertrend strategy (paper): 1m bars from the screener's own feed plus warm-up history
        self.book = TrendBook()
        self.trackers: dict[str, StockSt] = {}
        self.picked: dict[str, dict[str, int]] = {}
        self.pick_now: dict[str, set[str]] = {}       # directions each stock passes the pick gates in, latest scan
        self.sim_stocks: set[str] = set()              # candidates (near-picks) whose bars are saved
        self.sim_keys: dict[str, int] = {}             # picked stocks' bars saved for the simulator: key -> last minute
        self.skipped_today = 0
        self.ticks: deque = deque()
        self.builder = MinuteCandleBuilder()
        self.ltp: dict[str, float] = {}
        self.warm_queue: list[tuple[str, str]] = []
        self.warmed: set[str] = set()
        self._warm_failures: dict[str, int] = {}
        self._last_warm = -1e9
        self.last_st_minute: datetime | None = None
        self._feed_token: str | None = None
        # Only the service passes a real feed (main); tests and rebuilds get an inert one.
        self.feed_factory = feed_factory or (lambda on_tick: NullFeed())
        self.feed = None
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

    def quote_many(self, by_segment: dict[str, list[str]]) -> dict[str, dict[str, dict]]:
        """Quotes for any number of instruments, in requests of at most QUOTE_LIMIT, 1.1 s apart."""
        items = [(seg, sid) for seg, ids in by_segment.items() for sid in ids]
        out: dict[str, dict[str, dict]] = {}
        for i in range(0, len(items), QUOTE_LIMIT):
            if i:
                self.sleep(1.1)
            chunk: dict[str, list[str]] = {}
            for seg, sid in items[i:i + QUOTE_LIMIT]:
                chunk.setdefault(seg, []).append(sid)
            for seg, rows in self.quote(chunk).items():
                out.setdefault(seg, {}).update(rows)
        return out

    def quote(self, by_segment: dict[str, list[str]]) -> dict[str, dict[str, dict]]:
        payload = {seg: [int(x) for x in ids] for seg, ids in by_segment.items() if ids}
        if sum(len(v) for v in payload.values()) > QUOTE_LIMIT:
            raise ValueError("quote request over 1000 instruments")
        body = self._dhan("POST", "/marketfeed/quote", payload)
        data = body.get("data", {}) if isinstance(body, dict) else {}
        return {seg: {str(k): v for k, v in (rows or {}).items()} for seg, rows in data.items()}

    def _config_path(self) -> Path:
        return Path(self.settings.state_database).parent / ST_CONFIG_FILE

    def _feed_url(self) -> str:
        from urllib.parse import quote as q
        token = self._token_now()
        self._feed_token = token
        base = getattr(self.settings, "market_feed_url", None) or "wss://api-feed.dhan.co"
        return f"{base}?version=2&token={q(token)}&clientId={q(self.settings.client_id)}&authType=2"

    def history(self, segment: str, security_id: str, start: datetime, end: datetime) -> list[tuple]:
        """1-minute bars from Dhan (fromDate is exclusive, so ask from a minute earlier)."""
        body = self._dhan("POST", "/charts/intraday", {
            "securityId": str(security_id), "exchangeSegment": segment,
            "instrument": "EQUITY" if segment == "NSE_EQ" else "OPTSTK", "interval": "1", "oi": False,
            "fromDate": (start - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"),
            "toDate": end.strftime("%Y-%m-%d %H:%M:%S")})
        return history_rows(body)

    @staticmethod
    def history_slot(now: datetime) -> bool:
        """In the session, history calls only at seconds 10-29 and 40-57: never near the bot's
        +3/+6 s checks, the Supertrend check or the scan."""
        if not (QUIET_FROM <= now.time() < SCAN_UNTIL):
            return True
        return 10 <= now.second < 30 or 40 <= now.second < 58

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
                            ladder=ladder, oi_ref=refs.get(u["security_id"]), reference=reference or None)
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
        self._st_prepare(now)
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

    # -- Supertrend strategy (paper)
    def _st_prepare(self, now: datetime) -> None:
        today = now.date()
        self.book, self.builder, self.ltp = TrendBook(), MinuteCandleBuilder(), {}
        self.ticks.clear()
        self.warmed, self._warm_failures, self.last_st_minute = set(), {}, None
        self.trackers = {sym: StockSt(sym, f"EQ:{st.eq_id}", st.ladder, st.fut["lot"]) for sym, st in self.stocks.items()}
        self.picked = self.store.pick_minutes(today)            # the smart-money pick gates the Supertrend entries
        for trade in self.store.open_st_trades(today):
            if trade.get("symbol") in self.trackers:
                self.trackers[trade["symbol"]].restore(trade)
        self.sim_keys = {}
        self.sim_stocks = set()
        for sym in self.store.candidates(today, CANDIDATE_SCORE) | set(self.picked):   # after a restart
            self._track_for_sim(today, sym)
        queue = [("EQ", st.eq_id) for st in self.stocks.values()]
        for st in self.stocks.values():          # the opening ATM pair; other strikes warm when they are chosen
            if st.ladder and st.reference:
                mid = min(range(len(st.ladder)), key=lambda i: abs(st.ladder[i]["strike"] - st.reference))
                queue += [("FNO", st.ladder[mid][s]["security_id"]) for s in ("CE", "PE")]
        for tracker in self.trackers.values():   # restored positions first
            if tracker.position:
                queue.insert(0, ("FNO", tracker.position.security_id))
        self.warm_queue = queue
        instruments = []
        for st in self.stocks.values():
            instruments.append(("NSE_EQ", st.eq_id))
            instruments += [("NSE_FNO", r[s]["security_id"]) for r in st.ladder for s in ("CE", "PE")]
        if self.feed is None:
            self.feed = self.feed_factory(self.ticks.append)
        self.feed.replace(instruments)
        self.feed.start()

    def _track_for_sim(self, day: date, symbol: str) -> None:
        """From now on, save a candidate stock's ladder and bars for the simulator (its earlier bars
        too); its option strikes follow its ATM (see st_step)."""
        st = self.stocks.get(symbol)
        if st is None or symbol in self.sim_stocks:
            return
        self.sim_stocks.add(symbol)
        self.store.save_st_meta(day, symbol, sim_meta(symbol, f"EQ:{st.eq_id}", st.fut["lot"], st.ladder))
        self.sim_keys.setdefault(f"EQ:{st.eq_id}", -1)
        tracker = self.trackers.get(symbol)
        for row in (tracker.sim_rows(tracker.atm) if tracker else []):
            self.sim_keys.setdefault(f"FNO:{row['security_id']}", -1)

    def _save_sim_bars(self, day: date, at: int) -> None:
        batch = []
        for key, last in list(self.sim_keys.items()):
            bars = self.book.bars.get(key)
            if bars is None:
                continue
            if bars.merged:                      # warm-up history arrived: save everything again
                last, bars.merged = -1, False
            rows = bar_rows(bars, last, at)
            if rows:
                batch += [(key, *row) for row in rows]
                self.sim_keys[key] = rows[-1][0]
        self.store.save_st_bars_many(day, batch)     # one transaction for every key

    def _drain_ticks(self) -> None:
        while self.ticks:
            key, stamp, price = self.ticks.popleft()
            self.ltp[key] = price
            for candle in self.builder.ingest(Tick(key, stamp, price)):
                self._add_live(candle)

    def _add_live(self, candle) -> None:
        minute = mkey(candle.timestamp)
        joined = getattr(self.feed, "connected_at", None)
        if joined is not None and minute <= mkey(joined):
            return                                 # the minute the feed (re)joined is partial
        self.book.of(candle.security_id).append(minute, candle.open, candle.high, candle.low, candle.close)

    def _warm_one(self, now: datetime) -> None:
        if not self.warm_queue or not self.history_slot(now) or self.monotonic() - self._last_warm < WARM_GAP:
            return
        segment, sid = self.warm_queue.pop(0)
        key = f"{segment}:{sid}"
        if key in self.warmed:
            return
        self._last_warm = self.monotonic()
        open_today = now.replace(hour=9, minute=15, second=0, microsecond=0)
        days = EQ_WARM_DAYS if segment == "EQ" else OPTION_WARM_DAYS
        try:
            rows = self.history("NSE_EQ" if segment == "EQ" else "NSE_FNO", sid, open_today - timedelta(days=days), now)
        except Exception as exc:
            failures = self._warm_failures[key] = self._warm_failures.get(key, 0) + 1
            LOG.warning("screener warm-up %s failed (%d): %s", key, failures, exc)
            if failures < 3:
                self.warm_queue.append((segment, sid))
            return
        current = mkey(now)
        bars = self.book.of(key)
        bars.merge(r for r in rows if r[0] < current)
        if segment == "FNO":
            bars.trim_before(mkey(open_today), OPTION_WARMUP_BARS)
        self.warmed.add(key)

    def _st_tick(self, now: datetime) -> None:
        self._drain_ticks()
        self._warm_one(now)
        if not self.trackers or now.second < ST_SECOND or not (ST_FROM <= now.time() < ST_UNTIL):
            return
        minute = now.replace(second=0, microsecond=0)
        if self.last_st_minute == minute:
            return
        self.last_st_minute = minute
        if self.feed is not None and self._feed_token is not None and self._token_now() != self._feed_token:
            self.feed.reconnect()                 # the token was renewed
        try:
            self.st_step(now, minute)
        except Exception as exc:
            LOG.exception("screener Supertrend step failed")
            self.store.set_status("st", {"ok": False, "at": now.isoformat(), "error": str(exc)})

    def st_step(self, now: datetime, minute: datetime) -> list[dict]:
        for candle in self.builder.flush(minute):
            self._add_live(candle)
        at = mkey(minute)
        feed = {"connected": bool(getattr(self.feed, "connected", False)), "error": getattr(self.feed, "error", None)}
        live = sum(1 for tr in self.trackers.values()     # stocks with a bar for the minute just closed
                   if (b := self.book.bars.get(tr.eq_key)) and (i := b.last_index_before(at)) >= 0 and b.t[i] == at - 1)
        if not live:
            self.store.set_status("st", {"ok": True, "at": now.isoformat(), "market": "waiting", "feed": feed,
                                         "warm_left": len(self.warm_queue),
                                         "detail": "no stock traded in the last minute (feed starting, or market closed)"})
            return []
        states, events = [], []
        cfg = load_st_config(self._config_path())
        for sym, tracker in self.trackers.items():
            tracker.cfg = cfg                          # new entries use the latest saved settings
        booked = sum(t.get("pnl") or 0 for t in self.store.st_trades(now.date()) if t.get("exit_at"))
        for tracker in step_order(list(self.trackers.values()), self.picked):
            sym = tracker.symbol
            open_elsewhere = sum(1 for t in self.trackers.values() if t is not tracker and t.position is not None)
            free = capital_free(cfg.capital, booked, list(self.trackers.values()))
            state, evs = tracker.step(at, self.book, self.ltp.get, self.events.get(sym), self.picked.get(sym, {}),
                                      self.pick_now.get(sym, set()), open_elsewhere, free)
            booked += sum(ev.get("pnl") or 0 for ev in evs if ev["type"] == "exit")
            states.append(state)
            events += evs
            if sym in self.sim_stocks:                        # candidates keep 1 OTM to 3 ITM, both sides
                for row in tracker.sim_rows(tracker.atm):
                    self.sim_keys.setdefault(f"FNO:{row['security_id']}", -1)
            for leg in (state.get("ce"), state.get("pe")):   # warm a newly chosen ATM pair first
                if leg and f"FNO:{leg['security_id']}" not in self.warmed and ("FNO", leg["security_id"]) not in self.warm_queue:
                    self.warm_queue.insert(0, ("FNO", leg["security_id"]))
        self.store.save_st(now.date(), now.isoformat(), states, events)
        self._save_sim_bars(now.date(), at)
        for ev in events:
            LOG.info("screener ST %s %s %s %s at %.2f%s", ev["type"], ev["symbol"], ev["side"], ev["strike"],
                     ev["exit"] if ev["type"] == "exit" else ev["entry"],
                     f" ({ev['reason']})" if ev["type"] == "exit" else "")
        self.skipped_today += sum(1 for ev in events if ev["type"] == "skipped")
        self.store.set_status("st", {"ok": True, "at": now.isoformat(), "market": "open", "feed": feed,
                                     "stocks_live": live, "warm_left": len(self.warm_queue),
                                     "open": sum(1 for t in self.trackers.values() if t.position),
                                     "max_open": cfg.max_open, "skipped": self.skipped_today, "config": cfg.to_dict(),
                                     "signals": sum(1 for s in states if s["signal"])})
        return states

    def rebuild(self, day: date) -> dict:
        """Recreate a day's Supertrend states and paper trades from Dhan 1-minute history.

        Uses the universe saved for that day, else the latest saved; replaces the day's rows.
        """
        which, universe = self.store.universe_rows(day)
        if not universe:
            raise RuntimeError("no saved universe to rebuild from; the screener must have prepared once")
        text = self._dhan("GET", "/instrument/NSE_FNO", timeout=60)
        text = text if isinstance(text, str) else ""
        futures, _ = parse_fno(text)
        symbols = [u["symbol"] for u in universe if u["symbol"] in futures]
        _, options = parse_fno(text, set(symbols))
        del text
        open_dt = datetime.combine(day, time(9, 15), IST)
        end = datetime.combine(day, time(15, 30), IST)
        book, trackers, skipped_stocks = TrendBook(), [], []
        picks = self.store.pick_minutes(day)
        # near-picks (|score| >= CANDIDATE_SCORE at a scan) and picks get option history and simulator data
        candidates = self.store.candidates(day, CANDIDATE_SCORE) | set(picks)

        def fetch(segment: str, sid: str, start: datetime) -> list[tuple]:
            while not self.history_slot(self.clock()):
                self.sleep(1.0)
            try:
                return self.history(segment, sid, start, end)
            finally:
                self.sleep(WARM_GAP)

        for sym in symbols:
            rows = futures[sym]
            eq_id = rows[0]["underlying_id"]
            fut_expiry = pick_expiry((r["expiry"] for r in rows), day)
            lot = next((r["lot"] for r in rows if r["expiry"] == fut_expiry), rows[0]["lot"])
            eq_key = f"EQ:{eq_id}"
            book.of(eq_key).merge(fetch("NSE_EQ", eq_id, open_dt - timedelta(days=EQ_WARM_DAYS)))
            bars = book.of(eq_key)
            first = bars.last_index_before(mkey(open_dt)) + 1
            expiry = pick_expiry((o["expiry"] for o in options.get(sym, [])), day)
            if first >= len(bars) or expiry is None:
                skipped_stocks.append(sym)
                continue
            ladder = build_ladder(options[sym], expiry, bars.o[first], width=12)
            tracker = StockSt(sym, eq_key, ladder, lot)
            wanted = {}
            for rung in (atm_strikes_used(tracker, book, day) if sym in candidates else []):   # 1 OTM .. 3 ITM
                for row in tracker.sim_rows(rung):
                    wanted[row["security_id"]] = row
            for sid in wanted:
                okey = f"FNO:{sid}"
                book.of(okey).merge(fetch("NSE_FNO", sid, open_dt - timedelta(days=OPTION_WARM_DAYS)))
                book.of(okey).trim_before(mkey(open_dt), OPTION_WARMUP_BARS)
            trackers.append(tracker)
        cfg = load_st_config(self._config_path())
        for tracker in trackers:
            tracker.cfg = cfg
        frames, trades, skipped = replay_day(day, trackers, book, picks=picks,
                                             picked_now=self.store.picked_now_lookup(day))

        def stamp(at: int) -> str:
            return (datetime.fromtimestamp(at * 60, IST) + timedelta(seconds=ST_SECOND)).isoformat()
        self.store.replace_st_day(day, [(stamp(at), states) for at, states in frames], trades, source="history")
        close = mkey(end)
        for tracker in trackers:                  # the simulator's inputs, for the candidates
            if tracker.symbol not in candidates:
                continue
            self.store.save_st_meta(day, tracker.symbol, sim_meta(tracker.symbol, tracker.eq_key, tracker.lot, tracker.ladder))
            keys = [tracker.eq_key] + [f"FNO:{r[s]['security_id']}" for r in tracker.ladder for s in ("CE", "PE")
                                       if f"FNO:{r[s]['security_id']}" in book.bars]
            self.store.save_st_bars_many(day, [(key, *row) for key in keys
                                               for row in bar_rows(book.bars.get(key), -1, close + 1)])
        result = dict(st_summary(trades, skipped, cfg.capital), day=day.isoformat(), universe_from=which, stocks=len(trackers),
                      not_rebuilt=skipped_stocks)
        LOG.info("screener rebuilt %s: %s", day, result)
        return result

    # -- scanning
    def scan(self, now: datetime) -> list[dict]:
        fno: list[str] = []
        for st in self.stocks.values():
            fno.append(st.fut["security_id"])
            fno += [r[s]["security_id"] for r in st.ladder for s in ("CE", "PE")]
        started = time_module.monotonic()
        quotes = self.quote_many({"IDX_I": ["13"], "NSE_EQ": [s.eq_id for s in self.stocks.values()], "NSE_FNO": fno})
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
        self.pick_now = {r["symbol"]: ({r["direction"]} if r.get("pick") and r.get("direction") else set())
                         for r in results if "symbol" in r}
        for pick in new:                     # the Supertrend strategy may trade it from the next minute
            self.picked.setdefault(pick["symbol"], {}).setdefault(pick["direction"], mkey(now))
        for r in results:                    # near-picks keep their bars, so the simulator can re-pick them
            if r.get("pick") or abs(r.get("score") or 0) >= CANDIDATE_SCORE:
                self._track_for_sim(now.date(), r["symbol"])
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
        self._st_tick(now)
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
    screener = Screener(settings, store)
    screener.feed_factory = lambda on_tick: ScreenerFeed(screener._feed_url, on_tick)
    screener.run_forever()


def sim_meta(symbol: str, eq_key: str, lot: int, ladder: list[dict]) -> dict:
    """What the simulator needs to rebuild a stock's tracker: its keys, lot and strike ladder."""
    return {"symbol": symbol, "eq_key": eq_key, "lot": lot,
            "ladder": [{"strike": r["strike"], **{s: {k: r[s].get(k) for k in ("security_id", "lot", "display")}
                                                  for s in ("CE", "PE") if r.get(s)}} for r in ladder]}


def load_st_config(path: Path) -> ExitConfig:
    """The paper strategy's exit settings saved from the simulator (defaults when none or invalid)."""
    try:
        return ExitConfig.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return ExitConfig()


def rebuild_main(config: str, day_text: str) -> dict:
    """``python -m quick_scalp_live screener-rebuild --day YYYY-MM-DD``: a past day's Supertrend
    replay from Dhan history (1.5 s per call, paced away from the bot's busy seconds)."""
    from .config import load_settings
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    now = datetime.now(IST)
    day = now.date() if day_text in ("", "today") else date.fromisoformat(day_text)
    if day > now.date() or (day == now.date() and now.time() < ST_UNTIL):
        raise SystemExit("rebuild a past day, or today only after 15:31 (the live run is still writing it)")
    settings = load_settings(config, mode="paper")
    store = ScreenerStore(Path(settings.state_database).parent / "screener.sqlite3")
    return Screener(settings, store).rebuild(day)
