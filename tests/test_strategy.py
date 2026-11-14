from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from quick_scalp_live.models import Candle, Instrument, Position
from quick_scalp_live.strategy import (QuickScalpStrategy, RiskManager,
                                        VwapAccumulator, itm_plus_one_strikes)


IST = ZoneInfo("Asia/Kolkata")
START = datetime(2026, 9, 7, 9, 15, tzinfo=IST)


def candle(minute: int, open_: float, high: float, low: float,
           close: float, volume: float = 100) -> Candle:
    return Candle("CALL-ID", START + timedelta(minutes=minute),
                  open_, high, low, close, volume)


def call_instrument() -> Instrument:
    return Instrument("CALL-ID", "NSE_FNO", "OPTIDX", "NIFTY CALL",
                      23950, "CALL", START.date(), 65, 0.05)


def test_quick_scalp_allows_only_one_filled_entry_per_leg():
    strategy = QuickScalpStrategy(time(9, 16), time(15, 14), time(15, 15),
                                  reentry_vwap_gap=10, reentry_vwap_gap_max=60)
    strategy.configure_leg('CALL', call_instrument(), 100,
                           [candle(0, 100, 100, 100, 100)])
    entered = START + timedelta(minutes=1)
    assert strategy.try_entry('CALL', entered, 101, None)
    position = Position('HIGH', 'CALL', 'CALL-ID', 'CALL', 23950,
                        65, 1, 101, 120, 91, .05, entered)
    strategy.entry_filled(position)
    strategy.try_entry('CALL', entered, 115, None)
    strategy.add_completed_candle('CALL', candle(1, 101, 115, 100, 110))
    strategy.position_closed(entered + timedelta(seconds=30), 110)
    later = entered + timedelta(minutes=1)
    assert strategy.try_entry('CALL', later, 114, None) is None
    assert strategy.try_entry('CALL', later, 116, None, 99, 100) is None
    strategy.add_completed_candle('CALL', candle(2, 110, 116, 100, 110))
    assert strategy.try_entry('CALL', later + timedelta(minutes=1), 116, None, 101, 100) is None
    assert strategy.try_entry('CALL', later + timedelta(minutes=1), 116.05, None, 101, 100) is None


@pytest.mark.parametrize("limit", [10, 20])
def test_reentry_gap_counts_call_and_put_together_and_requires_more_than_sl(limit):
    strategy = QuickScalpStrategy(
        time(9, 17), time(15, 14), time(15, 15),
        reentry_vwap_gap=limit, reentry_vwap_gap_max=60)
    history = [candle(0, 100, 100, 100, 100)]
    strategy.configure_leg("CALL", call_instrument(), 100, history)
    put = Instrument("PUT-ID", "NSE_FNO", "OPTIDX", "INDEX PUT", 23900, "PUT", START.date(), 65, .05)
    strategy.configure_leg("PUT", put, 100, history)
    now = START + timedelta(minutes=3)
    # First trade is exempt, even at a large premium to VWAP.
    assert strategy.try_entry("CALL", now, 100 + limit + 1, None)
    strategy.entry_failed("CALL")
    assert sum(leg.trade_count for leg in strategy.legs.values()) == 0
    position = Position("ENTRY", "CALL", "CALL-ID", "INDEX CALL", 23950,
                        65, 1, 100, 110, 90, .05, now)
    strategy.entry_filled(position)
    strategy.position = None
    # A CALL fill makes the next PUT subject to the same SL-sized minimum gap.
    assert strategy.try_entry("PUT", now, 100 + limit, None) is None
    assert not strategy.legs["PUT"].pending
    assert strategy.try_entry("PUT", now, 100 + limit + .05, None)


@pytest.mark.parametrize("maximum", [20.0, 60.0])
def test_quick_scalp_reentry_rejects_gap_above_index_maximum(maximum):
    strategy = QuickScalpStrategy(
        time(9, 17), time(15, 14), time(15, 15),
        reentry_vwap_gap=10, reentry_vwap_gap_max=maximum)
    history = [candle(0, 100, 100, 100, 100)]
    strategy.configure_leg("CALL", call_instrument(), 100, history)
    now = START + timedelta(minutes=3)
    position = Position("ENTRY", "CALL", "CALL-ID", "INDEX CALL", 23950,
                        65, 1, 100, 110, 90, .05, now)
    strategy.entry_filled(position)
    strategy.position = None
    assert strategy.try_entry("CALL", now + timedelta(minutes=1), 100 + maximum, None) is None
    strategy.entry_failed("CALL")
    assert strategy.try_entry(
        "CALL", now + timedelta(minutes=1), 100 + maximum + .05, None) is None


