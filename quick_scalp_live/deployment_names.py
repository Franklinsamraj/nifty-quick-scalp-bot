"""System-generated deployment names, built from the settings a deployment trades with.

A typed name drifts from the real settings (on 1 Dec 2026 "Nifty ST 15pts T1 5m Trailing" traded
a +10 point target), so trade reviews can't trust it. Names are generated from the worker's
effective trade controls on create and on every settings change, in a compact form:

    Nifty ST · 3L · ITM3 · T +10 all · trail 5m · no SL
    Sensex ST · 3L · ₹250 · T +30 all · trail 3m · no SL
    Nifty QS · 1L · T +10 · trail VWAP 1m · SL 20
    Nifty ST 0DTE · 3L · ITM2 · T +9 · runner · trail 15m-adaptive · max 3/trend · SL 27 (3×T)

The days to expiry of the contracts traded today (0DTE = expiry day) follow the strategy's name
once the day's expiry is known, and are refreshed every trading day.
"""
from __future__ import annotations

from typing import Any, Iterable

from . import profit_lock, sl_rules

PREFIX = {"QS_NIFTY": "Nifty QS", "QS_SENSEX": "Sensex QS", "N2": "Nifty ST", "ST_SENSEX": "Sensex ST",
          "ST3_NIFTY": "Nifty ST 3m"}
SEP = " · "
MAX_LENGTH = 130      # the stop is the last part of a name, so a name must not be cut

ST_TRAIL = {"INDEX_ST_ADAPTIVE_15M": "trail 15m-adaptive"}
QS_TRAIL = {"VWAP_1M": "trail VWAP 1m", "SUPERTREND_1M": "trail ST 1m", "SUPERTREND_3M": "trail ST 3m",
            "SUPERTREND_10_2_1M": "trail ST10,2 1m", "MA_CROSSOVER_1M": "trail MA 1m"}
ST_RULE_SHORT = {"INDEX_ST_3M": "idx 3m ST", "INDEX_ST_5M": "idx 5m ST", "HELD_ST_1M": "held 1m ST",
                 "HELD_ST_3M": "held 3m ST", "HELD_ST_5M": "held 5m ST"}


def _num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _g(value: float) -> str:
    """12.0 -> '12', 12.5 -> '12.5'."""
    return f"{value:g}"


def _lots(controls: dict[str, Any]) -> tuple[str, int]:
    funds = _num(controls.get("funds_percent"))
    if funds > 0:                      # funds sizing wins over the saved lot count
        return f"{_g(funds)}% funds", 0
    lots = max(int(_num(controls.get("entry_lots"))), 1)
    return f"{lots}L", lots


def _st_strike(controls: dict[str, Any]) -> str | None:
    mode = str(controls.get("strike_mode") or "ATM").upper()
    if mode == "PREMIUM":
        return f"₹{_g(_num(controls.get('target_premium')))}"
    if mode == "DELTA":
        return f"Δ{_num(controls.get('target_delta')):.2f}"

    def offset(value: int) -> str:
        return "ATM" if value == 0 else (f"ITM{value}" if value > 0 else f"OTM{-value}")
    call, put = int(_num(controls.get("call_strike_offset"))), int(_num(controls.get("put_strike_offset")))
    if call == put:
        return None if call == 0 else offset(call)
    return f"CE {offset(call)}/PE {offset(put)}"


def _qs_strike(controls: dict[str, Any]) -> str | None:
    low, high = _num(controls.get("strike_premium_min")), _num(controls.get("strike_premium_max"))
    if low > 0 and high > 0:
        rank = str(controls.get("strike_rank") or "VOLUME").upper()
        return f"₹{_g(low)}-{_g(high)}" + (" by OI" if rank == "OI" else "")
    if str(controls.get("strike_rule") or "ITM+1").upper() == "ATM":
        call, put = int(_num(controls.get("call_strike_offset"))), int(_num(controls.get("put_strike_offset")))
        word = lambda n: "ATM" if n == 0 else (f"ITM{n}" if n > 0 else f"OTM{-n}")
        return word(call) if call == put else f"CE {word(call)}/PE {word(put)}"
    return None


def _level(level: dict[str, Any], index: int, lots: int, single: bool) -> str:
    if level.get("trigger") == "st":
        trigger = ST_RULE_SHORT.get(str(level.get("rule")), str(level.get("rule")))
    elif level.get("trigger") == "percent":
        trigger = f"+{_g(_num(level.get('value')))}%"
    else:
        trigger = f"+{_g(_num(level.get('value')))}"
    amount = _num(level.get("amount"))
    if level.get("qty") == "percent":
        size = "all" if amount >= 100 else f"{_g(amount)}%"
    else:
        size = "all" if lots and int(amount) >= lots else f"×{int(amount)}"
    return f"{'T' if single else f'T{index}'} {trigger} {size}"


