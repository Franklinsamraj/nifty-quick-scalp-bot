"""Open-interest profile of an index option chain, for display next to an open trade.

Pure functions over a Dhan option-chain ``oc`` mapping::

    {"25800.000000": {"ce": {"oi": ..., "previous_oi": ..., "last_price": ...,
                             "previous_close_price": ..., "security_id": ...}, "pe": {...}}}

Read-only: nothing here places or changes orders. ``previous_oi`` and
``previous_close_price`` are optional; without them OI change and build-up are None.
"""
from __future__ import annotations

import math
from typing import Any, Iterable

SIDES = (("ce", "CALL"), ("pe", "PUT"))
WINDOW = 10     # strikes each side of ATM searched for support / resistance
SHOWN = 5       # strikes each side of ATM returned for the per-strike profile

# Today's OI change x premium change: who is adding or closing positions.
BUILDUP = {(True, True): "LB",    # long build-up: OI up, price up
           (True, False): "SB",   # short build-up: OI up, price down
           (False, True): "SC",   # short covering: OI down, price up
           (False, False): "LU"}  # long unwinding: OI down, price down


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def buildup(oi_change: float | None, price_change: float | None) -> str | None:
    if oi_change is None or price_change is None or oi_change == 0 or price_change == 0:
        return None
    return BUILDUP[(oi_change > 0, price_change > 0)]


def _leg(option: Any) -> dict[str, Any] | None:
    if not isinstance(option, dict):
        return None
    oi = _num(option.get("oi"))
    prev_oi = _num(option.get("previous_oi"))
    ltp = _num(option.get("last_price"))
    prev_close = _num(option.get("previous_close_price"))
    chg = oi - prev_oi if oi is not None and prev_oi is not None else None
    price_chg = ltp - prev_close if ltp is not None and prev_close is not None and prev_close > 0 else None
    return dict(oi=oi or 0.0, chg=chg, ltp=ltp, price_chg=price_chg, buildup=buildup(chg, price_chg),
                sid=str(option["security_id"]) if option.get("security_id") is not None else None)


def _rows(chain: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for key, row in (chain or {}).items():
        strike = _num(key)
        if strike is None or not isinstance(row, dict):
            continue
        legs = {kind: _leg(row.get(kind)) for kind, _ in SIDES}
        if legs["ce"] is None and legs["pe"] is None:
            continue
        rows.append(dict(strike=strike, ce=legs["ce"], pe=legs["pe"]))
    rows.sort(key=lambda r: r["strike"])
    return rows


def _oi(row: dict[str, Any], kind: str) -> float:
    leg = row.get(kind)
    return leg["oi"] if leg else 0.0


def _chg(row: dict[str, Any], kind: str) -> float | None:
    leg = row.get(kind)
    return leg["chg"] if leg else None


def max_pain(rows: list[dict[str, Any]]) -> float | None:
    """Strike at which option buyers would be paid the least at expiry."""
    if not rows:
        return None
    strikes = [r["strike"] for r in rows]

    def payout(at: float) -> float:
        return sum(_oi(r, "ce") * max(0.0, at - r["strike"]) + _oi(r, "pe") * max(0.0, r["strike"] - at)
                   for r in rows)

    if not any(_oi(r, "ce") or _oi(r, "pe") for r in rows):
        return None
    return min(strikes, key=lambda k: (payout(k), k))


def _level(row: dict[str, Any] | None, kind: str, spot: float) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(strike=row["strike"], oi=_oi(row, kind), chg=_chg(row, kind),
                distance=round(row["strike"] - spot, 2))


def build(chain: dict[str, Any], spot: float | None, *, window: int = WINDOW, shown: int = SHOWN,
          tracked: Iterable[str] = ()) -> dict[str, Any] | None:
    """The OI profile around ``spot``; None when the chain or spot is unusable."""
    rows = _rows(chain)
    spot = _num(spot)
    if not rows or spot is None or spot <= 0:
        return None
    strikes = [r["strike"] for r in rows]
    atm_index = min(range(len(rows)), key=lambda i: (abs(strikes[i] - spot), strikes[i]))
    near = rows[max(0, atm_index - window):atm_index + window + 1]
    below = [r for r in near if r["strike"] <= spot]
    above = [r for r in near if r["strike"] >= spot]
    support = max(below, key=lambda r: _oi(r, "pe"), default=None)
    resistance = max(above, key=lambda r: _oi(r, "ce"), default=None)
    with_chg = any(_chg(r, kind) is not None for r in near for kind in ("ce", "pe"))
    fresh_support = max(near, key=lambda r: _chg(r, "pe") or 0.0) if with_chg else None
    fresh_resistance = max(near, key=lambda r: _chg(r, "ce") or 0.0) if with_chg else None
    ce_total = sum(_oi(r, "ce") for r in near)
    pe_total = sum(_oi(r, "pe") for r in near)
    ce_add = sum(_chg(r, "ce") or 0.0 for r in near)
    pe_add = sum(_chg(r, "pe") or 0.0 for r in near)
    atm = rows[atm_index]
    straddle = None
    if atm["ce"] and atm["pe"] and atm["ce"]["ltp"] and atm["pe"]["ltp"]:
        straddle = atm["ce"]["ltp"] + atm["pe"]["ltp"]
    wanted = {str(s) for s in tracked}
    held = {}
    for r in rows:
        for kind, side in SIDES:
            leg = r[kind]
            if leg and leg["sid"] in wanted:
                held[leg["sid"]] = dict(leg, strike=r["strike"], side=side)
    return dict(
        spot=spot, atm=atm["strike"],
        support=_level(support, "pe", spot), resistance=_level(resistance, "ce", spot),
        fresh_support=_level(fresh_support, "pe", spot) if fresh_support and (_chg(fresh_support, "pe") or 0) > 0 else None,
        fresh_resistance=(_level(fresh_resistance, "ce", spot)
                          if fresh_resistance and (_chg(fresh_resistance, "ce") or 0) > 0 else None),
        max_pain=max_pain(rows),
        pcr=round(pe_total / ce_total, 2) if ce_total > 0 else None,
        pcr_change=round(pe_add / ce_add, 2) if with_chg and ce_add > 0 and pe_add > 0 else None,
        ce_added=ce_add if with_chg else None, pe_added=pe_add if with_chg else None,
        expected_move=(dict(straddle=round(straddle, 2), up=round(spot + straddle, 2), down=round(spot - straddle, 2))
                       if straddle else None),
        rows=rows[max(0, atm_index - shown):atm_index + shown + 1],
        tracked=held, has_change=with_chg)
