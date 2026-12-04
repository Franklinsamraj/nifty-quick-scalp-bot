"""Shared Wilder ATR Supertrend indicator."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Literal

from .models import Candle, Side

Trend = Literal["UP", "DOWN", "NEUTRAL"]


# ============================================================================
# 1. Indicator Calculations
# ============================================================================

def true_range(current: Candle, previous: Candle | None) -> float:
    """True Range (TR) calculation."""
    if previous is None:
        return current.high - current.low
    return max(
        current.high - current.low,
        abs(current.high - previous.close),
        abs(current.low - previous.close),
    )


@dataclass(frozen=True)
class SuperTrendValues:
    supertrend: float | None
    trend: Trend
    upper_band: float | None
    lower_band: float | None


def calculate_supertrend(
    candles: list[Candle],
    period: int = 10,
    multiplier: float = 2.0,
) -> SuperTrendValues:
    """Calculate SuperTrend (period, multiplier) using standard Wilder's ATR.

    Requires at least `period + 1` candles to start computing rolling values.
    """
    if len(candles) < period + 1:
        return SuperTrendValues(None, "NEUTRAL", None, None)

    # 1. Compute True Range series
    trs: list[float] = [candles[0].high - candles[0].low]
    for i in range(1, len(candles)):
        trs.append(true_range(candles[i], candles[i - 1]))

    # 2. Compute Wilder's ATR series
    # First ATR is simple SMA of first `period` TRs
    atrs: list[float] = [0.0] * len(candles)
    atrs[period - 1] = sum(trs[:period]) / float(period)
    for i in range(period, len(candles)):
        atrs[i] = (atrs[i - 1] * (period - 1) + trs[i]) / float(period)

    # 3. Compute Basic Upper & Lower Bands
    basic_upper: list[float] = [0.0] * len(candles)
    basic_lower: list[float] = [0.0] * len(candles)
    for i in range(len(candles)):
        hl2 = (candles[i].high + candles[i].low) / 2.0
        basic_upper[i] = hl2 + multiplier * atrs[i]
        basic_lower[i] = hl2 - multiplier * atrs[i]

    # 4. Compute Final Upper & Lower Bands and SuperTrend
    final_upper: list[float] = [0.0] * len(candles)
    final_lower: list[float] = [0.0] * len(candles)
    supertrend: list[float] = [0.0] * len(candles)
    trend: list[Trend] = ["NEUTRAL"] * len(candles)

    # Initialize at period - 1
    final_upper[period - 1] = basic_upper[period - 1]
    final_lower[period - 1] = basic_lower[period - 1]
    if candles[period - 1].close > final_upper[period - 1]:
        trend[period - 1] = "UP"
        supertrend[period - 1] = final_lower[period - 1]
    else:
        trend[period - 1] = "DOWN"
        supertrend[period - 1] = final_upper[period - 1]

    for i in range(period, len(candles)):
        c_prev = candles[i - 1].close
        # Final Upper Band
        if basic_upper[i] < final_upper[i - 1] or c_prev > final_upper[i - 1]:
            final_upper[i] = basic_upper[i]
        else:
            final_upper[i] = final_upper[i - 1]

        # Final Lower Band
        if basic_lower[i] > final_lower[i - 1] or c_prev < final_lower[i - 1]:
            final_lower[i] = basic_lower[i]
        else:
            final_lower[i] = final_lower[i - 1]

        # SuperTrend & Trend
        if trend[i - 1] == "DOWN":
            if candles[i].close > final_upper[i]:
                trend[i] = "UP"
                supertrend[i] = final_lower[i]
            else:
                trend[i] = "DOWN"
                supertrend[i] = final_upper[i]
        else:  # Previous was UP
            if candles[i].close < final_lower[i]:
                trend[i] = "DOWN"
                supertrend[i] = final_upper[i]
            else:
                trend[i] = "UP"
                supertrend[i] = final_lower[i]

    last_idx = len(candles) - 1
    return SuperTrendValues(
        supertrend=supertrend[last_idx],
        trend=trend[last_idx],
        upper_band=final_upper[last_idx],
        lower_band=final_lower[last_idx],
    )


def supertrend_series(
    candles: list[Candle],
    period: int = 10,
    multiplier: float = 2.0,
) -> list[tuple[float | None, Trend]]:
    """Per-candle (supertrend, trend) for charts: the same algorithm as
    calculate_supertrend, whose result equals this list's last element for the
    same candles. Kept separate so chart code can never alter the trading path."""
    n = len(candles)
    if n < period + 1:
        return [(None, "NEUTRAL")] * n
    trs = [candles[0].high - candles[0].low]
    for i in range(1, n):
        trs.append(true_range(candles[i], candles[i - 1]))
    atrs = [0.0] * n
    atrs[period - 1] = sum(trs[:period]) / float(period)
    for i in range(period, n):
        atrs[i] = (atrs[i - 1] * (period - 1) + trs[i]) / float(period)
    upper = [(c.high + c.low) / 2.0 + multiplier * a for c, a in zip(candles, atrs)]
    lower = [(c.high + c.low) / 2.0 - multiplier * a for c, a in zip(candles, atrs)]
    out: list[tuple[float | None, Trend]] = [(None, "NEUTRAL")] * n
    final_upper, final_lower = upper[period - 1], lower[period - 1]
    trend: Trend = "UP" if candles[period - 1].close > final_upper else "DOWN"
    # calculate_supertrend reports nothing until period + 1 candles, so neither do we.
    for i in range(period, n):
        prev_close = candles[i - 1].close
        final_upper = upper[i] if (upper[i] < final_upper or prev_close > final_upper) else final_upper
        final_lower = lower[i] if (lower[i] > final_lower or prev_close < final_lower) else final_lower
        if trend == "DOWN":
            trend = "UP" if candles[i].close > final_upper else "DOWN"
        else:
            trend = "DOWN" if candles[i].close < final_lower else "UP"
        out[i] = (final_lower if trend == "UP" else final_upper, trend)
    return out
