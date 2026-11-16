"""Multi-level profit-booking ladder shared by N2 and Quick Scalp.

A ladder is up to ``MAX_LEVELS`` levels.  Each level has:

* a trigger: ``points`` above the option entry, or ``percent`` of the entry
  premium (e.g. 20 = entry x 1.20);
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
TRIGGERS = ("points", "percent")
QUANTITIES = ("lots", "percent")


def _number(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label} must be finite")
    return number


def normalize(levels: Any) -> list[dict[str, Any]]:
    """Validate a ladder configuration from the UI or storage.

    Returns a clean list (possibly empty).  Raises ValueError with a message
    that is safe to show to the user.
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
            raise ValueError(f"T{index}: trigger must be points or percent")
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
        clean.append(dict(trigger=trigger, value=value, qty=qty,
                          amount=int(amount) if qty == "lots" else amount))
    return clean


def trigger_price(level: dict[str, Any], entry_price: float, tick_size: float) -> float:
    if level["trigger"] == "percent":
        raw = entry_price * (1 + float(level["value"]) / 100)
    else:
        raw = entry_price + float(level["value"])
    return round_to_tick(raw, tick_size, "up")


def arm(levels: list[dict[str, Any]], entry_price: float, tick_size: float) -> list[dict[str, Any]]:
    """Attach absolute trigger prices for an open position; sorted by price."""
    armed = [dict(level, price=trigger_price(level, entry_price, tick_size), done=False,
                  result=None) for level in normalize(levels)]
    armed.sort(key=lambda level: level["price"])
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
    """The lowest not-yet-fired level whose trigger the price has reached."""
    for level in armed or ():
        if not level.get("done") and price + 1e-9 >= float(level["price"]):
            return level
    return None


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
                 done=bool(level.get("done")), result=level.get("result"))
            for level in armed or ()]


def percent_target(entry_price: float, percent: float, tick_size: float) -> float:
    return round_to_tick(entry_price * (1 + float(percent) / 100), tick_size, "up")
