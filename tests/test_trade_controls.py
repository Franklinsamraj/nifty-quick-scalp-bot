from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from quick_scalp_live.broker import PaperBroker
from quick_scalp_live.models import Candle, EntrySignal, Instrument, Position, Tick
from quick_scalp_live.ma_worker import MaCrossoverWorker
from quick_scalp_live.store import StateStore
from quick_scalp_live.telegram import TelegramBot
from quick_scalp_live.workers import ExistingStrategyWorker, VwmaStrategyWorker
from test_dual_workers import make_test_settings

NOW = datetime(2026, 9, 23, 10, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
CLASSES = [ExistingStrategyWorker, VwmaStrategyWorker, MaCrossoverWorker]


@pytest.mark.parametrize('cls', CLASSES)
@pytest.mark.parametrize('mode', ['SUPERTREND_10_2_1M', 'MA_CROSSOVER_1M'])
def test_open_position_indicator_trails_only_selected_lots(cls, mode, tmp_path, monkeypatch):
    worker = make_worker(cls, tmp_path, monkeypatch)
    worker.update_trade_controls(dict(entry_lots=3, trailing_mode='VWAP_1M' if cls is ExistingStrategyWorker else 'OFF', trailing_lots=0))
    enter(worker)
    pos = worker.position
    if mode == 'MA_CROSSOVER_1M':
        monkeypatch.setattr('quick_scalp_live.ma_crossover_strategy.values',
                            lambda bars: SimpleNamespace(trend='UP', ema9=100, sma20=90))
    worker.configure_trailing(mode, 2)
    tick(worker, pos.target_price)
    assert worker.position is pos
    assert pos.remaining_quantity == 2 * 65
    if mode == 'MA_CROSSOVER_1M':
        monkeypatch.setattr('quick_scalp_live.ma_crossover_strategy.values',
                            lambda bars: SimpleNamespace(trend='DOWN', ema9=90, sma20=100))
    monkeypatch.setattr('quick_scalp_live.trade_controls.calculate_supertrend',
                        lambda *args: SimpleNamespace(trend='DOWN', supertrend=112))
    bar = Candle('1001', NOW, 110, 111, 102, 105, 100)
    worker._option_bars(pos).append(bar)
    worker.plan_candle(bar, NOW + timedelta(minutes=1))
    assert worker.position is None
CONTROLS = dict(entry_lots=4, target_points=10, sl_points=8,
                reentry_target_points=12, reentry_sl_points=6, trailing_mode="SUPERTREND",
                trailing_lots=2, partial_exit_lots=0, partial_target_points=5)


def make_worker(cls, tmp_path, monkeypatch):
    settings = make_test_settings(tmp_path, ma_crossover_product_type="INTRADAY",
        ma_crossover_entry_lots=1, ma_crossover_exit_lots=1, ma_crossover_target_points=10,
        ma_crossover_nifty_security_id="13", ma_crossover_nifty_exchange_segment="IDX_I",
        ma_crossover_enabled=True, ma_crossover_mandatory_exit_time=NOW.replace(hour=15, minute=15).time(),
        vwma_entry_lots=1, vwma_exit_lots=1, max_loss_per_trade=100000)
    worker = cls(settings, StateStore(settings.state_database), PaperBroker(),
                 TelegramBot("", "", lambda: {}, lambda a, p: {}))
    worker.reset_day(NOW.date())
    call = Instrument("1001", "NSE_FNO", "OPTIDX", "CALL", 25000, "CALL",
                      NOW.date(), 65, 0.05)
    put = Instrument("1002", "NSE_FNO", "OPTIDX", "PUT", 25000, "PUT",
                     NOW.date(), 65, 0.05)
    bar = Candle(call.security_id, NOW-timedelta(minutes=1), 99, 101, 98, 100, 100)
    if cls is ExistingStrategyWorker:
        worker.contracts = {"CALL": call, "PUT": put}
        worker.security_to_side = {"1001": "CALL", "1002": "PUT"}
        opening = Candle("1001", NOW.replace(hour=9, minute=15), 98, 99, 97, 98, 100)
        worker.strategy.configure_leg("CALL", call, 99, [opening, bar])
        worker.strategy.configure_leg("PUT", put, 99, [opening])
    elif cls is VwmaStrategyWorker:
        worker.call, worker.put = call, put
        worker.strategy.set_contracts(call, put)
        worker.strategy.candles_1m[call.security_id] = [bar]
    else:
        worker.call, worker.put = call, put
        getattr(worker, "candles", getattr(worker, "candles_1m", {}))[call.security_id] = [bar]
    worker.prepared = True
    monkeypatch.setattr("quick_scalp_live.trade_controls.calculate_supertrend",
                        lambda *args: SimpleNamespace(trend="UP", supertrend=90))
    return worker


def enter(worker):
    if isinstance(worker, ExistingStrategyWorker):
        worker.enter(EntrySignal("CALL", NOW, 100, 99))
    elif isinstance(worker, VwmaStrategyWorker):
        worker.enter("CALL", 100, NOW)
    else:
        worker.enter("CALL", NOW)
    assert worker.position is not None


def tick(worker, price):
    t = Tick("1001", NOW+timedelta(seconds=1), price)
    if isinstance(worker, ExistingStrategyWorker):
        worker.on_tick(t, running_candle=None, feed_safe=True, needs_backfill=False,
                       check_can_enter=lambda *args: (False, "test"))
    else:
        worker.on_tick(t)


def red_candle(worker, monkeypatch):
    monkeypatch.setattr("quick_scalp_live.trade_controls.calculate_supertrend",
                        lambda *args: SimpleNamespace(trend="DOWN", supertrend=112))
    bar = Candle("1001", NOW, 110, 111, 102, 105, 100)
    if isinstance(worker, ExistingStrategyWorker):
        worker.on_completed_candle(bar)
    elif isinstance(worker, VwmaStrategyWorker):
        worker.on_completed_candle_1m(bar, NOW+timedelta(minutes=1), lambda *args: (False, "test"))
    else:
        worker.on_completed_candle(bar, NOW+timedelta(minutes=1), lambda *args: (False, "test"))


@pytest.mark.parametrize("cls", [VwmaStrategyWorker, MaCrossoverWorker])
def test_controls_drive_real_entries_fixed_target_and_trail(cls, tmp_path, monkeypatch):
    worker = make_worker(cls, tmp_path, monkeypatch)
    worker.update_trade_controls(CONTROLS)
    enter(worker)
    pos = worker.position
    assert (pos.lots, pos.target_price, pos.hard_stop_price) == (4, 112, 92)
    assert pos.exit_plan["trend"] == "UP"
    tick(worker, 105)
    assert pos.remaining_quantity == 4*65
    tick(worker, 112)
    assert pos.remaining_quantity == 2*65
    tick(worker, 113)
    assert pos.remaining_quantity == 2*65
    # The exact per-trade allocation survives persistence, independent of settings.
    restored = Position.from_dict(pos.to_dict())
    assert restored.exit_plan == pos.exit_plan
    saved = worker.store.load_day(NOW.date(), "paper", worker.strategy_id)
    assert saved["position"].exit_plan == pos.exit_plan
    red_candle(worker, monkeypatch)
    assert worker.position is None


@pytest.mark.parametrize("cls", [VwmaStrategyWorker, MaCrossoverWorker])
def test_flip_first_leaves_fixed_lots_and_stop_still_works(cls, tmp_path, monkeypatch):
    worker = make_worker(cls, tmp_path, monkeypatch)
    worker.update_trade_controls({**CONTROLS, "partial_exit_lots": 0})
    enter(worker)
    red_candle(worker, monkeypatch)
    assert worker.position.remaining_quantity == 2*65
    assert worker.position.exit_plan["trail_remaining"] == 0
    tick(worker, 112)
    assert worker.position is None
    enter(worker)
    assert worker.position.exit_plan["trail_remaining"] == 2
    tick(worker, 91)
    assert worker.position is None


def test_partial_exit_settings_are_rejected(tmp_path, monkeypatch):
    worker = make_worker(MaCrossoverWorker, tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="Partial exits are disabled"):
        worker.update_trade_controls({**CONTROLS, "partial_exit_lots": 1})


@pytest.mark.parametrize("bad", [
    {"entry_lots": 1.5}, {"entry_lots": 0}, {"sl_points": float("nan")},
    {"sl_points": 0}, {"trailing_lots": 5}, {"trailing_lots": 0},
    {"partial_exit_lots": 3}, {"trailing_mode": "BOGUS"},
    {"retrace_multiplier": 0}, {"retrace_multiplier": float("nan")},
])
def test_invalid_controls_do_not_modify_saved_document(tmp_path, monkeypatch, bad):
    worker = make_worker(MaCrossoverWorker, tmp_path, monkeypatch)
    worker.update_trade_controls(CONTROLS)
    before = worker.trade_controls()
    with pytest.raises(ValueError):
        worker.update_trade_controls(bad)
    assert worker.trade_controls() == before


@pytest.mark.parametrize("cls", CLASSES)
def test_settings_recover_and_remain_separate_by_mode(cls, tmp_path, monkeypatch):
    worker = make_worker(cls, tmp_path, monkeypatch)
    worker.update_trade_controls(CONTROLS)
    recovered = make_worker(cls, tmp_path, monkeypatch)
    expected = {**CONTROLS, "trailing_mode": "SUPERTREND_1M", "retrace_multiplier": 1.5,
                "funds_percent": 0} if cls is ExistingStrategyWorker else {
        **CONTROLS,
        "target_points": 12,
        "reentry_target_points": 10,
        "reentry_sl_points": 8,
        "second_reentry_target_points": 8,
        "target_multiplier": 1.5,
        "retrace_multiplier": 1.5,
    }
    assert recovered.trade_controls() == {**expected, 'retrace_percent': 0,
                                          'target_percent': 0, 'exit_ladder': []}
    recovered.mode = "live"
    assert recovered.trade_controls()["trailing_mode"] == ("VWAP_1M" if cls is ExistingStrategyWorker else "OFF")
    recovered.mode = "paper"
    enter(recovered)
    position = recovered.position
    original = (position.target_price, position.hard_stop_price, dict(position.exit_plan))
    result = recovered.update_trade_controls({"entry_lots": 3, "target_points": 20})
    assert result["ok"] and "open position keeps" in result["message"]
    assert (position.target_price, position.hard_stop_price, position.exit_plan) == original
    assert recovered.trade_controls()["entry_lots"] == 3
    assert recovered.trade_controls()["target_points"] == (20 if cls is ExistingStrategyWorker else 12)


@pytest.mark.parametrize("cls", [VwmaStrategyWorker, MaCrossoverWorker])
def test_target_multiplier_controls_future_entry_targets(cls, tmp_path, monkeypatch):
    worker = make_worker(cls, tmp_path, monkeypatch)
    worker.update_trade_controls({**CONTROLS, "target_multiplier": 2.0})
    controls = worker.trade_controls()
    assert controls["target_multiplier"] == 2.0
    assert controls["target_points"] == 16.0
    assert controls["reentry_target_points"] == 14.0
    assert controls["second_reentry_target_points"] == 12.0
    assert worker.cycle_entry_distances() == (16.0, 8.0)


def test_controls_endpoint_validates_and_routes_strategy():
    from fastapi.testclient import TestClient
    from quick_scalp_live.dashboard import DashboardServer
    calls = []
    def control(action, payload):
        calls.append((action, payload))
        return {"ok": False, "status_code": 422, "error": "Invalid lots"}
    client = TestClient(DashboardServer("127.0.0.1", 8787, "", "", lambda: {}, control).app)
    path = "/strategies/ma-crossover/trade-controls"
    assert client.put(path, json={}).status_code == 403
    response = client.put(path, json={"strategy": "existing", "entry_lots": 0},
                          headers={"X-Requested-With": "quick-scalp-dashboard"})
    assert response.status_code == 422
    assert calls[-1] == ("trade_controls", {"strategy": "ma-crossover", "entry_lots": 0})


def test_s1_settings_preserve_day_pnl(tmp_path, monkeypatch):
    worker = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    worker.risk.realized_pnl = -123
    worker.update_trade_controls(CONTROLS)
    enter(worker)
    assert worker.risk.realized_pnl == -123


@pytest.mark.parametrize('strategy_id', ['EXISTING', 'SENSEX_EXISTING'])
def test_open_fixed_sl_overrides_vwap_and_survives_restore(tmp_path, monkeypatch, strategy_id):
    worker = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    worker.strategy_id = strategy_id
    enter(worker)
    pos = worker.position
    assert worker.modify_position(stop_price=90)['ok']
    assert Position.from_dict(pos.to_dict()).exit_plan['fixed_sl_overrides_vwap']
    bar = Candle('1001', NOW, 95, 96, 91, 92, 100)
    worker.on_completed_candle(bar)
    assert worker.position is pos
    tick(worker, 89)
    assert worker.position is None


def test_explicit_vwap_selection_restores_candle_exit(tmp_path, monkeypatch):
    worker = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    enter(worker)
    worker.modify_position(stop_price=90)
    worker.configure_trailing('VWAP_1M', 1)
    assert not worker.position.exit_plan.get('fixed_sl_overrides_vwap')
    worker.on_completed_candle(Candle('1001', NOW, 95, 96, 91, 92, 100))
    assert worker.position is None


def test_open_position_retrace_points_are_editable_and_trigger_s1_exit(tmp_path, monkeypatch):
    worker = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    worker.update_trade_controls({**CONTROLS, "sl_points": 10})
    enter(worker)
    assert worker.position.exit_plan["retrace_points"] == pytest.approx(15)
    assert worker.modify_retrace_points(3)["ok"]
    assert worker.position.exit_plan["retrace_points"] == pytest.approx(3)
    tick(worker, worker.position.entry_price + 5)
    tick(worker, worker.position.entry_price + 2)
    assert worker.position is None


def test_quick_scalp_keeps_margin_estimate_warm_only_near_the_trigger(tmp_path, monkeypatch):
    worker = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    calls = []
    worker.broker.prewarm_entry_budget = lambda *args: calls.append(args)
    worker.mode = 'live'
    clock = [1000.0]
    monkeypatch.setattr('quick_scalp_live.workers.time_module.monotonic', lambda: clock[0])
    trigger = worker.strategy.legs['CALL'].opening_high            # 99

    worker._warm_entry_margin('CALL', trigger * 0.90)               # far below: no request
    assert calls == []
    worker._warm_entry_margin('CALL', trigger * 0.99)               # near: warms at the trigger
    assert len(calls) == 1 and calls[0][2] == trigger
    worker._warm_entry_margin('CALL', trigger * 0.99)               # throttled within 4 s
    assert len(calls) == 1
    clock[0] += 4.5
    worker._warm_entry_margin('CALL', trigger + 5)                  # above: warms at current price
    assert len(calls) == 2 and calls[1][2] == trigger + 5

    worker.strategy.legs['CALL'].pending = True                     # signal in flight: leave it alone
    clock[0] += 10
    worker._warm_entry_margin('CALL', trigger + 5)
    assert len(calls) == 2
    worker.strategy.legs['CALL'].pending = False
    worker.strategy.legs['CALL'].used = True                        # leg already traded today
    worker._warm_entry_margin('CALL', trigger + 5)
    assert len(calls) == 2

    worker.strategy.legs['PUT'].used = False
    worker.mode = 'paper'                                           # never in paper mode
    worker._warm_entry_margin('PUT', 200, force=True)
    assert len(calls) == 2


def build_quick_scalp(tmp_path, **overrides):
    settings = make_test_settings(tmp_path, live_confirmation="I_UNDERSTAND_REAL_ORDERS", **overrides)
    return ExistingStrategyWorker(
        settings, StateStore(settings.state_database), PaperBroker(),
        TelegramBot("", "", lambda: {}, lambda a, p: {}),
        live_broker=PaperBroker(), paper_broker=PaperBroker())


def test_quick_scalp_restart_keeps_the_saved_lots_target_and_sl(tmp_path):
    """Regression: saved controls used to revert to defaults after a restart."""
    worker = build_quick_scalp(tmp_path)
    assert (worker.runtime_lots, worker.runtime_target_points, worker.runtime_trailing_sl_points) == (1, 10.0, 0.0)
    assert worker.update_trade_controls(dict(entry_lots=4, target_points=15, sl_points=7))['ok']

    reborn = build_quick_scalp(tmp_path)                      # simulated service restart
    assert (reborn.runtime_lots, reborn.runtime_target_points, reborn.runtime_trailing_sl_points) == (4, 15.0, 7.0)
    assert reborn.strategy.trailing_sl_points == 7.0 and reborn.risk.trailing_sl_points == 7.0
    # What the dashboard shows and what the next entry uses now agree.
    shown = reborn.trade_controls()
    assert (shown['entry_lots'], shown['target_points'], shown['sl_points']) == (4, 15.0, 7.0)

    # The post-restart pause persists runtime state; it must not write defaults back.
    reborn.persist_runtime()
    third = build_quick_scalp(tmp_path)
    assert (third.runtime_lots, third.runtime_target_points, third.runtime_trailing_sl_points) == (4, 15.0, 7.0)
    third.reset_day(NOW.date())                               # the daily rollover keeps them too
    assert (third.runtime_lots, third.runtime_target_points) == (4, 15.0)


def test_quick_scalp_controls_follow_the_mode_they_were_saved_in(tmp_path):
    worker = build_quick_scalp(tmp_path)
    worker.update_trade_controls(dict(entry_lots=2, target_points=11, sl_points=5))      # paper
    worker.store.save_runtime_settings('live', dict(
        entry_lots=6, target_points=20, sl_points=9, reentry_target_points=20, reentry_sl_points=9,
        trailing_mode='VWAP_1M', trailing_lots=0, partial_exit_lots=0, partial_target_points=5.0,
        retrace_multiplier=1.5, retrace_percent=0), worker.strategy_id + '_CONTROLS')

    worker.set_mode('live')
    assert (worker.runtime_lots, worker.runtime_target_points, worker.runtime_trailing_sl_points) == (6, 20, 9)
    saved = worker.store.load_runtime_settings('live', worker.strategy_id)
    assert saved['lots'] == 6 and saved['sl_points'] == 9     # persisted the loaded values, not stale ones
    worker.set_mode('paper')
    assert (worker.runtime_lots, worker.runtime_target_points, worker.runtime_trailing_sl_points) == (2, 11, 5)

    fresh = build_quick_scalp(tmp_path)                       # a mode with nothing saved keeps its defaults
    fresh.store.clear_runtime_settings('live', fresh.strategy_id + '_CONTROLS')
    fresh.store.clear_runtime_settings('paper', fresh.strategy_id + '_CONTROLS')
    fresh.runtime_lots = 3
    fresh.set_mode('live')
    assert fresh.runtime_lots == 3


def test_quick_scalp_ignores_a_corrupt_saved_controls_document(tmp_path):
    settings = make_test_settings(tmp_path)
    store = StateStore(settings.state_database)
    store.save_runtime_settings('paper', {'entry_lots': 'banana'}, 'EXISTING_CONTROLS')   # missing keys + junk
    worker = ExistingStrategyWorker(settings, store, PaperBroker(),
                                    TelegramBot("", "", lambda: {}, lambda a, p: {}))
    assert (worker.runtime_lots, worker.runtime_target_points) == (1, 10.0)               # boots on defaults
