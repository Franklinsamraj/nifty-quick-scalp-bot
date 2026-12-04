"""The setups: every strategy configuration judged in option points.

Read-only analytics over closed legs from ``StateStore.trade_log``. A setup is
one strategy id (a built-in worker or a deployment). Points are option points
per leg (exit price - entry price), so setups with different lot sizes compare
fairly; rupee P&L is shown alongside.

Verdict (under ``MIN_LEGS`` legs there is none):
    KEEP   points per leg > 0 and profit factor > 1
    DROP   points per leg < 0 and profit factor < 1
    WATCH  anything in between
Form compares the points per leg of the latest legs (the last quarter, at least
10) with the legs before them.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Iterable

from .record import IST, _number, _when, index_of

MIN_LEGS = 20
SPARK_POINTS = 60
ACTIVE_DAYS = 14


def _r(value: float | None, digits: int = 2) -> float | None:
    return round(value, digits) if value is not None else None


def _pf(values: list[float]) -> float | None:
    gains = sum(v for v in values if v > 0)
    losses = -sum(v for v in values if v < 0)
    if losses == 0:
        return None if gains == 0 else float("inf")
    return gains / losses


def _dip(values: Iterable[float]) -> float:
    cum = peak = dip = 0.0
    for v in values:
        cum += v
        peak = max(peak, cum)
        dip = max(dip, peak - cum)
    return dip


def verdict(legs: int, per_leg: float | None, pf: float | None) -> str | None:
    if legs < MIN_LEGS or per_leg is None:
        return None
    pf_value = pf if pf is not None else 1.0
    if per_leg > 0 and pf_value > 1:
        return "KEEP"
    if per_leg < 0 and pf_value < 1:
        return "DROP"
    return "WATCH"


def _form(points: list[float]) -> dict[str, Any] | None:
    if len(points) < MIN_LEGS:
        return None
    recent_n = max(10, len(points) // 4)
    recent, earlier = points[-recent_n:], points[:-recent_n]
    if not earlier:
        return None
    r, e = sum(recent) / len(recent), sum(earlier) / len(earlier)
    band = max(1.0, abs(sum(points) / len(points)) * 0.25)
    trend = "improving" if r - e > band else "fading" if e - r > band else "steady"
    return dict(trend=trend, recent_per_leg=_r(r), earlier_per_leg=_r(e), delta=_r(r - e), recent_legs=len(recent))


def _spark(pnls: list[float]) -> list[float]:
    cum, out = 0.0, []
    for p in pnls:
        cum += p
        out.append(cum)
    if len(out) > SPARK_POINTS:
        step = len(out) / SPARK_POINTS
        out = [out[min(len(out) - 1, int(round((i + 1) * step)) - 1)] for i in range(SPARK_POINTS)]
    return [round(v, 2) for v in out]


def _summary(legs: list[dict]) -> dict[str, Any]:
    pts = [l["points"] for l in legs]
    pnls = [l["pnl"] for l in legs]
    per_leg = sum(pts) / len(pts) if pts else None
    pf = _pf(pnls)
    wins = sum(1 for p in pnls if p > 0)
    return dict(legs=len(legs), points=_r(sum(pts)), per_leg=_r(per_leg), pnl=_r(sum(pnls)),
                pf=(None if pf is None else ("inf" if pf == float("inf") else _r(pf))),
                win_pct=_r(wins / len(pnls) * 100, 1) if pnls else None,
                dip_points=_r(_dip(pts)), dip_pnl=_r(_dip(pnls)),
                verdict=verdict(len(legs), per_leg, pf))


def compute(rows: Iterable[dict], meta: dict[str, dict] | None = None, *, index: str | None = None,
            now: datetime | None = None) -> dict[str, Any]:
    """``meta`` maps strategy id -> {name, kind, controls, mode, running, retired, deployment}."""
    meta = meta or {}
    index = (index or "").upper() or None
    now = now or datetime.now(IST)
    groups: dict[str, list[dict]] = defaultdict(list)
    open_count = 0
    for row in rows:
        if str(row.get("status") or "").upper() != "CLOSED":
            open_count += 1
            continue
        entered, exited = _when(row.get("entry_time")), _when(row.get("exit_time"))
        entry, exit_price = _number(row.get("entry_price")), _number(row.get("exit_price"))
        if entered is None or entry is None or exit_price is None:
            continue
        idx = index_of(row.get("symbol"))
        if index and idx != index:
            continue
        groups[str(row.get("strategy_id") or "")].append(dict(
            day=str(row.get("trading_date") or entered.date().isoformat()), entered=entered,
            exited=exited or entered, points=exit_price - entry, pnl=_number(row.get("profit_loss")) or 0.0,
            mode=str(row.get("execution_mode") or "live").lower(), index=idx))
    recent_cut = (now - timedelta(days=ACTIVE_DAYS)).date().isoformat()
    setups = []
    for sid in sorted(set(groups) | {k for k, m in meta.items() if m.get("running")}):
        legs = sorted(groups.get(sid, []), key=lambda l: l["exited"])
        info = meta.get(sid, {})
        if index and not legs:
            sensex = sid.startswith("SENSEX_")
            if (index == "SENSEX") != sensex:
                continue
        summary = _summary(legs)
        books = {}
        for mode in ("live", "paper"):
            mine = [l for l in legs if l["mode"] == mode]
            if mine:
                pts = [l["points"] for l in mine]
                books[mode] = dict(legs=len(mine), per_leg=_r(sum(pts) / len(pts)), pnl=_r(sum(l["pnl"] for l in mine)))
        days = sorted({l["day"] for l in legs})
        last_day = days[-1] if days else None
        running = bool(info.get("running")) or (not info.get("retired") and last_day is not None
                                                and last_day >= recent_cut and sid in meta)
        setups.append(dict(
            strategy_id=sid, name=info.get("name"), kind=info.get("kind"), deployment=bool(info.get("deployment")),
            index=(legs[0]["index"] if legs else ("SENSEX" if sid.startswith("SENSEX_") else "NIFTY")),
            controls=info.get("controls") or {}, mode=info.get("mode"), running=running,
            retired=bool(info.get("retired")), archived=not running,
            sessions=len(days), first_day=days[0] if days else None, last_day=last_day,
            spark=_spark([l["pnl"] for l in legs]), books=books, form=_form([l["points"] for l in legs]),
            last10=["W" if l["pnl"] > 0 else "L" for l in legs[-10:]], **summary))
    return dict(ok=True, setups=setups, open_skipped=open_count, min_legs=MIN_LEGS,
                counts=dict(total=len(setups), running=sum(1 for s in setups if s["running"]),
                            keep=sum(1 for s in setups if s["verdict"] == "KEEP"),
                            with_legs=sum(1 for s in setups if s["legs"])))
