from datetime import datetime, time
from zoneinfo import ZoneInfo
import pytest

from quick_scalp_live.models import Candle, Fill, Instrument, Position, TradeResult
from quick_scalp_live.vwma_strategy import (
    VwmaStrategy, buffered_straddle_strikes, calculate_vwma, calculate_ema,
    VwmaConditionsSnapshot, vwma_straddle_strikes
)
from quick_scalp_live.marketdata import (
    ThreeMinuteCandleAggregator, aggregate_1m_to_3m
)
from quick_scalp_live.indicators import SuperTrendValues

IST = ZoneInfo("Asia/Kolkata")


def test_paused_strategy_updates_and_invalidates_stale_3m_arm(monkeypatch):
    monkeypatch.setattr("quick_scalp_live.vwma_strategy.calculate_ema", lambda *args: 100.0)
    monkeypatch.setattr("quick_scalp_live.vwma_strategy.calculate_vwma", lambda *args: 100.0)
    strategy = VwmaStrategy(
        nifty_instrument=Instrument("13", "IDX_I", "INDEX", "NIFTY"),
        call_instrument=Instrument("1001", "NSE_FNO", "OPTIDX", "CALL"),
        put_instrument=Instrument("1002", "NSE_FNO", "OPTIDX", "PUT"),
        enable_orb=False)
    strategy.manual_paused = True
    strategy.armed_side = "CALL"
    strategy.armed_candle_time = datetime(2026, 9, 7, 10, 0, tzinfo=IST)
    invalid_at = datetime(2026, 9, 7, 10, 3, tzinfo=IST)
    for security in ("13", "1001", "1002"):
        strategy.candles_3m[security] = [Candle(security, invalid_at, 100, 101, 99, 100, 100)]

    strategy._evaluate_3m_setup(invalid_at)

    assert strategy.armed_side is None
    assert strategy.armed_candle_time is None


def test_3m_setup_waits_for_same_timestamp_on_all_instruments(monkeypatch):
    monkeypatch.setattr("quick_scalp_live.vwma_strategy.calculate_ema", lambda *args: 100.0)
    monkeypatch.setattr("quick_scalp_live.vwma_strategy.calculate_vwma", lambda *args: 100.0)
    strategy = VwmaStrategy(
        nifty_instrument=Instrument("13", "IDX_I", "INDEX", "NIFTY"),
        call_instrument=Instrument("1001", "NSE_FNO", "OPTIDX", "CALL"),
        put_instrument=Instrument("1002", "NSE_FNO", "OPTIDX", "PUT"),
        enable_orb=False)
    old_at = datetime(2026, 9, 7, 10, 0, tzinfo=IST)
    new_at = datetime(2026, 9, 7, 10, 3, tzinfo=IST)
    strategy.candles_3m["13"] = [Candle("13", new_at, 100, 115, 95, 110, 100)]
    strategy.candles_3m["1001"] = [Candle("1001", old_at, 100, 115, 95, 110, 100)]
    strategy.candles_3m["1002"] = [Candle("1002", old_at, 100, 105, 85, 90, 100)]

    strategy._evaluate_3m_setup(new_at)

    assert strategy.armed_side is None


def make_candle(sec_id: str, minute_str: str, o: float, h: float, l: float, c: float, v: float) -> Candle:
    h_val, m_val = map(int, minute_str.split(":"))
    ts = datetime(2026, 9, 7, h_val, m_val, tzinfo=IST)
    return Candle(sec_id, ts, o, h, l, c, v)


def test_calculate_vwma():
    candles = [
        make_candle("13", "09:15", 100, 105, 95, 100, 10),
        make_candle("13", "09:16", 100, 105, 95, 110, 20),
    ]
    # sum(pv) = 100*10 + 110*20 = 1000 + 2200 = 3200
    # sum(v) = 10 + 20 = 30
    # vwma = 3200 / 30 = 106.6667
    vwma = calculate_vwma(candles, length=2)
    assert vwma is not None
    assert pytest.approx(vwma, 0.001) == 106.667

    # Zero volume returns None
    zero_vol_candles = [
        make_candle("13", "09:15", 100, 105, 95, 100, 0),
        make_candle("13", "09:16", 100, 105, 95, 110, 0),
    ]
    assert calculate_vwma(zero_vol_candles) is None


