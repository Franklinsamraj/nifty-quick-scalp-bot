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
from .screener_st import (ALIGN_TFS, MULTIPLIER, OPTION_WARMUP_BARS, PERIOD, RULES as ST_RULES, SESSION_MINUTES,
                          Bars, ExitConfig, StockSt, TrendBook, aggregate, atm_strikes_used,
                          bar_rows, capital_free, history_rows, session_offset, st_series, step_order,
                          mkey, replay_day, summary as st_summary)

from zoneinfo import ZoneInfo

LOG = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

UNIVERSE_SIZE: int | None = None  # every F&O stock with a quoted future (was the 40 most liquid)
CANDIDATE_SCORE = 40              # stocks reaching this |score| keep their bars for the simulator
TOP_TRACKED = 10                  # ...and so do the 10 best-ranked of each scan (the "top N" universe)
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
# Two paper books run side by side on the same picks and signals: options (buy the CE / PE) and
# stocks (the stock itself intraday, long on CE, short on PE). Each has its own settings and trades.
ST_STOCK_CONFIG_FILE = "screener_st_stock_config.json"
ST_CONFIG_FILES = {"option": ST_CONFIG_FILE, "stock": ST_STOCK_CONFIG_FILE}
BOOK_TABLES = {"option": "st_trades", "stock": "st_stock_trades"}
# the stock book's settings until some are applied from the simulator
STOCK_DEFAULTS = {"instrument": "stock", "size_mode": "risk", "risk_pct": 1.0, "capital": 200000.0, "max_open": 0,
                  "stop_tf": "3", "reward_r": 2.0, "leverage": 4.0, "partial_pct": 100, "trail": True,
                  "trail_tf": "adaptive", "reenter": "aligned"}
ST_FROM, ST_UNTIL = time(9, 16), time(15, 31)
WARM_GAP = 1.5                  # seconds between warm-up history calls
EQ_WARM_DAYS, OPTION_WARM_DAYS = 5, 4
NSE_EVENTS_URL = "https://www.nseindia.com/api/event-calendar"
# Sectors: the industry of each Nifty 500 stock (nearly every F&O stock is one), with banks split
# out of financial services by the Nifty Bank and PSU Bank lists. Cached for days NSE is unreachable.
SECTOR_URLS = {"n500": "https://niftyindices.com/IndexConstituent/ind_nifty500list.csv",
               "bank": "https://niftyindices.com/IndexConstituent/ind_niftybanklist.csv",
               "psubank": "https://niftyindices.com/IndexConstituent/ind_niftypsubanklist.csv"}
SECTORS_FILE = "screener_sectors.json"
SECTOR_SHORT = {"Automobile and Auto Components": "Auto", "Fast Moving Consumer Goods": "FMCG",
                "Information Technology": "IT", "Oil Gas & Consumable Fuels": "Oil & Gas",
                "Metals & Mining": "Metals", "Media Entertainment & Publication": "Media",
                "Financial Services": "Financials", "Construction Materials": "Cement & Materials"}
