"""Shared closed-candle, eight-condition entry rules for S2 and S3."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from .models import Candle
from .indicators import calculate_supertrend


@dataclass(frozen=True)
class EntryConditions:
    checks: dict[str, dict[str, bool]]
    values: dict
    valid: bool
    reason: str

    @property
    def counts(self):
        return {side: sum(checks.values()) for side, checks in self.checks.items()}

    @property
    def entry_side(self):
        return next((side for side, count in self.counts.items() if self.valid and count == 8), None)

    @property
    def armed_side(self):
        return next((side for side, count in self.counts.items() if self.valid and count >= 7), None)

    def to_dict(self):
        return dict(checks=self.checks, counts=self.counts, values=self.values,
                    valid=self.valid, blocking_reason=self.reason,
                    armed_side=self.armed_side, entry_side=self.entry_side)


def evaluate(histories_1m: dict[str, list[Candle]], histories_3m: dict[str, list[Candle]],
             ids: dict[str, str], now: datetime, kind: str, length: int = 20,
             index_ema: bool = True) -> EntryConditions:
    from .ma_crossover_strategy import values
    from .vwma_strategy import calculate_ema, calculate_vwma

    series = {(name, tf): source.get(sec, [])
              for name, sec in ids.items()
              for tf, source in ((1, histories_1m), (3, histories_3m))}
    checks = {side: {} for side in ("CALL", "PUT")}
    readings = {}
    available = len(ids) == 3 and all(series.values())
    aligned = False
    if available:
        one_times = {series[name, 1][-1].timestamp for name in ids}
        three_times = {series[name, 3][-1].timestamp for name in ids}
        latest = max(one_times)
        close = latest + timedelta(minutes=1)
        session = close.replace(hour=9, minute=15, second=0, microsecond=0)
        completed_buckets = int((close - session).total_seconds() // 180)
        expected = session + timedelta(minutes=3 * (completed_buckets - 1))
        aligned = (len(one_times) == len(three_times) == 1
                   and 0 <= (now - close).total_seconds() <= 60
                   and completed_buckets > 0 and next(iter(three_times)) == expected)
    for name in ("INDEX", "CALL", "PUT"):
        for tf in (1, 3):
            bars = series.get((name, tf), [])
            label = f"{name}_{tf}M"
            if kind == "MA":
                ma = values(bars)
                direction = ma.trend
                readings[label] = dict(close=ma.close, fast=ma.ema9, slow=ma.sma20,
                                       indicator="EMA9 / SMA14", trend=direction)
            else:
                use_ema = name == "INDEX" and index_ema
                line = (calculate_ema(bars, length) if use_ema else calculate_vwma(bars, length))
                close_price = bars[-1].close if bars else None
                direction = ("NEUTRAL" if line is None or close_price is None or len(bars) < length
                             else "UP" if close_price > line else "DOWN" if close_price < line else "NEUTRAL")
                readings[label] = dict(close=close_price, line=line,
                                       indicator=f"{'EMA' if use_ema else 'VWMA'}{length}", trend=direction)
            for side in checks:
                wanted = "UP" if name == side or (name == "INDEX" and side == "CALL") else "DOWN"
                checks[side][label] = direction == wanted
    for tf, multiplier in ((1, 1.0), (3, 2.0)):
        st = calculate_supertrend(series.get(("INDEX", tf), []), 10, multiplier)
        label = f"INDEX_ST_{tf}M"
        readings[label] = dict(value=st.supertrend, trend=st.trend, period=10, multiplier=multiplier)
        for side in checks:
            checks[side][label] = st.trend == ("UP" if side == "CALL" else "DOWN")
    reason = "OK" if aligned else "WAITING_FOR_FRESH_ALIGNED_COMPLETED_CANDLES"
    return EntryConditions(checks, readings, aligned, reason)


def reversal(histories: dict[str, list[Candle]], index_id: str, opposite_id: str,
             side: str, now: datetime) -> dict:
    index, opposite = histories.get(index_id, []), histories.get(opposite_id, [])
    fresh = bool(index and opposite and index[-1].timestamp == opposite[-1].timestamp
                 and 60 <= (now - index[-1].timestamp).total_seconds() <= 120)
    index_st = calculate_supertrend(index, 10, 1.0)
    opposite_st = calculate_supertrend(opposite, 10, 1.0)
    active = fresh and index_st.trend == ("DOWN" if side == "CALL" else "UP") and opposite_st.trend == "UP"
    return dict(active=bool(active), fresh=fresh, index_trend=index_st.trend,
                opposite_trend=opposite_st.trend, label="Supertrend reversal in 1 min")
