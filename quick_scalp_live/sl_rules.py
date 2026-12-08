"""Stop-loss distance worked out from the target or from past trades (9 Dec 2026, ST deployments).

A tight fixed stop is hit by the small dip that often comes before the move. ``sl_rule`` sets the
distance as a multiple (3 by default) of either the deployment's own target or the median best
move of past live trades with the same days to expiry:

    POINTS       the typed points, as before (0 = no stop)
    TARGET       multiple x Final target (points)
    MEDIAN_MOVE  multiple x median best move after entry, last 30 days, live ST trades

The result is saved as the normal ``sl_points``, so the order path is unchanged: the same broker
stop, the same bot check, and the same stop for lots a Runner buys back.
"""
from __future__ import annotations

from typing import Any

RULES = ('POINTS', 'TARGET', 'MEDIAN_MOVE')
DEFAULT_MULTIPLE = 3.0
MAX_MULTIPLE = 10.0
MIN_LEGS = 20        # fewer trades than this say little about the usual move
LOOKBACK_DAYS = 30


def validated(rule: Any, multiple: Any) -> tuple[str, float]:
    name = str(rule or 'POINTS').upper()
    if name not in RULES:
        raise ValueError('Stop-loss from must be ' + ', '.join(RULES))
    try:
        value = float(DEFAULT_MULTIPLE if multiple in (None, '') else multiple)
    except (TypeError, ValueError):
        raise ValueError('Stop-loss multiple must be a number') from None
    if not 0.5 <= value <= MAX_MULTIPLE:
        raise ValueError(f'Stop-loss multiple must be between 0.5 and {MAX_MULTIPLE:g}')
    return name, value


def median_best_move(store: Any, index: str, dte: int | None, today: Any = None) -> dict[str, Any] | None:
    """{'points', 'legs', 'basis'}: the bucket for these days to expiry, or every bucket together
    when that one has too few trades. None without enough trades."""
    ref = store.move_reference(index=index, family='ST', days=LOOKBACK_DAYS, today=today)
    if dte is not None:
        key = next((k for k, _, low, high in store.MOVE_BUCKETS if low <= dte <= high), None)
        bucket = next((b for b in ref['buckets'] if b['key'] == key), None)
        if bucket and bucket['legs'] >= MIN_LEGS and bucket['median_move']:
            return dict(points=float(bucket['median_move']), legs=bucket['legs'], basis=bucket['label'])
    moves = sorted(move for bucket in ref['buckets'] for move in bucket['moves'])
    if len(moves) < MIN_LEGS:
        return None
    middle = len(moves) // 2
    median = moves[middle] if len(moves) % 2 else (moves[middle - 1] + moves[middle]) / 2
    return dict(points=float(median), legs=len(moves), basis='all days to expiry') if median > 0 else None


def points(rule: str, multiple: float, *, typed: float, target_points: float, target_percent: float,
           median: dict[str, Any] | None) -> float:
    """The stop distance in points for a validated rule."""
    if rule == 'POINTS':
        return typed
    if rule == 'TARGET':
        if target_percent > 0 or not target_points > 0:
            raise ValueError('Stop-loss from TARGET needs the Final target in points (and target % at 0)')
        return round(multiple * target_points, 2)
    if median is None:
        raise ValueError(f'Stop-loss from MEDIAN_MOVE needs at least {MIN_LEGS} closed live trades in the '
                         f'last {LOOKBACK_DAYS} days; use TARGET or POINTS')
    return round(multiple * median['points'], 2)


def name_part(controls: dict[str, Any]) -> str:
    """'SL 27 (3×T)', 'SL 31.5 (3×median)', 'SL 20' or 'no SL'."""
    sl = float(controls.get('sl_points') or 0)
    if sl <= 0:
        return 'no SL'
    source = {'TARGET': 'T', 'MEDIAN_MOVE': 'median'}.get(str(controls.get('sl_rule') or '').upper())
    if source is None:
        return f'SL {sl:g}'
    return f"SL {sl:g} ({float(controls.get('sl_multiple') or DEFAULT_MULTIPLE):g}×{source})"
