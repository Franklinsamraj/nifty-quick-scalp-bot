"""Signal funnel: what became of every entry signal.

Read-only analytics over the store. A *signal* is one entry attempt episode for a
strategy and side: the order intents (role ENTRY) the worker recorded, plus the
bot-side refusals that never created an intent (cross-strategy policy blocks and
stale premium-strike skips). Attempts for the same strategy, side and mode that
follow each other within ``GROUP_SECONDS`` (20 s) are one signal, so the +3 s / +6 s
N2 attempts and an S1 retry after a refusal count once.

Each signal ends at the furthest stage it reached:

    blocked   the bot's own gate stopped it before any order was prepared
    refused   an order intent was recorded but the bot did not send it
              (margin estimate, funds pre-check, quantity mismatch ...)
    unfilled  sent to the broker but no leg came of it (RMS reject, cancelled)
    leg       a trade exists; then open / green (P&L > 0) / red (P&L <= 0)
"""
from __future__ import annotations

import json
import re
import statistics
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any, Iterable

GROUP_SECONDS = 20
DEDUPE_SECONDS = 3
BLOCK_EVENTS = ("ENTRY_BLOCKED_POLICY", "PREMIUM_STRIKE_ENTRY_SKIPPED")
# Failure events that normally duplicate a FAILED intent; kept only when no intent
# for the same strategy and side sits within DEDUPE_SECONDS of them.
FAIL_EVENTS = ("LIVE_ENTRY_FAILED", "ENTRY_FAILED")
EVENT_NAMES = BLOCK_EVENTS + FAIL_EVENTS
STAGE_ORDER = {"blocked": 0, "refused": 1, "unfilled": 2, "leg": 3}
OUTCOMES = ("green", "red", "open", "unfilled", "refused", "blocked")

_POLICY_LABELS = {
    "ENTRY_SAFETY_SNAPSHOT_STALE": "Safety snapshot stale",
    "FEED_RECOVERY_OR_STALE_DATA": "Feed recovering or stale data",
    "MARKET_EVENT_CONSUMER_BEHIND": "Tick queue behind",
    "OPERATIONAL_HALT_ACTIVE": "Emergency halt active",
    "DHAN_TOKEN_EXPIRED": "Dhan token expired",
    "PAUSED_AFTER_RESTART": "Paused after restart",
    "DATA_DEGRADED_REQUIRED_INSTRUMENT_STALE": "Required instrument stale",
    "PREVIOUS_ORDER_OUTCOME_UNCONFIRMED": "Previous order unconfirmed",
    "ALTERNATING_LOSS_PAUSED": "Alternating-loss pause",
    "FUNDS_SHORT_RETRY_NEXT_MINUTE": "Not enough funds (bot check)",
}


def leak_label(text: Any) -> str:
    """A short, stable label for a refusal reason (numbers and ids removed)."""
    raw = str(text or "").strip()
    low = raw.lower()
    if not raw:
        return "No reason recorded"
    if raw in _POLICY_LABELS:
        return _POLICY_LABELS[raw]
    if "margin estimate is refreshing" in low:
        return "Margin estimate refreshing"
    if "margin estimate unavailable" in low or "margincalculator" in low:
        return "Margin estimate unavailable"
    if low.startswith("rms") and "insufficient funds" in low:
        return "Broker: insufficient funds"
    if "funds still settling" in low:
        return "Funds settling after an exit"
    if "insufficient" in low and "fund" in low:
        return "Not enough funds (bot check)"
    if "tracked bot quantity" in low:
        return "Broker quantity mismatch"
    if "premium strike" in low or "strike_quote_stale" in low:
        return "Strike quote stale"
    if "did not fill completely" in low:
        return "Partial fill"
    if "protective stop was not accepted" in low:
        return "Protective stop not accepted"
    if "invalid order" in low:
        return "Dhan returned an invalid order"
    if re.fullmatch(r"[A-Z0-9_]+", raw):
        return raw.replace("_", " ").capitalize()
    cleaned = re.sub(r"RMS:\d+:?", "RMS: ", raw)
    cleaned = re.sub(r"(Rs\.?\s*)?\d[\d,.]*", "#", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:70] + ("…" if len(cleaned) > 70 else "")


