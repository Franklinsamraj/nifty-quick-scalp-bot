"""Profit lock (4 Dec 2026): once a trade is up ``after`` points, its exit floor moves to
entry + ``lock`` points, so a trade that was clearly working cannot turn into a loss.

Off by default (``profit_lock_after`` = 0). Settings live in the deployment's controls and
are copied into each position's exit plan at entry. The floor is checked by the bot on each
tick of the held option, like the fixed target; the broker's protective stop stays at the
original SL. On N2 deployments a lock exit counts as a profit exit, so the immediate
re-entry window follows it as after a target (all entry gates still apply).
"""
from __future__ import annotations

from typing import Any

from .broker import round_to_tick

REASON = 'Profit Lock Exit'
DEFAULT_LOCK = 1.0


def validated(after: Any, lock: Any, target_points: Any = 0) -> tuple[float, float]:
    """Return (after, lock) or raise ValueError with a dashboard-ready message."""
    try:
        after_value = float(after or 0)
        lock_value = float(DEFAULT_LOCK if lock is None or lock == '' else lock)
    except (TypeError, ValueError):
        raise ValueError('Profit lock values must be numbers') from None
    if after_value < 0 or lock_value < 0:
        raise ValueError('Profit lock values cannot be negative')
    if not after_value:
        return 0.0, lock_value
    if lock_value >= after_value:
        raise ValueError('Profit lock: the locked points must be below the "lock after" points')
    target = float(target_points or 0)
    if target > 0 and after_value >= target:
        raise ValueError('Profit lock: "lock after" must be below the target points')
    return after_value, lock_value


def check(position: Any, price: float) -> bool:
    """Arm the lock once the position's high is ``after`` points up; True when ``price`` is at
    or below the locked floor. The floor follows the position's (average) entry: if a re-entry
    changes the entry, the lock re-arms from the new entry."""
    plan = position.exit_plan or {}
    after = float(plan.get('profit_lock_after') or 0)
    if after <= 0:
        return False
    entry = float(position.entry_price)
    lock = plan.get('profit_lock')
    if lock and abs(float(lock.get('entry', 0)) - entry) > 1e-9:
        plan.pop('profit_lock', None)
        lock = None
    if lock is None:
        high = float(position.highest_price or entry)
        if high - entry + 1e-9 < after:
            return False
        points = float(plan.get('profit_lock_points', DEFAULT_LOCK) or 0)
        lock = {'entry': entry,
                'price': round_to_tick(entry + points, position.tick_size, 'up'),
                'armed_high': high}
        plan['profit_lock'] = lock
    return price <= float(lock['price']) + 1e-9


def floor(position: Any) -> float | None:
    lock = (position.exit_plan or {}).get('profit_lock')
    return float(lock['price']) if lock else None


def name_part(controls: dict[str, Any]) -> str | None:
    after = float(controls.get('profit_lock_after') or 0)
    if after <= 0:
        return None
    points = float(controls.get('profit_lock_points', DEFAULT_LOCK) or 0)
    return f"lock +{points:g} after +{after:g}"