def test_exchange_aligned_3m_candle_aggregator():
    agg = ThreeMinuteCandleAggregator()
    # 09:15 (first minute of 09:15-18)
    c1 = make_candle("13", "09:15", 100, 105, 99, 102, 10)
    assert agg.add_1m_candle(c1) is None

    # 09:16 (second minute)
    c2 = make_candle("13", "09:16", 102, 106, 101, 104, 15)
    assert agg.add_1m_candle(c2) is None

    # 09:17 (third minute, closes exchange 3M bar 09:15-18)
    c3 = make_candle("13", "09:17", 104, 108, 103, 107, 25)
    bar3m = agg.add_1m_candle(c3)
    assert bar3m is not None
    assert bar3m.timestamp.time() == time(9, 15)
    assert bar3m.open == 100
    assert bar3m.high == 108
    assert bar3m.low == 99
    assert bar3m.close == 107
    assert bar3m.volume == 50


def test_vwma_orb_calculation():
    nifty = Instrument("13", "IDX_I", "INDEX", "NIFTY")
    call = Instrument("1001", "NSE_FNO", "OPTIDX", "NIFTY_CALL", 25000, "CALL", None, 65, 0.05)
    put = Instrument("1002", "NSE_FNO", "OPTIDX", "NIFTY_PUT", 25000, "PUT", None, 65, 0.05)

    strategy = VwmaStrategy(
        nifty_instrument=nifty,
        call_instrument=call,
        put_instrument=put,
        orb_minutes=5,
    )

    # Ingest 5 candles from 09:15 to 09:19
    for m in range(15, 20):
        c = make_candle("13", f"09:{m}", 25000, 25050 + m, 24950 - m, 25000, 100)
        strategy.on_candle_1m_completed(c)

    # Before 09:20, ORB is not completed
    strategy.update_orb(datetime(2026, 9, 7, 9, 19, tzinfo=IST))
    assert not strategy.orb.completed

    # At 09:20, ORB completes
    strategy.update_orb(datetime(2026, 9, 7, 9, 20, tzinfo=IST))
    assert strategy.orb.completed
    assert strategy.orb.high == 25050 + 19
    assert strategy.orb.low == 24950 - 19


def test_fixed_stop_and_partial_target():
    nifty = Instrument("13", "IDX_I", "INDEX", "NIFTY")
    call = Instrument("1001", "NSE_FNO", "OPTIDX", "NIFTY_CALL", 25000, "CALL", None, 65, 0.05)
    put = Instrument("1002", "NSE_FNO", "OPTIDX", "NIFTY_PUT", 25000, "PUT", None, 65, 0.05)

    strategy = VwmaStrategy(
        nifty_instrument=nifty,
        call_instrument=call,
        put_instrument=put,
        points_sl=10.0,
        points_target=10.0,
        enable_target=True,
        entry_lots=2,
        partial_exit_lots=1,
    )

    entry_price = 100.0
    stop = strategy.calculate_stop_price(entry_price)
    target = strategy.calculate_target_price(entry_price)
    assert stop == 90.0
    assert target == 110.0

    pos = Position(
        trade_id="VWM-1", side="CALL", security_id="1001", symbol="NIFTY_CALL", strike=25000,
        lots=2, quantity=130, entry_price=100.0, target_price=110.0,
        hard_stop_price=90.0, tick_size=0.05, opened_at=datetime.now(IST),
        remaining_quantity=130, partial_exit_filled=False,
    )
    strategy.on_entry_filled(pos)

    # 1. Check partial target
    exit_reason = strategy.check_live_exits(110.5, datetime(2026, 9, 7, 10, 0, tzinfo=IST))
    assert exit_reason == "VWMA Partial Target Hit"

    # Fill partial exit
    strategy.on_partial_exit_filled(65, 10.0 * 65)
    assert pos.partial_exit_filled is True
    assert pos.remaining_quantity == 65

    # 2. Check fixed stop loss
    exit_reason_sl = strategy.check_live_exits(89.5, datetime(2026, 9, 7, 10, 5, tzinfo=IST))
    assert exit_reason_sl == "VWMA Fixed Stop Loss"


