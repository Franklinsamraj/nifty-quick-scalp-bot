"""How old the tick being handled is: the seconds it waited in the trading thread's queue.

The runner sets it as it takes each market event off the queue. After the trading thread was
busy (a slow prepare, a burst at the open), queued ticks can be seconds behind the market, and
on a fast day, such as an expiry, that is tens of points away from the real price.

Entries and profit-taking exits (the fixed target, ladder levels, partial targets) wait for a
fresh tick (FRESH_TICK_SECONDS or newer), because they are market orders priced off that tick.
Protective exits (stop, retrace, square-off) still act on any tick: getting out late is better
than staying in.
"""
from __future__ import annotations

FRESH_TICK_SECONDS = 2.0

_age = 0.0


def set_age(seconds: float) -> None:
    global _age
    _age = max(0.0, float(seconds or 0.0))


def age() -> float:
    return _age


def stale(limit: float = FRESH_TICK_SECONDS) -> bool:
    return _age > limit
