"""Choose option strikes by premium (e.g. the CE/PE trading nearest ₹200).

Pure helpers over a Dhan option-chain ``oc`` mapping:
``{"24500.000000": {"ce": {"last_price": 201.5, "security_id": 123}, "pe": {...}}}``
"""
from __future__ import annotations

import math
from typing import Any

SIDES = {"CALL": "ce", "PUT": "pe"}
# Hysteresis: keep the current strike while its premium stays within this
# fraction of the target (200 -> 150..250), so the selection does not flip on
# every small move and N2's 1m confirmation has a stable strike to watch.
DEFAULT_BAND = 0.25
# A last price this far outside the live bid/ask is a stale reference, not a market.
QUOTE_SANITY_RATIO = 1.5


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def tradable(option: Any) -> bool:
    """Whether a chain row is a live market rather than a stale reference price.

    Far-OTM strikes that have not traded today keep an old ``last_price`` (e.g. a
    Sensex 67500 PE shown at 198.45 with 0 volume, 0 OI and a 0.25/3.95 quote).
    Picking one by premium selects a contract that never ticks, so every entry
    is skipped on a stale quote. Fields missing from the row are not checked.
    """
    if not isinstance(option, dict):
        return False
    volume = _number(option.get("volume"))
    if volume is not None and volume <= 0:
        return False
    price = _number(option.get("last_price"))
    bid, ask = _number(option.get("top_bid_price")), _number(option.get("top_ask_price"))
    if price is not None:
        if ask is not None and ask > 0 and price > ask * QUOTE_SANITY_RATIO:
            return False
        if bid is not None and bid > 0 and price < bid / QUOTE_SANITY_RATIO:
            return False
    return True


def premiums(chain: dict[str, Any], side: str) -> dict[float, float]:
    """strike -> last traded premium for one side; untraded/unusable rows are skipped."""
    kind = SIDES[side]
    found: dict[float, float] = {}
    for key, row in (chain or {}).items():
        try:
            strike = float(key)
            option = row.get(kind) if isinstance(row, dict) else None
            price = float(option.get("last_price")) if isinstance(option, dict) else math.nan
        except (TypeError, ValueError):
            continue
        if math.isfinite(strike) and math.isfinite(price) and price > 0 and tradable(option):
            found[strike] = price
    return found


def pick(prices: dict[float, float], target: float, current: float | None = None,
         band: float = DEFAULT_BAND) -> float | None:
    """Strike whose premium is nearest ``target``; ties prefer the cheaper premium.

    The current strike is kept while its premium is inside the hysteresis band.
    """
    if not prices or target <= 0:
        return None
    if current is not None and current in prices \
            and abs(prices[current] - target) <= target * band:
        return current
    return min(prices, key=lambda strike: (abs(prices[strike] - target), prices[strike]))


def deltas(chain: dict[str, Any], side: str) -> dict[float, float]:
    """strike -> absolute option delta for one side (PE deltas are negative in the chain)."""
    kind = SIDES[side]
    found: dict[float, float] = {}
    for key, row in (chain or {}).items():
        try:
            strike = float(key)
            option = row.get(kind) if isinstance(row, dict) else None
            greeks = option.get("greeks") if isinstance(option, dict) else None
            value = abs(float(greeks.get("delta"))) if isinstance(greeks, dict) else math.nan
        except (TypeError, ValueError):
            continue
        if math.isfinite(strike) and math.isfinite(value) and 0 < value < 1 and tradable(option):
            found[strike] = value
    return found


# Keep the current delta strike while it stays within this absolute distance of the target.
DELTA_BAND = 0.05


def pick_delta(values: dict[float, float], target: float, current: float | None = None,
               band: float = DELTA_BAND) -> float | None:
    """Strike whose |delta| is nearest ``target``; ties prefer the lower delta (cheaper)."""
    if not values or not 0 < target < 1:
        return None
    if current is not None and current in values and abs(values[current] - target) <= band:
        return current
    return min(values, key=lambda strike: (abs(values[strike] - target), values[strike]))


def pick_pair_by_delta(chain: dict[str, Any], target: float,
                       current: dict[str, float | None] | None = None,
                       band: float = DELTA_BAND) -> dict[str, float | None]:
    current = current or {}
    return {side: pick_delta(deltas(chain, side), target, current.get(side), band)
            for side in SIDES}


def pick_pair(chain: dict[str, Any], target: float,
              current: dict[str, float | None] | None = None,
              band: float = DEFAULT_BAND) -> dict[str, float | None]:
    current = current or {}
    return {side: pick(premiums(chain, side), target, current.get(side), band)
            for side in SIDES}


RANK_FIELDS = {"VOLUME": "volume", "OI": "oi"}


def pick_in_range(chain: dict[str, Any], side: str, low: float, high: float,
                  rank: str = "VOLUME") -> dict[str, Any] | None:
    """The tradable strike whose premium is within ``low``..``high`` with the most volume (or OI).

    Quick Scalp's daily strike pick: an actively traded strike ticks often, so
    its 09:15 high and VWAP are not built from stale prices. Ties go to the
    premium nearest the middle of the range. None when no strike qualifies.
    """
    kind, field = SIDES[side], RANK_FIELDS[str(rank).upper()]
    middle = (float(low) + float(high)) / 2
    best: tuple[float, float, float] | None = None
    found: dict[str, Any] | None = None
    for key, row in (chain or {}).items():
        strike = _number(key)
        option = row.get(kind) if isinstance(row, dict) else None
        if strike is None or not isinstance(option, dict) or not tradable(option):
            continue
        price = _number(option.get("last_price"))
        if price is None or not low <= price <= high:
            continue
        metric = _number(option.get(field)) or 0.0
        score = (metric, -abs(price - middle), -strike if side == "CALL" else strike)
        if best is None or score > best:
            best = score
            found = dict(strike=strike, price=price, volume=_number(option.get("volume")) or 0.0,
                         oi=_number(option.get("oi")) or 0.0)
    return found