def test_mandatory_1510_exit():
    nifty = Instrument("13", "IDX_I", "INDEX", "NIFTY")
    call = Instrument("1001", "NSE_FNO", "OPTIDX", "NIFTY_CALL", 25000, "CALL", None, 65, 0.05)
    put = Instrument("1002", "NSE_FNO", "OPTIDX", "NIFTY_PUT", 25000, "PUT", None, 65, 0.05)

    strategy = VwmaStrategy(
        nifty_instrument=nifty,
        call_instrument=call,
        put_instrument=put,
        mandatory_exit=time(15, 10),
    )

    pos = Position(
        trade_id="VWM-1", side="CALL", security_id="1001", symbol="NIFTY_CALL", strike=25000,
        lots=2, quantity=130, entry_price=100.0, target_price=120.0,
        hard_stop_price=80.0, tick_size=0.05, opened_at=datetime.now(IST),
    )
    strategy.on_entry_filled(pos)

    # At 15:10 IST, mandatory exit triggers
    exit_reason = strategy.check_live_exits(105.0, datetime(2026, 9, 7, 15, 10, tzinfo=IST))
    assert exit_reason == "15:10 Mandatory Exit"


def test_trailing_sl_candle_exit():
    nifty = Instrument("13", "IDX_I", "INDEX", "NIFTY")
    call = Instrument("1001", "NSE_FNO", "OPTIDX", "NIFTY_CALL", 25000, "CALL", None, 65, 0.05)
    put = Instrument("1002", "NSE_FNO", "OPTIDX", "NIFTY_PUT", 25000, "PUT", None, 65, 0.05)

    strategy = VwmaStrategy(
        nifty_instrument=nifty,
        call_instrument=call,
        put_instrument=put,
        vwma_length=2,
        trailing_sl_condition="3M_VWMA_RATCHET",
    )

    pos = Position(
        trade_id="VWM-1", side="CALL", security_id="1001", symbol="NIFTY_CALL", strike=25000,
        lots=2, quantity=130, entry_price=100.0, target_price=120.0,
        hard_stop_price=80.0, tick_size=0.05, opened_at=datetime.now(IST),
    )
    strategy.on_entry_filled(pos)

    # 3M VWMA for CALL is 110
    strategy.on_candle_3m_completed(make_candle("1001", "09:15", 100, 115, 95, 110, 100))
    strategy.on_candle_3m_completed(make_candle("1001", "09:18", 105, 120, 100, 110, 100))

    # 1M candle completed with close 104 (which is < 3M VWMA 110)
    strategy.on_candle_1m_completed(make_candle("1001", "09:20", 108, 109, 103, 104, 50))

    reason = strategy.check_candle_exits(104.0, datetime(2026, 9, 7, 9, 21, tzinfo=IST))
    assert reason == "1M Close Below 3M VWMA (Trailing SL)"


def test_vwma_straddle_strikes():
    # Exact user examples
    # 1. Spot at 23995 -> 23950 CALL, 24000 PUT
    call_k, put_k = vwma_straddle_strikes(23995.0, 50)
    assert call_k == 23950.0
    assert put_k == 24000.0

    # 2. Spot at 24000 -> 24000 CALL, 24050 PUT
    call_k, put_k = vwma_straddle_strikes(24000.0, 50)
    assert call_k == 24000.0
    assert put_k == 24050.0

    # Boundary and intermediate conditions
    assert vwma_straddle_strikes(24000.01, 50) == (24000.0, 24050.0)
    assert vwma_straddle_strikes(24025.0, 50) == (24000.0, 24050.0)
    assert vwma_straddle_strikes(24049.99, 50) == (24000.0, 24050.0)
    assert vwma_straddle_strikes(24050.0, 50) == (24050.0, 24100.0)
    assert vwma_straddle_strikes(23950.0, 50) == (23950.0, 24000.0)
    assert vwma_straddle_strikes(23949.99, 50) == (23900.0, 23950.0)