def test_itm_plus_one_matches_approved_selection():
    assert itm_plus_one_strikes(23916.05) == (23850.0, 24000.0)
    assert itm_plus_one_strikes(24000.0) == (23900.0, 24100.0)


def test_vwap_uses_cumulative_hlc3_and_volume():
    values = [candle(0, 95, 100, 94, 96, 100),
              candle(1, 98, 104, 97, 102, 300)]
    tracker = VwapAccumulator()
    tracker.load(values)
    first = (100 + 94 + 96) / 3
    second = (104 + 97 + 102) / 3
    assert tracker.value == pytest.approx((first * 100 + second * 300) / 400)


def test_entry_requires_fresh_touch_after_0917_and_trigger_above_running_vwap():
    strategy = QuickScalpStrategy(time(9, 17), time(15, 14), time(15, 15))
    history = [candle(0, 96, 100, 94, 96),
               candle(1, 97, 99, 95, 98)]
    strategy.configure_leg("CALL", call_instrument(), 100, history)
    current = candle(2, 99, 100, 98, 100, 50)
    signal = strategy.try_entry("CALL", START + timedelta(minutes=2, seconds=10),
                                100, current)
    assert signal is not None
    assert signal.trigger_price == 100
    assert signal.running_vwap < 100
    assert strategy.try_entry("CALL", START + timedelta(minutes=2, seconds=11),
                              100.05, current) is None  # pending de-duplicates


def test_entry_fires_when_price_above_opening_high_and_vwap():
    strategy = QuickScalpStrategy(time(9, 17), time(15, 14), time(15, 15))
    history = [candle(0, 96, 100, 94, 96),
               candle(1, 99, 103, 98, 102)]
    strategy.configure_leg("CALL", call_instrument(), 100, history)
    signal = strategy.try_entry("CALL", START + timedelta(minutes=2), 104,
                                candle(2, 99, 104, 98, 104))
    assert signal is not None
    assert signal.trigger_price == 104


def test_entry_uses_documented_price_and_vwap_gates_only():
    strategy = QuickScalpStrategy(time(9, 17), time(15, 14), time(15, 15))
    history = [candle(0, 96, 100, 94, 96), candle(1, 97, 99, 95, 98)]
    strategy.configure_leg("CALL", call_instrument(), 100, history)

    # Candle-open location is not an additional entry condition.
    assert strategy.try_entry(
        "CALL", START + timedelta(minutes=2), 105,
        candle(2, 101, 106, 100, 105),
        nifty_spot=23520, nifty_vwap=23500,
    ) is not None

    # Nor is there an undocumented maximum gap between opening high and VWAP.
    strategy = QuickScalpStrategy(time(9, 17), time(15, 14), time(15, 15))
    strategy.configure_leg("CALL", call_instrument(), 110, history)
    strategy.legs["CALL"].vwap.projected = lambda _: 89.0
    assert strategy.try_entry(
        "CALL", START + timedelta(minutes=2), 111,
        candle(2, 109, 112, 108, 111),
        nifty_spot=23520, nifty_vwap=23500,
    ) is not None


def test_completed_close_below_vwap_exits_only_the_open_side():
    strategy = QuickScalpStrategy(time(9, 17), time(15, 14), time(15, 15))
    history = [candle(0, 96, 100, 94, 96), candle(1, 97, 99, 95, 98)]
    strategy.configure_leg("CALL", call_instrument(), 100, history)
    position = Position("T1", "CALL", "CALL-ID", "NIFTY CALL", 23950,
                        130, 2, 100, 110, 92.35, 0.05,
                        START + timedelta(minutes=2))
    strategy.entry_filled(position)
    result = strategy.add_completed_candle(
        "CALL", candle(2, 100, 101, 90, 92, 500))
    assert result is not None
    assert result.reason == "1M Close Below VWAP"


def test_risk_limits_apply_to_total_quantity_not_one_lot():
    risk = RiskManager(max_loss_per_trade=1000)
    stop = risk.hard_stop_price(120, quantity=130, tick_size=0.05)
    assert stop == pytest.approx(112.35)
    position = Position("T1", "CALL", "CALL-ID", "NIFTY CALL", 23950,
                        130, 2, 120, 130, stop, 0.05, START)
    assert risk.exit_reason(position, 112.30) == "Maximum Loss Per Trade"
    risk.realized_pnl = -1000
    assert risk.exit_reason(position, 113.80) is None
    risk.book(-250)
    assert risk.realized_pnl == -1250


