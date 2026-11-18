from datetime import timedelta

import pytest

from quick_scalp_live import exit_ladder, premium_strikes
from quick_scalp_live.models import Instrument, Tick
from quick_scalp_live.workers import ExistingStrategyWorker
from test_nifty_st import setup_worker
from test_trade_controls import NOW, enter, make_worker, tick


# ---------------------------------------------------------------- pure ladder
def test_normalize_validates_levels():
    assert exit_ladder.normalize(None) == []
    clean = exit_ladder.normalize([{"trigger": "points", "value": 10, "qty": "lots", "amount": 2},
                                   {"trigger": "percent", "value": 20, "qty": "percent", "amount": 50}])
    assert clean[0] == dict(trigger="points", value=10.0, qty="lots", amount=2)
    for bad in ([{"trigger": "x", "value": 1, "qty": "lots", "amount": 1}],
                [{"trigger": "points", "value": 0, "qty": "lots", "amount": 1}],
                [{"trigger": "points", "value": 5, "qty": "lots", "amount": 1.5}],
                [{"trigger": "points", "value": 5, "qty": "percent", "amount": 0}],
                [{"trigger": "points", "value": 5, "qty": "lots", "amount": 1}] * 4,
                "nope"):
        with pytest.raises(ValueError):
            exit_ladder.normalize(bad)


def test_arm_prices_sorts_and_names_levels():
    armed = exit_ladder.arm([{"trigger": "percent", "value": 20, "qty": "lots", "amount": 1},
                             {"trigger": "points", "value": 10, "qty": "lots", "amount": 1}],
                            100.0, 0.05)
    assert [(lvl["name"], lvl["price"]) for lvl in armed] == [("T1", 110.0), ("T2", 120.0)]
    assert exit_ladder.due(armed, 109.95) is None
    assert exit_ladder.due(armed, 125)["name"] == "T1"


def test_percent_of_open_lots_rounds_down_with_one_lot_minimum():
    level = {"qty": "percent", "amount": 50}
    assert exit_ladder.lots_for(level, 5) == 2
    assert exit_ladder.lots_for(level, 1) == 1
    assert exit_ladder.lots_for({"qty": "percent", "amount": 100}, 3) == 3
    assert exit_ladder.lots_for({"qty": "lots", "amount": 9}, 3) == 3


def test_replace_pending_keeps_fired_levels():
    armed = exit_ladder.arm([{"trigger": "points", "value": 5, "qty": "lots", "amount": 1}], 100, 0.05)
    armed[0]["done"] = True
    new = exit_ladder.replace_pending(armed, [{"trigger": "points", "value": 15, "qty": "lots",
                                               "amount": 1}], 100, 0.05)
    assert [(lvl["name"], lvl["done"], lvl["price"]) for lvl in new] == [("T1", True, 105.0),
                                                                          ("T2", False, 115.0)]


# ------------------------------------------------------------------------ N2
LADDER = [{"trigger": "points", "value": 10, "qty": "lots", "amount": 1},
          {"trigger": "percent", "value": 20, "qty": "percent", "amount": 50}]


def n2_tick(worker, price, seconds=1):
    worker.on_tick(Tick(worker.position.security_id, NOW + timedelta(seconds=seconds), price))


