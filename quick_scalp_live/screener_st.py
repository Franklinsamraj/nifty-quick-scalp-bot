"""Supertrend (21,1) strategy on the screener's stocks: paper only, never an order.

N2's staged entry, applied to the stocks the smart-money screener picks:

0. **The pick comes first.** A stock is traded only after the momentum screener has picked
   it today (score ±60, 4 of 6 components agreeing, liquid ATM option, no event), and only
   in the pick's direction: a CE pick allows CE trades, a PE pick PE trades. From the
   minute after the pick, the Supertrend rules below decide the entry and the exit, for
   the rest of the day (re-entries included).
1. **Alignment.** The stock's completed 15m, 5m and 3m Supertrends (21,1) all agree:
   all green selects CE, all red selects PE. Each one must come from a bar that closed
   today, and from the latest bar that should have closed, so the first entry is
   possible only after 09:30, when today's first 15m bar closes.
2. **1m option confirmation.** The ATM option pair on completed 1m candles: the chosen
   side's option green and the opposite side's option red. Both must have traded within
   the last ``OPTION_FRESH`` minutes.
3. **Exit (15m-adaptive trail, N2's default).** While the stock's latest completed 15m
   Supertrend agrees with the position, the first completed 5m candle against it closes the
   trade; while the 15m disagrees, the first completed 3m candle against it. The choice is
   re-made every minute, so when the 15m turns and the 3m has already reversed the trade
   exits at once. Or the 15:20 square-off. An exit can be followed at once by an entry on
   the other side when that side passes every check (N2's reversal rule).

One lot per trade. Fills are the option's last traded price at the check (live), or the
open of the next 1-minute bar (history rebuild); charges are an NSE option round trip.
Bars are 1-minute OHLC keyed by minute epoch, so the live feed and the history rebuild run
exactly the same decisions.
"""
from __future__ import annotations

from array import array
from bisect import bisect_right
import math
from dataclasses import dataclass, field, fields
from datetime import date, datetime, time, timedelta
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

from .option_math import greeks
from .record import estimate_costs

IST = ZoneInfo("Asia/Kolkata")
PERIOD, MULTIPLIER = 21, 1.0
ALIGN_TFS = (15, 5, 3)
EXIT_WITH_15M, EXIT_AGAINST_15M = 5, 3     # adaptive trail: 5m while the 15m agrees, else 3m
ENTRY_UNTIL, SQUARE_OFF = time(15, 0), time(15, 20)
OPTION_FRESH = 3                # minutes: the option's last 1m bar must be this recent
ATM_BUFFER = 0.2                # of a strike step: keep the current ATM until clearly past it
SESSION_MINUTES = 375           # 09:15-15:30
OPEN_OFFSET = 9 * 60 + 15
OPTION_WARMUP_BARS = 400        # option 1m bars kept from before today


# ---------------------------------------------------------------- minute arithmetic (IST, no DST)
def mkey(stamp: datetime) -> int:
    """Minute epoch of a timestamp (the bar's start minute)."""
    return int(stamp.timestamp()) // 60


def mtime(minute: int) -> datetime:
    return datetime.fromtimestamp(minute * 60, IST)


def session_offset(minute: int) -> int:
    """Minutes since that day's 09:15 IST."""
    return (minute + 330) % 1440 - OPEN_OFFSET


def day_open(minute: int) -> int:
    return minute - session_offset(minute)


def hhmm(minute: int | None) -> str | None:
    return None if minute is None else mtime(minute).strftime("%H:%M")


# ---------------------------------------------------------------- bars and Supertrend
class Bars:
    """One instrument's 1-minute bars, sorted by minute, in compact arrays."""
    __slots__ = ("t", "o", "h", "l", "c", "version", "merged")

    def __init__(self) -> None:
        self.t, self.o, self.h, self.l, self.c = array("q"), array("d"), array("d"), array("d"), array("d")
        self.version = 0
        self.merged = False           # set by merge(): older bars may have arrived

    def __len__(self) -> int:
        return len(self.t)

    def append(self, minute: int, o: float, h: float, l: float, c: float) -> bool:
        """A live bar; ignored unless it is newer than the last bar held."""
        if self.t and minute <= self.t[-1]:
            return False
        self.t.append(minute); self.o.append(o); self.h.append(h); self.l.append(l); self.c.append(c)
        self.version += 1
        return True

    def merge(self, rows: Iterable[tuple[int, float, float, float, float]]) -> None:
        """History bars; they replace live bars of the same minute (a live first minute is partial)."""
        merged = {self.t[i]: (self.o[i], self.h[i], self.l[i], self.c[i]) for i in range(len(self.t))}
        merged.update({int(m): (float(o), float(h), float(l), float(c)) for m, o, h, l, c in rows})
        self.t, self.o, self.h, self.l, self.c = array("q"), array("d"), array("d"), array("d"), array("d")
        for m in sorted(merged):
            o, h, l, c = merged[m]
            self.t.append(m); self.o.append(o); self.h.append(h); self.l.append(l); self.c.append(c)
        self.version += 1
        self.merged = True

    def trim_before(self, minute: int, keep: int) -> None:
        """Keep at most ``keep`` bars before ``minute`` (option warm-up), and every bar after it."""
        first = bisect_right(self.t, minute - 1)
        cut = max(0, first - keep)
        if cut:
            for name in self.__slots__[:5]:
                setattr(self, name, getattr(self, name)[cut:])
            self.version += 1

    def last_index_before(self, minute: int) -> int:
        """Index of the last bar that started before ``minute`` (-1 if none)."""
        return bisect_right(self.t, minute - 1) - 1

    def bar(self, minute: int) -> tuple[float, float, float, float] | None:
        """(o, h, l, c) of the bar that started at ``minute``, if there is one."""
        i = bisect_right(self.t, minute) - 1
        if i >= 0 and self.t[i] == minute:
            return self.o[i], self.h[i], self.l[i], self.c[i]
        return None


def aggregate(bars: Bars, tf: int) -> tuple[list[int], list[float], list[float], list[float]]:
    """Session bars of ``tf`` minutes aligned to 09:15, complete groups only: (starts, highs, lows, closes)."""
    starts: list[int] = []
    highs: list[float] = []
    lows: list[float] = []
    closes: list[float] = []
    cur, count, hi, lo, cl = None, 0, 0.0, 0.0, 0.0
    for i in range(len(bars.t)):
        m = bars.t[i]
        off = session_offset(m)
        if off < 0 or off >= SESSION_MINUTES:
            continue
        start = m - off % tf
        if start != cur:
            if cur is not None and count == tf:
                starts.append(cur); highs.append(hi); lows.append(lo); closes.append(cl)
            cur, count, hi, lo = start, 0, bars.h[i], bars.l[i]
        count += 1
        hi, lo, cl = max(hi, bars.h[i]), min(lo, bars.l[i]), bars.c[i]
    if cur is not None and count == tf:
        starts.append(cur); highs.append(hi); lows.append(lo); closes.append(cl)
    return starts, highs, lows, closes


def st_series(highs: list[float], lows: list[float], closes: list[float], period: int = PERIOD,
              multiplier: float = MULTIPLIER) -> tuple[list[float | None], list[str]]:
    """indicators.supertrend_series on plain lists (same Wilder ATR algorithm, same output)."""
    n = len(closes)
    values: list[float | None] = [None] * n
    trends = ["NEUTRAL"] * n
    if n < period + 1:
        return values, trends
    trs = [highs[0] - lows[0]] + [max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
                                  for i in range(1, n)]
    atr = sum(trs[:period]) / period
    hl2 = (highs[period - 1] + lows[period - 1]) / 2
    final_upper, final_lower = hl2 + multiplier * atr, hl2 - multiplier * atr
    trend = "UP" if closes[period - 1] > final_upper else "DOWN"
    for i in range(period, n):
        atr = (atr * (period - 1) + trs[i]) / period
        hl2 = (highs[i] + lows[i]) / 2
        upper, lower = hl2 + multiplier * atr, hl2 - multiplier * atr
        prev_close = closes[i - 1]
        final_upper = upper if (upper < final_upper or prev_close > final_upper) else final_upper
        final_lower = lower if (lower > final_lower or prev_close < final_lower) else final_lower
        if trend == "DOWN":
            trend = "UP" if closes[i] > final_upper else "DOWN"
        else:
            trend = "DOWN" if closes[i] < final_lower else "UP"
        values[i], trends[i] = (final_lower if trend == "UP" else final_upper), trend
    return values, trends