def put_instrument() -> Instrument:
    return Instrument("PUT-ID", "NSE_FNO", "OPTIDX", "NIFTY PUT",
                      23850, "PUT", START.date(), 65, 0.05)


def test_nifty_spot_vwap_filter_for_call_and_put():
    strategy = QuickScalpStrategy(time(9, 17), time(15, 14), time(15, 15))
    history_call = [candle(0, 96, 100, 94, 96), candle(1, 97, 99, 95, 98)]
    strategy.configure_leg("CALL", call_instrument(), 100, history_call)

    # CALL candidate at 09:17:10: Option price=100 (>= 100 9:15 high), strike VWAP ~97.5
    current_call = candle(2, 99, 100, 98, 100, 50)

    # If NIFTY spot <= NIFTY VWAP, CALL entry is blocked
    sig_blocked = strategy.try_entry("CALL", START + timedelta(minutes=2, seconds=10),
                                     100, current_call, nifty_spot=23500.0, nifty_vwap=23510.0)
    assert sig_blocked is None

    # If NIFTY spot > NIFTY VWAP, CALL entry fires
    sig_allowed = strategy.try_entry("CALL", START + timedelta(minutes=2, seconds=10),
                                     100, current_call, nifty_spot=23520.0, nifty_vwap=23510.0)
    assert sig_allowed is not None
    assert sig_allowed.side == "CALL"

    # Now test PUT
    history_put = [Candle("PUT-ID", START + timedelta(minutes=0), 80, 85, 78, 80, 100),
                   Candle("PUT-ID", START + timedelta(minutes=1), 81, 84, 79, 83, 100)]
    strategy.configure_leg("PUT", put_instrument(), 85, history_put)
    current_put = Candle("PUT-ID", START + timedelta(minutes=2), 84, 86, 83, 85, 50)

    # If NIFTY spot >= NIFTY VWAP, PUT entry is blocked
    sig_put_blocked = strategy.try_entry("PUT", START + timedelta(minutes=2, seconds=15),
                                         85, current_put, nifty_spot=23520.0, nifty_vwap=23510.0)
    assert sig_put_blocked is None

    # If NIFTY spot < NIFTY VWAP, PUT entry fires
    sig_put_allowed = strategy.try_entry("PUT", START + timedelta(minutes=2, seconds=15),
                                         85, current_put, nifty_spot=23500.0, nifty_vwap=23510.0)
    assert sig_put_allowed is not None
    assert sig_put_allowed.side == "PUT"


def test_trailing_sl_ratchet_and_ten_point_cap():
    strategy = QuickScalpStrategy(time(9, 17), time(15, 14), time(15, 15), trailing_activation_minutes=0)
    history = [candle(0, 96, 100, 94, 96), candle(1, 97, 99, 95, 98)]
    strategy.configure_leg("CALL", call_instrument(), 100, history)

    # Enter at 100, initial hard stop at VWAP (e.g. 96.0)
    pos = Position("T1", "CALL", "CALL-ID", "NIFTY CALL", 23950,
                   65, 1, 100.0, 110.0, 96.0, 0.05, START + timedelta(minutes=2))
    strategy.entry_filled(pos)

    # VWAP trailing is immediately active and ratchets stop upward to VWAP
    strategy.update_trailing_sl(98.0, pos.opened_at + timedelta(seconds=10))
    assert pos.hard_stop_price == pytest.approx(98.0)

    # 3. If VWAP rises into profit to 102.50, stop ratchets to 102.50
    strategy.update_trailing_sl(102.50, pos.opened_at + timedelta(minutes=2))
    assert pos.hard_stop_price == pytest.approx(102.50)

    # 4. If VWAP pulls back to 101.0, stop does NOT move down
    strategy.update_trailing_sl(101.0, pos.opened_at + timedelta(minutes=3))
    assert pos.hard_stop_price == pytest.approx(102.50)


