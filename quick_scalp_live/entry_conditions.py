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
    required_count: int = 8

    @property
    def counts(self):
        return {side: sum(checks.values()) for side, checks in self.checks.items()}

    @property
    def entry_side(self):
        return next((side for side, count in self.counts.items() if self.valid and count == self.required_count), None)

    @property
    def armed_side(self):
        return next((side for side, count in self.counts.items() if self.valid and count >= self.required_count - 1), None)

    def to_dict(self):
        return dict(checks=self.checks, counts=self.counts, values=self.values,
                    valid=self.valid, blocking_reason=self.reason,
                    armed_side=self.armed_side, entry_side=self.entry_side,
                    required_count=self.required_count)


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
            if kind == "SUPERTREND":
                multiplier = 1.0 if tf == 1 else 2.0
                st = calculate_supertrend(bars, 10, multiplier)
                direction = st.trend
                readings[label] = dict(value=st.supertrend, trend=direction,
                                       period=10, multiplier=multiplier)
            elif kind == "MA":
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
    for tf, multiplier in (() if kind == "SUPERTREND" else ((1, 1.0), (3, 2.0))):
        st = calculate_supertrend(series.get(("INDEX", tf), []), 10, multiplier)
        label = f"INDEX_ST_{tf}M"
        readings[label] = dict(value=st.supertrend, trend=st.trend, period=10, multiplier=multiplier)
        for side in checks:
            checks[side][label] = st.trend == ("UP" if side == "CALL" else "DOWN")
    reason = "OK" if aligned else "WAITING_FOR_FRESH_ALIGNED_COMPLETED_CANDLES"
    return EntryConditions(checks, readings, aligned, reason, 6 if kind == "SUPERTREND" else 8)


def evaluate_option_ma_supertrend(
        histories_1m: dict[str, list[Candle]],
        histories_3m: dict[str, list[Candle]], ids: dict[str, str],
        now: datetime) -> EntryConditions:
    """Sensex merged signal: option MA + option Supertrend, without index checks."""
    from .ma_crossover_strategy import values

    series = {(side, tf): source.get(sec, [])
              for side, sec in ids.items()
              for tf, source in ((1, histories_1m), (3, histories_3m))}
    available = len(ids) == 2 and all(series.values())
    aligned = False
    if available:
        one_times = {series[side, 1][-1].timestamp for side in ids}
        three_times = {series[side, 3][-1].timestamp for side in ids}
        latest = max(one_times)
        close = latest + timedelta(minutes=1)
        session = close.replace(hour=9, minute=15, second=0, microsecond=0)
        completed_buckets = int((close - session).total_seconds() // 180)
        expected = session + timedelta(minutes=3 * (completed_buckets - 1))
        aligned = (len(one_times) == len(three_times) == 1
                   and 0 <= (now - close).total_seconds() <= 60
                   and completed_buckets > 0 and next(iter(three_times)) == expected)

    readings: dict[str, dict] = {}
    ma_trends: dict[tuple[str, int], str] = {}
    st_trends: dict[tuple[str, int], str] = {}
    for side in ("CALL", "PUT"):
        for tf in (1, 3):
            bars = series.get((side, tf), [])
            ma = values(bars)
            ma_trends[side, tf] = ma.trend
            readings[f"{side}_MA_{tf}M"] = {
                "close": ma.close, "fast": ma.ema9, "slow": ma.sma20,
                "indicator": "EMA9 / SMA14", "trend": ma.trend,
            }
            st = calculate_supertrend(bars, 10, 1.0)
            st_trends[side, tf] = st.trend
            readings[f"{side}_ST_{tf}M"] = {
                "value": st.supertrend, "trend": st.trend,
                "period": 10, "multiplier": 1.0,
            }

    checks: dict[str, dict[str, bool]] = {"CALL": {}, "PUT": {}}
    for selected in ("CALL", "PUT"):
        opposite = "PUT" if selected == "CALL" else "CALL"
        for tf in (1, 3):
            checks[selected][f"{selected}_MA_{tf}M"] = ma_trends.get((selected, tf)) == "UP"
            checks[selected][f"{opposite}_MA_{tf}M"] = ma_trends.get((opposite, tf)) == "DOWN"
            checks[selected][f"{selected}_ST_{tf}M"] = st_trends.get((selected, tf)) == "UP"
            checks[selected][f"{opposite}_ST_{tf}M"] = st_trends.get((opposite, tf)) == "DOWN"
    reason = "OK" if aligned else "WAITING_FOR_FRESH_ALIGNED_COMPLETED_OPTION_CANDLES"
    return EntryConditions(checks, readings, aligned, reason, 8)


def evaluate_index_option_ma_supertrend(
        histories_1m: dict[str, list[Candle]],
        histories_3m: dict[str, list[Candle]], ids: dict[str, str],
        now: datetime) -> EntryConditions:
    """Nifty merged signal: index MA plus option MA and Supertrend."""
    from .ma_crossover_strategy import values

    series = {(name, tf): source.get(sec, [])
              for name, sec in ids.items()
              for tf, source in ((1, histories_1m), (3, histories_3m))}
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

    readings: dict[str, dict] = {}
    ma_trends: dict[tuple[str, int], str] = {}
    st_trends: dict[tuple[str, int], str] = {}
    for name in ("INDEX", "CALL", "PUT"):
        for tf in (1, 3):
            ma = values(series.get((name, tf), []))
            ma_trends[name, tf] = ma.trend
            label = f"{name}_MA_{tf}M"
            readings[label] = {
                "close": ma.close, "fast": ma.ema9, "slow": ma.sma20,
                "indicator": "EMA9 / SMA14", "trend": ma.trend,
            }
            if name != "INDEX":
                st = calculate_supertrend(series.get((name, tf), []), 10, 1.0)
                st_trends[name, tf] = st.trend
                readings[f"{name}_ST_{tf}M"] = {
                    "value": st.supertrend, "trend": st.trend,
                    "period": 10, "multiplier": 1.0,
                }

    checks: dict[str, dict[str, bool]] = {"CALL": {}, "PUT": {}}
    for selected in ("CALL", "PUT"):
        opposite = "PUT" if selected == "CALL" else "CALL"
        wanted_index = "UP" if selected == "CALL" else "DOWN"
        for tf in (1, 3):
            checks[selected][f"INDEX_MA_{tf}M"] = ma_trends.get(("INDEX", tf)) == wanted_index
            checks[selected][f"{selected}_MA_{tf}M"] = ma_trends.get((selected, tf)) == "UP"
            checks[selected][f"{opposite}_MA_{tf}M"] = ma_trends.get((opposite, tf)) == "DOWN"
            checks[selected][f"{selected}_ST_{tf}M"] = st_trends.get((selected, tf)) == "UP"
            checks[selected][f"{opposite}_ST_{tf}M"] = st_trends.get((opposite, tf)) == "DOWN"
    reason = "OK" if aligned else "WAITING_FOR_FRESH_ALIGNED_COMPLETED_CANDLES"
    return EntryConditions(checks, readings, aligned, reason, 10)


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
