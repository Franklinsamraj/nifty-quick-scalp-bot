"""The Clock: when the money is made, by half-hour of the session.

Read-only analytics over closed trades from ``StateStore.trade_log``. Slots run
09:15-09:45 ... 15:15-15:30 (the last one is 15 minutes). A leg is placed in the
slot of its entry time, or of its exit time when ``by='exit'``. Legs outside the
session are counted separately and not on the dial.
"""
from __future__ import annotations

from collections import defaultdict
from statistics import median
from typing import Any, Iterable

from .record import _number, _when, index_of

OPEN_MIN = 9 * 60 + 15
CLOSE_MIN = 15 * 60 + 30
SLOT_MIN = 30
CURVE_STEP = 15
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri")


def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def slot_bounds() -> list[tuple[int, int]]:
    out, start = [], OPEN_MIN
    while start < CLOSE_MIN:
        out.append((start, min(start + SLOT_MIN, CLOSE_MIN)))
        start += SLOT_MIN
    return out


SLOTS = slot_bounds()


def _slot_of(minute: int) -> int | None:
    if minute < OPEN_MIN or minute >= CLOSE_MIN:
        return None
    return (minute - OPEN_MIN) // SLOT_MIN


def _stats(legs: list[dict]) -> dict[str, Any]:
    pls = [leg["pnl"] for leg in legs]
    green = sum(1 for p in pls if p > 0)
    days: dict[str, float] = defaultdict(float)
    for leg in legs:
        days[leg["day"]] += leg["pnl"]
    return dict(net=round(sum(pls), 2), legs=len(pls), green=green,
                green_pct=round(green / len(pls) * 100, 1) if pls else None,
                avg=round(sum(pls) / len(pls), 2) if pls else None,
                best=round(max(pls), 2) if pls else None, worst=round(min(pls), 2) if pls else None,
                days=len(days), green_days=sum(1 for v in days.values() if v > 0))


def _legs(rows: Iterable[dict], index: str | None) -> tuple[list[dict], int]:
    legs, open_count = [], 0
    for row in rows:
        if str(row.get("status") or "").upper() != "CLOSED":
            open_count += 1
            continue
        entered, exited = _when(row.get("entry_time")), _when(row.get("exit_time"))
        if entered is None:
            continue
        idx = index_of(row.get("symbol"))
        if index and idx != index:
            continue
        legs.append(dict(trade_id=row.get("trade_id"), strategy_id=row.get("strategy_id"), index=idx,
                         day=str(row.get("trading_date") or entered.date().isoformat()),
                         entered=entered, exited=exited, pnl=_number(row.get("profit_loss")) or 0.0,
                         entry_min=entered.hour * 60 + entered.minute,
                         exit_min=(exited.hour * 60 + exited.minute) if exited else None))
    return legs, open_count


def compute(rows: Iterable[dict], *, by: str = "entry", index: str | None = None,
            strategy_id: str | None = None) -> dict[str, Any]:
    by = "exit" if by == "exit" else "entry"
    index = (index or "").upper() or None
    every, open_count = _legs(rows, index)
    strategies: dict[str, int] = defaultdict(int)
    for leg in every:
        strategies[str(leg["strategy_id"])] += 1
    legs = [leg for leg in every if not strategy_id or leg["strategy_id"] == strategy_id]

    buckets: list[list[dict]] = [[] for _ in SLOTS]
    heat: list[list[list[dict]]] = [[[] for _ in SLOTS] for _ in WEEKDAYS]
    outside: list[dict] = []
    for leg in legs:
        minute = leg["exit_min"] if by == "exit" else leg["entry_min"]
        slot = _slot_of(minute) if minute is not None else None
        if slot is None:
            outside.append(leg)
            continue
        buckets[slot].append(leg)
        weekday = (leg["exited"] if by == "exit" else leg["entered"]).weekday()
        if weekday < len(WEEKDAYS):
            heat[weekday][slot].append(leg)

    slots = [dict(start=_hhmm(a), end=_hhmm(b), **_stats(buckets[i])) for i, (a, b) in enumerate(SLOTS)]
    filled = [s for s in slots if s["legs"]]
    best = max(filled, key=lambda s: s["net"]) if filled else None
    worst = min(filled, key=lambda s: s["net"]) if filled else None

    # The split at the median entry time, rounded to the quarter hour inside the session.
    inside = [leg for leg in legs if _slot_of(leg["entry_min"]) is not None]
    split = None
    if len(inside) >= 2:
        mid = int(round(median(leg["entry_min"] for leg in inside) / CURVE_STEP) * CURVE_STEP)
        mid = max(OPEN_MIN + CURVE_STEP, min(CLOSE_MIN - CURVE_STEP, mid))
        before = [leg for leg in inside if leg["entry_min"] < mid]
        after = [leg for leg in inside if leg["entry_min"] >= mid]
        split = dict(at=_hhmm(mid), before=_stats(before), after=_stats(after))

    # If you stopped entering at T: every leg entered before T, as it closed.
    total = round(sum(leg["pnl"] for leg in legs), 2)
    early = round(sum(leg["pnl"] for leg in legs if leg["entry_min"] < OPEN_MIN), 2)
    curve = []
    for cut in range(OPEN_MIN + CURVE_STEP, CLOSE_MIN + 1, CURVE_STEP):
        taken = [leg for leg in legs if leg["entry_min"] < cut]
        curve.append(dict(at=_hhmm(cut), net=round(sum(leg["pnl"] for leg in taken), 2), legs=len(taken)))
    stop_best = max(curve, key=lambda c: c["net"]) if legs else None
    overnight = [leg for leg in legs if leg["exited"] and leg["exited"].date() != leg["entered"].date()]
    days = {leg["day"] for leg in legs}
    return dict(
        ok=True,
        by=by,
        count=dict(legs=len(legs), days=len(days), open_skipped=open_count,
                   outside=dict(legs=len(outside), net=round(sum(leg["pnl"] for leg in outside), 2))),
        total=total,
        slots=slots,
        best=best, worst=worst if worst is not best else None,
        split=split,
        overnight=dict(legs=len(overnight), net=round(sum(leg["pnl"] for leg in overnight), 2)),
        stop_curve=curve,
        stop_best=(dict(at=stop_best["at"], net=stop_best["net"], legs=stop_best["legs"],
                        vs_total=round(stop_best["net"] - total, 2)) if stop_best else None),
        before_open=early,
        heat=[dict(weekday=WEEKDAYS[w], slots=[dict(net=round(sum(l["pnl"] for l in cell), 2), legs=len(cell))
                                                for cell in heat[w]]) for w in range(len(WEEKDAYS))],
        strategies=[dict(strategy_id=k, legs=v) for k, v in sorted(strategies.items(), key=lambda kv: -kv[1])],
    )