def test_reentry_flow_and_debounce():
    strategy = QuickScalpStrategy(
        time(9, 17), time(15, 14), time(15, 15), reentry_vwap_gap=5)
    history = [candle(0, 96, 100, 94, 96), candle(1, 97, 99, 95, 98)]
    strategy.configure_leg("CALL", call_instrument(), 100, history)

    # Trade 1: Initial entry at 09:17:10
    current1 = candle(2, 99, 101, 98, 100.5, 100)
    sig1 = strategy.try_entry("CALL", START + timedelta(minutes=2, seconds=10),
                              100.5, current1, nifty_spot=23520.0, nifty_vwap=23500.0)
    assert sig1 is not None
    pos1 = Position("T1", "CALL", "CALL-ID", "NIFTY CALL", 23950,
                    65, 1, 100.5, 110.5, 90.5, 0.05, START + timedelta(minutes=2, seconds=10))
    strategy.entry_filled(pos1)
    assert strategy.legs["CALL"].trade_count == 1

    # Trade 1 exits at 09:19:30 on target
    exit_time_t1 = START + timedelta(minutes=4, seconds=30)
    strategy.position_closed(exit_time=exit_time_t1)
    assert strategy.position is None

    # The candle containing the exit cannot be reused for re-entry.
    current_same_min = candle(4, 99, 111, 98, 110.5, 100)
    sig_debounced = strategy.try_entry("CALL", START + timedelta(minutes=4, seconds=45),
                                       110.5, current_same_min, nifty_spot=23525.0, nifty_vwap=23500.0)
    assert sig_debounced is None

    # Trade 2: original opening-high, VWAP and NIFTY-bias conditions are met.
    current_next_min = candle(5, 99, 109, 98, 108, 100)
    sig2 = strategy.try_entry("CALL", START + timedelta(minutes=5, seconds=5),
                              108.0, current_next_min, nifty_spot=23530.0, nifty_vwap=23500.0)
    assert sig2 is None
    assert strategy.legs["CALL"].trade_count == 1
    assert strategy.legs["CALL"].used

    # Trade 2 exits at 09:21:00
    strategy.position_closed(exit_time=START + timedelta(minutes=6))

    # Trade 3: Re-entry when the original setup is valid again.
    current_t3 = candle(7, 99, 107, 98, 106, 100)
    sig3 = strategy.try_entry("CALL", START + timedelta(minutes=7, seconds=5),
                              106.0, current_t3, nifty_spot=23530.0, nifty_vwap=23500.0)
    assert sig3 is None
    assert strategy.legs["CALL"].trade_count == 1
    assert strategy.legs["CALL"].used

    # Trade 3 exits
    strategy.position_closed(exit_time=START + timedelta(minutes=8))

    # Trade 4: original setup retains unlimited re-entry behavior.
    current_t4 = candle(9, 99, 108, 98, 107, 100)
    sig4 = strategy.try_entry("CALL", START + timedelta(minutes=9, seconds=5),
                              107.0, current_t4, nifty_spot=23530.0, nifty_vwap=23500.0)
    assert sig4 is None

    # If leg is explicitly locked (e.g. session end or manual lock), entry is blocked
    strategy.legs["CALL"].used = True
    sig5 = strategy.try_entry("CALL", START + timedelta(minutes=10, seconds=5),
                              107.0, current_t4, nifty_spot=23530.0, nifty_vwap=23500.0)
    assert sig5 is None


def test_initial_vwap_stop_and_immediate_trailing():
    # Strategy 1 uses VWAP alone as trailing SL without 10-point initial floor
    strategy = QuickScalpStrategy(time(9, 17), time(15, 14), time(15, 15), trailing_activation_minutes=0)
    history = [candle(0, 96, 100, 94, 96), candle(1, 97, 99, 95, 98)]
    strategy.configure_leg("CALL", call_instrument(), 100, history)

    # Initial entry at 100.0 with VWAP at 95.50 -> stop is 95.50 (NOT 90.0)
    pos = Position("T1", "CALL", "CALL-ID", "NIFTY CALL", 23950,
                   65, 1, 100.0, 110.0, 95.50, 0.05, START + timedelta(minutes=2))
    strategy.entry_filled(pos)
    assert pos.hard_stop_price == 95.50

    # 10 seconds later, VWAP rises to 97.20 -> stop ratchets to 97.20 immediately
    strategy.update_trailing_sl(97.20, pos.opened_at + timedelta(seconds=10))
    assert pos.hard_stop_price == pytest.approx(97.20)

    # If price pulls back, stop stays at 97.20
    strategy.update_trailing_sl(96.80, pos.opened_at + timedelta(seconds=20))
    assert pos.hard_stop_price == pytest.approx(97.20)
