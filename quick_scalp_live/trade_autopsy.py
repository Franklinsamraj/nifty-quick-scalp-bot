"""Per-trade "autopsy" for the dashboard: how far the option and its index ran.

Pure functions over a trade row (``StateStore.trade``) and the 1m candles of the
traded option and its index. Display only; no rule uses these numbers.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any, Iterable
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
MONTHS = {m: i for i, m in enumerate(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), start=1)}
CHART_PADDING = timedelta(minutes=20)
CHART_MAX_BARS = 400


def _when(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=IST)


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def expiry_from_symbol(symbol: str, traded_on: date) -> date | None:
    """'NIFTY 23 NOV 25150 CALL' traded in Nov 2026 -> 2026-11-23 (rolls into next year if needed)."""
    match = re.search(r"\b(\d{1,2}) ([A-Z]{3})\b", str(symbol or "").upper())
    if not match or match.group(2) not in MONTHS:
        return None
    day, month = int(match.group(1)), MONTHS[match.group(2)]
    for year in (traded_on.year, traded_on.year + 1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            return None
        if candidate >= traded_on:
            return candidate
    return None


def _extreme(bars, pick, attr, start_price, start_time):
    best_price, best_time = start_price, start_time
    for bar in bars:
        price = getattr(bar, attr)
        if best_price is None or pick(price, best_price):
            best_price, best_time = price, bar.timestamp
    return best_price, best_time


def _series(bars: Iterable[Any]) -> list[dict[str, float]]:
    return [{"time": int(bar.timestamp.timestamp()) + 19800, "open": bar.open, "high": bar.high,
             "low": bar.low, "close": bar.close} for bar in bars]


def compute(trade: dict[str, Any], option_bars: list[Any], index_bars: list[Any],
            *, now: datetime, last_price: float | None = None) -> dict[str, Any]:
    entry_time = _when(trade.get("entry_time"))
    exit_time = _when(trade.get("exit_time"))
    closed = str(trade.get("status", "")).upper() == "CLOSED" and exit_time is not None
    end = exit_time if closed else now
    side = str(trade.get("side", "")).upper()
    sign = -1.0 if side == "PUT" else 1.0
    entry = _number(trade.get("entry_price")) or 0.0
    quantity = int(trade.get("quantity") or 0)
    remaining = int(trade.get("remaining_quantity") or quantity) if not closed else 0
    start_minute = entry_time.replace(second=0, microsecond=0) if entry_time else None
    end_minute = end.replace(second=0, microsecond=0)

    def window(bars):
        if start_minute is None:
            return []
        return [bar for bar in bars if start_minute <= bar.timestamp <= end_minute]

    option, index = window(option_bars), window(index_bars)
    exit_price = _number(trade.get("exit_price")) if closed else (
        last_price if last_price is not None else (option[-1].close if option else None))
    if exit_price is None:
        exit_price = entry
    peak, peak_at = _extreme(option, lambda a, b: a > b, "high", max(entry, exit_price), entry_time)
    low, low_at = _extreme(option, lambda a, b: a < b, "low", min(entry, exit_price), entry_time)

    index_entry = _number(trade.get("entry_index_price")) or (index[0].open if index else None)
    index_exit = (_number(trade.get("exit_index_price")) if closed else None) or (index[-1].close if index else None)
    index_high, index_high_at = _extreme(index, lambda a, b: a > b, "high", index_entry, entry_time)
    index_low, index_low_at = _extreme(index, lambda a, b: a < b, "low", index_entry, entry_time)

    points = exit_price - entry
    booked = _number(trade.get("profit_loss")) if closed else None
    pnl = booked if booked is not None else points * (remaining or quantity)
    peak_profit = (peak - entry) * quantity
    option_travel = peak - low
    index_travel = (index_high - index_low) if index_high is not None and index_low is not None else None
    captured = (sign * (index_exit - index_entry)) if index_entry is not None and index_exit is not None else None
    # The index's best and worst point in the trade's direction.
    if index_entry is not None and index_high is not None:
        favour_peak = (index_high - index_entry) if sign > 0 else (index_entry - index_low)
        favour_low = (index_low - index_entry) if sign > 0 else (index_entry - index_high)
        favour_peak_at = index_high_at if sign > 0 else index_low_at
        favour_low_at = index_low_at if sign > 0 else index_high_at
        favour_peak_level = index_high if sign > 0 else index_low
        favour_low_level = index_low if sign > 0 else index_high
    else:
        favour_peak = favour_low = favour_peak_at = favour_low_at = favour_peak_level = favour_low_level = None
    strike = _number(trade.get("strike"))
    moneyness = (sign * (index_entry - strike)) if strike is not None and index_entry is not None else None
    traded_on = entry_time.date() if entry_time else now.date()
    expiry = expiry_from_symbol(trade.get("symbol", ""), traded_on)
    option_pct = option_travel / entry * 100 if entry else None
    index_pct = index_travel / index_entry * 100 if index_travel is not None and index_entry else None

    chart_from = (start_minute - CHART_PADDING) if start_minute else None
    chart_to = end_minute + CHART_PADDING
    chart = lambda bars: _series([bar for bar in bars if chart_from is not None and chart_from <= bar.timestamp <= chart_to][-CHART_MAX_BARS:])
    iso = lambda moment: moment.isoformat() if moment else None
    rnd = lambda value, digits=2: round(value, digits) if value is not None else None
    return {
        "ok": True,
        "trade": {key: trade.get(key) for key in (
            "trade_id", "strategy_id", "execution_mode", "side", "symbol", "strike", "security_id",
            "quantity", "remaining_quantity", "entry_time", "exit_time", "exit_reason", "status",
            "entry_delta", "exit_delta", "lots")},
        "closed": closed,
        "entry_price": entry, "exit_price": rnd(exit_price),
        "points": rnd(points), "pnl": rnd(pnl),
        "option": {
            "peak": rnd(peak), "peak_at": iso(peak_at), "peak_profit": rnd(peak_profit),
            "low": rnd(low), "low_at": iso(low_at), "low_worth": rnd((low - entry) * quantity),
            "given_back": rnd((peak - exit_price) * quantity),
            "kept_pct": rnd(points / (peak - entry) * 100, 1) if peak > entry else None,
            "travel": rnd(option_travel), "travel_pct": rnd(option_pct),
        },
        "index": {
            "entry": rnd(index_entry), "exit": rnd(index_exit),
            "high": rnd(index_high), "high_at": iso(index_high_at),
            "low": rnd(index_low), "low_at": iso(index_low_at),
            "favour_peak": rnd(favour_peak), "favour_peak_at": iso(favour_peak_at), "favour_peak_level": rnd(favour_peak_level),
            "favour_low": rnd(favour_low), "favour_low_at": iso(favour_low_at), "favour_low_level": rnd(favour_low_level),
            "captured": rnd(captured), "travel": rnd(index_travel), "travel_pct": rnd(index_pct, 3),
        },
        "tracking": {
            "capture": rnd(points / captured, 3) if captured else None,
            "premium_per_index": rnd(option_travel / index_travel, 3) if index_travel else None,
            "travel_ratio": rnd(option_pct / index_pct, 1) if option_pct and index_pct else None,
            "moneyness": rnd(moneyness), "expiry": expiry.isoformat() if expiry else None,
            "days_to_expiry": (expiry - traded_on).days if expiry else None,
        },
        "held_seconds": int((end - entry_time).total_seconds()) if entry_time else None,
        "candles": len(option),
        "candles_missing": not option,
        "chart": {"option": chart(option_bars), "index": chart(index_bars)},
    }