def test_buffered_straddle_strikes_keeps_current_pair_inside_outer_buffer():
    assert buffered_straddle_strikes(23990, 24000, 24050, 50) == (24000.0, 24050.0)
    assert buffered_straddle_strikes(24060, 24000, 24050, 50) == (24000.0, 24050.0)
    assert buffered_straddle_strikes(23989.99, 24000, 24050, 50) == (23950.0, 24000.0)
    assert buffered_straddle_strikes(23940, 23950, 24000, 50) == (23950.0, 24000.0)
    assert buffered_straddle_strikes(24010, 23950, 24000, 50) == (23950.0, 24000.0)
    assert buffered_straddle_strikes(24010.01, 23950, 24000, 50) == (24000.0, 24050.0)


def test_calculate_ema():
    # Empty returns None
    assert calculate_ema([]) is None

    # Constant prices -> EMA equals constant price
    candles = [
        make_candle("13", "09:15", 100, 105, 95, 100, 10),
        make_candle("13", "09:16", 100, 105, 95, 100, 20),
        make_candle("13", "09:17", 100, 105, 95, 100, 30),
    ]
    assert calculate_ema(candles, length=2) == 100.0

    # Test formula with length 2:
    # C1 close = 10, C2 close = 20 -> SMA = 15.0
    # C3 close = 30 -> k = 2 / (2 + 1) = 2/3
    # EMA = (30 - 15) * (2/3) + 15 = 10 + 15 = 25.0
    c_list = [
        make_candle("13", "09:15", 10, 10, 10, 10, 10),
        make_candle("13", "09:16", 20, 20, 20, 20, 10),
        make_candle("13", "09:17", 30, 30, 30, 30, 10),
    ]
    ema_val = calculate_ema(c_list, length=2)
    assert ema_val is not None
    assert pytest.approx(ema_val, 0.001) == 25.0


def test_fixed_point_sl_and_target_for_all_option_premiums():
    nifty = Instrument("13", "IDX_I", "INDEX", "NIFTY")
    call = Instrument("1001", "NSE_FNO", "OPTIDX", "NIFTY_CALL", 25000, "CALL", None, 65, 0.05)
    put = Instrument("1002", "NSE_FNO", "OPTIDX", "NIFTY_PUT", 25000, "PUT", None, 65, 0.05)
    strategy = VwmaStrategy(
        nifty_instrument=nifty,
        call_instrument=call,
        put_instrument=put,
        points_sl=10.0,
        points_target=10.0,
    )

    # Every premium uses the configured 10-point SL and target.
    assert strategy.calculate_stop_price(100.0) == 90.0
    assert strategy.calculate_target_price(100.0) == 110.0

    assert pytest.approx(strategy.calculate_stop_price(77.1), 0.01) == 67.10
    assert pytest.approx(strategy.calculate_target_price(77.1), 0.01) == 87.10

    assert strategy.calculate_stop_price(50.0) == 40.0
    assert strategy.calculate_target_price(50.0) == 60.0

    assert pytest.approx(strategy.calculate_stop_price(77.0), 0.01) == 67.00
    assert pytest.approx(strategy.calculate_target_price(77.0), 0.01) == 87.00

    assert strategy.calculate_stop_price(20.0) == 10.0
    assert strategy.calculate_target_price(20.0) == 30.0


