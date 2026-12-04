"""Rulebook Lab: real closed legs replayed under rules you switch on.

Display only; it never changes how the bot trades. Each rule decides whether a
leg would have been *entered*; a kept leg keeps its real P&L (except the leg
cap, which books a leg at +X when its recorded high shows it reached +X).

Day rules (max legs, day stop, day target, tilt, cool-down) walk each day in
entry order and only see exits of kept legs that happened before the entry, so
a leg already open when a stop triggers is kept as it closed. Days are kept per
book (live and paper apart) and, in the "alone" replay, per desk as well.
"""
from __future__ import annotations

import random
from collections import defaultdict
from datetime import date
from typing import Any, Iterable

from .record import _number, _when, index_of
from .trade_autopsy import expiry_from_symbol

MIN_LEGS_FOR_VERDICT = 20
BOOTSTRAP_ROUNDS = 400
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _minutes(text: Any) -> int | None:
    if text in (None, ""):
        return None
    hh, _, mm = str(text).partition(":")
    try:
        value = int(hh) * 60 + int(mm or 0)
    except ValueError as exc:
        raise ValueError(f"Times must be HH:MM, not {text!r}") from exc
    if not 0 <= value < 24 * 60:
        raise ValueError(f"Times must be HH:MM, not {text!r}")
    return value


def _positive(value: Any, name: str, integer: bool = False) -> float | None:
    if value in (None, "", 0, "0"):
        return None
    try:
        number = int(value) if integer else float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a positive number") from exc
    if number <= 0:
        raise ValueError(f"{name} must be a positive number")
    return number


