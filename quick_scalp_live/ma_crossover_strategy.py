"""One-minute HLC3 moving-average signal engine for the MA Crossover strategy.

This module deliberately contains no broker code.  It makes the entry and stop
decisions deterministic and independently testable before a worker submits an
order.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from .models import Candle, Side
from .indicators import calculate_supertrend

Trend = Literal["UP", "DOWN", "NEUTRAL"]
SLOW_MA_LENGTH = 14


def sma_hlc3(candles: list[Candle], length: int = 9) -> float | None:
    """SMA of TradingView's ``(high + low + close) / 3`` source."""
    if length <= 0 or len(candles) < length:
        return None
    return sum(c.typical_price for c in candles[-length:]) / length


def ema_hlc3(candles: list[Candle], length: int = 20) -> float | None:
    """EMA of HLC3, seeded with the first complete length-sized SMA."""
    if length <= 0 or len(candles) < length:
        return None
    values = [c.typical_price for c in candles]
    ema = sum(values[:length]) / length
    multiplier = 2.0 / (length + 1.0)
    for value in values[length:]:
        ema += (value - ema) * multiplier
    return ema


def trend(fast_sma: float | None, slow_ema: float | None) -> Trend:
    if fast_sma is None or slow_ema is None:
        return "NEUTRAL"
    if fast_sma > slow_ema:
        return "UP"
    if fast_sma < slow_ema:
        return "DOWN"
    return "NEUTRAL"


@dataclass(frozen=True)
class MaValues:
    close: float | None
    sma9: float | None
    ema20: float | None
    ema9: float | None
    sma20: float | None
    trend: Trend


@dataclass(frozen=True)
class MaConditions:
    armed_side: Side | None
    entry_side: Side | None
    call: MaValues
    put: MaValues
    nifty: MaValues
    nifty_3m: MaValues
    call_green: bool
    put_green: bool
    call_red: bool
    put_red: bool
    nifty_green: bool
    nifty_red: bool
    call_confirmations: int
    put_confirmations: int
    candles_time_aligned: bool
    nifty_3m_aligned: bool
    call_supertrend: float | None
    put_supertrend: float | None
    call_supertrend_trend: str
    put_supertrend_trend: str
    blocking_reason: str
    eight_conditions: dict


def values(candles: list[Candle]) -> MaValues:
    last = candles[-1] if candles else None
    exit_sma9, exit_ema20 = sma_hlc3(candles, 9), ema_hlc3(candles, SLOW_MA_LENGTH)
    entry_ema9, entry_sma20 = ema_hlc3(candles, 9), sma_hlc3(candles, SLOW_MA_LENGTH)
    return MaValues(last.close if last else None, exit_sma9, exit_ema20,
                    entry_ema9, entry_sma20, trend(entry_ema9, entry_sma20))


def _latest_color(candles: list[Candle], direction: Literal["green", "red"]) -> bool:
    if not candles:
        return False
    latest = candles[-1]
    return latest.close > latest.open if direction == "green" else latest.close < latest.open


def conditions(call_candles: list[Candle], put_candles: list[Candle],
               nifty_candles: list[Candle], nifty_3m_candles: list[Candle],
               call_3m_candles: list[Candle] | None = None,
               put_3m_candles: list[Candle] | None = None,
               now: datetime | None = None) -> MaConditions:
    from .entry_conditions import evaluate
    from .marketdata import aggregate_1m_to_3m
    from datetime import timedelta
    call, put, nifty = values(call_candles), values(put_candles), values(nifty_candles)
    nifty_3m = values(nifty_3m_candles)
    one = {"CALL": call_candles, "PUT": put_candles, "INDEX": nifty_candles}
    three = {"CALL": call_3m_candles if call_3m_candles is not None else aggregate_1m_to_3m(call_candles),
             "PUT": put_3m_candles if put_3m_candles is not None else aggregate_1m_to_3m(put_candles),
             "INDEX": nifty_3m_candles}
    latest = max((bars[-1].timestamp for bars in one.values() if bars), default=datetime.now().astimezone())
    result = evaluate(one, three, {key: key for key in one}, now or latest + timedelta(minutes=1), "MA")
    call_st, put_st = calculate_supertrend(call_candles, 10, 1.0), calculate_supertrend(put_candles, 10, 1.0)
    reason = result.reason if not result.valid else (
        "ENTRY_READY" if result.entry_side else
        f"CALL {result.counts['CALL']}/8; PUT {result.counts['PUT']}/8")
    return MaConditions(
        result.armed_side, result.entry_side, call, put, nifty, nifty_3m,
        _latest_color(call_candles, "green"), _latest_color(put_candles, "green"),
        _latest_color(call_candles, "red"), _latest_color(put_candles, "red"),
        _latest_color(nifty_candles, "green"), _latest_color(nifty_candles, "red"),
        result.counts["CALL"], result.counts["PUT"], result.valid,
        nifty.trend != "NEUTRAL" and nifty.trend == nifty_3m.trend,
        call_st.supertrend, put_st.supertrend, call_st.trend, put_st.trend, reason, result.to_dict())


def initial_stop(entry_price: float, option_ema20: float | None) -> float | None:
    """The 14-EMA stop is valid only below the long option entry price."""
    if option_ema20 is None or option_ema20 >= entry_price:
        return None
    return option_ema20


def ratchet_stop(current_stop: float, option_sma9: float | None) -> float:
    """9-SMA trailing stop: it may only move upward for a long option."""
    return max(current_stop, option_sma9) if option_sma9 is not None else current_stop