def test_3m_vwma_trailing_sl_ratchet():
    nifty = Instrument("13", "IDX_I", "INDEX", "NIFTY")
    call = Instrument("1001", "NSE_FNO", "OPTIDX", "NIFTY_CALL", 25000, "CALL", None, 65, 0.05)
    put = Instrument("1002", "NSE_FNO", "OPTIDX", "NIFTY_PUT", 25000, "PUT", None, 65, 0.05)
    strategy = VwmaStrategy(
        nifty_instrument=nifty,
        call_instrument=call,
        put_instrument=put,
        vwma_length=2,
        enable_trailing_sl=True,
        trailing_sl_condition="3M_VWMA_RATCHET",
    )

    pos = Position(
        trade_id="VWM-1", side="CALL", security_id="1001", symbol="NIFTY_CALL", strike=25000,
        lots=2, quantity=130, entry_price=100.0, target_price=110.0,
        hard_stop_price=90.0, tick_size=0.05, opened_at=datetime.now(IST),
    )
    strategy.on_entry_filled(pos)

    # Initially 3M candles for CALL have VWMA = 95.0
    strategy.candles_3m["1001"] = [
        make_candle("1001", "09:15", 90, 95, 88, 95, 100),
        make_candle("1001", "09:18", 95, 96, 90, 95, 100),
    ]
    # Update trailing stop: 95.0 > 90.0 -> Stop ratchets up to 95.0
    new_sl = strategy.update_trailing_stop(0.05)
    assert new_sl == 95.0
    assert pos.hard_stop_price == 95.0

    # Price advances, new 3M candle closes higher, VWMA rises to 102.0
    strategy.candles_3m["1001"].append(make_candle("1001", "09:21", 100, 115, 100, 109, 100))
    # Rolling 2-period VWMA of (95*100 + 109*100) / 200 = 102.0
    new_sl_2 = strategy.update_trailing_stop(0.05)
    assert new_sl_2 == 102.0
    assert pos.hard_stop_price == 102.0

    # If VWMA temporarily dips to 101.0, trailing stop must NEVER lower
    strategy.candles_3m["1001"].append(make_candle("1001", "09:24", 105, 106, 92, 93, 100))
    # Rolling 2-period VWMA is now (109 + 93)/2 = 101.0 < 102.0
    assert strategy.update_trailing_stop(0.05) is None
    assert pos.hard_stop_price == 102.0


def test_opposite_3m_armed_priority_live_exit():
    nifty = Instrument("13", "IDX_I", "INDEX", "NIFTY")
    call = Instrument("1001", "NSE_FNO", "OPTIDX", "NIFTY_CALL", 25000, "CALL", None, 65, 0.05)
    put = Instrument("1002", "NSE_FNO", "OPTIDX", "NIFTY_PUT", 25000, "PUT", None, 65, 0.05)

    strategy = VwmaStrategy(
        nifty_instrument=nifty,
        call_instrument=call,
        put_instrument=put,
    )

    pos = Position(
        trade_id="VWM-1", side="CALL", security_id="1001", symbol="NIFTY_CALL", strike=25000,
        lots=2, quantity=130, entry_price=100.0, target_price=120.0,
        hard_stop_price=80.0, tick_size=0.05, opened_at=datetime.now(IST),
    )
    strategy.on_entry_filled(pos)

    # When opposite side gets armed, check_live_exits immediately exits at Priority 0
    strategy.armed_side = "PUT"
    exit_reason = strategy.check_live_exits(95.0, datetime(2026, 9, 7, 10, 0, tzinfo=IST))
    assert exit_reason == "Opposite Strike 3M Setup Armed (PUT 3/3)"