def _targets(controls: dict[str, Any], lots: int) -> list[str]:
    parts: list[str] = []
    ladder = [level for level in controls.get("exit_ladder") or [] if isinstance(level, dict)]
    for index, level in enumerate(ladder, start=1):
        parts.append(_level(level, index, lots, single=len(ladder) == 1))
    percent, points = _num(controls.get("target_percent")), _num(controls.get("target_points"))
    final = f"+{_g(percent)}%" if percent > 0 else (f"+{_g(points)}" if points > 0 else None)
    if final:
        parts.append(f"final {final}" if ladder else f"T {final}")
    return parts


def _st_exits(controls: dict[str, Any]) -> list[str]:
    parts: list[str] = []
    rule = str(controls.get("exit_rule") or "").upper()
    if rule:
        short = ST_TRAIL.get(rule)
        if short is None:
            source, _, minutes = rule.partition("_ST_")
            word = {"INDEX": "", "HELD": "held ", "OPPOSITE": "opp "}.get(source, source.lower() + " ")
            short = f"trail {word}{minutes.lower()}" if minutes else f"trail {rule.lower()}"
        parts.append(short)
    if int(_num(controls.get("partial_exit_lots"))) > 0:
        price = _num(controls.get("partial_exit_price"))
        partial_rule = str(controls.get("partial_exit_rule") or "OFF").upper()
        how = f"@{_g(price)}" if price > 0 else ST_RULE_SHORT.get(partial_rule, partial_rule.lower())
        parts.append(f"partial ×{int(_num(controls['partial_exit_lots']))} {how}")
    return parts


def _qs_exits(controls: dict[str, Any]) -> list[str]:
    parts: list[str] = []
    trail = str(controls.get("trailing_mode") or "OFF").upper()
    if trail in QS_TRAIL:
        parts.append(QS_TRAIL[trail])
    st_rule = str(controls.get("st_exit_rule") or "OFF").upper()
    if st_rule != "OFF":
        parts.append(f"exit {ST_RULE_SHORT.get(st_rule, st_rule.lower())}")
    st_partial = str(controls.get("st_partial_rule") or "OFF").upper()
    if st_partial != "OFF" and int(_num(controls.get("st_partial_lots"))) > 0:
        parts.append(f"partial ×{int(_num(controls['st_partial_lots']))} {ST_RULE_SHORT.get(st_partial, st_partial.lower())}")
    return parts


def _retrace(controls: dict[str, Any], quick_scalp: bool) -> str | None:
    percent = _num(controls.get("retrace_percent"))
    if percent > 0:
        return f"retrace {_g(percent)}%"
    points = 0.0 if quick_scalp else _num(controls.get("retrace_points"))
    return f"retrace {_g(points)}" if points > 0 else None


def auto_name(kind: str, controls: dict[str, Any], dte: int | None = None) -> str:
    """The compact name for a deployment of this type running these trade controls."""
    quick_scalp = kind.startswith("QS_")
    size, lots = _lots(controls)
    parts = [PREFIX.get(kind, kind) + (f" {dte}DTE" if dte is not None else ""), size]
    strike = _qs_strike(controls) if quick_scalp else _st_strike(controls)
    if strike:
        parts.append(strike)
    if not quick_scalp:
        both = (bool(controls.get("option_3m_selected")), bool(controls.get("option_3m_opposite")))
        label = {(True, True): "3m pair", (True, False): "3m strike", (False, True): "3m opp"}.get(both)
        if label:
            parts.append(label)
    parts += _targets(controls, lots)
    if not quick_scalp and controls.get("runner"):
        parts.append("runner")
    parts += _qs_exits(controls) if quick_scalp else _st_exits(controls)
    lock = profit_lock.name_part(controls)
    if lock:
        parts.append(lock)
    retrace = _retrace(controls, quick_scalp)
    if retrace:
        parts.append(retrace)
    per_trend = int(_num(controls.get("max_trend_entries")))
    if not quick_scalp and per_trend > 0:
        parts.append(f"max {per_trend}/trend")
    parts.append(sl_rules.name_part(controls))
    name = SEP.join(parts)
    return name if len(name) <= MAX_LENGTH else name[:MAX_LENGTH - 1] + "…"


def unique_name(name: str, taken: Iterable[str]) -> str:
    """``name``, or ``name #2``, ``name #3``… when another active deployment in the same
    book already uses it (a paper copy and its live original may share a name)."""
    used = set(taken)
    if name not in used:
        return name
    number = 2
    while f"{name} #{number}" in used:
        number += 1
    return f"{name} #{number}"