def _ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _payload(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        data = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# Reasons the bot gives when it declines to send an order it had prepared.
_PRE_SUBMIT = ("no buy submitted", "margin estimate", "margincalculator", "insufficient funds: estimated",
               "insufficient reserved funds", "refusing", "not submitted", "blocked")


def _broker_side(reason: str, status: str) -> bool:
    """True when the order reached the broker (or may have): RMS rejects, partial fills ..."""
    low = reason.lower()
    if status == "REJECTED" or low.startswith("rms"):
        return True
    return not any(mark in low for mark in _PRE_SUBMIT)


def _attempts(intents: Iterable[dict], events: Iterable[dict], trades: dict[str, dict],
              current_modes: dict[str, str]) -> list[dict]:
    out: list[dict] = []
    by_strategy_day: dict[tuple[str, str], Counter] = defaultdict(Counter)
    for row in intents:
        at = _ts(row.get("created_at"))
        if at is None:
            continue
        payload = _payload(row.get("payload_json"))
        sid = str(row.get("strategy_id") or "")
        mode = str(row.get("execution_mode") or "live").lower()
        status = str(row.get("status") or "").upper()
        reason = str(row.get("outcome_reason") or "")
        cid = str(row.get("correlation_id") or "")
        if cid in trades:
            stage = "leg"
        elif status in {"FAILED", "REJECTED"}:
            stage = "unfilled" if _broker_side(reason, status) else "refused"
        else:
            stage = "unfilled"
            reason = reason or f"Order {status.lower() or 'unconfirmed'}"
        by_strategy_day[(sid, at.date().isoformat())][mode] += 1
        out.append(dict(at=at, strategy_id=sid, side=str(payload.get("side") or "").upper(),
                        mode=mode, stage=stage, reason=reason, trade_id=cid if stage == "leg" else None,
                        source="intent"))
    intent_index: dict[tuple[str, str], list[datetime]] = defaultdict(list)
    for a in out:
        intent_index[(a["strategy_id"], a["side"])].append(a["at"])
    for row in events:
        at = _ts(row.get("timestamp"))
        name = str(row.get("event") or "")
        if at is None or name not in EVENT_NAMES:
            continue
        payload = _payload(row.get("payload_json"))
        sid = str(row.get("strategy_id") or payload.get("strategy_id") or "")
        side = str(payload.get("side") or "").upper()
        if name in FAIL_EVENTS:
            near = intent_index.get((sid, side), [])
            if any(abs((at - t).total_seconds()) <= DEDUPE_SECONDS for t in near):
                continue
            stage, reason = "refused", str(payload.get("error") or name)
        elif name == "PREMIUM_STRIKE_ENTRY_SKIPPED":
            stage, reason = "blocked", "PREMIUM_STRIKE_QUOTE_STALE"
        else:
            stage, reason = "blocked", str(payload.get("reason") or name)
        if name == "LIVE_ENTRY_FAILED":
            mode = "live"
        else:
            seen = by_strategy_day.get((sid, at.date().isoformat()))
            mode = seen.most_common(1)[0][0] if seen else str(current_modes.get(sid) or "live").lower()
        out.append(dict(at=at, strategy_id=sid, side=side, mode=mode, stage=stage,
                        reason=reason, trade_id=None, source=name))
    out.sort(key=lambda a: a["at"])
    return out


def _signals(attempts: list[dict]) -> list[dict]:
    open_by_key: dict[tuple[str, str, str], dict] = {}
    signals: list[dict] = []
    for a in attempts:
        key = (a["mode"], a["strategy_id"], a["side"])
        cur = open_by_key.get(key)
        if (cur is None or cur["stage"] == "leg"
                or (a["at"] - cur["last_at"]).total_seconds() > GROUP_SECONDS):
            cur = dict(mode=a["mode"], strategy_id=a["strategy_id"], side=a["side"], first_at=a["at"],
                       last_at=a["at"], attempts=0, stage=a["stage"], reason=a["reason"], trade_id=None,
                       reasons=[])
            open_by_key[key] = cur
            signals.append(cur)
        cur["attempts"] += 1
        cur["last_at"] = a["at"]
        if a["stage"] != "leg":
            cur["reasons"].append(a["reason"])
        if STAGE_ORDER[a["stage"]] >= STAGE_ORDER[cur["stage"]]:
            cur["stage"], cur["reason"] = a["stage"], a["reason"]
        if a["trade_id"]:
            cur["trade_id"] = a["trade_id"]
    return signals


def _outcome(signal: dict, trades: dict[str, dict]) -> tuple[str, float | None]:
    if signal["stage"] != "leg":
        return signal["stage"], None
    trade = trades.get(signal["trade_id"] or "") or {}
    if str(trade.get("status") or "").upper() != "CLOSED":
        return "open", None
    try:
        pnl = float(trade.get("profit_loss") or 0.0)
    except (TypeError, ValueError):
        pnl = 0.0
    return ("green" if pnl > 0 else "red"), pnl


def _pct(part: int, whole: int) -> float | None:
    return round(part / whole * 100, 1) if whole else None


def compute(intents: Iterable[dict], events: Iterable[dict], trades: Iterable[dict], *,
            execution_mode: str = "live", strategy_id: str | None = None,
            current_modes: dict[str, str] | None = None, recent_limit: int = 40) -> dict[str, Any]:
    trade_map = {str(t.get("trade_id")): t for t in trades if t.get("trade_id")}
    mode = str(execution_mode or "live").lower()
    every = _signals(_attempts(intents, events, trade_map, current_modes or {}))
    in_mode = [s for s in every if s["mode"] == mode]
    strategies = Counter(s["strategy_id"] for s in in_mode)
    signals = [s for s in in_mode if not strategy_id or s["strategy_id"] == strategy_id]

    counts = Counter()
    pnl_by_outcome: dict[str, float] = defaultdict(float)
    desks: dict[str, dict] = {}
    leaks: dict[tuple[str, str], dict] = {}
    days: dict[str, Counter] = defaultdict(Counter)
    latencies: list[float] = []
    retried = retried_filled = 0
    for s in signals:
        outcome, pnl = _outcome(s, trade_map)
        s["outcome"], s["pnl"] = outcome, pnl
        counts[outcome] += 1
        if pnl is not None:
            pnl_by_outcome[outcome] += pnl
        desk = desks.setdefault(s["strategy_id"], dict(strategy_id=s["strategy_id"], signals=0, legs=0,
                                                       pnl=0.0, counts={k: 0 for k in OUTCOMES}))
        desk["signals"] += 1
        desk["counts"][outcome] += 1
        if s["stage"] == "leg":
            desk["legs"] += 1
            desk["pnl"] += pnl or 0.0
        day = days[s["first_at"].date().isoformat()]
        day["signals"] += 1
        day["legs" if s["stage"] == "leg" else "missed"] += 1
        if s["attempts"] > 1:
            retried += 1
            retried_filled += s["stage"] == "leg"
        if s["stage"] == "leg":
            entry = _ts((trade_map.get(s["trade_id"]) or {}).get("entry_time"))
            if entry is not None:
                secs = (entry - s["first_at"]).total_seconds()
                if 0 <= secs <= 300:
                    latencies.append(secs)
        else:
            label = leak_label(s["reason"])
            leak = leaks.setdefault((s["stage"], label), dict(stage=s["stage"], label=label, count=0,
                                                              strategies=Counter(), last_at=None))
            leak["count"] += 1
            leak["strategies"][s["strategy_id"]] += 1
            leak["last_at"] = max(filter(None, [leak["last_at"], s["last_at"]]))
    # Refusals on the way to a leg: attempts that failed before a retry filled.
    rescued = Counter(leak_label(r) for s in signals if s["stage"] == "leg" for r in s["reasons"])

    total = len(signals)
    blocked, refused, unfilled = counts["blocked"], counts["refused"], counts["unfilled"]
    passed = total - blocked
    sent = passed - refused
    legs = sent - unfilled
    open_legs = counts["open"]
    closed = legs - open_legs
    green = counts["green"]
    funnel = [
        dict(key="signal", label="Signal fired", count=total, pct=_pct(total, total),
             leak=dict(count=blocked, label="blocked by the bot's gates")),
        dict(key="passed", label="Passed the bot's gates", count=passed, pct=_pct(passed, total),
             leak=dict(count=refused, label="refused before the broker")),
        dict(key="sent", label="Order sent", count=sent, pct=_pct(sent, total),
             leak=dict(count=unfilled, label="sent, no fill")),
        dict(key="leg", label="Became a leg", count=legs, pct=_pct(legs, total),
             leak=dict(count=open_legs, label="still open")),
        dict(key="closed", label="Closed", count=closed, pct=_pct(closed, total),
             leak=dict(count=counts["red"], label="closed red")),
        dict(key="green", label="Closed green", count=green, pct=_pct(green, total), leak=None),
    ]
    leak_rows = sorted(leaks.values(), key=lambda r: (-r["count"], r["label"]))
    biggest = leak_rows[0] if leak_rows else None
    for r in leak_rows:
        r["strategies"] = [dict(strategy_id=k, count=v) for k, v in r["strategies"].most_common()]
        r["last_at"] = r["last_at"].isoformat() if r["last_at"] else None
    latencies.sort()
    recent = sorted((s for s in signals if s["stage"] != "leg"), key=lambda s: s["first_at"], reverse=True)
    return dict(
        ok=True,
        totals=dict(signals=total, legs=legs, green=green, red=counts["red"], open=open_legs,
                    blocked=blocked, refused=refused, unfilled=unfilled,
                    legs_pnl=round(pnl_by_outcome["green"] + pnl_by_outcome["red"], 2)),
        funnel=funnel,
        tiles=dict(
            signal_to_leg_pct=_pct(legs, total),
            signal_to_green_pct=_pct(green, total),
            biggest_leak=(dict(label=biggest["label"], stage=biggest["stage"], count=biggest["count"])
                          if biggest else None),
            fill_seconds=dict(n=len(latencies),
                              median=round(statistics.median(latencies), 2) if latencies else None,
                              p90=round(latencies[min(len(latencies) - 1, int(len(latencies) * 0.9))], 2)
                              if latencies else None),
            retried=dict(signals=retried, filled=retried_filled),
        ),
        desks=sorted(({**d, "pnl": round(d["pnl"], 2)} for d in desks.values()),
                     key=lambda d: (-d["signals"], d["strategy_id"])),
        leaks=leak_rows,
        rescued=[dict(label=k, count=v) for k, v in rescued.most_common()],
        days=[dict(date=k, **{f: v[f] for f in ("signals", "legs", "missed")}) for k, v in sorted(days.items())],
        recent_misses=[dict(time=s["first_at"].isoformat(), strategy_id=s["strategy_id"], side=s["side"],
                            stage=s["stage"], reason=leak_label(s["reason"]), detail=s["reason"][:240],
                            attempts=s["attempts"]) for s in recent[:recent_limit]],
        strategies=[dict(strategy_id=k, signals=v) for k, v in strategies.most_common()],
        rules=dict(group_seconds=GROUP_SECONDS),
    )