SECTOR_MIN_STOCKS = 3             # a sector needs this many scored stocks to be ranked
# NSE's securities in the F&O ban period (open interest past 95% of the market-wide limit): no new
# F&O position may be opened in them that day, only closed. Published each evening for the next day.
NSE_BAN_URL = "https://nsearchives.nseindia.com/content/fo/fo_secban.csv"
BAN_FILE = "screener_ban.txt"     # manual additions, one symbol a line (runtime folder)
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
CREATE TABLE IF NOT EXISTS fno_ban (trading_date TEXT, symbol TEXT, PRIMARY KEY (trading_date, symbol));
CREATE TABLE IF NOT EXISTS st_stock_trades (trading_date TEXT, symbol TEXT, entry_at TEXT, side TEXT, exit_at TEXT,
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

    def save_st(self, day: date, ts: str, states: list[dict], events: list[dict], source: str = "live",
                stock_events: list[dict] | None = None) -> None:
        """One minute of Supertrend states, and the paper entries/exits it made in each book."""
        with self._db() as db:
            db.executemany("INSERT OR REPLACE INTO st_states VALUES (?,?,?,?)",
                           [(day.isoformat(), ts, s["symbol"], json.dumps(s, default=str)) for s in states])
            for book, evs in (("option", events), ("stock", stock_events or [])):
                for ev in evs:
                    if ev["type"] in ("entry", "partial", "exit"):
                        self._put_trade(db, day, {k: v for k, v in ev.items() if k != "type"}, source, book)

    @staticmethod
    def _put_trade(db: sqlite3.Connection, day: date, trade: dict, source: str, book: str = "option") -> None:
        table = BOOK_TABLES[book]
        row = db.execute(f"SELECT data FROM {table} WHERE trading_date=? AND symbol=? AND entry_at=?",
                         (day.isoformat(), trade["symbol"], trade["entry_at"])).fetchone()
        merged = dict(json.loads(row[0]) if row else {}, **trade)
        db.execute(f"INSERT OR REPLACE INTO {table} VALUES (?,?,?,?,?,?,?,?)",
                   (day.isoformat(), merged["symbol"], merged["entry_at"], merged["side"], merged.get("exit_at"),
                    merged.get("pnl"), source, json.dumps(merged, default=str)))

    def replace_st_day(self, day: date, frames: list[tuple[str, list[dict]]], trades: list[dict], source: str,
                       stock_trades: list[dict] | None = None) -> None:
        """A rebuilt day replaces whatever Supertrend rows that day had (both books)."""
        with self._db() as db:
            db.execute("DELETE FROM st_states WHERE trading_date=?", (day.isoformat(),))
            db.execute("DELETE FROM st_trades WHERE trading_date=?", (day.isoformat(),))
            db.execute("DELETE FROM st_stock_trades WHERE trading_date=?", (day.isoformat(),))
            db.execute("DELETE FROM st_bars WHERE trading_date=?", (day.isoformat(),))
            db.execute("DELETE FROM st_meta WHERE trading_date=?", (day.isoformat(),))
            db.executemany("INSERT INTO st_states VALUES (?,?,?,?)",
                           [(day.isoformat(), ts, s["symbol"], json.dumps(dict(s, source=source), default=str))
                            for ts, states in frames for s in states])
            for trade in trades:
                self._put_trade(db, day, trade, source)
            for trade in stock_trades or []:
                self._put_trade(db, day, trade, source, "stock")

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

    def st_trades(self, day: date, book: str = "option") -> list[dict]:
        with self._db() as db:
            return [json.loads(d) for (d,) in db.execute(
                f"SELECT data FROM {BOOK_TABLES[book]} WHERE trading_date=? ORDER BY entry_at", (day.isoformat(),))]

    def open_st_trades(self, day: date, book: str = "option") -> list[dict]:
        with self._db() as db:
            return [json.loads(d) for (d,) in db.execute(
                f"SELECT data FROM {BOOK_TABLES[book]} WHERE trading_date=? AND exit_at IS NULL", (day.isoformat(),))]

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

    def futures_lookup(self, day: date, symbols: set[str] | None = None):
        """(symbol, minute) -> the stock future's OI reading at the latest scan before it:
        {"oi": the OI component, "label": the day's price/OI pattern}, or None before the first."""
        from bisect import bisect_right
        scans: dict[str, tuple[list[int], list[dict]]] = {}
        with self._db() as db:
            for ts, symbol, oi, label in db.execute(
                    "SELECT ts, symbol, json_extract(data, '$.components.oi'), json_extract(data, '$.notes.oi_label') "
                    "FROM scores WHERE trading_date=? ORDER BY ts", (day.isoformat(),)):
                if symbols is not None and symbol not in symbols:
                    continue
                minutes, reads = scans.setdefault(symbol, ([], []))
                minutes.append(mkey(datetime.fromisoformat(ts)))
                reads.append({"oi": oi, "label": label})

        def lookup(symbol: str, at: int) -> dict | None:
            minutes, reads = scans.get(symbol, ([], []))
            i = bisect_right(minutes, at - 1) - 1
            return reads[i] if i >= 0 else None
        return lookup

    def save_ban(self, day: date, symbols: Iterable[str]) -> None:
        """Replace a day's F&O ban list."""
        with self._db() as db:
            db.execute("DELETE FROM fno_ban WHERE trading_date=?", (day.isoformat(),))
            db.executemany("INSERT OR IGNORE INTO fno_ban VALUES (?,?)", [(day.isoformat(), s) for s in sorted(set(symbols))])

    def ban_list(self, day: date) -> set[str]:
        """The stocks in the F&O ban period on a day (empty when none was saved)."""
        with self._db() as db:
            return {s for (s,) in db.execute("SELECT symbol FROM fno_ban WHERE trading_date=?", (day.isoformat(),))}

    def sector_lookup(self, day: date, fallback: dict[str, str] | None = None):
        """(symbol, minute) -> its sector's rank at the latest scan before the minute (``sector_info``).
        A scan saved before sectors were recorded uses ``fallback`` ({symbol: sector})."""
        from bisect import bisect_right
        fallback = fallback or {}
        scans: list[tuple[int, dict[str, dict], dict[str, str]]] = []
        with self._db() as db:
            rows = db.execute("SELECT ts, symbol, json_extract(data, '$.change_pct'), json_extract(data, '$.sector') "
                              "FROM scores WHERE trading_date=? ORDER BY ts", (day.isoformat(),)).fetchall()
        i = 0
        while i < len(rows):
            j = i
            while j < len(rows) and rows[j][0] == rows[i][0]:
                j += 1
            part = [(s, chg, sec or fallback.get(s)) for _, s, chg, sec in rows[i:j]]
            scans.append((mkey(datetime.fromisoformat(rows[i][0])), sector_ranks(part), {s: sec for s, _, sec in part}))
            i = j
        minutes = [x[0] for x in scans]

        def lookup(symbol: str, at: int) -> dict | None:
            k = bisect_right(minutes, at - 1) - 1
            if k < 0:
                return None
            _, ranks, of = scans[k]
            return sector_info(of.get(symbol), ranks)
        return lookup

    def rank_scans(self, day: date) -> list[tuple[int, dict[str, tuple[int, str]]]]:
        """Each scan's ranking by |score|: [(minute, {symbol: (rank, lean)})], in time order.
        Rank 1 is the strongest score either way; the lean is CE for a score above 0, PE below."""
        out: list[tuple[int, dict[str, tuple[int, str]]]] = []
        with self._db() as db:
            rows = db.execute("SELECT ts, symbol, score FROM scores WHERE trading_date=? AND score IS NOT NULL "
                              "AND score != 0 ORDER BY ts", (day.isoformat(),)).fetchall()
        i = 0
        while i < len(rows):
            j = i
            while j < len(rows) and rows[j][0] == rows[i][0]:
                j += 1
            out.append((mkey(datetime.fromisoformat(rows[i][0])), rank_scan([(s, sc) for _, s, sc in rows[i:j]])))
            i = j
        return out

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
            for table in ("scores", "universe", "picks", "oi_log", "st_trades", "st_stock_trades", "fno_ban"):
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
             "st": {"rows": [], "trades": [], "summary": st_summary([]), "rules": ST_RULES,
                    "stock": {"trades": [], "summary": st_summary([])}}}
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
        if any(not r.get("sector") for r in rows):        # scans saved before sectors were recorded
            fallback = load_sectors(path.parent)
            for r in rows:
                r["sector"] = r.get("sector") or fallback.get(r.get("symbol"), "Other")
        banned = {s for (s,) in db.execute("SELECT symbol FROM fno_ban WHERE trading_date=?", (day,))} \
            if db.execute("SELECT name FROM sqlite_master WHERE name='fno_ban'").fetchone() else set()
        for r in rows:
            r["ban"] = r.get("symbol") in banned
        sectors, flow = ([], [])
        if ts:                                # the day's flow changes only with a new scan: cached by it
            key = (str(path), day, ts)
            if _FLOW_CACHE.get("key") != key:
                _FLOW_CACHE.update(key=key, value=day_flow(db, day, bound, rows))
            sectors, flow = _FLOW_CACHE["value"]
        history = []
        if symbol:
            history = [dict(json.loads(d), ts=t) for t, d in db.execute(
                "SELECT ts, data FROM scores WHERE trading_date=? AND symbol=? AND ts<? ORDER BY ts", (day, symbol, bound))]
        st = {"rows": [], "trades": [], "at": None, "source": None, "stock": {"trades": [], "summary": st_summary([])}}
        if has_st:
            st_ts = db.execute("SELECT max(ts) FROM st_states WHERE trading_date=? AND ts<?", (day, bound)).fetchone()[0]
            st["at"] = st_ts
            st["rows"] = [json.loads(d) for (d,) in db.execute(
                "SELECT data FROM st_states WHERE trading_date=? AND ts=? ORDER BY symbol", (day, st_ts))] if st_ts else []
            marks = {r["symbol"]: (r.get("pos") or {}).get("mark") for r in st["rows"]}
            prices = {r["symbol"]: r.get("price") for r in st["rows"]}       # a stock trade is marked at the stock
            has_stock = db.execute("SELECT name FROM sqlite_master WHERE name='st_stock_trades'").fetchone() is not None
            stock: list[dict] = []
            stock_source = None
            for table, out, mark_of in (("st_trades", st["trades"], marks),
                                        ("st_stock_trades", stock, prices)):
                if table == "st_stock_trades" and not has_stock:
                    continue
                for source, d in db.execute(f"SELECT source, data FROM {table} WHERE trading_date=? AND entry_at<? "
                                            "ORDER BY entry_at", (day, bound)):
                    trade = json.loads(d)
                    if table == "st_trades":
                        st["source"] = source
                    else:
                        stock_source = source
                    if trade.get("exit_at") and trade["exit_at"] >= bound:        # still open at this minute
                        trade = {k: v for k, v in trade.items()
                                 if k not in ("exit_at", "exit", "reason", "pts", "charges", "pnl", "r_multiple", "exit_info")}
                    if not trade.get("exit_at"):
                        trade["mark"] = mark_of.get(trade["symbol"])
                    out.append(trade)
            st["stock"] = {"trades": stock, "summary": st_summary(stock), "source": stock_source}
            if st["source"] is None and st["rows"]:
                st["source"] = st["rows"][0].get("source", "live")
        st["summary"] = st_summary(st["trades"])
        st["rules"] = ST_RULES
        return {"ok": True, "available": True, "trading_date": day, "scan_at": ts, "rows": rows,
                "picks": picks, "status": status, "history": history, "days": days, "timeline": timeline,
                "sectors": sectors, "flow": flow, "ban": sorted(banned),
                "at": at, "live": live and day == days[0], "st": st,
                "rules": {"weights": WEIGHTS, "pick_score": PICK_SCORE, "agree_min": AGREE_MIN,
                          "max_spread_pct": MAX_SPREAD_PCT, "min_option_lots": MIN_OPTION_LOTS,
                          "universe": UNIVERSE_SIZE or "all", "candidate_score": CANDIDATE_SCORE,
                          "scan_second": SCAN_SECOND}}
    finally:
        db.close()


