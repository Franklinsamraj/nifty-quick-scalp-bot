"""Shared completed-option-candle exit after the 15:15 session handover."""
from datetime import time, timedelta

from .indicators import calculate_supertrend

LATE_EXIT_AT = time(15, 15)
LATE_EXIT_RULE = 'HELD_OR_OPPOSITE_1M'


def late_session(now):
    # No forced 15:15 handover. Entry windows may still close at their
    # configured times while normal position exits continue to operate.
    return False


def option_pair_exit(histories, held_id, opposite_id, now):
    """Either leg can trigger independently; never use forming/stale bars."""
    if not late_session(now):
        return None
    for security_id, below, reason in (
        (held_id, True, 'After 15:15: held strike 1m close below ST (21,1)'),
        (opposite_id, False, 'After 15:15: opposite strike 1m close above ST (21,1)'),
    ):
        if not security_id:
            continue
        bars = [bar for bar in histories.get(security_id, [])
                if bar.timestamp + timedelta(minutes=1) <= now]
        if not bars:
            continue
        closed = bars[-1].timestamp + timedelta(minutes=1)
        if (closed.date() != now.date() or not late_session(closed)
                or not 0 <= (now - closed).total_seconds() < 60):
            continue
        reading = calculate_supertrend(bars, 21, 1)
        line = reading.supertrend
        if line is not None and (
            (below and reading.trend == 'DOWN' and bars[-1].close < line)
            or (not below and reading.trend == 'UP' and bars[-1].close > line)
        ):
            return reason
    return None
