"""Quick Scalp: strike pick by premium range (most volume / OI) and Supertrend-reversal ladder levels."""
import sqlite3
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from quick_scalp_live import exit_ladder, premium_strikes
from quick_scalp_live.broker import PaperBroker
from quick_scalp_live.models import Candle
from quick_scalp_live.store import StateStore
from quick_scalp_live.telegram import TelegramBot
from quick_scalp_live.workers import ExistingStrategyWorker
from test_dual_workers import make_test_settings
from test_st_reversal_exits import Reader
from test_trade_controls import NOW, enter, make_worker, tick

IST = ZoneInfo("Asia/Kolkata")


def row(price, volume=1000, oi=500, bid=None, ask=None, sid=None):
    return {"last_price": price, "volume": volume, "oi": oi, "security_id": sid or f"X{price}",
            "top_bid_price": price - 0.5 if bid is None else bid,
            "top_ask_price": price + 0.5 if ask is None else ask}


CHAIN = {
    "25000.000000": {"ce": row(420, volume=9000), "pe": row(150, volume=9000)},
    "25050.000000": {"ce": row(380, volume=4000, oi=900), "pe": row(190, volume=8000)},
    "25100.000000": {"ce": row(340, volume=7000, oi=100), "pe": row(230, volume=3000, oi=800)},
    "25150.000000": {"ce": row(300, volume=0, oi=5000), "pe": row(270, volume=6000, oi=100)},  # CE untraded
    "25200.000000": {"ce": row(260, volume=2000), "pe": row(310, volume=1000)},
}


# ------------------------------------------------------------------ picker
def test_pick_in_range_takes_the_most_traded_strike_in_range():
    assert premium_strikes.pick_in_range(CHAIN, "CALL", 200, 400)["strike"] == 25100     # 7000 > 4000 > 2000
    assert premium_strikes.pick_in_range(CHAIN, "PUT", 200, 400)["strike"] == 25150      # 420 CE / 150 PE out of range


def test_pick_in_range_by_oi_skips_untraded_strikes():
    # 25150 CE has the most OI but no volume today: a stale price, never picked.
    assert premium_strikes.pick_in_range(CHAIN, "CALL", 200, 400, "OI")["strike"] == 25050
    assert premium_strikes.pick_in_range(CHAIN, "PUT", 200, 400, "OI")["strike"] == 25100


def test_pick_in_range_returns_none_when_nothing_is_priced_in_range():
    assert premium_strikes.pick_in_range(CHAIN, "CALL", 500, 600) is None
    assert premium_strikes.pick_in_range({}, "PUT", 200, 400) is None


def test_pick_in_range_breaks_volume_ties_by_premium_nearest_the_middle():
    chain = {"100": {"ce": row(210, volume=50)}, "200": {"ce": row(310, volume=50)}}
    assert premium_strikes.pick_in_range(chain, "CALL", 200, 400)["strike"] == 200


# ------------------------------------------------------------------ ladder module
def test_st_ladder_levels_are_quick_scalp_only_and_validated():
    level = {"trigger": "st", "rule": "held_st_1m", "qty": "lots", "amount": 2}
    with pytest.raises(ValueError, match="Quick Scalp only"):
        exit_ladder.normalize([level])                                  # N2's default
    assert exit_ladder.normalize([level], allow_st=True) == [
        {"trigger": "st", "rule": "HELD_ST_1M", "value": 0.0, "qty": "lots", "amount": 2}]
    with pytest.raises(ValueError, match="Supertrend rule"):
        exit_ladder.normalize([{**level, "rule": "INDEX_ST_15M"}], allow_st=True)