def parse_ban(text: str, today: date) -> set[str]:
    """Symbols from NSE's fo_secban.csv ("Securities in Ban For Trade Date 26-NOV-2026:" then
    "1,SYMBOL" lines). ValueError when the file is for another trade date or not that file."""
    lines = [x.strip() for x in (text or "").splitlines() if x.strip()]
    if not lines or "ban" not in lines[0].lower():
        raise ValueError("not the F&O ban list")
    head = lines[0].upper()
    if today.strftime("%d-%b-%Y").upper() not in head:
        raise ValueError(f"the list is not for {today.isoformat()}: {lines[0][:60]}")
    out = set()
    for line in lines[1:]:
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 2 and parts[0].isdigit() and parts[1]:
            out.add(parts[1].upper())
    return out


def parse_sectors(n500: str, banks: Iterable[str] = ()) -> dict[str, str]:
    """{symbol: sector} from NSE's index constituent CSVs (Company Name, Industry, Symbol, ...)."""
    out: dict[str, str] = {}
    for row in csv.DictReader(io.StringIO(n500 or "")):
        sym, industry = (row.get("Symbol") or "").strip().upper(), (row.get("Industry") or "").strip()
        if sym and industry:
            out[sym] = SECTOR_SHORT.get(industry, industry)
    for text in banks:
        for row in csv.DictReader(io.StringIO(text or "")):
            sym = (row.get("Symbol") or "").strip().upper()
            if sym:
                out[sym] = "Banks"
    return out


def load_sectors(runtime: Path) -> dict[str, str]:
    """The cached sector map (empty when there is none)."""
    try:
        return dict(json.loads((Path(runtime) / SECTORS_FILE).read_text(encoding="utf-8")).get("sectors") or {})
    except (OSError, ValueError, AttributeError):
        return {}