def test_n2_ladder_books_profit_without_partial_reentry(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls({"entry_lots": 4, "exit_ladder": LADDER})
    w.enter("CALL", NOW, 100)
    p = w.position
    assert [lvl["price"] for lvl in p.exit_plan["ladder"]] == [110.0, 120.0]
    n2_tick(w, 110)
    assert p.remaining_quantity == 3 * 65
    assert p.exit_plan["ladder"][0]["done"]
    assert not p.exit_plan.get("pending_partial_reentry")
    n2_tick(w, 111, 2)                     # nothing fires twice
    assert p.remaining_quantity == 3 * 65
    n2_tick(w, 120, 3)                     # 50% of 3 open lots -> 1
    assert p.remaining_quantity == 2 * 65
    assert w.position is p                 # remainder left for the Nifty ST trail


def test_n2_ladder_last_level_can_close_everything(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls({"entry_lots": 2, "exit_ladder": [
        {"trigger": "points", "value": 5, "qty": "percent", "amount": 100}]})
    w.enter("CALL", NOW, 100)
    n2_tick(w, 105)
    assert w.position is None


def test_n2_percent_target_and_ladder_conflicts(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls({"target_percent": 30})
    w.enter("CALL", NOW, 100)
    assert w.position.target_price == 130.0 and w.position.exit_plan["target_enabled"]
    with pytest.raises(ValueError, match="either the exit ladder"):
        w.update_trade_controls({"entry_lots": 3, "partial_exit_lots": 1,
                                 "partial_exit_price": 5, "exit_ladder": LADDER})


def test_n2_open_position_ladder_edit(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls({"entry_lots": 3})
    w.enter("CALL", NOW, 100)
    result = w.configure_exit_ladder([{"trigger": "points", "value": 8, "qty": "lots", "amount": 2}],
                                     target_percent=50)
    assert result["ok"] and result["ladder"][0]["price"] == 108.0
    assert w.position.target_price == 150.0
    n2_tick(w, 108)
    assert w.position.remaining_quantity == 65


# ------------------------------------------------------------------------ QS
def test_qs_ladder_sells_then_target_handles_remainder(tmp_path, monkeypatch):
    w = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    w.update_trade_controls(dict(entry_lots=4, target_points=30, trailing_mode="VWAP_1M",
                                 trailing_lots=0, exit_ladder=[
                                     {"trigger": "points", "value": 10, "qty": "lots", "amount": 2},
                                     {"trigger": "points", "value": 20, "qty": "percent", "amount": 50}]))
    enter(w)
    pos = w.position
    entry = pos.entry_price
    tick(w, entry + 10)
    assert pos.remaining_quantity == 2 * 65
    assert pos.exit_plan["ladder"][0]["done"] and not pos.exit_plan.get("pending")
    tick(w, entry + 20)
    assert pos.remaining_quantity == 65
    tick(w, pos.target_price)
    assert w.position is None


def test_qs_percent_target(tmp_path, monkeypatch):
    w = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    w.update_trade_controls(dict(entry_lots=1, target_percent=25))
    enter(w)
    assert w.position.target_price == pytest.approx(
        exit_ladder.percent_target(w.position.entry_price, 25, 0.05))


# ----------------------------------------------------------- premium strikes
CHAIN = {f"{strike}.000000": {"ce": {"last_price": ce, "security_id": strike + 1},
                              "pe": {"last_price": pe, "security_id": strike + 2}}
         for strike, ce, pe in ((24900, 260, 120), (25000, 205, 160), (25100, 150, 214),
                                (25200, 110, 270))}


def test_pick_nearest_premium_with_hysteresis():
    assert premium_strikes.pick_pair(CHAIN, 200) == {"CALL": 25000.0, "PUT": 25100.0}
    # current strike kept while its premium stays within +/-25%
    assert premium_strikes.pick(premium_strikes.premiums(CHAIN, "CALL"), 200, 25100.0) == 25100.0
    assert premium_strikes.pick(premium_strikes.premiums(CHAIN, "CALL"), 200, 25200.0) == 25000.0
    assert premium_strikes.pick({}, 200) is None



def test_untraded_strikes_with_stale_last_price_are_never_picked():
    # Real 18 Nov Sensex rows: far-OTM PEs keep an old last_price near 200 with no trades.
    def pe(price, volume, oi, bid, ask, delta):
        return {"pe": {"last_price": price, "volume": volume, "oi": oi, "top_bid_price": bid,
                       "top_ask_price": ask, "greeks": {"delta": delta}}}
    chain = {"67500.000000": pe(198.45, 0, 0, 0.25, 3.95, 0),
             "67900.000000": pe(246.85, 0, 0, 0.15, 7.95, 0),
             "81400.000000": pe(157.15, 36241360, 661180, 156.9, 157.35, -0.29),
             "81500.000000": pe(190.65, 76350400, 1979400, 190.05, 190.6, -0.33),
             "81600.000000": pe(228.2, 36009860, 850920, 227.35, 227.95, -0.38)}
    assert set(premium_strikes.premiums(chain, "PUT")) == {81400.0, 81500.0, 81600.0}
    assert premium_strikes.pick_pair(chain, 200)["PUT"] == 81500.0
    # a held pick that stops trading is dropped instead of kept by hysteresis
    assert premium_strikes.pick(premium_strikes.premiums(chain, "PUT"), 200, 67500.0) == 81500.0
    assert premium_strikes.pick_pair_by_delta(chain, 0.38)["PUT"] == 81600.0
    # a last price far outside a live quote is stale even with some volume
    assert not premium_strikes.tradable({"last_price": 200, "volume": 5, "top_bid_price": 1, "top_ask_price": 4})
    assert premium_strikes.tradable({"last_price": 200})          # rows without quote fields still count


class FakeRest:
    def __init__(self):
        self.chain_calls = 0

    def fresh_option_chain(self, expiry, sid, seg):
        self.chain_calls += 1
        return CHAIN


def premium_worker(tmp_path, monkeypatch, use):
    w = setup_worker(tmp_path, monkeypatch)
    w.expiry = NOW.date()
    call = Instrument("2001", "NSE_FNO", "OPTIDX", "N 25000 CE", 25000, "CALL", NOW.date(), 65, 0.05)
    put = Instrument("2002", "NSE_FNO", "OPTIDX", "N 25100 PE", 25100, "PUT", NOW.date(), 65, 0.05)
    monkeypatch.setattr("quick_scalp_live.ma_worker.MaCrossoverWorker._contracts",
                        lambda self, rest, spot, now, strikes=None: (call, put))
    w.update_trade_controls({"strike_mode": "PREMIUM", "target_premium": 200, "premium_use": use,
                             "exit_rule": "INDEX_ST_3M"})
    added = []
    w._premium_maintain(NOW, FakeRest(), added.extend)
    return w, call, put, added


def test_trade_mode_orders_premium_strike_but_signals_on_atm(tmp_path, monkeypatch):
    w, call, put, added = premium_worker(tmp_path, monkeypatch, "TRADE")
    assert w._premium_picks == {"CALL": 25000.0, "PUT": 25100.0}
    assert added == [call, put] and {"2001", "2002"} <= w._extra_tick_ids()
    signal_call = w.call
    w.on_tick(Tick("2001", NOW, 201.0))     # premium strike quote arrives
    w.enter("CALL", NOW + timedelta(seconds=2))
    p = w.position
    assert p.security_id == "2001" and p.entry_price == 201.0
    assert w.call is signal_call             # signal pair is untouched
    assert p.exit_plan["trade_instrument"]["security_id"] == "2001"
    assert p.exit_plan["signal_strike"] == signal_call.strike


def test_trade_mode_skips_entry_without_fresh_premium_quote(tmp_path, monkeypatch):
    w, *_ = premium_worker(tmp_path, monkeypatch, "TRADE")
    w.enter("CALL", NOW)
    assert w.position is None and w.entry_gate_reason == "PREMIUM_STRIKE_QUOTE_STALE"


def test_trade_mode_refuses_held_option_exit_rules(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="index Supertrend"):
        w.update_trade_controls({"strike_mode": "PREMIUM", "premium_use": "TRADE",
                                 "exit_rule": "HELD_ST_1M"})


def test_both_mode_selects_premium_strikes_for_signal(tmp_path, monkeypatch):
    w, *_ = premium_worker(tmp_path, monkeypatch, "BOTH")
    assert w._selected_strikes(25040) == (25000.0, 25100.0)
    assert w._force_strike_refresh
    w.enter("PUT", NOW)                      # monitored PE (25000) is not the pick (25100)
    assert w.position is None and w.entry_gate_reason == "PREMIUM_STRIKE_NOT_READY"


def test_premium_lookup_is_throttled(tmp_path, monkeypatch):
    w, *_ = premium_worker(tmp_path, monkeypatch, "TRADE")
    rest = FakeRest()
    w._premium_maintain(NOW, rest, lambda items: None)
    assert rest.chain_calls == 0


# ----------------------------------------------------------- delta strikes
DELTA_CHAIN = {f"{strike}.000000": {"ce": {"last_price": 100, "security_id": strike + 1, "greeks": {"delta": ce}},
                                    "pe": {"last_price": 100, "security_id": strike + 2, "greeks": {"delta": pe}}}
               for strike, ce, pe in ((24900, 0.71, -0.28), (25000, 0.56, -0.43), (25100, 0.41, -0.58),
                                      (25200, 0.27, -0.72))}


def test_pick_nearest_delta_with_hysteresis():
    assert premium_strikes.pick_pair_by_delta(DELTA_CHAIN, 0.5) == {"CALL": 25000.0, "PUT": 25000.0}
    assert premium_strikes.pick_pair_by_delta(DELTA_CHAIN, 0.3) == {"CALL": 25200.0, "PUT": 24900.0}
    calls = premium_strikes.deltas(DELTA_CHAIN, "CALL")
    assert premium_strikes.pick_delta(calls, 0.45, 25000.0) == 25100.0   # 0.56 is 0.11 away: moves to 0.41
    assert premium_strikes.pick_delta(calls, 0.52, 25000.0) == 25000.0   # kept while within +/-0.05
    assert premium_strikes.pick_delta(calls, 0.45, 25100.0) == 25100.0
    assert premium_strikes.pick_delta({}, 0.5) is None and premium_strikes.pick_delta(calls, 1.2) is None


class DeltaRest(FakeRest):
    def fresh_option_chain(self, expiry, sid, seg):
        self.chain_calls += 1
        return DELTA_CHAIN


def delta_worker(tmp_path, monkeypatch, use, target=0.3):
    w = setup_worker(tmp_path, monkeypatch)
    w.expiry = NOW.date()
    call = Instrument("3001", "NSE_FNO", "OPTIDX", "N 25200 CE", 25200, "CALL", NOW.date(), 65, 0.05)
    put = Instrument("3002", "NSE_FNO", "OPTIDX", "N 24900 PE", 24900, "PUT", NOW.date(), 65, 0.05)
    monkeypatch.setattr("quick_scalp_live.ma_worker.MaCrossoverWorker._contracts",
                        lambda self, rest, spot, now, strikes=None: (call, put))
    w.update_trade_controls({"strike_mode": "DELTA", "target_delta": target, "premium_use": use,
                             "exit_rule": "INDEX_ST_3M"})
    added = []
    w._premium_maintain(NOW, DeltaRest(), added.extend)
    return w, call, put, added


def test_delta_both_mode_monitors_and_trades_the_delta_strikes(tmp_path, monkeypatch):
    w, *_ = delta_worker(tmp_path, monkeypatch, "BOTH")
    assert w._premium_picks == {"CALL": 25200.0, "PUT": 24900.0}
    assert w._selected_strikes(25040) == (25200.0, 24900.0)   # monitored strikes follow delta, not ATM
    status = w.status({})["premium_strikes"]
    assert status["basis"] == "DELTA" and status["target"] == 0.3 and status["mode"] == "BOTH"


def test_delta_trade_mode_orders_the_delta_strike(tmp_path, monkeypatch):
    w, call, put, added = delta_worker(tmp_path, monkeypatch, "TRADE")
    assert added == [call, put]
    w.on_tick(Tick("3001", NOW, 61.0))
    w.enter("CALL", NOW + timedelta(seconds=2))
    assert w.position.security_id == "3001" and w.position.entry_price == 61.0


@pytest.mark.parametrize("bad", [0, 0.01, 0.99, 1.5, "x"])
def test_target_delta_is_validated(tmp_path, monkeypatch, bad):
    w = setup_worker(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="delta"):
        w.update_trade_controls({"strike_mode": "DELTA", "target_delta": bad})
    assert w.trade_controls()["strike_mode"] == "ATM"


def test_entry_signature_separates_index_and_delta_target(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls({"strike_mode": "DELTA", "target_delta": 0.4, "premium_use": "BOTH"})
    signature = w.entry_signature()
    assert "NIFTY" in signature and 0.4 in signature
    w.update_trade_controls({"target_delta": 0.45})
    assert w.entry_signature() != signature


# ------------------------------------------------- Quick Scalp funds sizing
def qs_funds_worker(tmp_path, monkeypatch, available, percent):
    w = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    w.update_trade_controls(dict(entry_lots=1, funds_percent=percent))
    w.funds_provider = lambda: available
    return w


def test_qs_funds_percent_sizes_the_entry(tmp_path, monkeypatch):
    w = qs_funds_worker(tmp_path, monkeypatch, 26000, 100)
    assert w.trade_controls()["funds_percent"] == 100 and w.runtime_funds_percent == 100
    enter(w)                                   # premium 100, lot 65 -> 3 lots
    assert w.position.lots == 3 and w.position.quantity == 195


def test_qs_funds_below_one_lot_skips_without_pausing(tmp_path, monkeypatch):
    w = qs_funds_worker(tmp_path, monkeypatch, 5000, 100)
    from quick_scalp_live.models import EntrySignal
    w.enter(EntrySignal("CALL", NOW, 100, 99))
    assert w.position is None and not w.manual_paused
    assert w.phase == "ENTRY_BLOCKED" and "cannot cover one complete lot" in w.message
    assert not w.strategy.legs["CALL"].pending


def test_qs_funds_unavailable_blocks_the_entry(tmp_path, monkeypatch):
    w = qs_funds_worker(tmp_path, monkeypatch, 0, 50)
    def stale():
        raise RuntimeError("snapshot stale")
    w.funds_provider = stale
    from quick_scalp_live.models import EntrySignal
    w.enter(EntrySignal("CALL", NOW, 100, 99))
    assert w.position is None and "Fresh funds are unavailable" in w.message


def test_qs_funds_percent_survives_restart_and_fixed_lots_turn_it_off(tmp_path, monkeypatch):
    w = qs_funds_worker(tmp_path, monkeypatch, 26000, 40)
    again = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    assert again.runtime_funds_percent == 40
    again.update_trade_controls(dict(entry_lots=2, funds_percent=0))
    assert again.runtime_funds_percent == 0 and again.runtime_lots == 2
    with pytest.raises(ValueError):
        again.update_trade_controls(dict(funds_percent=101))