def test_partial_exit_disabled_and_sl_actions():
    nifty = Instrument("13", "IDX_I", "INDEX", "NIFTY")
    call = Instrument("1001", "NSE_FNO", "OPTIDX", "NIFTY_CALL", 25000, "CALL", None, 65, 0.05)
    put = Instrument("1002", "NSE_FNO", "OPTIDX", "NIFTY_PUT", 25000, "PUT", None, 65, 0.05)

    # 1. When enable_partial_exit is False, partial target does not trigger exit
    strat_no_pe = VwmaStrategy(
        nifty_instrument=nifty,
        call_instrument=call,
        put_instrument=put,
        enable_partial_exit=False,
        partial_target_points=10.0,
    )
    pos1 = Position(
        trade_id="VWM-PE1", side="CALL", security_id="1001", symbol="NIFTY_CALL", strike=25000,
        lots=2, quantity=130, entry_price=100.0, target_price=120.0, partial_target_price=110.0,
        hard_stop_price=90.0, tick_size=0.05, opened_at=datetime.now(IST),
    )
    strat_no_pe.on_entry_filled(pos1)
    # LTP reaches partial target 110.0, but partial exit is disabled:
    assert strat_no_pe.check_live_exits(110.5, datetime(2026, 9, 7, 10, 0, tzinfo=IST)) is None

    # 2. When enable_partial_exit is True and after_partial_sl_action is COST:
    strat_pe_cost = VwmaStrategy(
        nifty_instrument=nifty,
        call_instrument=call,
        put_instrument=put,
        enable_partial_exit=True,
        partial_exit_lots=1,
        partial_target_points=10.0,
        after_partial_sl_action="COST",
    )
    pos2 = Position(
        trade_id="VWM-PE2", side="CALL", security_id="1001", symbol="NIFTY_CALL", strike=25000,
        lots=2, quantity=130, entry_price=100.0, target_price=120.0, partial_target_price=110.0,
        hard_stop_price=90.0, tick_size=0.05, opened_at=datetime.now(IST),
    )
    strat_pe_cost.on_entry_filled(pos2)
    # LTP reaches partial target:
    assert strat_pe_cost.check_live_exits(110.5, datetime(2026, 9, 7, 10, 0, tzinfo=IST)) == "VWMA Partial Target Hit"
    # Partial exit fills:
    strat_pe_cost.on_partial_exit_filled(65, 650.0)
    # SL should now be moved to entry price (100.0):
    assert strat_pe_cost.position.hard_stop_price == 100.0
    assert strat_pe_cost.position.partial_exit_filled is True
    assert strat_pe_cost.position.remaining_quantity == 65

    # 3. When after_partial_sl_action is 3M_VWMA:
    strat_pe_vwma = VwmaStrategy(
        nifty_instrument=nifty,
        call_instrument=call,
        put_instrument=put,
        enable_partial_exit=True,
        partial_exit_lots=1,
        partial_target_points=10.0,
        after_partial_sl_action="3M_VWMA",
    )
    # Setup completed 3M candles with VWMA = 105.0
    strat_pe_vwma.candles_3m["1001"] = [
        make_candle("1001", "09:15", 100, 108, 98, 105, 100),
        make_candle("1001", "09:18", 104, 110, 102, 105, 100),
    ]
    pos3 = Position(
        trade_id="VWM-PE3", side="CALL", security_id="1001", symbol="NIFTY_CALL", strike=25000,
        lots=2, quantity=130, entry_price=100.0, target_price=120.0, partial_target_price=110.0,
        hard_stop_price=90.0, tick_size=0.05, opened_at=datetime.now(IST),
    )
    strat_pe_vwma.on_entry_filled(pos3)
    strat_pe_vwma.on_partial_exit_filled(65, 650.0)
    # SL should move to candidate 3M VWMA (105.0):
    assert strat_pe_vwma.position.hard_stop_price == 105.0


