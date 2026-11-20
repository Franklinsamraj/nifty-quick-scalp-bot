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
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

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
    __slots__ = ("t", "o", "h", "l", "c", "version")

    def __init__(self) -> None:
        self.t, self.o, self.h, self.l, self.c = array("q"), array("d"), array("d"), array("d"), array("d")
        self.version = 0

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


def history_rows(raw: Any) -> list[tuple[int, float, float, float, float]]:
    """Dhan /charts/intraday OHLC arrays to (minute, o, h, l, c) rows."""
    data = raw.get("data", raw) if isinstance(raw, dict) else {}
    try:
        stamps, o, h, l, c = (data[k] for k in ("timestamp", "open", "high", "low", "close"))
        return [(int(float(t)) // 60, float(o[i]), float(h[i]), float(l[i]), float(c[i])) for i, t in enumerate(stamps)]
    except (KeyError, TypeError, ValueError, IndexError):
        return []


# ---------------------------------------------------------------- the per-stock tracker
@dataclass
class Position:
    side: str
    strike: float
    security_id: str
    display: str
    lot: int
    entry_at: int
    entry: float
    mark: float | None = None
    exit_tf: int = EXIT_WITH_15M


def _trend_word(trend: str | None) -> str:
    return {"UP": "green", "DOWN": "red"}.get(trend or "", "warming up")


def trade_result(position: Position, exit_price: float) -> dict[str, float]:
    pts = round(exit_price - position.entry, 2)
    charges = round(estimate_costs({"entry": position.entry, "exit": exit_price, "quantity": position.lot,
                                    "index": "NIFTY"}), 2)
    return {"pts": pts, "charges": charges, "pnl": round(pts * position.lot - charges, 2)}


class StockSt:
    """N2-style Supertrend entries and exits for one stock (paper)."""

    def __init__(self, symbol: str, eq_key: str, ladder: list[dict], lot: int) -> None:
        self.symbol, self.eq_key, self.lot = symbol, eq_key, lot
        self.ladder = sorted((r for r in ladder if r.get("CE") and r.get("PE")), key=lambda r: r["strike"])
        steps = [b["strike"] - a["strike"] for a, b in zip(self.ladder, self.ladder[1:]) if b["strike"] > a["strike"]]
        self.step_size = min(steps) if steps else None
        self.atm: dict | None = None
        self.position: Position | None = None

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

    def restore(self, trade: dict) -> None:
        """An open paper trade written before a restart."""
        self.position = Position(trade["side"], float(trade["strike"]), str(trade["security_id"]), trade.get("display") or "",
                                 int(trade["lot"]), mkey(datetime.fromisoformat(trade["entry_at"])), float(trade["entry"]))

    def _trade(self, position: Position) -> dict:
        return {"symbol": self.symbol, "side": position.side, "strike": position.strike,
                "security_id": position.security_id, "display": position.display, "lot": position.lot,
                "entry_at": mtime(position.entry_at).isoformat(), "entry": position.entry,
                "capital": round(position.entry * position.lot, 2)}     # premium x lot: all a buyer pays

    def step(self, at: int, book: TrendBook, price: Callable[[str], float | None],
             event: str | None = None, picks: dict[str, int] | None = None) -> tuple[dict, list[dict]]:
        """Run the checks for the minute that has just closed (bars before ``at``).

        ``picks`` maps a direction (CE / PE) to the minute the screener picked the stock that
        way; entries are allowed only in a picked direction from the next minute. ``None``
        means no pick gate (tests of the Supertrend rules alone).
        """
        allowed = None if picks is None else {side for side, minute in picks.items() if minute < at}
        open_m = day_open(at)
        now_t = mtime(at).time()
        reads = {tf: book.reading(self.eq_key, tf, at) for tf in (15, 5, 3, 1)}
        spot = reads[1].close if reads[1] else None
        events: list[dict] = []
        # -- exits first
        pos = self.position
        if pos is not None:
            okey = f"FNO:{pos.security_id}"
            tf = self.exit_tf(reads[15], pos.side)
            pos.exit_tf = tf
            r = reads[tf]
            reason = None
            if now_t >= SQUARE_OFF:
                reason = "15:20 square-off"
            elif r and r.end > pos.entry_at and r.trend == ("DOWN" if pos.side == "CE" else "UP"):
                reason = (f"{self.symbol} {tf}m close {r.close:.2f} {'below' if pos.side == 'CE' else 'above'} "
                          f"Supertrend {r.value:.2f} (21,1) · 15m {'with' if tf == EXIT_WITH_15M else 'against'} the trade")
            px = price(okey)
            if px is not None:
                pos.mark = px
            if reason and px is not None:
                trade = dict(self._trade(pos), exit_at=mtime(at).isoformat(), exit=px, reason=reason,
                             **trade_result(pos, px))
                events.append(dict(trade, type="exit"))
                self.position = pos = None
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
        legs: dict[str, dict] = {}
        for side in ("CE", "PE"):
            row = rung.get(side) if rung else None
            if row:
                okey = self.option_key(row)
                r = book.reading(okey, 1, at)
                legs[side] = {"security_id": row["security_id"], "display": row.get("display"),
                              "trend": r.trend if r else None, "value": r.value if r else None,
                              "close": r.close if r else None, "bar": hhmm(r.start) if r else None,
                              "fresh": bool(r and r.end >= at - OPTION_FRESH + 1), "ltp": price(okey)}
        gate = None
        signal = False
        if self.position is not None:
            gate = None
        elif now_t >= ENTRY_UNTIL:
            gate = "no new entries after 15:00"
        elif event:
            gate = f"event: {event}"
        elif allowed is not None and not allowed:
            gate = "no smart-money pick yet"
        elif problem:
            gate = problem
        elif direction is None:
            gate = "not aligned: " + " · ".join(f"{tf}m {_trend_word(t)}" for tf, t in zip(ALIGN_TFS, trends))
        elif allowed is not None and direction not in allowed:
            gate = f"Supertrend says {direction}, the pick was {'/'.join(sorted(allowed))}"
        elif rung is None or set(legs) != {"CE", "PE"}:
            gate = "no ATM option pair"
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
                row = rung[direction]
                px = price(self.option_key(row))
                if px is None or px <= 0:
                    gate = f"no {direction} price"
                else:
                    signal = True
                    self.position = Position(direction, float(rung["strike"]), str(row["security_id"]),
                                             row.get("display") or "", int(row.get("lot") or self.lot), at, px, px)
                    events.append(dict(self._trade(self.position), type="entry",
                                       signal=(f"{direction} pick {hhmm(picks[direction])}, " if picks else "") +
                                              f"15m·5m·3m {'green' if direction == 'CE' else 'red'}, "
                                              f"{direction} 1m green, {other} 1m red"))
        pos = self.position
        lean = pos.side if pos else direction
        lean_leg = legs.get(lean) if lean else None
        lean_px = pos.entry if pos else (lean_leg and (lean_leg["ltp"] or lean_leg["close"]))
        state = {"symbol": self.symbol, "at": hhmm(at), "price": spot, "lot": self.lot,
                 "capital": round(lean_px * (pos.lot if pos else self.lot)) if lean_px else None,
                 "t": {**tf_state, "1": reads[1].trend if reads[1] else None},
                 "v": {str(tf): (round(reads[tf].value, 2) if reads[tf] and reads[tf].value is not None else None)
                       for tf in (15, 5, 3, 1)},
                 "stale": stale, "dir": direction, "atm": rung["strike"] if rung else None,
                 "ce": legs.get("CE"), "pe": legs.get("PE"), "signal": signal, "gate": gate, "event": event,
                 "picks": None if picks is None else {side: hhmm(minute) for side, minute in sorted(picks.items())
                                                      if minute < at},
                 "pos": None if pos is None else {"side": pos.side, "strike": pos.strike, "display": pos.display,
                                                  "entry": pos.entry, "entry_at": hhmm(pos.entry_at), "mark": pos.mark,
                                                  "lot": pos.lot, "exit_tf": pos.exit_tf,
                                                  "pts": round(pos.mark - pos.entry, 2) if pos.mark is not None else None}}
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
               picks: dict[str, dict[str, int]] | None = None) -> tuple[list[tuple[int, list[dict]]], list[dict]]:
    """Run every tracker through a whole session on history bars: (frames, trades).

    ``picks`` is {symbol: {direction: pick minute}}; ``None`` runs without the pick gate.
    """
    frames: list[tuple[int, list[dict]]] = []
    trades: dict[tuple[str, str], dict] = {}
    events_by_symbol = events_by_symbol or {}
    for at in session_minutes(day):
        states = []
        for tracker in trackers:
            state, events = tracker.step(at, book, lambda key, at=at: book.fill_price(key, at),
                                         events_by_symbol.get(tracker.symbol),
                                         None if picks is None else picks.get(tracker.symbol, {}))
            states.append(state)
            for ev in events:          # an exit carries the entry fields too; the entry adds the signal
                trades.setdefault((ev["symbol"], ev["entry_at"]), {}).update(
                    {k: v for k, v in ev.items() if k != "type"})
        frames.append((at, states))
    return frames, list(trades.values())


def capital_of(trade: dict) -> float:
    """Capital one paper trade used: entry premium x lot size (an option buyer pays only the premium)."""
    return float(trade.get("capital") or (trade.get("entry") or 0) * (trade.get("lot") or 0))


def peak_capital(trades: list[dict]) -> float:
    """Most capital tied up at one time if every signal had been taken (an exit frees it first)."""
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


def summary(trades: list[dict]) -> dict[str, Any]:
    closed = [t for t in trades if t.get("exit_at")]
    wins = [t for t in closed if (t.get("pnl") or 0) > 0]
    caps = [capital_of(t) for t in trades]
    return {"trades": len(closed), "open": len(trades) - len(closed), "wins": len(wins),
            "pnl": round(sum(t.get("pnl") or 0 for t in closed), 2),
            "pts": round(sum(t.get("pts") or 0 for t in closed), 2),
            "charges": round(sum(t.get("charges") or 0 for t in closed), 2),
            "capital_avg": round(sum(caps) / len(caps)) if caps else None,
            "capital_max": round(max(caps)) if caps else None,
            "capital_peak": peak_capital(trades) if trades else None}


RULES = {"period": PERIOD, "multiplier": MULTIPLIER, "align": list(ALIGN_TFS), "needs_pick": True,
         "exit_with_15m": EXIT_WITH_15M, "exit_against_15m": EXIT_AGAINST_15M,
         "entry_until": ENTRY_UNTIL.strftime("%H:%M"), "square_off": SQUARE_OFF.strftime("%H:%M"),
         "option_fresh_minutes": OPTION_FRESH}
