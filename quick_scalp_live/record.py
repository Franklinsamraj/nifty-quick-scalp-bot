"""The record: a strategy's (or a whole mode's) results across days, for the dashboard.

Pure functions over ``StateStore.trade_log`` rows. Display only; no rule reads it.
Definitions are in docs/ui-design-reference.md (sections 7 and 10).
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime
from typing import Any, Iterable
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
PREMIUM_BANDS = ((0, 50), (50, 100), (100, 150), (150, 200), (200, 300), (300, None))


def _when(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=IST)).astimezone(IST)


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _round(value: float | None, digits: int = 2) -> float | None:
    return round(value, digits) if value is not None else None


def index_of(symbol: str) -> str:
    text = str(symbol or "").upper()
    for name in ("BANKNIFTY", "SENSEX", "NIFTY"):
        if text.startswith(name):
            return name
    return text.split(" ")[0].split("-")[0] or "OTHER"


def exit_reason_group(reason: Any) -> str:
    """'Nifty 3m close 25177.45 above Supertrend 25152.95 (21,1)' -> 'Nifty 3m close above Supertrend'."""
    text = str(reason or "").strip()
    if not text:
        return "Unrecorded"
    text = re.sub(r"\([^)]*\)", "", text)                       # parameter lists such as (21,1)
    # Standalone numbers only: "3m" and "T1" are part of the reason's name.
    text = re.sub(r"[@₹]?\s*(?<![A-Za-z\d])[-+]?\d[\d,.:]*(?![A-Za-z\d])\s*(pts?|%)?", " ", text, flags=re.I)
    text = re.sub(r"\s{2,}", " ", text).strip(" ;:-·,")
    return text[:1].upper() + text[1:] if text else "Unrecorded"


def _stats(trades: list[dict[str, Any]]) -> dict[str, Any]:
    pls = [trade["pnl"] for trade in trades]
    wins = [value for value in pls if value > 0]
    losses = [value for value in pls if value < 0]
    count = len(pls)
    return {"trades": count, "wins": len(wins), "losses": len(losses),
            "win_rate": _round(len(wins) / count * 100, 1) if count else None,
            "net": _round(sum(pls)), "per_trade": _round(sum(pls) / count) if count else None}


def _edge(trades: list[dict[str, Any]]) -> dict[str, Any]:
    """Band / symbol card: stats, CE vs PE split, capture and premium per index point."""
    out = _stats(trades)
    for side, key in (("CALL", "ce"), ("PUT", "pe")):
        mine = [trade for trade in trades if trade["side"] == side]
        out[key + "_trades"] = len(mine)
        out[key + "_net"] = _round(sum(trade["pnl"] for trade in mine))
    captures = [trade["capture"] for trade in trades if trade["capture"] is not None]
    per_point = [trade["prem_per_point"] for trade in trades if trade["prem_per_point"] is not None]
    out["capture"] = _round(sum(captures) / len(captures), 3) if captures else None
    out["prem_per_point"] = _round(sum(per_point) / len(per_point), 3) if per_point else None
    out["index_covered"] = len(captures)
    return out


def _runs(pls: Iterable[float]) -> tuple[int, int]:
    best_win = best_loss = win = loss = 0
    for value in pls:
        if value > 0:
            win, loss = win + 1, 0
        elif value < 0:
            win, loss = 0, loss + 1
        else:
            win = loss = 0
        best_win, best_loss = max(best_win, win), max(best_loss, loss)
    return best_win, best_loss


def _normalise(row: dict[str, Any]) -> dict[str, Any] | None:
    entered, exited = _when(row.get("entry_time")), _when(row.get("exit_time"))
    entry, exit_price = _number(row.get("entry_price")), _number(row.get("exit_price"))
    quantity = int(_number(row.get("quantity")) or 0)
    if entered is None or entry is None:
        return None
    side = str(row.get("side") or "").upper()
    sign = -1.0 if side == "PUT" else 1.0
    index_in, index_out = _number(row.get("entry_index_price")), _number(row.get("exit_index_price"))
    index_move = (index_out - index_in) if index_in and index_out is not None else None
    points = (exit_price - entry) if exit_price is not None else None
    captured = sign * index_move if index_move is not None else None
    highest = _number(row.get("highest_price"))
    return {
        "trade_id": row.get("trade_id"), "strategy_id": row.get("strategy_id"), "side": side,
        "symbol": row.get("symbol"), "index": index_of(row.get("symbol")),
        "trading_date": str(row.get("trading_date") or entered.date().isoformat()),
        "entered": entered, "exited": exited, "entry": entry, "exit": exit_price, "quantity": quantity,
        "pnl": _number(row.get("profit_loss")) or 0.0, "status": str(row.get("status") or "").upper(),
        "reason": row.get("exit_reason"), "deployed": entry * quantity,
        "points": points,
        "premium_pct": (points / entry * 100) if points is not None and entry else None,
        "index_pct": (index_move / index_in * 100) if index_move is not None and index_in else None,
        "capture": (points / captured) if points is not None and captured else None,
        "prem_per_point": (abs(points) / abs(index_move)) if points is not None and index_move else None,
        "peak_profit": max(0.0, (highest - entry) * quantity) if highest and highest > 0 else None,
    }


def compute(rows: Iterable[dict[str, Any]], *, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(IST)
    trades = [trade for trade in (_normalise(row) for row in rows) if trade is not None]
    closed = sorted((trade for trade in trades if trade["status"] == "CLOSED" and trade["exited"] is not None),
                    key=lambda trade: (trade["exited"], trade["entered"]))
    open_trades = [trade for trade in trades if trade["status"] == "OPEN"]
    pls = [trade["pnl"] for trade in closed]
    wins = [value for value in pls if value > 0]
    losses = [value for value in pls if value < 0]
    first = min((trade["entered"] for trade in trades), default=None)
    days = sorted({trade["trading_date"] for trade in closed})
    holds = [(trade["exited"] - trade["entered"]).total_seconds() / 60 for trade in closed]

    # Equity: the running booked total after each closed trade (from 0).
    equity, running, peak, trough, drawdown = [], 0.0, 0.0, 0.0, 0.0
    peak_at = trough_at = None
    for number, trade in enumerate(closed, start=1):
        running += trade["pnl"]
        equity.append({"n": number, "time": trade["exited"].isoformat(), "value": _round(running),
                       "trade_id": trade["trade_id"]})
        if running > peak:
            peak, peak_at = running, number
        if running < trough:
            trough, trough_at = running, number
        drawdown = max(drawdown, max(peak, 0.0) - running)

    # Day by day, with each day's own running high and low.
    by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for trade in closed:
        by_day[trade["trading_date"]].append(trade)
    day_rows, cumulative = [], 0.0
    for day in days:
        items = by_day[day]
        run = high = low = 0.0
        for trade in items:
            run += trade["pnl"]
            high, low = max(high, run), min(low, run)
        cumulative += run
        stats = _stats(items)
        day_rows.append({**stats, "date": day, "first": min(t["entered"] for t in items).isoformat(),
                         "last": max(t["exited"] for t in items).isoformat(), "pnl": _round(run),
                         "cumulative": _round(cumulative), "high": _round(high), "low": _round(low),
                         "gave_back": _round(max(0.0, high - run))})
    day_pnls = [row["pnl"] for row in day_rows]

    # Capital: the most premium ever deployed at once (overlapping trades), and turnover.
    events = sorted([(t["entered"], 1, t["deployed"]) for t in trades] +
                    [(t["exited"], 0, -t["deployed"]) for t in closed], key=lambda e: (e[0], e[1]))
    in_market = peak_deployed = 0.0
    for _, _, amount in events:
        in_market += amount
        peak_deployed = max(peak_deployed, in_market)
    turnover = sum(t["deployed"] for t in trades)

    # How far each trade ran (trades with a recorded option high).
    ran = [t for t in closed if t["peak_profit"] is not None]
    side_counter: dict[str, int] = defaultdict(int)
    ran_rows = []
    for trade in ran:
        side_counter[trade["side"]] += 1
        ran_rows.append({"label": ("CE" if trade["side"] == "CALL" else "PE") + str(side_counter[trade["side"]]),
                         "trade_id": trade["trade_id"], "pnl": _round(trade["pnl"]),
                         "peak_profit": _round(trade["peak_profit"]),
                         "given_back": _round(max(0.0, trade["peak_profit"] - trade["pnl"]))})
    available = sum(t["peak_profit"] for t in ran)
    booked_ran = sum(t["pnl"] for t in ran)

    by_hour: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for trade in closed:
        by_hour[trade["entered"].hour].append(trade)
    reasons: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for trade in closed:
        reasons[exit_reason_group(trade["reason"])].append(trade)

    bands = []
    for low_band, high_band in PREMIUM_BANDS:
        mine = [t for t in closed if t["entry"] >= low_band and (high_band is None or t["entry"] < high_band)]
        if mine:
            label = f"₹{low_band}+" if high_band is None else f"₹{low_band}-{high_band}"
            bands.append({"band": label, **_edge(mine)})
    symbols = []
    for name in sorted({t["index"] for t in closed}):
        symbols.append({"symbol": name, **_edge([t for t in closed if t["index"] == name])})
    levered = [t for t in closed if t["premium_pct"] is not None and t["index_pct"] is not None]
    premium_pct = sum(t["premium_pct"] for t in levered) / len(levered) if levered else None
    index_pct = sum(t["index_pct"] for t in levered) / len(levered) if levered else None
    abs_premium = sum(abs(t["premium_pct"]) for t in levered) / len(levered) if levered else None
    abs_index = sum(abs(t["index_pct"]) for t in levered) / len(levered) if levered else None

    win_run, loss_run = _runs(pls)
    gross_win, gross_loss = sum(wins), -sum(losses)
    return {
        "ok": True,
        "session": {
            "started": first.isoformat() if first else None,
            "running_days": (now.date() - first.date()).days + 1 if first else 0,
            "traded_days": len(days), "first_day": days[0] if days else None, "last_day": days[-1] if days else None,
        },
        "result": {
            **_stats(closed), "booked": _round(sum(pls)), "open_legs": len(open_trades),
            "open": [{"trade_id": t["trade_id"], "strategy_id": t["strategy_id"], "side": t["side"],
                      "symbol": t["symbol"], "entry": t["entry"], "quantity": t["quantity"],
                      "entered": t["entered"].isoformat()} for t in open_trades],
            "profit_factor": _round(gross_win / gross_loss) if gross_loss else None,
            "expectancy": _round(sum(pls) / len(pls)) if pls else None,
            "avg_win": _round(gross_win / len(wins)) if wins else None,
            "avg_loss": _round(-gross_loss / len(losses)) if losses else None,
            "best": _round(max(pls)) if pls else None, "worst": _round(min(pls)) if pls else None,
            "avg_hold_minutes": _round(sum(holds) / len(holds), 1) if holds else None,
            "longest_win_run": win_run, "longest_loss_run": loss_run,
        },
        "sides": {key: _stats([t for t in closed if t["side"] == side]) for side, key in (("CALL", "ce"), ("PUT", "pe"))},
        "high_low": {
            "peak_equity": _round(peak), "peak_trade": peak_at, "trough_equity": _round(trough), "trough_trade": trough_at,
            "max_drawdown": _round(drawdown),
            "best_day": _round(max(day_pnls)) if day_pnls else None, "worst_day": _round(min(day_pnls)) if day_pnls else None,
            "best_intraday_high": _round(max(row["high"] for row in day_rows)) if day_rows else None,
            "worst_intraday_low": _round(min(row["low"] for row in day_rows)) if day_rows else None,
            "green_days": sum(value > 0 for value in day_pnls), "red_days": sum(value < 0 for value in day_pnls),
        },
        "capital": {
            "peak_deployed": _round(peak_deployed),
            "return_pct": _round(sum(pls) / peak_deployed * 100) if peak_deployed else None,
            "avg_per_leg": _round(turnover / len(trades)) if trades else None,
            "turnover": _round(turnover),
        },
        "equity": equity,
        "ran": {"covered": len(ran), "of": len(closed), "available": _round(available),
                "booked": _round(booked_ran), "given_back": _round(max(0.0, available - booked_ran)),
                "trades": ran_rows[-60:]},
        "by_hour": [{"hour": hour, **_stats(by_hour[hour])} for hour in sorted(by_hour)],
        "days": day_rows[::-1],
        "exit_reasons": sorted(({"reason": name, **_stats(items)} for name, items in reasons.items()),
                               key=lambda row: row["trades"], reverse=True),
        "edge": {
            "leverage": {"trades": len(levered), "premium_pct": _round(premium_pct, 3), "index_pct": _round(index_pct, 4),
                         "multiplier": _round(abs_premium / abs_index, 1) if abs_premium and abs_index else None,
                         "abs_premium_pct": _round(abs_premium, 3), "abs_index_pct": _round(abs_index, 4)},
            "bands": bands, "symbols": symbols,
        },
    }