def test_st_levels_follow_price_levels_and_never_fire_on_price():
    armed = exit_ladder.arm([
        {"trigger": "st", "rule": "INDEX_ST_3M", "qty": "lots", "amount": 1},
        {"trigger": "points", "value": 20, "qty": "lots", "amount": 1},
        {"trigger": "st", "rule": "HELD_ST_5M", "qty": "percent", "amount": 100}], 100, 0.05)
    assert [(l["name"], l["trigger"], l["price"]) for l in armed] == [
        ("T1", "points", 120), ("T2", "st", None), ("T3", "st", None)]
    assert exit_ladder.due(armed, 10000)["name"] == "T1"
    armed[0]["done"] = True
    assert exit_ladder.due(armed, 10000) is None
    assert exit_ladder.reserved_lots(armed, 4) == 4                     # 1 lot, then 100% of the 3 left
    assert exit_ladder.summary(armed)[1]["rule"] == "INDEX_ST_3M"


# ------------------------------------------------------------------ worker exits
def last_reason(w):
    with sqlite3.connect(w.store.path) as con:
        return con.execute("select exit_reason from trades order by rowid desc limit 1").fetchone()[0]


def test_held_1m_st_ladder_level_books_its_lots_and_skips_the_fixed_target(tmp_path, monkeypatch):
    w = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    w.update_trade_controls({"entry_lots": 3, "target_points": 10, "exit_ladder": [
        {"trigger": "st", "rule": "HELD_ST_1M", "qty": "lots", "amount": 2}]})
    enter(w)
    pos = w.position
    tick(w, pos.target_price)
    assert pos.remaining_quantity == 2 * 65                             # the target sold only 1 lot
    r = Reader()
    r.set(pos.security_id, 1, "UP", NOW)
    assert not w.check_st_exits(NOW + timedelta(minutes=1, seconds=2), r)
    r.set(pos.security_id, 1, "DOWN", NOW + timedelta(minutes=1), close=104.0, value=106.5)
    assert w.check_st_exits(NOW + timedelta(minutes=2, seconds=2), r)
    assert w.position is None
    assert last_reason(w) == "Ladder T1: Held strike 1m close 104.00 below Supertrend 106.50 (21,1)"


def test_index_st_ladder_level_sells_a_part_and_fires_once(tmp_path, monkeypatch):
    w = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    w.update_trade_controls({"entry_lots": 3, "target_points": 50, "exit_ladder": [
        {"trigger": "st", "rule": "INDEX_ST_5M", "qty": "lots", "amount": 1}]})
    enter(w)
    r = Reader()
    r.set(w.spot.security_id, 5, "UP", NOW)
    w.check_st_exits(NOW + timedelta(minutes=5, seconds=2), r)
    r.set(w.spot.security_id, 5, "DOWN", NOW + timedelta(minutes=5))
    assert w.check_st_exits(NOW + timedelta(minutes=10, seconds=2), r)
    assert w.position.remaining_quantity == 2 * 65
    assert w.position.exit_plan["ladder"][0]["done"]
    assert not w.check_st_exits(NOW + timedelta(minutes=10, seconds=5), r)
    assert w.position.remaining_quantity == 2 * 65
    assert "INDEX_ST_5M" not in w.st_watch_status()                     # nothing pending on it now


def test_open_position_ladder_edit_accepts_st_levels(tmp_path, monkeypatch):
    w = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    w.update_trade_controls({"entry_lots": 2})
    enter(w)
    result = w.configure_exit_ladder([{"trigger": "st", "rule": "HELD_ST_3M", "qty": "lots", "amount": 1}])
    assert result["ok"] and result["ladder"][0]["rule"] == "HELD_ST_3M"


def test_held_1m_is_a_quick_scalp_final_exit_choice(tmp_path, monkeypatch):
    w = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    assert w.update_trade_controls({"st_exit_rule": "HELD_ST_1M"})["settings"]["st_exit_rule"] == "HELD_ST_1M"


# ------------------------------------------------------------------ settings
@pytest.mark.parametrize("bad", [
    {"strike_premium_min": 200, "strike_premium_max": 0},
    {"strike_premium_min": 400, "strike_premium_max": 200},
    {"strike_premium_min": 0, "strike_premium_max": 300},
    {"strike_premium_min": 200, "strike_premium_max": 400, "strike_rank": "DELTA"},
])
def test_strike_range_settings_are_validated(bad, tmp_path, monkeypatch):
    w = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        w.update_trade_controls(bad)