def sector_ranks(rows: Iterable[tuple[str, float | None, str | None]]) -> dict[str, dict]:
    """Sector strength today from one scan's (symbol, change %, sector): {sector: {n, chg (mean change %),
    up, down, rank_up (1 = strongest), rank_down (1 = weakest)}}. Sectors with fewer than
    ``SECTOR_MIN_STOCKS`` stocks with a change are listed but not ranked."""
    groups: dict[str, list[float]] = {}
    for _, chg, sector in rows:
        if sector and chg is not None:
            groups.setdefault(sector, []).append(float(chg))
    out = {s: {"n": len(v), "chg": round(sum(v) / len(v), 2), "up": sum(1 for c in v if c > 0),
               "down": sum(1 for c in v if c < 0), "rank_up": None, "rank_down": None} for s, v in groups.items()}
    ranked = sorted((s for s, g in out.items() if g["n"] >= SECTOR_MIN_STOCKS), key=lambda s: (-out[s]["chg"], s))
    for i, s in enumerate(ranked):
        out[s]["rank_up"], out[s]["rank_down"] = i + 1, len(ranked) - i
    return out


def sector_info(sector: str | None, ranks: dict[str, dict]) -> dict | None:
    if not sector:
        return None
    g = ranks.get(sector) or {}
    return {"sector": sector, "rank_up": g.get("rank_up"), "rank_down": g.get("rank_down"), "chg": g.get("chg")}


def rank_scan(scored: Iterable[tuple[str, float]]) -> dict[str, tuple[int, str]]:
    """{symbol: (rank by |score|, lean)} for one scan's (symbol, score) pairs; zero scores are left out."""
    ordered = sorted(((s, sc) for s, sc in scored if sc), key=lambda x: (-abs(x[1]), x[0]))
    return {s: (i + 1, "CE" if sc > 0 else "PE") for i, (s, sc) in enumerate(ordered)}


def rank_timeline(scans: list[tuple[int, dict[str, tuple[int, str]]]], n: int | None):
    """The top ``n`` (None = every scored stock) as a pick timeline: ({symbol: {lean: first minute in
    it}}, (symbol, minute) -> the leans it is in at the latest scan before the minute)."""
    from bisect import bisect_right
    first: dict[str, dict[str, int]] = {}
    seen: dict[str, tuple[list[int], list[set]]] = {}
    for minute, ranks in scans:
        for sym, (rank, lean) in ranks.items():
            inside = n is None or rank <= n
            if inside:
                first.setdefault(sym, {}).setdefault(lean, minute)
            minutes, sides = seen.setdefault(sym, ([], []))
            minutes.append(minute)
            sides.append({lean} if inside else set())

    def lookup(symbol: str, at: int) -> set[str]:
        minutes, sides = seen.get(symbol, ([], []))
        i = bisect_right(minutes, at - 1) - 1
        return sides[i] if i >= 0 else set()
    return first, lookup


def universe_for(cfg: ExitConfig, picks, picked_now, scans):
    """The stocks a book's entry rules run on, as (picks, picked_now): the smart-money picks, or a
    ranking of every scan by score (``cfg.universe`` "top" / "all")."""
    if cfg.universe == "picks":
        return picks, picked_now
    return rank_timeline(scans, cfg.top_n if cfg.universe == "top" else None)


_FLOW_CACHE: dict[str, Any] = {}


