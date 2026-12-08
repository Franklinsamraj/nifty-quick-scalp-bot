"""Price levels in front of an open trade, for display only: nothing here changes an exit.

A CALL is stopped by what is above the index, a PUT by what is below it; the bought option itself
always has to get past its own earlier highs. The levels come from the 1m candles the bot already
keeps, plus the strikes with the most open interest.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any, Iterable

INDEX_NEAR = 0.0006         # 0.06% of the index: about 16 Nifty or 50 Sensex points
OPTION_NEAR = 0.03          # 3% of the premium, at least OPTION_NEAR_MIN points
OPTION_NEAR_MIN = 3.0
SETTLED = timedelta(minutes=5)      # a high made in the last minutes is the move itself, not a level
FIRST_15M_END = time(9, 30)


def base_levels(bars: Iterable[Any], now: datetime) -> list[dict[str, Any]]:
    """High and low levels from 1m candles of the last sessions: [{'name', 'price', 'kind'}]."""
    sessions: dict[Any, list[Any]] = {}
    for bar in bars:
        sessions.setdefault(bar.timestamp.date(), []).append(bar)
    today = sessions.pop(now.date(), [])
    found: list[dict[str, Any]] = []

    def add(name: str, rows: list[Any]) -> None:
        if rows:
            found.append(dict(name=f'{name} high', price=max(b.high for b in rows), kind='high'))
            found.append(dict(name=f'{name} low', price=min(b.low for b in rows), kind='low'))

    if sessions:
        previous = sessions[max(sessions)]
        add('prev day', previous)
        found.append(dict(name='prev day close', price=previous[-1].close, kind='close'))
        if len(sessions) > 1:
            add(f'{len(sessions)}-day', [bar for rows in sessions.values() for bar in rows])
    add("today's", [b for b in today if b.timestamp <= now - SETTLED])
    if now.time() >= FIRST_15M_END:
        add('first 15m', [b for b in today if b.timestamp.time() < FIRST_15M_END])
    return found


def round_levels(price: float, step: float) -> list[dict[str, Any]]:
    below = price // step * step
    return [dict(name='round number', price=value, kind='round') for value in (below, below + step)]


def oi_levels(profile: dict[str, Any] | None) -> list[dict[str, Any]]:
    rows = (('resistance', 'most call OI'), ('support', 'most put OI'))
    return [dict(name=name, price=float(profile[key]['strike']), kind='oi')
            for key, name in rows if profile and profile.get(key)]


def ahead(levels: list[dict[str, Any]], price: float | None, upward: bool, near: float) -> dict[str, Any] | None:
    """The first level in the direction the trade needs, with its distance; None if there is none.

    Levels at the same price are named together ("prev day high + round number")."""
    if not price or price <= 0:
        return None
    rows = sorted((abs(level['price'] - price), level['name'], level['price']) for level in levels
                  if level['price'] > 0
                  and (level['price'] >= price if upward else level['price'] <= price))
    if not rows:
        return None
    distance, _, at = rows[0]
    names = list(dict.fromkeys(name for _, name, value in rows if abs(value - at) <= near * 0.1))
    return dict(name=' + '.join(names[:2]), price=round(at, 2), distance=round(distance, 2),
                near=distance <= near)


def for_trade(side: str, index_price: float | None, option_price: float | None,
              index_bars_levels: list[dict[str, Any]], option_bars_levels: list[dict[str, Any]],
              profile: dict[str, Any] | None, round_step: float) -> dict[str, Any]:
    """{'index': level or None, 'strike': level or None} for one open position."""
    index = None
    if index_price:
        index = ahead(index_bars_levels + oi_levels(profile) + round_levels(index_price, round_step),
                      index_price, side == 'CALL', index_price * INDEX_NEAR)
    strike = None
    if option_price:
        highs = [level for level in option_bars_levels if level['kind'] in ('high', 'close')]
        strike = ahead(highs, option_price, True, max(OPTION_NEAR_MIN, option_price * OPTION_NEAR))
    return dict(index=index, strike=strike)