# ------------------------------------------------------------------ prepare
DAY = date(2026, 10, 22)
OPEN = datetime(2026, 10, 22, 9, 15, tzinfo=IST)


def fake_rest(chain, calls):
    def option_security_ids(expiry, call_k, put_k, *args):
        return f"CE{call_k:g}", f"PE{put_k:g}"

    def intraday(instrument, start, end):
        if instrument.security_id == "13":
            return [Candle("13", OPEN, 25080, 25120, 25060, 25110, 1000)]
        return [Candle(instrument.security_id, OPEN, 300, 320, 290, 310, 100)]

    def fresh_option_chain(*args):
        calls.append(args)
        if isinstance(chain, Exception):
            raise chain
        return chain

    return SimpleNamespace(
        intraday=intraday, expiries=lambda *args: [date(2026, 10, 27)],
        option_security_ids=option_security_ids, fresh_option_chain=fresh_option_chain,
        instrument_metadata=lambda ids, segment: {i: dict(symbol=i, lot_size=65, tick_size=.05) for i in ids})


def range_worker(tmp_path, **controls):
    settings = make_test_settings(tmp_path)
    w = ExistingStrategyWorker(settings, StateStore(settings.state_database), PaperBroker(),
                               TelegramBot('', '', lambda: {}, lambda a, p: {}))
    w.update_trade_controls({"strike_premium_min": 200, "strike_premium_max": 400, **controls})
    w.reset_day(DAY)
    return w


def strikes(w):
    return w.contracts["CALL"].strike, w.contracts["PUT"].strike


def test_prepare_trades_the_in_range_strikes_with_most_volume(tmp_path):
    w, calls = range_worker(tmp_path), []
    w.prepare(OPEN.replace(minute=16, second=1), fake_rest(CHAIN, calls), OPEN)
    assert strikes(w) == (25100, 25150)
    assert len(calls) == 1
    assert w.status({})["strike_selection"]["rank"] == "VOLUME"
    assert "premium 200-400 by volume" in w.status({})["message"]


def test_a_restart_keeps_the_days_pick_even_if_volumes_change(tmp_path):
    w = range_worker(tmp_path)
    w.prepare(OPEN.replace(minute=16, second=1), fake_rest(CHAIN, []), OPEN)
    later = {k: {"ce": dict(v["ce"], volume=1), "pe": dict(v["pe"], volume=1)} for k, v in CHAIN.items()}
    later["25200.000000"]["ce"]["volume"] = 99999
    again, calls = range_worker(tmp_path), []
    again.prepare(OPEN.replace(hour=11), fake_rest(later, calls), OPEN)
    assert strikes(again) == (25100, 25150) and not calls               # saved pick, no chain read


def test_no_strike_in_range_falls_back_to_itm_plus_one(tmp_path):
    w = range_worker(tmp_path, strike_premium_min=500, strike_premium_max=600)
    w.prepare(OPEN.replace(minute=16, second=1), fake_rest(CHAIN, []), OPEN)
    assert strikes(w) == (25050, 25200)                                 # ITM+1 from the 25110 close
    with sqlite3.connect(w.store.path) as con:
        assert con.execute("select count(*) from events where event='STRIKE_RANGE_FALLBACK'").fetchone()[0] == 2


def test_a_failed_chain_read_falls_back_to_itm_plus_one(tmp_path):
    from quick_scalp_live.marketdata import DhanApiError
    w = range_worker(tmp_path)
    w.prepare(OPEN.replace(minute=16, second=1), fake_rest(DhanApiError("rate limited"), []), OPEN)
    assert strikes(w) == (25050, 25200)
    assert "rate limited" in w.range_strikes["call_fallback"]


def test_range_off_keeps_itm_plus_one_and_reads_no_chain(tmp_path):
    w, calls = range_worker(tmp_path, strike_premium_min=0, strike_premium_max=0), []
    w.prepare(OPEN.replace(minute=16, second=1), fake_rest(CHAIN, calls), OPEN)
    assert strikes(w) == (25050, 25200) and not calls
    assert w.range_strikes is None