def day_flow(db, day: str, bound: str, rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """Where smart money has flowed today, by stock and by sector, up to ``bound``.

    A stock's day flow is its average score over every scan so far (the same six components:
    futures OI build-up, relative volume, options flow, VWAP / opening range, strength against
    Nifty, the futures order book); strong minutes are the scans at ±``CANDIDATE_SCORE`` or beyond.
    A sector's strength is the mean change of its stocks today (``sector_ranks``), its flow the
    mean day flow of its stocks.
    """
    agg = {s: (n, avg, bull, bear, pk) for s, n, avg, bull, bear, pk in db.execute(
        "SELECT symbol, COUNT(*), AVG(score), SUM(score>=?), SUM(score<=?), MAX(pick) FROM scores "
        "WHERE trading_date=? AND ts<? AND score IS NOT NULL GROUP BY symbol",
        (CANDIDATE_SCORE, -CANDIDATE_SCORE, day, bound))}
    flow = []
    for r in rows:
        a = agg.get(r.get("symbol"))
        if r.get("error") or not a:
            continue
        n, avg, bull, bear, pk = a
        notes = r.get("notes") or {}
        flow.append({"symbol": r["symbol"], "sector": r.get("sector") or "Other", "avg": round(avg or 0.0, 1), "scans": n,
                     "bull": bull or 0, "bear": bear or 0, "now": r.get("score"), "chg": r.get("change_pct"),
                     "oi_label": notes.get("oi_label"), "oi_chg": notes.get("oi_chg_pct"), "rvol": notes.get("rvol"),
                     "pick": bool(pk), "ban": bool(r.get("ban"))})
    flow.sort(key=lambda f: (-abs(f["avg"]), f["symbol"]))
    ranks = sector_ranks((r["symbol"], r.get("change_pct"), r.get("sector")) for r in rows if not r.get("error"))
    by_sector: dict[str, list[dict]] = {}
    for f in flow:
        by_sector.setdefault(f["sector"], []).append(f)
    sectors = []
    for name, g in ranks.items():
        members = by_sector.get(name, [])
        sectors.append(dict(g, name=name, flow=round(sum(f["avg"] for f in members) / len(members), 1) if members else None,
                            leaders=[f["symbol"] for f in members[:3]]))
    sectors.sort(key=lambda x: (-(x["chg"] if x["chg"] is not None else -99), x["name"]))
    return sectors, flow


CHART_SYMBOL_CHARS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789&-_.")


def read_chart(path: Path, symbol: str, day: str | None = None, at: str | None = None) -> dict[str, Any]:
    """Dashboard side (read-only): one picked stock's day for the pick card's chart.

    The stock's 1-minute bars (the session only), its 3m / 5m / 15m Supertrend from the same
    engine code and saved bars the strategy used (warm-up included), the bars of each option it
    traded, and its trades in both paper books. Bars are saved only for picked stocks. ``at``
    (HH:MM) cuts everything at that minute, as the replay does.
    """
    symbol = (symbol or "").strip().upper()
    if not symbol or len(symbol) > 30 or not set(symbol) <= CHART_SYMBOL_CHARS:
        raise ValueError("bad symbol")
    if day is not None:
        date.fromisoformat(day)
    if at is not None and not (len(at) == 5 and at[2] == ":" and at.replace(":", "").isdigit()
                               and int(at[:2]) < 24 and int(at[3:]) < 60):
        raise ValueError("at must be HH:MM")
    path = Path(path)
    none = {"ok": True, "available": False, "symbol": symbol, "day": day}
    if not path.exists():
        return dict(none, reason="No screener data yet.")
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    try:
        tables = {n for (n,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "st_meta" not in tables:
            return dict(none, reason="No saved bars yet.")
        day = day or (db.execute("SELECT max(trading_date) FROM st_meta WHERE symbol=?", (symbol,)).fetchone() or [None])[0]
        if not day:
            return dict(none, reason=f"No saved bars for {symbol}. Bars are saved only for picked stocks.")
        row = db.execute("SELECT data FROM st_meta WHERE trading_date=? AND symbol=?", (day, symbol)).fetchone()
        if not row:
            return dict(none, day=day, reason=f"No saved bars for {symbol} on {day}. Bars are saved only for picked stocks.")
        meta = json.loads(row[0])
        opens = mkey(datetime.combine(date.fromisoformat(day), time(9, 15), IST))
        bound = mkey(datetime.combine(date.fromisoformat(day), time(int(at[:2]), int(at[3:])), IST)) + 1 if at else None
        bound_iso = f"{day}T{_next_minute(at)}" if at else f"{day}T99"

        def bars_of(key: str) -> list[tuple]:
            return [r for r in db.execute("SELECT minute, o, h, l, c FROM st_bars WHERE trading_date=? AND key=? ORDER BY minute",
                                          (day, key)) if bound is None or r[0] < bound]

        def session(rows: list[tuple]) -> list[list]:
            return [[m, round(o, 2), round(h, 2), round(l, 2), round(c, 2)] for m, o, h, l, c in rows
                    if m >= opens and 0 <= session_offset(m) < SESSION_MINUTES]

        rows = bars_of(meta["eq_key"])
        held = Bars()
        held.merge(rows)
        trend: dict[str, list[list]] = {}
        for tf in ALIGN_TFS:
            starts, highs, lows, closes = aggregate(held, tf)
            values, trends = st_series(highs, lows, closes)
            trend[str(tf)] = [[starts[i], round(values[i], 2), trends[i]] for i in range(len(starts))
                              if starts[i] >= opens and values[i] is not None]
        stock_bars = session(rows)
        trades: dict[str, list[dict]] = {"option": [], "stock": []}
        for book, table in (("option", "st_trades"), ("stock", "st_stock_trades")):
            if table not in tables:
                continue
            for source, d in db.execute(f"SELECT source, data FROM {table} WHERE trading_date=? AND symbol=? AND entry_at<? "
                                        "ORDER BY entry_at", (day, symbol, bound_iso)):
                trade = json.loads(d)
                if trade.get("exit_at") and trade["exit_at"] >= bound_iso:        # still open at this minute
                    trade = {k: v for k, v in trade.items()
                             if k not in ("exit_at", "exit", "reason", "pts", "charges", "pnl", "r_multiple", "exit_info")}
                trade["source"] = source
                trades[book].append(trade)
        options: dict[str, dict] = {}
        for trade in trades["option"]:
            sid = str(trade.get("security_id") or "")
            if sid and sid not in options:
                options[sid] = {"display": trade.get("display"), "side": trade.get("side"), "strike": trade.get("strike"),
                                "bars": session(bars_of(f"FNO:{sid}"))}
        last = stock_bars[-1][4] if stock_bars else None
        for trade in trades["stock"]:
            if not trade.get("exit_at"):
                trade["mark"] = last
        for trade in trades["option"]:
            ob = options.get(str(trade.get("security_id") or ""), {}).get("bars")
            if not trade.get("exit_at"):
                trade["mark"] = ob[-1][4] if ob else None
        picks = [{"direction": dr, "first_at": f, "score": sc} for dr, f, sc in db.execute(
            "SELECT direction, first_at, score FROM picks WHERE trading_date=? AND symbol=? AND first_at<? ORDER BY first_at",
            (day, symbol, bound_iso))] if "picks" in tables else []
        return {"ok": True, "available": bool(stock_bars), "symbol": symbol, "day": day, "at": at,
                "reason": None if stock_bars else f"No bars saved yet for {symbol} on {day}.",
                "bars": stock_bars, "st": trend, "options": options, "trades": trades, "picks": picks,
                "rules": {"period": PERIOD, "multiplier": MULTIPLIER, "align": list(ALIGN_TFS)}}
    finally:
        db.close()


def stock_books_summary(path: Path, day: date | None = None) -> dict[str, Any]:
    """Dashboard monitoring (read-only, light): today's two paper books, options and equity.

    For each: closed trades, wins, booked net, open trades and their marked P&L. Options are
    marked at the option's last price, equity trades at the stock's.
    """
    day = day or datetime.now(IST).date()
    empty = {"trades": 0, "wins": 0, "net": 0.0, "open": 0, "open_pnl": 0.0, "charges": 0.0, "source": None}
    out: dict[str, Any] = {"day": day.isoformat(), "option": dict(empty), "stock": dict(empty), "picks": 0}
    path = Path(path)
    if not path.exists():
        return out
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    try:
        names = {n for (n,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "picks" in names:
            out["picks"] = db.execute("SELECT COUNT(*) FROM picks WHERE trading_date=?", (day.isoformat(),)).fetchone()[0]
        marks: dict[str, Any] = {}
        prices: dict[str, Any] = {}
        if "st_states" in names:
            ts = db.execute("SELECT max(ts) FROM st_states WHERE trading_date=?", (day.isoformat(),)).fetchone()[0]
            for sym, d in (db.execute("SELECT symbol, data FROM st_states WHERE trading_date=? AND ts=?",
                                      (day.isoformat(), ts)) if ts else []):
                row = json.loads(d)
                marks[sym], prices[sym] = (row.get("pos") or {}).get("mark"), row.get("price")
        for book, table, mark in (("option", "st_trades", marks), ("stock", "st_stock_trades", prices)):
            if table not in names:
                continue
            b = out[book]
            for source, d in db.execute(f"SELECT source, data FROM {table} WHERE trading_date=?", (day.isoformat(),)):
                t = json.loads(d)
                b["source"] = source
                if t.get("exit_at"):
                    b["trades"] += 1
                    b["wins"] += 1 if (t.get("pnl") or 0) > 0 else 0
                    b["net"] = round(b["net"] + (t.get("pnl") or 0), 2)
                    b["charges"] = round(b["charges"] + (t.get("charges") or 0), 2)
                else:
                    b["open"] += 1
                    m = mark.get(t["symbol"])
                    if m is not None:
                        units = (t.get("lot") or 1) * (t.get("open_lots") or t.get("lots") or 1)
                        b["open_pnl"] = round(b["open_pnl"] + (m - t["entry"]) * (t.get("sign") or 1) * units, 2)
        return out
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
        self.stock_trackers: dict[str, StockSt] = {}     # the stock book: the same signals, traded in the stock
        self.picked: dict[str, dict[str, int]] = {}
        self.pick_now: dict[str, set[str]] = {}       # directions each stock passes the pick gates in, latest scan
        self.fut_now: dict[str, dict] = {}             # each stock future's OI reading, latest scan
        self.sectors: dict[str, str] = {}              # {symbol: sector}, from NSE's lists at prepare
        self.sector_now: dict[str, dict] = {}          # each stock's sector rank, latest scan
        self.banned: set[str] = set()                  # stocks in the F&O ban period today
        self.rank_scans: list[tuple[int, dict]] = []    # today's scans ranked by |score| (universe top / all)
        self._ranked: dict[tuple, tuple] = {}           # rank_timeline cache by (scans seen, n)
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

    def _config_path(self, book: str = "option") -> Path:
        return Path(self.settings.state_database).parent / ST_CONFIG_FILES[book]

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

    def fetch_ban(self, today: date) -> tuple[set[str], str]:
        """Today's F&O ban list from NSE, plus any manual additions (``screener_ban.txt``). When NSE
        cannot be reached, or its file is for another day, only the manual list applies and the
        source says so (the prepare status shows it on the page)."""
        manual = Path(self.settings.state_database).parent / BAN_FILE
        banned: set[str] = set()
        source = "NSE F&O ban list"
        try:
            resp = self.http.get(NSE_BAN_URL, headers={"User-Agent": BROWSER_HEADERS["User-Agent"]}, timeout=15)
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code}")
            banned = parse_ban(resp.text, today)
        except Exception as exc:
            source = f"NSE F&O ban list unavailable ({exc}); manual list only"
        try:
            for line in manual.read_text(encoding="utf-8").splitlines():
                word = line.strip().split("#", 1)[0].strip().upper()
                if word:
                    banned.add(word)
        except OSError:
            pass
        return banned, source

    def fetch_sectors(self) -> tuple[dict[str, str], str]:
        """{symbol: sector} from NSE's Nifty 500, Nifty Bank and PSU Bank lists; the cached map when
        they cannot be fetched."""
        runtime = Path(self.settings.state_database).parent
        try:
            texts = {}
            for name, url in SECTOR_URLS.items():
                resp = self.http.get(url, headers={"User-Agent": BROWSER_HEADERS["User-Agent"]}, timeout=20)
                if resp.status_code != 200:
                    raise RuntimeError(f"{name}: HTTP {resp.status_code}")
                texts[name] = resp.text
            sectors = parse_sectors(texts["n500"], (texts["bank"], texts["psubank"]))
            if len(sectors) < 300:
                raise RuntimeError(f"only {len(sectors)} stocks in the lists")
            (runtime / SECTORS_FILE).write_text(json.dumps({"updated": datetime.now(IST).isoformat(), "sectors": sectors}),
                                                encoding="utf-8")
            return sectors, "NSE index lists"
        except Exception as exc:
            cached = load_sectors(runtime)
            return cached, f"NSE index lists unavailable ({exc}); {'cached map' if cached else 'no sectors'}"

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
        self.sectors, self.sector_source = self.fetch_sectors()
        self.banned, ban_source = self.fetch_ban(today)
        self.store.save_ban(today, self.banned)
        self.stocks, self.prepared_for = stocks, today
        self.store.save_universe(today, rows_out)
        self.store.prune()
        self._st_prepare(now)
        self.store.set_status("prepare", {"ok": True, "at": now.isoformat(), "universe": len(stocks),
                                          "with_volume_baseline": sum(1 for s in stocks.values() if s.curve),
                                          "events": self.events, "events_source": source,
                                          "ban": sorted(self.banned), "ban_source": ban_source,
                                          "fno_stocks": len(futures)})
        LOG.info("screener prepared: %d stocks, %d events, F&O ban %s (%s)", len(stocks), len(self.events),
                 ",".join(sorted(self.banned)) or "none", ban_source)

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
        self.rank_scans, self._ranked = self.store.rank_scans(today), {}
        self.banned = self.banned or self.store.ban_list(today)
        self.stock_trackers = {sym: StockSt(sym, f"EQ:{st.eq_id}", st.ladder, st.fut["lot"]) for sym, st in self.stocks.items()}
        for book, trackers in (("option", self.trackers), ("stock", self.stock_trackers)):
            for trade in self.store.open_st_trades(today, book):
                if trade.get("symbol") in trackers:
                    trackers[trade["symbol"]].restore(trade)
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
        for tracker in self.stock_trackers.values():
            if tracker.position:
                queue.insert(0, ("EQ", tracker.eq_key.split(":", 1)[-1]))
        self.warm_queue = queue
        instruments = []
        for st in self.stocks.values():
            instruments.append(("NSE_EQ", st.eq_id))
            instruments += [("NSE_FNO", r[s]["security_id"]) for r in st.ladder for s in ("CE", "PE")]
        if self.feed is None:
            self.feed = self.feed_factory(self.ticks.append)
        self.feed.replace(instruments)
        self.feed.start()

    def _universe(self, cfg: ExitConfig):
        """(picks, picked_now) for a book's live entries, from its universe setting."""
        if cfg.universe == "picks":
            return self.picked, lambda s, a: self.pick_now.get(s, set())
        key = (len(self.rank_scans), cfg.top_n if cfg.universe == "top" else None)
        if key not in self._ranked:
            self._ranked = {key: rank_timeline(self.rank_scans, key[1])}
        return self._ranked[key]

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
        picks, now_in = self._universe(cfg)
        for tracker in step_order(list(self.trackers.values()), picks):
            sym = tracker.symbol
            open_elsewhere = sum(1 for t in self.trackers.values() if t is not tracker and t.position is not None)
            free = capital_free(cfg.capital, booked, list(self.trackers.values()))
            state, evs = tracker.step(at, self.book, self.ltp.get, self.events.get(sym), picks.get(sym, {}),
                                      now_in(sym, at), open_elsewhere, free,
                                      cfg.capital + booked if cfg.capital else None, self.fut_now.get(sym),
                                      self.sector_now.get(sym), sym in self.banned)
            booked += sum(ev.get("pnl") or 0 for ev in evs if ev["type"] == "exit")
            states.append(state)
            events += evs
            if sym in self.sim_stocks:                        # candidates keep 1 OTM to 3 ITM, both sides
                for row in tracker.sim_rows(tracker.atm):
                    self.sim_keys.setdefault(f"FNO:{row['security_id']}", -1)
            for leg in (state.get("ce"), state.get("pe")):   # warm a newly chosen ATM pair first
                if leg and f"FNO:{leg['security_id']}" not in self.warmed and ("FNO", leg["security_id"]) not in self.warm_queue:
                    self.warm_queue.insert(0, ("FNO", leg["security_id"]))
        # the stock book: the same signals, its own settings, capital and trades (no states of its own)
        stock_cfg = load_st_config(self._config_path("stock"), "stock")
        for tracker in self.stock_trackers.values():
            tracker.cfg = stock_cfg
        stock_events: list[dict] = []
        stock_booked = sum(t.get("pnl") or 0 for t in self.store.st_trades(now.date(), "stock") if t.get("exit_at"))
        stock_list = list(self.stock_trackers.values())
        stock_picks, stock_in = self._universe(stock_cfg)
        for tracker in step_order(stock_list, stock_picks):
            sym = tracker.symbol
            open_elsewhere = sum(1 for t in stock_list if t is not tracker and t.position is not None)
            free = capital_free(stock_cfg.capital, stock_booked, stock_list)
            _, evs = tracker.step(at, self.book, self.ltp.get, self.events.get(sym), stock_picks.get(sym, {}),
                                  stock_in(sym, at), open_elsewhere, free,
                                  stock_cfg.capital + stock_booked if stock_cfg.capital else None, self.fut_now.get(sym),
                                  self.sector_now.get(sym), sym in self.banned)
            stock_booked += sum(ev.get("pnl") or 0 for ev in evs if ev["type"] == "exit")
            stock_events += evs
        self.store.save_st(now.date(), now.isoformat(), states, events, stock_events=stock_events)
        self._save_sim_bars(now.date(), at)
        for book, evs in (("option", events), ("stock", stock_events)):
            for ev in evs:
                if ev["type"] == "skipped":
                    continue
                LOG.info("screener ST %s %s %s %s %s at %.2f%s", book, ev["type"], ev["symbol"], ev["side"], ev["strike"],
                         ev["exit"] if ev["type"] == "exit" else ev["entry"],
                         f" ({ev['reason']})" if ev["type"] == "exit" else "")
        self.skipped_today += sum(1 for ev in events if ev["type"] == "skipped")
        self.stock_skipped_today = getattr(self, "stock_skipped_today", 0) + sum(
            1 for ev in stock_events if ev["type"] == "skipped")
        self.store.set_status("st", {"ok": True, "at": now.isoformat(), "market": "open", "feed": feed,
                                     "stocks_live": live, "warm_left": len(self.warm_queue),
                                     "open": sum(1 for t in self.trackers.values() if t.position),
                                     "max_open": cfg.max_open, "skipped": self.skipped_today, "config": cfg.to_dict(),
                                     "signals": sum(1 for s in states if s["signal"]),
                                     "stock": {"open": sum(1 for t in stock_list if t.position),
                                               "skipped": self.stock_skipped_today, "config": stock_cfg.to_dict()}})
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
        scans = self.store.rank_scans(day)
        top = {sym for _, ranks in scans for sym, (rank, _) in ranks.items() if rank <= TOP_TRACKED}
        candidates = self.store.candidates(day, CANDIDATE_SCORE) | set(picks) | top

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
        opt_picks, opt_now = universe_for(cfg, picks, self.store.picked_now_lookup(day), scans)
        sector_at = self.store.sector_lookup(day, load_sectors(Path(self.settings.state_database).parent))
        frames, trades, skipped = replay_day(day, trackers, book, picks=opt_picks, picked_now=opt_now,
                                             futures=self.store.futures_lookup(day), sector=sector_at,
                                             banned=self.store.ban_list(day))
        stock_cfg = load_st_config(self._config_path("stock"), "stock")
        stock_trackers = [StockSt(t.symbol, t.eq_key, t.ladder, t.lot, stock_cfg) for t in trackers]
        st_picks, st_now = universe_for(stock_cfg, picks, self.store.picked_now_lookup(day), scans)
        _, stock_trades, stock_skipped = replay_day(day, stock_trackers, book, picks=st_picks, picked_now=st_now,
                                                    keep_frames=False, futures=self.store.futures_lookup(day),
                                                    sector=sector_at, banned=self.store.ban_list(day))

        def stamp(at: int) -> str:
            return (datetime.fromtimestamp(at * 60, IST) + timedelta(seconds=ST_SECOND)).isoformat()
        self.store.replace_st_day(day, [(stamp(at), states) for at, states in frames], trades, source="history",
                                  stock_trades=stock_trades)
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
                      not_rebuilt=skipped_stocks, stock=st_summary(stock_trades, stock_skipped, stock_cfg.capital))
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
        if not self.sectors:                  # a restart after prepare: the cached map
            self.sectors = load_sectors(Path(self.settings.state_database).parent)
        for r in results:
            r["sector"] = self.sectors.get(r.get("symbol"), "Other")
        new = self.store.save_scan(now.date(), now, results)
        ranks = sector_ranks((r["symbol"], r.get("change_pct"), r["sector"]) for r in results if "symbol" in r and not r.get("error"))
        self.sector_now = {r["symbol"]: sector_info(r["sector"], ranks) for r in results if "symbol" in r}
        self.pick_now = {r["symbol"]: ({r["direction"]} if r.get("pick") and r.get("direction") else set())
                         for r in results if "symbol" in r}
        self.fut_now = {r["symbol"]: {"oi": (r.get("components") or {}).get("oi"), "label": (r.get("notes") or {}).get("oi_label")}
                        for r in results if "symbol" in r and not r.get("error")}
        ranks = rank_scan([(r["symbol"], r.get("score")) for r in results if "symbol" in r and not r.get("error")])
        if ranks:
            self.rank_scans.append((mkey(now), ranks))
            tops = {sym for sym, (rank, _) in ranks.items() if rank <= TOP_TRACKED}
            for sym in tops:                 # the best-ranked keep their bars for the simulator and the chart
                self._track_for_sim(now.date(), sym)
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
            "ladder": [{"strike": r["strike"], **{s: {**{k: r[s].get(k) for k in ("security_id", "lot", "display")},
                                                      "expiry": _iso(r[s].get("expiry"))}
                                                  for s in ("CE", "PE") if r.get(s)}} for r in ladder]}


def _iso(value: Any) -> str | None:
    return value.isoformat() if hasattr(value, "isoformat") else (str(value)[:10] if value else None)


def load_st_config(path: Path, book: str = "option") -> ExitConfig:
    """A paper book's settings saved from the simulator (defaults when none or invalid). The book
    decides the instrument: the options book always buys options, the stock book trades the stock."""
    base = dict(STOCK_DEFAULTS) if book == "stock" else {}
    try:
        saved = json.loads(Path(path).read_text(encoding="utf-8"))
        return ExitConfig.from_dict({**base, **saved, "instrument": book})
    except (OSError, ValueError, TypeError):
        return ExitConfig.from_dict(base) if base else ExitConfig()


def backfill_stock_book(store: ScreenerStore, day: date, cfg: ExitConfig) -> dict:
    """Replay a day's stocks paper book from the simulator's saved bars (``st_meta`` / ``st_bars``).

    For days before the stocks book existed, or to redo one with new settings. It replaces that
    day's stock paper trades, marked ``source="simulated"``; the options book is untouched. Only
    the day's picks trade, and every pick has saved bars, so this is what the simulator shows.
    """
    from .screener_sim import _replay, load
    scans = store.rank_scans(day) if cfg.universe != "picks" else []
    ranked = universe_for(cfg, {}, None, scans)[0] if scans else {}
    book, metas, picks, picked_now = load(store, day, extra=set(ranked))
    picks, picked_now = universe_for(cfg, picks, picked_now, scans)
    trades, skipped = _replay(day, cfg, metas, book, picks, picked_now, futures=store.futures_lookup(day, set(picks)),
                              sector=store.sector_lookup(day, load_sectors(Path(store.path).parent)),
                              banned=store.ban_list(day))
    with store._db() as db:
        db.execute("DELETE FROM st_stock_trades WHERE trading_date=?", (day.isoformat(),))
        for trade in trades:
            store._put_trade(db, day, trade, "simulated", "stock")
    missing = sorted(sym for sym in picks if sym not in metas)
    return dict(st_summary(trades, skipped, cfg.capital), day=day.isoformat(), picks=len(picks), missing=missing)


def stock_backfill_main(config: str, day_text: str) -> dict:
    """``python -m quick_scalp_live screener-stock-backfill --day YYYY-MM-DD``: a past day's stocks
    book from saved bars, with the stocks book's current settings (paper only, no API calls)."""
    from .config import load_settings
    now = datetime.now(IST)
    day = now.date() if day_text in ("", "today") else date.fromisoformat(day_text)
    if day > now.date() or (day == now.date() and now.time() < ST_UNTIL):
        raise SystemExit("backfill a past day, or today only after 15:31 (the live run is still writing it)")
    settings = load_settings(config, mode="paper")
    runtime = Path(settings.state_database).parent
    store = ScreenerStore(runtime / "screener.sqlite3")
    return backfill_stock_book(store, day, load_st_config(runtime / ST_STOCK_CONFIG_FILE, "stock"))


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