def test_full_target_exit_when_partial_exit_disabled_or_one_lot():
    nifty = Instrument("13", "IDX_I", "INDEX", "NIFTY")
    call = Instrument("1001", "NSE_FNO", "OPTIDX", "NIFTY_CALL", 23500, "CALL", None, 65, 0.05)
    put = Instrument("1002", "NSE_FNO", "OPTIDX", "NIFTY_PUT", 23550, "PUT", None, 65, 0.05)

    # Strategy with enable_partial_exit=False and 1 lot
    strat = VwmaStrategy(
        nifty_instrument=nifty,
        call_instrument=call,
        put_instrument=put,
        enable_partial_exit=False,
        partial_exit_lots=0,
        entry_lots=1,
        exit_lots=1,
        points_target=5.0,
    )
    pos = Position(
        trade_id="VWM-TEST-01", side="CALL", security_id="1001", symbol="NIFTY_CALL", strike=23500,
        lots=1, quantity=65, entry_price=170.0, target_price=175.0, partial_target_price=180.0,
        hard_stop_price=165.0, tick_size=0.05, opened_at=datetime.now(IST),
    )
    strat.on_entry_filled(pos)

    # When LTP is below target (174.5), no exit
    now = datetime(2026, 9, 9, 11, 0, tzinfo=IST)
    assert strat.check_live_exits(174.5, now) is None

    # When LTP reaches or crosses target (175.05 >= 175.0), exits with Full Target Hit
    assert strat.check_live_exits(175.05, now) == "VWMA Full Target Hit"


def test_1m_vwma_trailing_in_profit_zone_and_priority_exits():
    nifty = Instrument("13", "IDX_I", "INDEX", "NIFTY")
    call = Instrument("1001", "NSE_FNO", "OPTIDX", "NIFTY_CALL", 23500, "CALL", None, 65, 0.05)
    put = Instrument("1002", "NSE_FNO", "OPTIDX", "NIFTY_PUT", 23550, "PUT", None, 65, 0.05)

    strategy = VwmaStrategy(
        nifty_instrument=nifty,
        call_instrument=call,
        put_instrument=put,
        points_sl=10.0,
        enable_trailing_sl=True,
        trailing_sl_condition="1M_VWMA_PROFIT",
        vwma_length=2,
    )

    pos = Position(
        trade_id="VWM-TRAIL-1", side="CALL", security_id="1001", symbol="NIFTY_CALL", strike=23500,
        lots=1, quantity=65, entry_price=100.0, target_price=120.0,
        hard_stop_price=90.0, tick_size=0.05, opened_at=datetime.now(IST),
    )
    strategy.on_entry_filled(pos)

    # 1. Start with default SL point: initial SL is 90.0
    assert pos.hard_stop_price == 90.0

    # Populate 1M candles with VWMA = 98.0
    strategy.candles_1m["1001"] = [
        make_candle("1001", "09:20", 97, 99, 96, 98, 100),
        make_candle("1001", "09:21", 98, 99, 97, 98, 100),
    ]
    # Price is 98.0 (NOT in profit zone yet, <= entry 100.0)
    pos.last_price = 98.0
    assert strategy.update_trailing_stop(0.05) is None
    assert pos.hard_stop_price == 90.0  # SL still at default!

    # 2. Opposite strike 3M armed triggers immediate reversal exit
    strategy.armed_side = "PUT"
    now = datetime(2026, 9, 9, 11, 0, tzinfo=IST)
    assert strategy.check_live_exits(98.0, now) == "Opposite Strike 3M Setup Armed (PUT 3/3)"
    strategy.armed_side = None

    # 3. Move into profit zone! (last_price = 105.0 > entry 100.0)
    pos.last_price = 105.0
    # Update 1M candles with higher VWMA = 103.0
    strategy.candles_1m["1001"] = [
        make_candle("1001", "09:22", 100, 106, 100, 103, 100),
        make_candle("1001", "09:23", 103, 107, 102, 103, 100),
    ]
    new_stop = strategy.update_trailing_stop(0.05)
    # Trailing SL starts and ratchets up to 1M VWMA (103.0)!
    assert new_stop == 103.0
    assert pos.hard_stop_price == 103.0
    assert pos.in_profit_zone is True

    # When LTP drops to 102.5 (below 1M VWMA trailing stop 103.0), exits with trailing stop
    exit_reason = strategy.check_live_exits(102.5, now)
    assert exit_reason == "VWMA Trailing Stop Loss (1M VWMA)"
