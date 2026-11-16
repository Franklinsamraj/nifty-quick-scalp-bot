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


def premiums(chain: dict[str, Any], side: str) -> dict[float, float]:
    """strike -> last traded premium for one side; unusable rows are skipped."""
    kind = SIDES[side]
    found: dict[float, float] = {}
    for key, row in (chain or {}).items():
        try:
            strike = float(key)
            option = row.get(kind) if isinstance(row, dict) else None
            price = float(option.get("last_price")) if isinstance(option, dict) else math.nan
        except (TypeError, ValueError):
            continue
        if math.isfinite(strike) and math.isfinite(price) and price > 0:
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


def pick_pair(chain: dict[str, Any], target: float,
              current: dict[str, float | None] | None = None,
              band: float = DEFAULT_BAND) -> dict[str, float | None]:
    current = current or {}
    return {side: pick(premiums(chain, side), target, current.get(side), band)
            for side in SIDES}
