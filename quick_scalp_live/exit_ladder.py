"""Multi-level profit-booking ladder shared by N2 and Quick Scalp.

A ladder is up to ``MAX_LEVELS`` levels.  Each level has:

* a trigger: ``points`` above the option entry, ``percent`` of the entry
  premium (e.g. 20 = entry x 1.20), or ``st``: a completed-candle Supertrend
  (21,1) reversal named by ``rule`` (Quick Scalp only, e.g. ``HELD_ST_1M``).
  An ``st`` level has no price; the worker's timer check fires it;
* a quantity: a whole number of ``lots``, or a ``percent`` of the lots that are
  open when the level fires (rounded down, minimum one lot).

Whatever the ladder leaves open is managed by the strategy's normal final
target / stop / trailing rule (for N2 that is the Nifty Supertrend reversal).

Ladder exits never trigger N2's partial re-entry: booking profit is final.

Pure functions only; the workers own order submission and persistence.
"""
from __future__ import annotations

import math
from typing import Any

from .broker import round_to_tick

MAX_LEVELS = 3
TRIGGERS = ("points", "percent", "st")
QUANTITIES = ("lots", "percent")
# Supertrend (21,1) reversal rules a ladder level can wait for: INDEX = the
# strategy's index, HELD = the held option, on completed 1/3/5-minute candles.
ST_RULES = ("INDEX_ST_3M", "INDEX_ST_5M", "HELD_ST_1M", "HELD_ST_3M", "HELD_ST_5M")


def is_st(level: dict[str, Any]) -> bool:
    return level.get("trigger") == "st"


def has_st(levels: Any) -> bool:
    return any(isinstance(level, dict) and is_st(level) for level in levels or ())


def _number(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label} must be finite")
    return number


def normalize(levels: Any, *, allow_st: bool = False) -> list[dict[str, Any]]:
    """Validate a ladder configuration from the UI or storage.

    Returns a clean list (possibly empty).  Raises ValueError with a message
    that is safe to show to the user.  ``allow_st`` admits Supertrend-reversal
    levels; only Quick Scalp runs them, so N2 keeps the default.
    """
    if levels in (None, "", []):
        return []
    if not isinstance(levels, list):
        raise ValueError("Exit ladder must be a list of levels")
    if len(levels) > MAX_LEVELS:
        raise ValueError(f"Exit ladder supports at most {MAX_LEVELS} levels")
    clean: list[dict[str, Any]] = []
    for index, level in enumerate(levels, start=1):
        if not isinstance(level, dict):
            raise ValueError(f"T{index}: each level must be an object")
        trigger = str(level.get("trigger", "points")).lower()
        if trigger not in TRIGGERS:
            raise ValueError(f"T{index}: trigger must be points, percent or a Supertrend reversal")
        rule = None
        if trigger == "st":
            if not allow_st:
                raise ValueError(f"T{index}: Supertrend-reversal ladder levels are for Quick Scalp only")
            rule = str(level.get("rule") or "").upper()
            if rule not in ST_RULES:
                raise ValueError(f"T{index}: Supertrend rule must be one of " + ", ".join(ST_RULES))
            value = 0.0
        else:
            value = _number(level.get("value", 0), f"T{index} target")
            if not 0 < value <= (1000 if trigger == "percent" else 100000):
                raise ValueError(f"T{index}: target must be above 0")
        qty = str(level.get("qty", "lots")).lower()
        if qty not in QUANTITIES:
            raise ValueError(f"T{index}: quantity must be lots or percent")
        amount = _number(level.get("amount", 0), f"T{index} quantity")
        if qty == "lots" and (amount != int(amount) or not 1 <= amount <= 100):
            raise ValueError(f"T{index}: lots must be a whole number from 1 to 100")
        if qty == "percent" and not 0 < amount <= 100:
            raise ValueError(f"T{index}: percent of open lots must be 1-100")
        item = dict(trigger=trigger, value=value, qty=qty,
                    amount=int(amount) if qty == "lots" else amount)
        if rule:
            item["rule"] = rule
        clean.append(item)
    return clean


def trigger_price(level: dict[str, Any], entry_price: float, tick_size: float) -> float | None:
    """Absolute premium the level fires at; None for a Supertrend-reversal level."""
    if is_st(level):
        return None
    if level["trigger"] == "percent":
        raw = entry_price * (1 + float(level["value"]) / 100)
    else:
        raw = entry_price + float(level["value"])
    return round_to_tick(raw, tick_size, "up")


def arm(levels: list[dict[str, Any]], entry_price: float, tick_size: float) -> list[dict[str, Any]]:
    """Attach absolute trigger prices for an open position.

    Price levels come first, lowest price first; Supertrend levels follow in
    the order they were entered.
    """
    armed = [dict(level, price=trigger_price(level, entry_price, tick_size), done=False,
                  result=None) for level in normalize(levels, allow_st=True)]
    armed.sort(key=lambda level: (level["price"] is None, level["price"] or 0))
    for index, level in enumerate(armed, start=1):
        level["name"] = f"T{index}"
    return armed


def lots_for(level: dict[str, Any], open_lots: int) -> int:
    """Lots this level closes when it fires with ``open_lots`` held."""
    if open_lots <= 0:
        return 0
    if level["qty"] == "lots":
        return min(open_lots, int(level["amount"]))
    return min(open_lots, max(1, math.floor(open_lots * float(level["amount"]) / 100 + 1e-9)))


def due(armed: list[dict[str, Any]] | None, price: float) -> dict[str, Any] | None:
    """The lowest not-yet-fired price level whose trigger the price has reached."""
    for level in armed or ():
        if (not level.get("done") and level.get("price") is not None
                and price + 1e-9 >= float(level["price"])):
            return level
    return None


def pending_st(armed: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Not-yet-fired Supertrend-reversal levels, in ladder order."""
    return [level for level in armed or () if is_st(level) and not level.get("done")]


def reserved_lots(armed: list[dict[str, Any]] | None, open_lots: int) -> int:
    """Lots the pending Supertrend levels will close, held back from the fixed target.

    Worked level by level on what each would leave open, so "50% of open" then
    "100% of open" reserves every lot.
    """
    left = max(0, open_lots)
    for level in pending_st(armed):
        left -= lots_for(level, left)
    return max(0, open_lots) - left


def replace_pending(armed: list[dict[str, Any]] | None, levels: Any, entry_price: float,
                    tick_size: float) -> list[dict[str, Any]]:
    """Open-position edit: keep fired levels, replace every pending one."""
    done = [dict(level) for level in armed or () if level.get("done")]
    fresh = arm(levels, entry_price, tick_size)
    for index, level in enumerate(fresh, start=len(done) + 1):
        level["name"] = f"T{index}"
    return done + fresh


def summary(armed: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Dashboard-friendly view."""
    return [dict(name=level.get("name"), price=level["price"], trigger=level["trigger"],
                 value=level["value"], qty=level["qty"], amount=level["amount"],
                 rule=level.get("rule"), done=bool(level.get("done")), result=level.get("result"))
            for level in armed or ()]


def percent_target(entry_price: float, percent: float, tick_size: float) -> float:
    return round_to_tick(entry_price * (1 + float(percent) / 100), tick_size, "up")