def parse_rules(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate the rule set from query parameters (strings) into typed values."""
    desks = raw.get("desks")
    if isinstance(desks, str):
        desks = [d for d in desks.split(",") if d.strip()]
    weekdays = raw.get("skip_weekdays")
    if isinstance(weekdays, str):
        weekdays = [w for w in weekdays.split(",") if w.strip()]
    try:
        weekdays = sorted({int(w) for w in (weekdays or [])})
    except ValueError as exc:
        raise ValueError("skip_weekdays must be numbers 0 (Mon) to 4 (Fri)") from exc
    if any(not 0 <= w <= 6 for w in weekdays):
        raise ValueError("skip_weekdays must be numbers 0 (Mon) to 4 (Fri)")
    rules = dict(
        desks=sorted({str(d).strip() for d in desks}) if desks is not None else None,
        start_after=_minutes(raw.get("start_after")),
        stop_from=_minutes(raw.get("stop_from")),
        skip_weekdays=weekdays,
        skip_expiry=str(raw.get("skip_expiry") or "").lower() in {"1", "true", "yes", "on"},
        max_legs=_positive(raw.get("max_legs"), "Max legs a day", integer=True),
        day_stop=_positive(raw.get("day_stop"), "Day stop"),
        day_target=_positive(raw.get("day_target"), "Day target"),
        leg_cap=_positive(raw.get("leg_cap"), "Leg target"),
        tilt=_positive(raw.get("tilt"), "Tilt stop", integer=True),
        cooldown=_positive(raw.get("cooldown"), "Cool-down", integer=True),
    )
    if rules["start_after"] is not None and rules["stop_from"] is not None and rules["stop_from"] <= rules["start_after"]:
        raise ValueError("'No new entries from' must be later than 'No entries before'")
    return rules


def active(rules: dict[str, Any]) -> bool:
    return any(v not in (None, False, []) for v in rules.values())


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
        day = str(row.get("trading_date") or entered.date().isoformat())
        try:
            traded_on = date.fromisoformat(day)
        except ValueError:
            traded_on = entered.date()
        entry, high = _number(row.get("entry_price")), _number(row.get("highest_price"))
        qty = int(_number(row.get("quantity")) or 0)
        legs.append(dict(
            trade_id=row.get("trade_id"), strategy_id=str(row.get("strategy_id") or ""),
            mode=str(row.get("execution_mode") or "live").lower(), index=idx, day=day,
            weekday=traded_on.weekday(), entered=entered, exited=exited or entered,
            entry_min=entered.hour * 60 + entered.minute, pnl=_number(row.get("profit_loss")) or 0.0,
            peak=(high - entry) * qty if high and entry and qty and high > 0 else None,
            expiry_day=expiry_from_symbol(str(row.get("symbol") or ""), traded_on) == traded_on))
    legs.sort(key=lambda l: (l["entered"], str(l["trade_id"])))
    return legs, open_count


def _static_ok(leg: dict, rules: dict) -> bool:
    if rules["desks"] is not None and leg["strategy_id"] not in rules["desks"]:
        return False
    if rules["start_after"] is not None and leg["entry_min"] < rules["start_after"]:
        return False
    if rules["stop_from"] is not None and leg["entry_min"] >= rules["stop_from"]:
        return False
    if leg["weekday"] in rules["skip_weekdays"]:
        return False
    if rules["skip_expiry"] and leg["expiry_day"]:
        return False
    return True


def _replay_day(legs: list[dict], rules: dict) -> dict[str, float | None]:
    """Kept legs of one day (one book, or one desk) -> {trade_id: pnl under the rules}."""
    kept: list[dict] = []
    result: dict[str, float | None] = {}
    for leg in legs:
        if not _static_ok(leg, rules):
            result[leg["trade_id"]] = None
            continue
        closed = sorted((k for k in kept if k["exited"] <= leg["entered"]), key=lambda k: k["exited"])
        booked = sum(k["rule_pnl"] for k in closed)
        streak = 0
        for k in closed:
            streak = streak + 1 if k["rule_pnl"] < 0 else 0
        last_loss = max((k["exited"] for k in closed if k["rule_pnl"] < 0), default=None)
        stop = ((rules["max_legs"] is not None and len(kept) >= rules["max_legs"])
                or (rules["day_stop"] is not None and booked <= -rules["day_stop"])
                or (rules["day_target"] is not None and booked >= rules["day_target"])
                or (rules["tilt"] is not None and streak >= rules["tilt"])
                or (rules["cooldown"] is not None and last_loss is not None
                    and (leg["entered"] - last_loss).total_seconds() < rules["cooldown"] * 60))
        if stop:
            result[leg["trade_id"]] = None
            continue
        pnl = leg["pnl"]
        if rules["leg_cap"] is not None and leg["peak"] is not None and leg["peak"] >= rules["leg_cap"] and pnl < rules["leg_cap"]:
            pnl = rules["leg_cap"]
        kept.append(dict(leg, rule_pnl=pnl))
        result[leg["trade_id"]] = pnl
    return result


def _replay(legs: list[dict], rules: dict, per_desk: bool) -> dict[str, float | None]:
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for leg in legs:
        key = (leg["mode"], leg["day"]) + ((leg["strategy_id"],) if per_desk else ())
        groups[key].append(leg)
    out: dict[str, float | None] = {}
    for day_legs in groups.values():
        out.update(_replay_day(day_legs, rules))
    return out


def _summary(legs: list[dict], pnl_of) -> dict[str, Any]:
    taken = [(leg, pnl_of(leg)) for leg in legs]
    taken = [(leg, p) for leg, p in taken if p is not None]
    days: dict[str, float] = defaultdict(float)
    for leg, p in taken:
        days[leg["day"]] += p
    cum = peak = dip = 0.0
    for leg, p in sorted(taken, key=lambda lp: lp[0]["exited"]):
        cum += p
        peak = max(peak, cum)
        dip = max(dip, peak - cum)
    wins = sum(1 for _, p in taken if p > 0)
    return dict(pnl=round(sum(p for _, p in taken), 2), legs=len(taken),
                win_rate=round(wins / len(taken) * 100, 1) if taken else None,
                worst_day=round(min(days.values()), 2) if days else None,
                deepest_dip=round(dip, 2), green_days=sum(1 for v in days.values() if v > 0), days=len(days))


def _verdict(legs: list[dict], rule_pnl: dict[str, float | None], seed: str) -> dict[str, Any]:
    """Day test (bootstrap over days) and halves (older vs newer days) for rule - traded."""
    diff: dict[str, float] = defaultdict(float)
    for leg in legs:
        diff[leg["day"]] += (rule_pnl.get(leg["trade_id"]) or 0.0) - leg["pnl"]
    days = sorted(diff)
    if len(legs) < MIN_LEGS_FOR_VERDICT or len(days) < 2:
        return dict(day_test=None, halves=None, enough=False)
    values = [diff[d] for d in days]
    if not any(values):
        return dict(day_test=None, halves=["·", "·"], enough=True)
    rng = random.Random(seed)
    ahead = sum(1 for _ in range(BOOTSTRAP_ROUNDS) if sum(rng.choice(values) for _ in values) > 0)
    half = len(days) // 2
    older, newer = sum(values[:half]), sum(values[half:])
    mark = lambda v: "✓" if v > 0 else "✗" if v < 0 else "·"
    return dict(day_test=round(ahead / BOOTSTRAP_ROUNDS * 100), halves=[mark(older), mark(newer)], enough=True)


def compute(rows: Iterable[dict], rules: dict[str, Any], *, index: str | None = None,
            replay: str = "whole") -> dict[str, Any]:
    index = (index or "").upper() or None
    replay = "alone" if replay == "alone" else "whole"
    legs, open_count = _legs(rows, index)
    whole = _replay(legs, rules, per_desk=False)
    alone = _replay(legs, rules, per_desk=True) if replay == "alone" else whole

    traded = _summary(legs, lambda l: l["pnl"])
    ruled = _summary(legs, lambda l: whole.get(l["trade_id"]))
    day_rows: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
    for leg in legs:
        day_rows[leg["day"]][0] += leg["pnl"]
        day_rows[leg["day"]][1] += whole.get(leg["trade_id"]) or 0.0
    curve = []
    a = b = 0.0
    for day in sorted(day_rows):
        a += day_rows[day][0]
        b += day_rows[day][1]
        curve.append(dict(date=day, traded=round(a, 2), rule=round(b, 2)))

    capped = sum(1 for l in legs if whole.get(l["trade_id"]) is not None and whole[l["trade_id"]] != l["pnl"])
    no_peak = sum(1 for l in legs if l["peak"] is None)

    settings: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for leg in legs:
        settings[(leg["strategy_id"], leg["mode"])].append(leg)
    rows_out = []
    for (sid, mode), group in settings.items():
        traded_pnl = sum(l["pnl"] for l in group)
        rule_values = [alone.get(l["trade_id"]) for l in group]
        rule_pnl = sum(v for v in rule_values if v is not None)
        kept = sum(1 for v in rule_values if v is not None)
        rows_out.append(dict(strategy_id=sid, mode=mode, legs=len(group), kept=kept,
                             traded=round(traded_pnl, 2), rule=round(rule_pnl, 2),
                             change=round(rule_pnl - traded_pnl, 2),
                             first_day=min(l["day"] for l in group), last_day=max(l["day"] for l in group),
                             **_verdict(group, alone, f"{sid}|{mode}")))
    rows_out.sort(key=lambda r: (-r["legs"], r["strategy_id"]))
    strategies: dict[str, int] = defaultdict(int)
    for leg in legs:
        strategies[leg["strategy_id"]] += 1
    return dict(
        ok=True,
        active=active(rules),
        replay=replay,
        count=dict(legs=len(legs), days=traded["days"], open_skipped=open_count,
                   skipped=traded["legs"] - ruled["legs"], capped=capped, no_peak=no_peak),
        traded=traded,
        rulebook=ruled,
        change=round(ruled["pnl"] - traded["pnl"], 2),
        verdict=_verdict(legs, whole, "book"),
        curve=curve,
        settings=rows_out,
        strategies=[dict(strategy_id=k, legs=v) for k, v in sorted(strategies.items(), key=lambda kv: -kv[1])],
        rules={k: v for k, v in rules.items()},
    )