@dataclass(frozen=True)
class Reading:
    start: int                  # bar start minute
    end: int                    # bar end minute (start + tf)
    close: float
    value: float | None         # Supertrend level; None while warming up
    trend: str                  # UP, DOWN or NEUTRAL (warming up)


class TrendBook:
    """1-minute bars per instrument key and cached Supertrend series per timeframe."""

    def __init__(self) -> None:
        self.bars: dict[str, Bars] = {}
        self._cache: dict[tuple[str, int], tuple[int, tuple]] = {}

    def of(self, key: str) -> Bars:
        bars = self.bars.get(key)
        if bars is None:
            bars = self.bars[key] = Bars()
        return bars

    def _series(self, key: str, tf: int):
        bars = self.bars.get(key)
        if not bars:
            return None
        hit = self._cache.get((key, tf))
        if hit and hit[0] == bars.version:
            return hit[1]
        starts, highs, lows, closes = aggregate(bars, tf)
        values, trends = st_series(highs, lows, closes)
        series = (starts, closes, values, trends)
        self._cache[(key, tf)] = (bars.version, series)
        return series

    def reading(self, key: str, tf: int, at: int) -> Reading | None:
        """The latest bar of ``tf`` minutes that had closed by minute ``at``."""
        series = self._series(key, tf)
        if not series:
            return None
        starts, closes, values, trends = series
        i = bisect_right(starts, at - tf) - 1
        if i < 0:
            return None
        return Reading(starts[i], starts[i] + tf, closes[i], values[i], trends[i])

    def fill_price(self, key: str, at: int) -> float | None:
        """History fills: the open of the bar starting at ``at`` (or within 2 minutes), else the last close."""
        bars = self.bars.get(key)
        if not bars:
            return None
        i = bisect_right(bars.t, at - 1)
        if i < len(bars.t) and bars.t[i] <= at + 2:
            return bars.o[i]
        return bars.c[i - 1] if i > 0 else None


def bar_rows(bars: Bars | None, after: int, until: int) -> list[tuple[int, float, float, float, float]]:
    """(minute, o, h, l, c) for the bars starting after minute ``after`` and before ``until``."""
    if not bars:
        return []
    i = bisect_right(bars.t, after)
    out = []
    while i < len(bars.t) and bars.t[i] < until:
        out.append((bars.t[i], bars.o[i], bars.h[i], bars.l[i], bars.c[i]))
        i += 1
    return out


