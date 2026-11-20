"""Supertrend (21,1) 3m / 5m reversal exits: Quick Scalp (opt-in) and N2 / Sensex ST partials."""
import sqlite3
from datetime import timedelta
from types import SimpleNamespace

import pytest

from quick_scalp_live.marketdata import DhanApiError
from quick_scalp_live.models import Candle, Instrument
from quick_scalp_live.runner import TradingBot
from quick_scalp_live.workers import ExistingStrategyWorker
from test_trade_controls import NOW, enter, make_worker
from test_sensex_st import setup_sensex_worker


def qs_worker(tmp_path, monkeypatch, **controls):
    w = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    w.update_trade_controls({"entry_lots": 3, **controls})
    enter(w)
    return w


class Reader:
    """Fake completed-candle reader: one reading per (security, timeframe)."""
    def __init__(self):
        self.readings = {}
        self.calls = []

    def set(self, sid, tf, trend, at, close=25000.0, value=24990.0):
        self.readings[(sid, tf)] = dict(bucket_start=at, close=close, value=value, trend=trend)

    def __call__(self, sid, tf, now):
        self.calls.append((sid, tf))
        return self.readings.get((sid, tf))


def exit_reason(w):
    with sqlite3.connect(w.store.path) as con:
        return con.execute("select exit_reason from trades order by rowid desc limit 1").fetchone()[0]


def test_quick_scalp_index_3m_reversal_closes_the_position(tmp_path, monkeypatch):
    w = qs_worker(tmp_path, monkeypatch, st_exit_rule="INDEX_ST_3M")
    assert w.position.exit_plan["st_exit_rule"] == "INDEX_ST_3M"     # saved settings reach the trade
    r = Reader()
    r.set(w.spot.security_id, 3, "UP", NOW)                           # agrees with the CALL first
    assert not w.check_st_exits(NOW + timedelta(minutes=3, seconds=4), r)
    assert w.position is not None
    r.set(w.spot.security_id, 3, "DOWN", NOW + timedelta(minutes=3), close=24980.5, value=24995.25)
    assert w.check_st_exits(NOW + timedelta(minutes=6, seconds=4), r)
    assert w.position is None
    assert exit_reason(w) == "Nifty 3m close 24980.50 below Supertrend 24995.25 (21,1)"


def test_quick_scalp_needs_the_trend_in_favour_before_a_reversal(tmp_path, monkeypatch):
    # Quick Scalp entries do not require ST agreement: a trend already against the
    # trade at entry must not close it on the next candle.
    w = qs_worker(tmp_path, monkeypatch, st_exit_rule="INDEX_ST_5M")
    r = Reader()
    r.set(w.spot.security_id, 5, "DOWN", NOW + timedelta(minutes=5))
    assert not w.check_st_exits(NOW + timedelta(minutes=10, seconds=4), r)
    assert w.position is not None


def test_quick_scalp_held_option_5m_partial_then_index_final(tmp_path, monkeypatch):
    w = qs_worker(tmp_path, monkeypatch, st_partial_rule="HELD_ST_5M", st_partial_lots=1,
                  st_exit_rule="INDEX_ST_5M")
    held, index = w.position.security_id, w.spot.security_id
    r = Reader()
    r.set(held, 5, "UP", NOW)
    r.set(index, 5, "UP", NOW)
    w.check_st_exits(NOW + timedelta(minutes=5, seconds=4), r)
    r.set(held, 5, "DOWN", NOW + timedelta(minutes=5), close=95.0, value=97.5)
    assert w.check_st_exits(NOW + timedelta(minutes=10, seconds=4), r)
    assert w.position.remaining_quantity == 2 * 65                     # 1 of 3 lots out
    assert w.position.exit_plan["st_partial_done"]
    assert not w.check_st_exits(NOW + timedelta(minutes=10, seconds=8), r)   # the partial runs once
    assert w.position.remaining_quantity == 2 * 65
    r.set(index, 5, "DOWN", NOW + timedelta(minutes=10))
    assert w.check_st_exits(NOW + timedelta(minutes=15, seconds=4), r)
    assert w.position is None


def test_quick_scalp_put_index_reversal_is_a_close_above(tmp_path, monkeypatch):
    w = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    w.update_trade_controls({"entry_lots": 1, "st_exit_rule": "INDEX_ST_3M"})
    w.strategy.configure_leg("PUT", w.contracts["PUT"], 99, [
        Candle("1002", NOW.replace(hour=9, minute=15), 98, 99, 97, 98, 100),
        Candle("1002", NOW - timedelta(minutes=1), 99, 101, 98, 100, 100)])
    from quick_scalp_live.models import EntrySignal
    w.enter(EntrySignal("PUT", NOW, 100, 99))
    r = Reader()
    r.set(w.spot.security_id, 3, "DOWN", NOW)
    w.check_st_exits(NOW + timedelta(minutes=3, seconds=4), r)
    r.set(w.spot.security_id, 3, "UP", NOW + timedelta(minutes=3), close=25010.0, value=25000.0)
    assert w.check_st_exits(NOW + timedelta(minutes=6, seconds=4), r)
    assert exit_reason(w) == "Nifty 3m close 25010.00 above Supertrend 25000.00 (21,1)"


