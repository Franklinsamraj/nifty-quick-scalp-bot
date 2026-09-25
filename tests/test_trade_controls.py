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
CONTROLS = dict(entry_lots=4, target_points=10, sl_points=8, trailing_mode="SUPERTREND",
                trailing_lots=2, partial_exit_lots=1, partial_target_points=5)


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
def test_controls_drive_real_entries_partial_target_and_trail(cls, tmp_path, monkeypatch):
    worker = make_worker(cls, tmp_path, monkeypatch)
    worker.update_trade_controls(CONTROLS)
    enter(worker)
    pos = worker.position
    assert (pos.lots, pos.target_price, pos.hard_stop_price) == (4, 110, 92)
    assert pos.exit_plan["trend"] == "UP"
    tick(worker, 105)
    assert pos.remaining_quantity == 3*65
    assert pos.exit_plan["partial_done"]
    tick(worker, 105)
    assert pos.remaining_quantity == 3*65
    tick(worker, 111)
    assert pos.remaining_quantity == 2*65
    tick(worker, 112)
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
    tick(worker, 111)
    assert worker.position is None
    enter(worker)
    assert worker.position.exit_plan["trail_remaining"] == 2
    tick(worker, 91)
    assert worker.position is None


@pytest.mark.parametrize("cls", CLASSES)
def test_failed_partial_is_not_repeated_and_recovered_state_blocks_duplicates(cls, tmp_path, monkeypatch):
    worker = make_worker(cls, tmp_path, monkeypatch)
    worker.update_trade_controls(CONTROLS)
    enter(worker)
    calls = []
    def fail(*args, **kwargs):
        calls.append(1)
        raise RuntimeError("unknown order outcome")
    monkeypatch.setattr(worker.broker, "partial_close", fail)
    tick(worker, 105)
    tick(worker, 105)
    assert len(calls) == 1
    assert worker.position.exit_plan["pending"]
    assert not worker.position.exit_plan["partial_done"]
    saved = worker.store.load_day(NOW.date(), "paper", worker.strategy_id)["position"]
    assert saved.exit_plan["pending"]
    with pytest.raises(ValueError, match="pending"):
        worker.configure_supertrend(1)


@pytest.mark.parametrize("bad", [
    {"entry_lots": 1.5}, {"entry_lots": 0}, {"target_points": float("nan")},
    {"sl_points": 0}, {"trailing_lots": 5}, {"trailing_lots": 0},
    {"partial_exit_lots": 3}, {"partial_target_points": 10}, {"trailing_mode": "BOGUS"},
])
def test_invalid_controls_do_not_modify_saved_document(tmp_path, monkeypatch, bad):
    worker = make_worker(MaCrossoverWorker, tmp_path, monkeypatch)
    worker.update_trade_controls(CONTROLS)
    with pytest.raises(ValueError):
        worker.update_trade_controls(bad)
    assert worker.trade_controls() == CONTROLS


@pytest.mark.parametrize("cls", CLASSES)
def test_settings_recover_and_remain_separate_by_mode(cls, tmp_path, monkeypatch):
    worker = make_worker(cls, tmp_path, monkeypatch)
    worker.update_trade_controls(CONTROLS)
    recovered = make_worker(cls, tmp_path, monkeypatch)
    expected = {**CONTROLS, "sl_points": 0, "trailing_mode": "VWAP_1M"} if cls is ExistingStrategyWorker else CONTROLS
    assert recovered.trade_controls() == expected
    recovered.mode = "live"
    assert recovered.trade_controls()["trailing_mode"] == ("VWAP_1M" if cls is ExistingStrategyWorker else "OFF")
    recovered.mode = "paper"
    enter(recovered)
    with pytest.raises(ValueError, match="flat"):
        recovered.update_trade_controls({"entry_lots": 1})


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