def history_rows(raw: Any) -> list[tuple[int, float, float, float, float]]:
    """Dhan /charts/intraday OHLC arrays to (minute, o, h, l, c) rows."""
    data = raw.get("data", raw) if isinstance(raw, dict) else {}
    try:
        stamps, o, h, l, c = (data[k] for k in ("timestamp", "open", "high", "low", "close"))
        return [(int(float(t)) // 60, float(o[i]), float(h[i]), float(l[i]), float(c[i])) for i, t in enumerate(stamps)]
    except (KeyError, TypeError, ValueError, IndexError):
        return []


# ---------------------------------------------------------------- exit settings
# option points, rupees per lot, % of the trade's capital (premium x lot x lots), % of the total capital pool
LEVEL_KINDS = ("off", "pts", "rs", "pct", "pool")
REENTRY_MODES = ("signal", "aligned", "picked", "first")
INSTRUMENTS = ("option", "stock")
SIZE_MODES = ("risk", "fixed", "pct")
STOP_TFS = ("5", "3")
TRAIL_TFS = ("adaptive", "5", "3")
# entry confirmation from the stock's future, read at the latest minute scan before the entry:
# "off"; "agree" = the futures OI component (the day's price/OI pattern and the last 15 minutes')
# points the trade's way; "buildup" = the day's pattern is a fresh build-up the trade's way
# (long build-up for a CE / long, short build-up for a PE / short)
FUT_CONFIRM = ("off", "agree", "buildup")
# which stocks the entry rules run on: "picks" = the smart-money picks (score, agreement, liquidity
# and event gates); "top" = the top_n stocks by |score| at each minute's scan; "all" = every scored
# stock. With "top" and "all" a stock trades in the direction its score leans (CE above 0, PE below).
UNIVERSES = ("picks", "top", "all")
FNO_BAN_GATE = "F&O ban: no new option positions"


def sector_gate(top: int, direction: str, info: dict | None) -> str | None:
    """Why the stock's sector does not allow an entry in ``direction`` (None = it does, or no check).
    ``top`` > 0: a CE / long needs the sector among the ``top`` strongest today (mean change of its
    F&O stocks), a PE / short among the ``top`` weakest."""
    if not top:
        return None
    if not info or not info.get("sector"):
        return "sector: not known"
    name = info["sector"]
    rank = info.get("rank_up" if direction == "CE" else "rank_down")
    if rank is None:
        return f"sector {name}: too few stocks to rank"
    if rank <= top:
        return None
    word = "strongest" if direction == "CE" else "weakest"
    return f"sector {name} is #{rank} {word} today, a {direction} needs the {top} {word}"
FUT_BUILDUP = {"CE": "long build-up", "PE": "short build-up"}


def futures_gate(mode: str, direction: str, fut: dict | None) -> str | None:
    """Why the stock's future does not back an entry in ``direction`` (None = it does, or no check)."""
    if mode == "off":
        return None
    if not fut or (fut.get("oi") is None and not fut.get("label")):
        return "futures: no OI reading yet"
    label = fut.get("label") or "neutral"
    if mode == "buildup":
        return None if label == FUT_BUILDUP[direction] else f"futures: {label}, a {direction} needs {FUT_BUILDUP[direction]}"
    oi = float(fut.get("oi") or 0.0)
    if (oi > 0) if direction == "CE" else (oi < 0):
        return None
    return f"futures OI {oi:+.2f} ({label}) does not back a {direction}"


@dataclass
class ExitConfig:
    """Exit settings of the paper strategy and the simulator. The defaults are the plain rules:
    one lot, no target or stop, the 15m-adaptive trail, re-entry only on a new signal."""
    lots: int = 1
    target_kind: str = "off"
    target: float = 0.0
    stop_kind: str = "off"
    stop: float = 0.0
    be_kind: str = "off"          # breakeven: once up this much, the stop moves to the entry price
    be: float = 0.0
    partial_pct: int = 100        # % of the open lots booked at the target; the rest keeps trailing
    trail: bool = True            # trail the open lots on the stock's Supertrend (21,1)
    trail_tf: str = "adaptive"    # "adaptive": 5m while the 15m agrees, else 3m; or a fixed "5" or "3" minute trail
    # re-entry on a stock already traded today: "signal" = whenever the entry rules align (the day's
    # first pick is enough); "aligned" = the entry rules align AND the stock is still in the pick list;
    # "picked" = straight after a target, at the ATM, while the stock is still in the pick list
    reenter: str = "signal"
    max_open: int = 2             # paper positions open at once across all stocks (0 = no limit)
    capital: float = 0.0          # capital dedicated to stock options (0 = no pool): a trade needs room in it
    strike_offset: int = 0        # strikes from ATM: +1 = one in the money (CE lower, PE higher), -1 = one OTM
    # "option": buy the picked CE / PE. "stock": the same signal trades the stock itself intraday,
    # long on a CE signal and short on a PE signal, with the settings below (the option-only
    # strike, lots, target / stop / breakeven units do not apply).
    instrument: str = "option"
    # stock sizing: "risk" = risk_pct of the capital lost at the stop; "fixed" = per_trade_capital of
    # margin a trade; "pct" = alloc_pct % of the capital still free at entry, as margin
    size_mode: str = "risk"
    risk_pct: float = 1.0         # stock, risk sizing: % of the capital (plus booked P&L) lost if the stop is hit
    per_trade_capital: float = 0.0    # stock, fixed sizing: rupees of margin deployed a trade (position = this x leverage)
    alloc_pct: float = 25.0       # stock, % sizing: % of the free capital deployed as margin a trade
    stop_tf: str = "5"            # stock: the stop sits on the stock's 5m or 3m Supertrend (21,1) at entry
    reward_r: float = 2.0         # stock: target at this multiple of the entry-to-stop distance (0 = no target)
    leverage: float = 5.0         # stock: intraday leverage, 1 to 5; the margin a trade ties up is its value / this
    # F&O sizing, separate from the stock settings: "lots" = ``lots`` a trade; "pct" = as many lots as
    # fo_alloc_pct % of the F&O capital still free at entry pays for (premium x lot size each)
    fo_sizing: str = "lots"
    fo_alloc_pct: float = 25.0
    fut_confirm: str = "off"      # entry needs the stock's future to agree: see FUT_CONFIRM
    universe: str = "picks"       # which stocks may trade: see UNIVERSES
    top_n: int = 3                # universe "top": this many of the best-scored stocks, 1 to 50
    sector_top: int = 0           # 0 = off; else a CE / long needs its sector in the N strongest today, a PE / short the N weakest

    @classmethod
    def from_dict(cls, raw: dict | None) -> "ExitConfig":
        raw = dict(raw or {})
        unknown = set(raw) - {f.name for f in fields(cls)}
        if unknown:
            raise ValueError("unknown exit settings: " + ", ".join(sorted(unknown)))
        cfg = cls(**raw)
        cfg.lots, cfg.partial_pct = int(cfg.lots), int(cfg.partial_pct)
        cfg.trail, cfg.trail_tf = bool(cfg.trail), str(cfg.trail_tf)
        if cfg.trail_tf not in TRAIL_TFS:
            raise ValueError("trail must be adaptive, 5 or 3 (minutes)")
        cfg.max_open, cfg.capital = int(cfg.max_open), float(cfg.capital or 0)
        cfg.strike_offset = int(cfg.strike_offset)
        if not -1 <= cfg.strike_offset <= 3:
            raise ValueError("strike must be 1 OTM to 3 ITM")
        if not 0 <= cfg.max_open <= 10:
            raise ValueError("open positions at once must be 0 (no limit) to 10")
        if cfg.capital < 0:
            raise ValueError("capital cannot be negative")
        if cfg.max_open == 0 and cfg.capital == 0:
            raise ValueError("set a capital for stock options, or a limit on open positions")
        if not 1 <= cfg.lots <= 50:
            raise ValueError("lots must be 1 to 50")
        if not 1 <= cfg.partial_pct <= 100:
            raise ValueError("partial booking must be 1 to 100% of the lots")
        if cfg.reenter not in REENTRY_MODES:
            raise ValueError("re-entry must be signal, aligned, picked or first")
        cfg.universe, cfg.top_n = str(cfg.universe), int(cfg.top_n)
        if cfg.universe not in UNIVERSES:
            raise ValueError("stocks traded must be picks, top or all")
        if cfg.universe == "top" and not 1 <= cfg.top_n <= 50:
            raise ValueError("top-ranked stocks must be 1 to 50")
        cfg.sector_top = int(cfg.sector_top or 0)
        if not 0 <= cfg.sector_top <= 5:
            raise ValueError("sector focus must be 0 (off) to 5 sectors")
        cfg.fut_confirm = str(cfg.fut_confirm)
        if cfg.fut_confirm not in FUT_CONFIRM:
            raise ValueError("futures confirmation must be off, agree or buildup")
        cfg.instrument, cfg.size_mode, cfg.stop_tf = str(cfg.instrument), str(cfg.size_mode), str(cfg.stop_tf)
        cfg.risk_pct, cfg.per_trade_capital = float(cfg.risk_pct or 0), float(cfg.per_trade_capital or 0)
        cfg.alloc_pct = float(cfg.alloc_pct or 0)
        cfg.fo_sizing, cfg.fo_alloc_pct = str(cfg.fo_sizing), float(cfg.fo_alloc_pct or 0)
        if cfg.fo_sizing not in ("lots", "pct"):
            raise ValueError("F&O sizing must be lots or pct")
        if cfg.instrument == "option" and cfg.fo_sizing == "pct" and not (0 < cfg.fo_alloc_pct <= 100 and cfg.capital > 0):
            raise ValueError("F&O % sizing needs the F&O capital set and 1 to 100% of it per trade")
        cfg.reward_r, cfg.leverage = float(cfg.reward_r or 0), float(cfg.leverage or 0)
        if cfg.instrument not in INSTRUMENTS:
            raise ValueError("trade must be option or stock")
        if cfg.instrument == "stock":
            if cfg.size_mode not in SIZE_MODES:
                raise ValueError("stock sizing must be risk or fixed")
            if cfg.size_mode == "risk" and not (0 < cfg.risk_pct <= 5 and cfg.capital > 0):
                raise ValueError("risk sizing needs the capital set and a risk of more than 0 and at most 5% a trade")
            if cfg.size_mode == "fixed" and cfg.per_trade_capital <= 0:
                raise ValueError("fixed sizing needs the margin per trade in rupees")
            if cfg.size_mode == "pct" and not (0 < cfg.alloc_pct <= 100 and cfg.capital > 0):
                raise ValueError("% sizing needs the capital set and 1 to 100% of it per trade")
            if cfg.stop_tf not in STOP_TFS:
                raise ValueError("the stock stop must be on the 5m or 3m Supertrend")
            if not 0 <= cfg.reward_r <= 10:
                raise ValueError("the target must be 0 (off) to 10 times the risk")
            if not 1 <= cfg.leverage <= 5:
                raise ValueError("leverage must be 1 to 5")
            for name in ("target", "stop", "be"):        # option units do not apply to a stock trade
                setattr(cfg, name + "_kind", "off")
                setattr(cfg, name, 0.0)
        for name in ("target", "stop", "be"):
            kind, value = getattr(cfg, name + "_kind"), float(getattr(cfg, name) or 0)
            if kind not in LEVEL_KINDS:
                raise ValueError(f"{name}: unit must be one of {', '.join(LEVEL_KINDS)}")
            if kind != "off" and value <= 0:
                raise ValueError(f"{name}: enter a positive value or turn it off")
            if kind == "pool" and not cfg.capital:
                raise ValueError(f"{name}: % of total capital needs the capital for stock options set")
            if kind == "pct" and value >= 100 and name == "stop":
                raise ValueError("a stop of 100% or more of the capital is no stop")
            setattr(cfg, name, value)
        return cfg

    def to_dict(self) -> dict:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    def points(self, name: str, entry: float, lot: int, lots: int | None = None) -> float | None:
        """A level in option points from the entry: points, rupees per lot, or % of the capital.
        ``lots`` is the trade's lots when they were sized at entry (else ``self.lots``)."""
        kind, value = getattr(self, name + "_kind"), getattr(self, name)
        if kind == "pts":
            return value
        if kind == "rs":
            return value / lot if lot else None
        if kind == "pct":
            return entry * value / 100
        if kind == "pool":                         # rupees out of the whole pool, spread over the trade's units
            units = lot * (lots or self.lots)
            return self.capital * value / 100 / units if units else None
        return None


# ---------------------------------------------------------------- the per-stock tracker
@dataclass
class Position:
    side: str
    strike: float
    security_id: str
    display: str
    lot: int                      # lot size (units per lot)
    entry_at: int
    entry: float
    mark: float | None = None
    exit_tf: int = EXIT_WITH_15M
    lots: int = 1
    open_lots: int = 1
    target_px: float | None = None
    stop_px: float | None = None
    be_px: float | None = None
    be_on: bool = False
    target_done: bool = False
    fills: list = field(default_factory=list)      # [{at, px, lots, reason}]
    high: float | None = None     # the option's high after entry, and when
    high_at: int | None = None
    low: float | None = None      # the option's low after entry, and when
    low_at: int | None = None
    expiry: str | None = None     # the option's expiry (ISO date), for IV and delta
    # the entry snapshot: stock price, IV (% a year), delta, days to expiry, Supertrend levels
    entry_info: dict = field(default_factory=dict)
    spot_high: float | None = None    # the stock's high and low while the trade was open, and when
    spot_high_at: int | None = None
    spot_low: float | None = None
    spot_low_at: int | None = None
    kind: str = "option"          # "option", or "stock" (then lot = 1 and lots = shares)
    sign: int = 1                 # +1 long, -1 short (a stock trade on a PE signal)
    leverage: float = 1.0
    risk_pts: float | None = None     # stock: entry-to-stop distance at entry

    @property
    def margin(self) -> float:
        """Capital the trade ties up: the option premium, or the stock's value / leverage."""
        return self.entry * self.lot * self.lots / (self.leverage or 1.0)

    def seen(self, at: int, high: float, low: float) -> None:
        if self.high is None or high > self.high:
            self.high, self.high_at = high, at
        if self.low is None or low < self.low:
            self.low, self.low_at = low, at

    def seen_spot(self, at: int, high: float, low: float) -> None:
        if self.spot_high is None or high > self.spot_high:
            self.spot_high, self.spot_high_at = high, at
        if self.spot_low is None or low < self.spot_low:
            self.spot_low, self.spot_low_at = low, at


def _move(position: Position, price: float | None) -> float | None:
    return round((price - position.entry) * position.sign, 2) if price is not None else None


def _money(position: Position, price: float | None) -> float | None:
    move = _move(position, price)
    return round(move * position.lot * position.lots, 2) if move is not None else None


def _r2(value: float | None) -> float | None:
    return round(value, 2) if value is not None else None


def _minute_or_none(stamp: str | None) -> int | None:
    return mkey(datetime.fromisoformat(stamp)) if stamp else None


def exit_info(position: Position, spot: float | None, at: int) -> dict[str, Any]:
    """The exit snapshot of a closed trade: the stock price, IV and delta at the last fill, minutes
    held, and how the option moved against the stock (option points per point of the stock)."""
    px = position.fills[-1]["px"] if position.fills else position.mark
    info: dict[str, Any] = {"spot": round(spot, 2) if spot is not None else None,
                            **greeks(position.side, px, spot, position.strike, position.expiry, mtime(at)),
                            "held_min": at - position.entry_at}
    start = position.entry_info.get("spot")
    if start and spot is not None and px is not None:
        info["spot_move"] = round(spot - start, 2)
        info["spot_move_pct"] = round((spot - start) / start * 100, 2)
        if abs(spot - start) >= 0.01 and position.kind == "option":
            info["option_per_stock_pt"] = round((px - position.entry) / (spot - start), 3)
    if position.entry_info.get("iv") is not None and info.get("iv") is not None:
        info["iv_change"] = round(info["iv"] - position.entry_info["iv"], 2)
    return info


def _trend_word(trend: str | None) -> str:
    return {"UP": "green", "DOWN": "red"}.get(trend or "", "warming up")


def equity_intraday_costs(entry: float, exit: float, qty: int, sign: int = 1) -> float:
    """NSE intraday equity round trip: brokerage Rs20 or 0.03% an order (the lower), STT 0.025% of
    the sell, exchange 0.00297%, SEBI Rs10 a crore, stamp 0.003% of the buy, GST 18%."""
    buy, sell = (entry * qty, exit * qty) if sign > 0 else (exit * qty, entry * qty)
    brokerage = min(20.0, buy * 0.0003) + min(20.0, sell * 0.0003)
    exchange, sebi = (buy + sell) * 0.0000297, (buy + sell) * 0.000001
    return brokerage + sell * 0.00025 + buy * 0.00003 + exchange + sebi + 0.18 * (brokerage + exchange + sebi)


def trade_result(position: Position, exit_price: float | None = None) -> dict[str, float]:
    """P&L of a closed trade over all its fills (partials included); charges on the round trip."""
    fills = position.fills or [{"px": exit_price, "lots": position.lots}]
    lots = sum(f["lots"] for f in fills)
    avg = sum(f["px"] * f["lots"] for f in fills) / lots
    qty = lots * position.lot
    if position.kind == "stock":
        charges = round(equity_intraday_costs(position.entry, avg, qty, position.sign), 2)
    else:
        charges = round(estimate_costs({"entry": position.entry, "exit": avg, "quantity": qty, "index": "NIFTY"}), 2)
    gross = sum((f["px"] - position.entry) * f["lots"] for f in fills) * position.lot * position.sign
    out = {"pts": round((avg - position.entry) * position.sign, 2), "exit": round(avg, 2), "charges": charges,
           "pnl": round(gross - charges, 2)}
    if position.risk_pts:
        out["r_multiple"] = round((avg - position.entry) * position.sign / position.risk_pts, 2)
    return out


class StockSt:
    """N2-style Supertrend entries and exits for one stock (paper)."""

    def __init__(self, symbol: str, eq_key: str, ladder: list[dict], lot: int, cfg: ExitConfig | None = None) -> None:
        self.symbol, self.eq_key, self.lot = symbol, eq_key, lot
        self.cfg = cfg or ExitConfig()
        self.ladder = sorted((r for r in ladder if r.get("CE") and r.get("PE")), key=lambda r: r["strike"])
        steps = [b["strike"] - a["strike"] for a, b in zip(self.ladder, self.ladder[1:]) if b["strike"] > a["strike"]]
        self.step_size = min(steps) if steps else None
        self.atm: dict | None = None
        self.position: Position | None = None
        self._last_skip: tuple[str, int] | None = None
        self.entries = 0                                   # paper entries on this stock today

    @staticmethod
    def exit_tf(r15: Reading | None, side: str) -> int:
        """5m while the stock's latest completed 15m Supertrend agrees with the position, else 3m."""
        wanted = "UP" if side == "CE" else "DOWN"
        return EXIT_WITH_15M if r15 is not None and r15.trend == wanted else EXIT_AGAINST_15M

    @staticmethod
    def option_key(row: dict) -> str:
        return f"FNO:{row['security_id']}"

    def pick_atm(self, price: float | None) -> dict | None:
        if price is None or not self.ladder:
            return self.atm
        nearest = min(self.ladder, key=lambda r: abs(r["strike"] - price))
        if self.atm is not None and self.step_size:
            if abs(price - self.atm["strike"]) - abs(price - nearest["strike"]) <= ATM_BUFFER * self.step_size:
                return self.atm
        self.atm = nearest
        return nearest

    def strike_rows(self, rung: dict | None, offset: int | None = None) -> dict[str, tuple[float, dict]]:
        """{side: (strike, row)} traded and confirmed for this ATM rung: ``offset`` strikes in the money
        (CE lower, PE higher; negative = out of the money). A side past the ladder's end is left out."""
        if rung is None:
            return {}
        offset = self.cfg.strike_offset if offset is None else offset
        i = next((k for k, r in enumerate(self.ladder) if r["strike"] == rung["strike"]), None)
        if i is None:
            return {}
        out = {}
        for side, j in (("CE", i - offset), ("PE", i + offset)):
            if 0 <= j < len(self.ladder) and self.ladder[j].get(side):
                out[side] = (self.ladder[j]["strike"], self.ladder[j][side])
        return out

    def sim_rows(self, rung: dict | None) -> list[dict]:
        """The option rows the simulator keeps for an ATM rung: every strike from 1 OTM to 3 ITM, both sides."""
        rows = []
        for offset in range(-1, 4):
            rows += [row for _, row in self.strike_rows(rung, offset).values()]
        return rows

    def restore(self, trade: dict) -> None:
        """An open paper trade written before a restart."""
        lots = int(trade.get("lots") or 1)
        self.position = Position(trade["side"], float(trade["strike"]), str(trade["security_id"]), trade.get("display") or "",
                                 int(trade["lot"]), mkey(datetime.fromisoformat(trade["entry_at"])), float(trade["entry"]),
                                 lots=lots, open_lots=int(trade.get("open_lots") or lots),
                                 target_px=trade.get("target_px"), stop_px=trade.get("stop_px"), be_px=trade.get("be_px"),
                                 be_on=bool(trade.get("be_on")), target_done=bool(trade.get("target_done")),
                                 fills=list(trade.get("fills") or []), high=trade.get("high"), low=trade.get("low"),
                                 high_at=_minute_or_none(trade.get("high_at")), low_at=_minute_or_none(trade.get("low_at")),
                                 expiry=trade.get("expiry"), entry_info=dict(trade.get("entry_info") or {}),
                                 spot_high=trade.get("spot_high"), spot_high_at=_minute_or_none(trade.get("spot_high_at")),
                                 spot_low=trade.get("spot_low"), spot_low_at=_minute_or_none(trade.get("spot_low_at")),
                                 kind=trade.get("instrument") or "option", sign=int(trade.get("sign") or 1),
                                 leverage=float(trade.get("leverage") or 1.0), risk_pts=trade.get("risk_pts"))

    def _no_room(self, px: float, lot: int, open_elsewhere: int, capital_free: float | None,
                 lots: int | None = None) -> str | None:
        """Why a new position cannot be taken now (open-position limit, or not enough capital), else None."""
        cfg = self.cfg
        if cfg.max_open and open_elsewhere >= cfg.max_open:
            return f"{open_elsewhere} position{'' if open_elsewhere == 1 else 's'} open (max {cfg.max_open})"
        need = px * lot * (lots or cfg.lots)
        if capital_free is not None and need > capital_free:
            return f"needs ₹{need:,.0f}, ₹{max(0.0, capital_free):,.0f} free"
        return None

    def _stock_plan(self, side: str, px: float, reads: dict, open_elsewhere: int,
                    capital_free: float | None, equity: float | None) -> dict | str:
        """Shares, stop and target for a stock trade on a CE (long) or PE (short) signal, or why not.

        The stop is the stock's ``stop_tf`` Supertrend at entry. Risk sizing: shares = the capital
        (plus booked P&L) x risk % / the entry-to-stop distance. Fixed sizing: shares = margin per
        trade x leverage / price. % sizing: shares = alloc % of the free capital x leverage / price.
        The margin (value / leverage) must fit in the free capital; a trade that does not fit in full
        is cut to what fits. A reason starting "needs " is a capital skip.
        """
        cfg, sign = self.cfg, (1 if side == "CE" else -1)
        if cfg.max_open and open_elsewhere >= cfg.max_open:
            return f"{open_elsewhere} position{'' if open_elsewhere == 1 else 's'} open (max {cfg.max_open})"
        tf = int(cfg.stop_tf)
        r = reads.get(tf)
        if r is None or r.value is None:
            return f"gate: no {tf}m Supertrend for the stop"
        dist = (px - r.value) * sign
        if dist <= 0:
            return f"gate: {self.symbol} {px:.2f} is not {'above' if sign > 0 else 'below'} its {tf}m Supertrend {r.value:.2f}"
        if cfg.size_mode == "fixed":                   # a set margin: the position is margin x leverage
            qty = int(cfg.per_trade_capital * cfg.leverage // px)
            if qty < 1:
                return f"gate: ₹{cfg.per_trade_capital:,.0f} margin at {cfg.leverage:g}x buys less than 1 share"
        elif cfg.size_mode == "pct":                   # a share of what is free now, as margin
            avail = capital_free if capital_free is not None else (equity if equity is not None else cfg.capital)
            margin = max(0.0, avail) * cfg.alloc_pct / 100
            qty = int(margin * cfg.leverage // px)
            if qty < 1:
                return f"needs ₹{px / cfg.leverage:,.0f} margin for 1 share, {cfg.alloc_pct:g}% of ₹{max(0.0, avail):,.0f} free is ₹{margin:,.0f}"
        else:
            base = equity if equity is not None else cfg.capital
            qty = int(base * cfg.risk_pct / 100 // dist)
            if qty < 1:
                return f"gate: less than 1 share at {cfg.risk_pct:g}% risk"
        cut = False
        if capital_free is not None and qty * px / cfg.leverage > capital_free:
            fits = int(max(0.0, capital_free) * cfg.leverage // px)
            if fits < 1:
                return f"needs ₹{qty * px / cfg.leverage:,.0f} margin, ₹{max(0.0, capital_free):,.0f} free"
            qty, cut = fits, True
        return {"qty": qty, "stop": round(r.value, 2), "dist": dist, "sign": sign, "cut": cut,
                "target": round(px + sign * cfg.reward_r * dist, 2) if cfg.reward_r else None}

    def _enter(self, events: list[dict], side: str, strike: float, row: dict, at: int,
               price: Callable[[str], float | None], spot: float | None, reads: dict,
               open_elsewhere: int, capital_free: float | None, equity: float | None, signal: str) -> str | None:
        """Open a paper position on a signal; None when opened, else the gate text."""
        if self.cfg.instrument == "stock":
            px = price(self.eq_key)
            if px is None or px <= 0:
                return f"no {self.symbol} price"
            plan = self._stock_plan(side, px, reads, open_elsewhere, capital_free, equity)
            if isinstance(plan, str):
                return plan[6:] if plan.startswith("gate: ") else self._skip(events, side, at, 0.0, px, plan)
            self.position = self._open_stock(side, at, px, plan, reads)
            if plan["cut"]:
                signal += f" · cut to {plan['qty']} shares to fit the free capital"
        else:
            px = price(self.option_key(row))
            if px is None or px <= 0:
                return f"no {side} price"
            lot = int(row.get("lot") or self.lot)
            lots = self._fo_lots(px, lot, capital_free)
            why = lots if isinstance(lots, str) else self._no_room(px, lot, open_elsewhere, capital_free, lots)
            if why:
                return self._skip(events, side, at, strike, px, why)
            self.position = self._open(side, strike, row, at, px, price(self.eq_key) or spot, reads, lots)
        events.append(dict(self._trade(self.position), type="entry", signal=signal))
        return None

    def _open_stock(self, side: str, at: int, px: float, plan: dict, reads: dict) -> Position:
        self.entries += 1
        sign, qty = plan["sign"], plan["qty"]
        info: dict[str, Any] = {"spot": round(px, 2), "stop_tf": int(self.cfg.stop_tf),
                                "risk_pts": round(plan["dist"], 2), "risk_rs": round(plan["dist"] * qty, 2),
                                "exposure": round(px * qty, 2)}
        for tf in ALIGN_TFS:
            r = reads.get(tf)
            if r is not None and r.value:
                info[f"st{tf}"] = round(r.value, 2)
                info[f"st{tf}_gap_pct"] = round((px - r.value) / r.value * 100, 2)
        return Position(side, 0.0, self.eq_key.split(":", 1)[-1], f"{self.symbol} {'LONG' if sign > 0 else 'SHORT'}",
                        1, at, px, px, lots=qty, open_lots=qty, target_px=plan["target"], stop_px=plan["stop"],
                        entry_info=info, spot_high=px, spot_high_at=at, spot_low=px, spot_low_at=at,
                        kind="stock", sign=sign, leverage=self.cfg.leverage, risk_pts=round(plan["dist"], 4),
                        high=px, high_at=at, low=px, low_at=at)

    def _fo_lots(self, px: float, lot: int, capital_free: float | None) -> int | str:
        """Lots for an F&O entry: the set lots, or what fo_alloc_pct % of the free F&O capital pays for.
        A reason (str) when not even one lot fits; it starts "needs ", so it counts as a capital skip."""
        cfg = self.cfg
        if cfg.fo_sizing != "pct":
            return cfg.lots
        free = capital_free if capital_free is not None else cfg.capital
        budget = max(0.0, free) * cfg.fo_alloc_pct / 100
        lots = min(50, int(budget // (px * lot))) if px > 0 and lot else 0
        if lots < 1:
            return (f"needs ₹{px * lot:,.0f} for 1 lot, {cfg.fo_alloc_pct:g}% of ₹{max(0.0, free):,.0f} "
                    f"free is ₹{budget:,.0f}")
        return lots

    def _skip(self, events: list[dict], side: str, at: int, strike: float, px: float, why: str) -> str:
        if self._last_skip != (side, at - 1):            # a signal that persists counts once
            events.append({"type": "skipped", "symbol": self.symbol, "side": side, "at": hhmm(at),
                           "strike": strike, "entry": px, "why": why})
        self._last_skip = (side, at)
        return f"signal skipped: {why}"

    def _open(self, side: str, strike: float, row: dict, at: int, px: float,
              spot: float | None = None, reads: dict | None = None, lots: int | None = None) -> Position:
        self.entries += 1
        cfg, lot = self.cfg, int(row.get("lot") or self.lot)
        lots = lots or cfg.lots
        expiry = row.get("expiry")
        expiry = expiry.isoformat() if hasattr(expiry, "isoformat") else (str(expiry)[:10] if expiry else None)
        info: dict[str, Any] = {"spot": round(spot, 2) if spot is not None else None,
                                **greeks(side, px, spot, float(strike), expiry, mtime(at))}
        for tf in ALIGN_TFS:                     # how far the stock sits from each Supertrend, in %
            r = (reads or {}).get(tf)
            if r is not None and r.value and spot:
                info[f"st{tf}"] = round(r.value, 2)
                info[f"st{tf}_gap_pct"] = round((spot - r.value) / r.value * 100, 2)
        tgt, stp, be = (cfg.points(n, px, lot, lots) for n in ("target", "stop", "be"))
        return Position(side, float(strike), str(row["security_id"]), row.get("display") or "", lot, at, px, px,
                        lots=lots, open_lots=lots, expiry=expiry, entry_info=info,
                        spot_high=spot, spot_high_at=at if spot is not None else None,
                        spot_low=spot, spot_low_at=at if spot is not None else None,
                        target_px=round(px + tgt, 2) if tgt else None,
                        stop_px=round(px - stp, 2) if stp and stp < px else None,
                        be_px=round(px + be, 2) if be else None, high=px, high_at=at, low=px)

    def _trade(self, position: Position) -> dict:
        return {"symbol": self.symbol, "side": position.side, "strike": position.strike,
                "security_id": position.security_id, "display": position.display, "lot": position.lot,
                "lots": position.lots, "open_lots": position.open_lots,
                "entry_at": mtime(position.entry_at).isoformat(), "entry": position.entry,
                "target_px": position.target_px, "stop_px": position.stop_px, "be_px": position.be_px,
                "be_on": position.be_on, "target_done": position.target_done, "fills": list(position.fills),
                "high": position.high, "low": position.low,
                "high_at": mtime(position.high_at).isoformat() if position.high_at is not None else None,
                # best and worst after entry, in the trade's favour (a short gains as the price falls)
                "max_pts": _move(position, position.low if position.sign < 0 else position.high),
                "max_pnl": _money(position, position.low if position.sign < 0 else position.high),
                "low_at": mtime(position.low_at).isoformat() if position.low_at is not None else None,
                "min_pts": _move(position, position.high if position.sign < 0 else position.low),
                "min_pnl": _money(position, position.high if position.sign < 0 else position.low),
                "expiry": position.expiry, "entry_info": dict(position.entry_info),
                "spot_high": _r2(position.spot_high), "spot_low": _r2(position.spot_low),
                "spot_high_at": mtime(position.spot_high_at).isoformat() if position.spot_high_at is not None else None,
                "spot_low_at": mtime(position.spot_low_at).isoformat() if position.spot_low_at is not None else None,
                # premium x lot size x lots: all an option buyer pays; a stock trade's value / leverage
                "capital": round(position.margin, 2),
                "instrument": position.kind, "sign": position.sign, "leverage": position.leverage,
                "risk_pts": position.risk_pts, "qty": position.lot * position.lots,
                "exposure": round(position.entry * position.lot * position.lots, 2)}

    def _fill(self, pos: Position, at: int, px: float, lots: int, reason: str) -> None:
        pos.fills.append({"at": hhmm(at), "px": round(px, 2), "lots": lots, "reason": reason})
        pos.open_lots -= lots

    def step(self, at: int, book: TrendBook, price: Callable[[str], float | None],
             event: str | None = None, picks: dict[str, int] | None = None,
             picked_now: set[str] | None = None, open_elsewhere: int = 0,
             capital_free: float | None = None, equity: float | None = None,
             futures: dict | None = None, sector: dict | None = None,
             banned: bool = False) -> tuple[dict, list[dict]]:
        """Run the checks for the minute that has just closed (bars before ``at``).

        ``picks`` maps a direction (CE / PE) to the minute the screener picked the stock that
        way; entries are allowed only in a picked direction from the next minute. ``None``
        means no pick gate (tests of the Supertrend rules alone). ``picked_now`` is the set of
        directions the stock passes the pick gates in at the latest scan (for re-entry after a target).
        ``open_elsewhere`` counts the paper positions open in other stocks: no new entry once
        that reaches ``cfg.max_open``; ``capital_free`` is what is left of the capital pool (``None``
        = no pool): a position whose premium x lot size x lots does not fit is not taken. Either way
        the signal is reported as skipped. ``futures`` is the stock future's OI reading at the latest
        scan ({"oi": component, "label": the day's pattern}), for ``cfg.fut_confirm``; ``sector`` its
        sector's rank today ({"sector", "rank_up", "rank_down"}), for ``cfg.sector_top``. ``banned``:
        the stock is in NSE's F&O ban period today, so the options book opens no new position in it
        (exits go on; the stock itself, the equity book, is not restricted).
        """
        allowed = None if picks is None else {side for side, minute in picks.items() if minute < at}
        open_m = day_open(at)
        now_t = mtime(at).time()
        reads = {tf: book.reading(self.eq_key, tf, at) for tf in (15, 5, 3, 1)}
        spot = reads[1].close if reads[1] else None
        events: list[dict] = []
        # -- exits first: stop, target (all or part of the lots), breakeven, then the trail
        pos = self.position
        reenter_side = None
        if pos is not None:
            cfg = self.cfg
            okey = f"FNO:{pos.security_id}" if pos.kind == "option" else self.eq_key
            px = price(okey)
            if px is not None:
                pos.mark = px
            # the option's bar for the minute just closed, from the entry minute on
            bar = book.bars[okey].bar(at - 1) if okey in book.bars and at - 1 >= pos.entry_at else None
            if bar is not None:
                pos.seen(at - 1, bar[1], bar[2])
            elif px is not None:
                pos.seen(at, px, px)
            sbar = (book.bars[self.eq_key].bar(at - 1)
                    if self.eq_key in book.bars and at - 1 >= pos.entry_at else None)
            if sbar is not None:
                pos.seen_spot(at - 1, sbar[1], sbar[2])
            booked = False
            if now_t >= SQUARE_OFF:
                if px is not None:
                    self._fill(pos, at, px, pos.open_lots, "15:20 square-off")
            elif bar is not None:
                o, h, l, _c = bar
                long = pos.sign > 0                          # a short is stopped on the high, targets the low
                if pos.stop_px is not None and (l <= pos.stop_px if long else h >= pos.stop_px):
                    self._fill(pos, at, min(pos.stop_px, o) if long else max(pos.stop_px, o), pos.open_lots,
                               "breakeven stop" if pos.be_on and (pos.stop_px - pos.entry) * pos.sign >= 0
                               else f"stop {pos.stop_px:.2f}")
                elif (pos.target_px is not None and not pos.target_done
                      and (h >= pos.target_px if long else l <= pos.target_px)):
                    lots = min(pos.open_lots, max(1, math.ceil(pos.open_lots * cfg.partial_pct / 100)))
                    self._fill(pos, at, max(pos.target_px, o) if long else min(pos.target_px, o), lots,
                               f"target {pos.target_px:.2f}")
                    pos.target_done = booked = True
                if (pos.open_lots and pos.be_px is not None and not pos.be_on
                        and (h >= pos.be_px if long else l <= pos.be_px)):
                    pos.be_on = True                         # from the next bar the stop sits at the entry
                    pos.stop_px = (max(pos.stop_px or 0.0, pos.entry) if long
                                   else min(pos.stop_px if pos.stop_px is not None else math.inf, pos.entry))
            if pos.open_lots and cfg.trail and now_t < SQUARE_OFF:
                tf = self.exit_tf(reads[15], pos.side) if cfg.trail_tf == "adaptive" else int(cfg.trail_tf)
                pos.exit_tf = tf
                r = reads[tf]
                if r and r.end > pos.entry_at and r.trend == ("DOWN" if pos.side == "CE" else "UP") and px is not None:
                    self._fill(pos, at, px, pos.open_lots,
                               f"{self.symbol} {tf}m close {r.close:.2f} {'below' if pos.side == 'CE' else 'above'} "
                               f"Supertrend {r.value:.2f} (21,1)" + (f" · 15m {'with' if tf == EXIT_WITH_15M else 'against'} the trade"
                                                       if cfg.trail_tf == "adaptive" else f" · {tf}m trail"))
            if pos.open_lots <= 0:
                trade = dict(self._trade(pos), exit_at=mtime(at).isoformat(), reason=pos.fills[-1]["reason"],
                             **trade_result(pos))
                trade["exit_info"] = exit_info(pos, price(self.eq_key) or spot, at)
                events.append(dict(trade, type="exit"))
                if pos.target_done and cfg.reenter == "picked":
                    reenter_side = pos.side
                self.position = pos = None
            elif booked:
                events.append(dict(self._trade(pos), type="partial"))
        # -- entry checks
        tf_state: dict[str, Any] = {}
        stale: list[str] = []
        problem = None
        for tf in ALIGN_TFS:
            r = reads[tf]
            expected = open_m + (min(max(session_offset(at), 0), SESSION_MINUTES) // tf) * tf
            tf_state[str(tf)] = r.trend if r else None
            if expected == open_m:
                problem = problem or f"{tf}m: today's first bar has not closed"
                stale.append(str(tf))
            elif r is None or r.trend == "NEUTRAL":
                problem = problem or f"{tf}m warming up"
            elif r.end != expected:
                problem = problem or f"{tf}m bar missing (last {hhmm(r.end)})"
                stale.append(str(tf))
        trends = [reads[tf].trend if reads[tf] else None for tf in ALIGN_TFS]
        direction = "CE" if all(t == "UP" for t in trends) else "PE" if all(t == "DOWN" for t in trends) else None
        rung = self.pick_atm(spot)
        chosen = self.strike_rows(rung)                # ATM, or the configured strikes in / out of the money
        legs: dict[str, dict] = {}
        for side in ("CE", "PE"):
            row = chosen[side][1] if side in chosen else None
            if row:
                okey = self.option_key(row)
                r = book.reading(okey, 1, at)
                legs[side] = {"security_id": row["security_id"], "display": row.get("display"),
                              "trend": r.trend if r else None, "value": r.value if r else None,
                              "close": r.close if r else None, "bar": hhmm(r.start) if r else None,
                              "fresh": bool(r and r.end >= at - OPTION_FRESH + 1), "ltp": price(okey),
                              "strike": chosen[side][0]}
        gate = None
        signal = False
        if (reenter_side and self.position is None and now_t < ENTRY_UNTIL and picked_now is not None
                and reenter_side in picked_now and reenter_side in chosen):
            strike, row = chosen[reenter_side]
            what = "the stock" if self.cfg.instrument == "stock" else f"strike {strike:g}"
            gate = (FNO_BAN_GATE if banned and self.cfg.instrument == "option" else None) or \
                futures_gate(self.cfg.fut_confirm, reenter_side, futures) or \
                sector_gate(self.cfg.sector_top, reenter_side, sector)
            if gate is None:
                gate = self._enter(events, reenter_side, strike, row, at, price, spot, reads, open_elsewhere,
                                   capital_free, equity, f"re-entry after the target: still a {reenter_side} pick, {what}")
                signal = gate is None
        if self.position is not None:
            gate = None
        elif gate:
            pass                                           # the re-entry above was skipped
        elif now_t >= ENTRY_UNTIL:
            gate = "no new entries after 15:00"
        elif event:
            gate = f"event: {event}"
        elif banned and self.cfg.instrument == "option":
            gate = FNO_BAN_GATE
        elif allowed is not None and not allowed:
            gate = {"top": f"not in the top {self.cfg.top_n} by score yet", "all": "no score yet"}.get(
                self.cfg.universe, "no smart-money pick yet")
        elif problem:
            gate = problem
        elif direction is None:
            gate = "not aligned: " + " · ".join(f"{tf}m {_trend_word(t)}" for tf, t in zip(ALIGN_TFS, trends))
        elif allowed is not None and direction not in allowed:
            gate = f"Supertrend says {direction}, the pick was {'/'.join(sorted(allowed))}"
        elif fut_why := futures_gate(self.cfg.fut_confirm, direction, futures):
            gate = fut_why
        elif sector_why := sector_gate(self.cfg.sector_top, direction, sector):
            gate = sector_why
        elif (self.cfg.reenter == "aligned" and self.entries and picked_now is not None
              and direction not in picked_now):
            gate = "re-entry needs the stock still in the pick list"
        elif self.cfg.reenter == "first" and self.entries:
            gate = "first alignment only: this stock has traded today"
        elif rung is None or set(legs) != {"CE", "PE"}:
            gate = "no option pair at the chosen strikes"
        else:
            other = "PE" if direction == "CE" else "CE"
            sel, opp = legs[direction], legs[other]
            if sel["trend"] in (None, "NEUTRAL"):
                gate = f"{direction} 1m warming up"
            elif opp["trend"] in (None, "NEUTRAL"):
                gate = f"{other} 1m warming up"
            elif not sel["fresh"]:
                gate = f"{direction} 1m: no trade since {sel['bar']}"
            elif not opp["fresh"]:
                gate = f"{other} 1m: no trade since {opp['bar']}"
            elif sel["trend"] != "UP":
                gate = f"{direction} 1m red"
            elif opp["trend"] != "DOWN":
                gate = f"{other} 1m green"
            else:
                strike, row = chosen[direction]
                text = ((f"{direction} pick {hhmm(picks[direction])}, " if picks else "") +
                        f"15m·5m·3m {'green' if direction == 'CE' else 'red'}, {direction} 1m green, {other} 1m red")
                if self.cfg.instrument == "stock":
                    text += f" · {'long' if direction == 'CE' else 'short'} the stock, stop on the {self.cfg.stop_tf}m Supertrend"
                gate = self._enter(events, direction, strike, row, at, price, spot, reads, open_elsewhere,
                                   capital_free, equity, text)
                signal = gate is None
        pos = self.position
        lean = pos.side if pos else direction
        lean_leg = legs.get(lean) if lean else None
        lean_px = pos.entry if pos else (lean_leg and (lean_leg["ltp"] or lean_leg["close"]))
        if pos is not None:
            lean_capital = round(pos.margin)
        elif self.cfg.instrument == "stock":
            lean_capital = None                          # set by the stop distance at entry
        elif lean_px:
            fo = self._fo_lots(lean_px, self.lot, capital_free)
            lean_capital = round(lean_px * self.lot * fo) if isinstance(fo, int) else None
        else:
            lean_capital = None
        state = {"symbol": self.symbol, "at": hhmm(at), "price": spot, "lot": self.lot,
                 "capital": lean_capital,
                 "t": {**tf_state, "1": reads[1].trend if reads[1] else None},
                 "v": {str(tf): (round(reads[tf].value, 2) if reads[tf] and reads[tf].value is not None else None)
                       for tf in (15, 5, 3, 1)},
                 "stale": stale, "dir": direction, "atm": rung["strike"] if rung else None,
                 "ce": legs.get("CE"), "pe": legs.get("PE"), "signal": signal, "gate": gate, "event": event, "ban": banned,
                 "picks": None if picks is None else {side: hhmm(minute) for side, minute in sorted(picks.items())
                                                      if minute < at},
                 "pos": None if pos is None else {"side": pos.side, "strike": pos.strike, "display": pos.display,
                                                  "entry": pos.entry, "entry_at": hhmm(pos.entry_at), "mark": pos.mark,
                                                  "lot": pos.lot, "exit_tf": pos.exit_tf, "lots": pos.lots,
                                                  "open_lots": pos.open_lots, "target_px": pos.target_px,
                                                  "stop_px": pos.stop_px, "be_on": pos.be_on,
                                                  "instrument": pos.kind, "sign": pos.sign,
                                                  "pts": round((pos.mark - pos.entry) * pos.sign, 2)
                                                  if pos.mark is not None else None}}
        return state, events


# ---------------------------------------------------------------- rebuilding a past day from history
def session_minutes(day: date) -> list[int]:
    """The check minutes of a session: 09:16 ... 15:30 (each checks the minute before)."""
    start = mkey(datetime.combine(day, time(9, 15), IST))
    return [start + i for i in range(1, SESSION_MINUTES + 1)]


def atm_strikes_used(tracker: StockSt, book: TrendBook, day: date) -> list[dict]:
    """Every ATM rung the tracker would pick through the day (for fetching option history)."""
    probe = StockSt(tracker.symbol, tracker.eq_key, tracker.ladder, tracker.lot)
    used: dict[float, dict] = {}
    for at in session_minutes(day):
        r = book.reading(tracker.eq_key, 1, at)
        rung = probe.pick_atm(r.close if r else None)
        if rung:
            used[rung["strike"]] = rung
    return [used[k] for k in sorted(used)]


def replay_day(day: date, trackers: list[StockSt], book: TrendBook,
               events_by_symbol: dict[str, str] | None = None,
               picks: dict[str, dict[str, int]] | None = None,
               picked_now: Callable[[str, int], set[str]] | None = None,
               keep_frames: bool = True, limit_capital: bool = True,
               futures: Callable[[str, int], dict | None] | None = None,
               sector: Callable[[str, int], dict | None] | None = None,
               banned: set[str] | None = None) -> tuple[list[tuple[int, list[dict]]], list[dict], list[dict]]:
    """Run every tracker through a whole session on history bars: (frames, trades, skipped signals).

    ``picks`` is {symbol: {direction: pick minute}}; ``None`` runs without the pick gate.
    ``limit_capital`` False takes every signal while sizing from the same capital (what going
    live would need to fund them all).
    """
    frames: list[tuple[int, list[dict]]] = []
    trades: dict[tuple[str, str], dict] = {}
    events_by_symbol = events_by_symbol or {}
    skipped: list[dict] = []
    pool = trackers[0].cfg.capital if trackers else 0.0
    booked = 0.0
    for at in session_minutes(day):
        states = []
        for tracker in step_order(trackers, picks):
            open_elsewhere = sum(1 for t in trackers if t is not tracker and t.position is not None)
            free = capital_free(pool, booked, trackers) if limit_capital else None
            state, events = tracker.step(at, book, lambda key, at=at: book.fill_price(key, at),
                                         events_by_symbol.get(tracker.symbol),
                                         None if picks is None else picks.get(tracker.symbol, {}),
                                         picked_now(tracker.symbol, at) if picked_now else None, open_elsewhere, free,
                                         pool + booked if pool else None,
                                         futures(tracker.symbol, at) if futures else None,
                                         sector(tracker.symbol, at) if sector else None,
                                         bool(banned and tracker.symbol in banned))
            states.append(state)
            for ev in events:          # an exit carries the entry fields too; the entry adds the signal
                if ev["type"] == "skipped":
                    skipped.append(ev)
                    continue
                if ev["type"] == "exit":
                    booked += ev.get("pnl") or 0.0
                trades.setdefault((ev["symbol"], ev["entry_at"]), {}).update(
                    {k: v for k, v in ev.items() if k != "type"})
        if keep_frames:
            frames.append((at, sorted(states, key=lambda s: s["symbol"])))
    return frames, list(trades.values()), skipped


def capital_free(pool: float, booked: float, trackers: list[StockSt]) -> float | None:
    """What is left of the capital pool: the pool plus booked P&L, less the capital open positions tie up."""
    if not pool:
        return None
    locked = sum(t.position.margin for t in trackers if t.position is not None)
    return pool + booked - locked


def step_order(trackers: list[StockSt], picks: dict[str, dict[str, int]] | None) -> list[StockSt]:
    """Open positions first (their exits free slots), then the earliest picks."""
    def key(t: StockSt):
        first = min((picks or {}).get(t.symbol, {}).values(), default=10 ** 12)
        return (t.position is None, first, t.symbol)
    return sorted(trackers, key=key)


def capital_of(trade: dict) -> float:
    """Capital one paper trade used: entry premium x lot size x lots (an option buyer pays only the premium)."""
    return float(trade.get("capital") or (trade.get("entry") or 0) * (trade.get("lot") or 0) * (trade.get("lots") or 1))


def peak_capital(trades: list[dict]) -> float:
    """Most capital the trades tied up at one time (an exit at the same minute frees it first)."""
    moves = []
    for t in trades:
        moves.append((t["entry_at"], 1, capital_of(t)))
        if t.get("exit_at"):
            moves.append((t["exit_at"], 0, -capital_of(t)))
    held = peak = 0.0
    for _, _, amount in sorted(moves):
        held += amount
        peak = max(peak, held)
    return round(peak)


def capital_needed(trades: list[dict]) -> float:
    """Least starting capital that funds these trades as they ran, for going live.

    At every entry and exit: the capital open trades tie up (premium x lot size x lots, held
    until the trade fully exits) plus the booked losses so far. Booked profit is not counted
    on to fund later trades, so this is on the safe side. Charges are inside the booked P&L.
    """
    moves = []
    for t in trades:
        moves.append((t["entry_at"], 1, capital_of(t), 0.0))
        if t.get("exit_at"):
            moves.append((t["exit_at"], 0, -capital_of(t), t.get("pnl") or 0.0))
    locked = booked = need = 0.0
    for _, _, cap, pnl in sorted(moves):
        locked += cap
        booked += pnl
        need = max(need, locked + max(0.0, -booked))
    return round(need)


def pool_stats(trades: list[dict], pool: float) -> dict[str, Any]:
    """The capital pool through the day: start, end, return % and the least that was free."""
    if not pool:
        return {}
    moves = []
    for t in trades:
        moves.append((t["entry_at"], 1, -capital_of(t), 0.0))
        if t.get("exit_at"):
            moves.append((t["exit_at"], 0, capital_of(t), t.get("pnl") or 0.0))
    free = lowest = pool
    for _, _, cap, pnl in sorted(moves):
        free += cap + pnl
        lowest = min(lowest, free)
    end = pool + sum(t.get("pnl") or 0 for t in trades if t.get("exit_at"))
    return {"pool": round(pool), "pool_end": round(end), "pool_return_pct": round((end / pool - 1) * 100, 2),
            "pool_lowest_free": round(lowest)}


def summary(trades: list[dict], skipped: list[dict] | None = None, pool: float = 0.0) -> dict[str, Any]:
    closed = [t for t in trades if t.get("exit_at")]
    wins = [t for t in closed if (t.get("pnl") or 0) > 0]
    caps = [capital_of(t) for t in trades]
    return {"trades": len(closed), "open": len(trades) - len(closed), "wins": len(wins),
            "pnl": round(sum(t.get("pnl") or 0 for t in closed), 2),
            "pts": round(sum(t.get("pts") or 0 for t in closed), 2),
            "charges": round(sum(t.get("charges") or 0 for t in closed), 2),
            "capital_avg": round(sum(caps) / len(caps)) if caps else None,
            "capital_min": round(min(caps)) if caps else None,
            "capital_needed": capital_needed(trades) if trades else None,
            "capital_max": round(max(caps)) if caps else None,
            "capital_peak": peak_capital(trades) if trades else None,
            "max_pnl": round(sum(t.get("max_pnl") or 0 for t in closed), 2),   # had every trade exited at its high
            "skipped": len(skipped or []), **pool_stats(trades, pool)}


RULES = {"period": PERIOD, "multiplier": MULTIPLIER, "align": list(ALIGN_TFS), "needs_pick": True,
         "exit_with_15m": EXIT_WITH_15M, "exit_against_15m": EXIT_AGAINST_15M,
         "entry_until": ENTRY_UNTIL.strftime("%H:%M"), "square_off": SQUARE_OFF.strftime("%H:%M"),
         "option_fresh_minutes": OPTION_FRESH}