def test_quick_scalp_st_rules_are_opt_in_and_validated(tmp_path, monkeypatch):
    w = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    controls = w.trade_controls()
    assert (controls["st_exit_rule"], controls["st_partial_rule"], controls["st_partial_lots"]) == ("OFF", "OFF", 0)
    with pytest.raises(ValueError):
        w.update_trade_controls({"st_exit_rule": "INDEX_ST_15M"})
    with pytest.raises(ValueError):
        w.update_trade_controls({"entry_lots": 2, "st_partial_rule": "INDEX_ST_3M", "st_partial_lots": 0})
    with pytest.raises(ValueError):
        w.update_trade_controls({"entry_lots": 2, "st_partial_rule": "INDEX_ST_3M", "st_partial_lots": 2})
    enter(w)
    r = Reader()
    assert not w.check_st_exits(NOW + timedelta(minutes=3), r) and not r.calls   # off: nothing is read


def test_quick_scalp_open_position_edit_sets_the_rules(tmp_path, monkeypatch):
    w = qs_worker(tmp_path, monkeypatch)
    result = w.configure_st_exits("HELD_ST_3M", "INDEX_ST_3M", 2)
    assert result["ok"] and "2 lot(s)" in result["message"]
    plan = w.position.exit_plan
    assert (plan["st_exit_rule"], plan["st_partial_rule"], plan["st_partial_lots"]) == ("HELD_ST_3M", "INDEX_ST_3M", 2)
    with pytest.raises(ValueError):
        w.configure_st_exits(partial_lots=3)                            # all 3 open lots


def test_failed_st_partial_does_not_freeze_the_exit_plan(tmp_path, monkeypatch):
    w = qs_worker(tmp_path, monkeypatch, st_partial_rule="INDEX_ST_3M", st_partial_lots=1)
    monkeypatch.setattr(w, "partial_close", lambda *a, **k: {"ok": False, "error": "rejected"})
    r = Reader()
    r.set(w.spot.security_id, 3, "UP", NOW)
    w.check_st_exits(NOW + timedelta(minutes=3, seconds=4), r)
    r.set(w.spot.security_id, 3, "DOWN", NOW + timedelta(minutes=3))
    w.check_st_exits(NOW + timedelta(minutes=6, seconds=4), r)
    assert w.position.exit_plan["pending"] is None                      # stops and targets keep working
    assert w.position.exit_plan["st_partial_done"]


def _bot_with_history(bars, now):
    bot = object.__new__(TradingBot)
    index = Instrument("13", "IDX_I", "INDEX", "NIFTY", 0, "CALL", now.date(), 1, 0.05)
    bot._subscribed_instruments = {"13": index}
    calls = []

    def cached_intraday(instrument, start, end):
        calls.append(end)
        if bars is None:
            raise DhanApiError("Finalized candles are refreshing in background")
        return [b for b in bars if start <= b.timestamp < end.replace(second=0, microsecond=0)]
    bot.rest = SimpleNamespace(_history_service=object(), cached_intraday=cached_intraday)
    return bot, calls


def test_completed_reading_waits_for_every_minute_of_the_candle(monkeypatch):
    now = NOW + timedelta(seconds=5)                                  # 10:00:05; last 3m = 09:57-10:00
    minutes = [Candle("13", NOW - timedelta(minutes=i), 100, 101, 99, 100 + i % 3, 1) for i in range(400, 0, -1)]
    monkeypatch.setattr("quick_scalp_live.indicators.calculate_supertrend",
                        lambda bars, p, m: SimpleNamespace(trend="UP", supertrend=99.0))
    bot, calls = _bot_with_history(minutes[:-1], now)                 # 09:59 not final yet
    assert bot._completed_st_reading("13", 3, now) is None
    bot, calls = _bot_with_history(minutes, now)
    reading = bot._completed_st_reading("13", 3, now)
    assert reading["bucket_start"] == NOW - timedelta(minutes=3) and reading["trend"] == "UP"
    assert reading["close"] == minutes[-1].close
    assert bot._completed_st_reading("13", 3, now + timedelta(seconds=1)) is reading and len(calls) == 1  # cached
    five = bot._completed_st_reading("13", 5, now)
    assert five["bucket_start"] == NOW - timedelta(minutes=5)
    bot, _ = _bot_with_history(None, now)                             # cache still refreshing
    assert bot._completed_st_reading("13", 3, now) is None
    assert bot._completed_st_reading("99", 3, now) is None            # not subscribed


def test_n2_and_sensex_st_partial_on_a_5m_reversal(tmp_path, monkeypatch):
    w = setup_sensex_worker(tmp_path, monkeypatch, direction="DOWN")  # Sensex 5m turns red
    w.update_trade_controls({"entry_lots": 2})
    w.enter("CALL", NOW - timedelta(minutes=6), 100)
    assert "INDEX_ST_5M" in w.PARTIAL_ST_RULES and "HELD_ST_5M" in w.PARTIAL_ST_RULES
    w.position.exit_plan.update(partial_exit_rule="INDEX_ST_5M", partial_exit_lots=1)
    before = w.position.remaining_quantity
    assert w._check_partial_st_exit(NOW)
    assert w.position.remaining_quantity == before // 2
    assert "5m Supertrend Partial Exit" in w.position.exit_plan["partial_result"] or w.position.exit_plan["partial_done"]
