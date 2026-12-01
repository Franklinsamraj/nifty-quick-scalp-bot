"""After a target exit, N2 re-enters as soon as the exit fill is confirmed.

The entry conditions usually still hold after a target exit, so the re-entry no longer waits
for the next 1m candle close. The fixed target and a ladder level that sells the last lots
both arm it. Every tick for the rest of the exit minute checks the entry (every gate still
applies); after that minute the candle-close check takes over as before.
"""
from datetime import timedelta

import pytest

from quick_scalp_live import broker as broker_module
from test_exit_ladder import n2_tick
from test_nifty_st import setup_worker
from test_trade_controls import NOW


@pytest.fixture
def clock(monkeypatch):
    """Paper fills are stamped with the wall clock: pin it to the test's market time."""
    state = {"now": NOW}

    class Clock(broker_module.datetime):
        @classmethod
        def now(cls, tz=None):
            return state["now"] if tz is None else state["now"].astimezone(tz)
    monkeypatch.setattr(broker_module, "datetime", Clock)
    return state


def _worker(tmp_path, monkeypatch, controls, allow=None):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls(controls)
    calls = []

    def can_enter(sid, side):
        calls.append(side)
        return allow(len(calls)) if allow else (True, "OK")
    w._can_enter_callback = can_enter
    w.enter("CALL", NOW, 100)
    return w, w.position, calls


def test_fixed_target_reenters_on_the_exit_tick(tmp_path, monkeypatch, clock):
    w, first, _ = _worker(tmp_path, monkeypatch, {"target_percent": 30})
    clock["now"] = NOW + timedelta(seconds=1)
    n2_tick(w, 131)
    assert w.position is not None and w.position is not first
    assert w._target_reentry is False


def test_a_ladder_level_that_closes_everything_also_reenters(tmp_path, monkeypatch, clock):
    w, first, _ = _worker(tmp_path, monkeypatch, {"exit_ladder": [
        {"trigger": "points", "value": 30, "qty": "percent", "amount": 100}]})
    clock["now"] = NOW + timedelta(seconds=1)
    n2_tick(w, 131)
    assert w.position is not None and w.position is not first


def test_a_partial_ladder_level_keeps_the_position_and_arms_nothing(tmp_path, monkeypatch, clock):
    w, first, _ = _worker(tmp_path, monkeypatch, {"entry_lots": 2, "exit_ladder": [
        {"trigger": "points", "value": 30, "qty": "lots", "amount": 1}]})
    n2_tick(w, 131)
    assert w.position is first and first.remaining_quantity == 65
    assert not getattr(w, "_target_reentry", False)


def test_a_blocked_reentry_retries_on_later_ticks_in_the_exit_minute(tmp_path, monkeypatch, clock):
    # The first check is blocked (e.g. the account snapshot is refreshing); the next tick enters.
    w, first, calls = _worker(tmp_path, monkeypatch, {"target_percent": 30},
                              allow=lambda n: (n > 1, "OK" if n > 1 else "ENTRY_SAFETY_SNAPSHOT_STALE"))
    clock["now"] = NOW + timedelta(seconds=1)
    n2_tick(w, 131)
    assert w.position is None and w.entry_gate_reason == "ENTRY_SAFETY_SNAPSHOT_STALE"
    from quick_scalp_live.models import Tick
    w.on_tick(Tick(w.call.security_id, NOW + timedelta(seconds=8), 101))
    assert w.position is not None and len(calls) == 2


def test_after_the_exit_minute_ticks_wait_for_the_candle_close(tmp_path, monkeypatch, clock):
    w, first, calls = _worker(tmp_path, monkeypatch, {"target_percent": 30},
                              allow=lambda n: (False, "ENTRY_SAFETY_SNAPSHOT_STALE"))
    clock["now"] = NOW + timedelta(seconds=1)
    n2_tick(w, 131)
    assert w.position is None and len(calls) == 1
    events = []
    monkeypatch.setattr(w.store, "event", lambda *a, **k: events.append((a, k)))
    from quick_scalp_live.models import Tick
    w._can_enter_callback = lambda sid, side: (True, "OK")
    w.on_tick(Tick(w.call.security_id, NOW + timedelta(seconds=61), 101))
    assert w.position is None and w._target_reentry is False
    assert any(a[1] == "TARGET_REENTRY_WINDOW_ENDED" and k["reason"] == "ENTRY_SAFETY_SNAPSHOT_STALE"
               for a, k in events)


def test_a_stop_loss_exit_does_not_reenter_at_once(tmp_path, monkeypatch, clock):
    w, first, calls = _worker(tmp_path, monkeypatch, {"target_percent": 30, "sl_points": 10})
    assert first.hard_stop_price > 0
    n2_tick(w, first.hard_stop_price - 1)
    assert w.position is None and not calls and w._target_reentry is False


def test_a_peer_in_its_target_window_may_join_a_combined_entry(tmp_path, monkeypatch, clock):
    w, first, _ = _worker(tmp_path, monkeypatch, {"target_percent": 30},
                          allow=lambda n: (False, "BLOCKED"))
    clock["now"] = NOW + timedelta(seconds=1)
    n2_tick(w, 131)
    assert w.position is None
    assert w.would_enter_now("CALL", NOW + timedelta(seconds=5))
    w._target_reentry = False                    # outside the window: next completed candle
    assert not w.would_enter_now("CALL", NOW + timedelta(seconds=5))
