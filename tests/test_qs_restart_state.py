"""7 Dec 2026: a restart erased a Quick Scalp worker's saved day (P/L, trade counts, strike pick and
any open position): the restart pause saved the blank worker before prepare() had loaded the day."""
from types import SimpleNamespace

import pytest

from quick_scalp_live.broker import BrokerError
from quick_scalp_live.models import Position
from quick_scalp_live.runner import TradingBot
from test_deployments import NOW, create, make_bot
from test_qs_strike_range import CHAIN, DAY, OPEN, fake_rest, range_worker, strikes

LATER = OPEN.replace(hour=11)


def open_position(w, security_id=None):
    call = w.contracts["CALL"]
    return Position("T1", "CALL", security_id or call.security_id, call.symbol, call.strike,
                    call.lot_size, 1, 100, 110, 90, .05, OPEN, strategy_id=w.strategy_id)


def traded_worker(tmp_path, security_id=None):
    """A worker that booked a loss and holds a position, as saved just before a restart."""
    w = range_worker(tmp_path)
    w.prepare(OPEN.replace(minute=16, second=1), fake_rest(CHAIN, []), OPEN)
    w.risk.realized_pnl = -1235.0
    w.strategy.position = open_position(w, security_id)
    w.save_day()
    return w


def restart(tmp_path):
    """The real startup order: reset_day, then the restart pause (which saves), then prepare."""
    w = range_worker(tmp_path)
    bot = SimpleNamespace(_all_workers=lambda: (w,), existing_worker=w, sensex_existing_worker=None)
    bot._save_worker_state = lambda worker: TradingBot._save_worker_state(bot, worker)
    TradingBot._pause_all_after_restart(bot, record_event=False)
    return w


def saved(w):
    return w.store.load_day(DAY, w.mode, w.strategy_id)


def test_restart_keeps_the_open_position_pnl_and_strike_pick(tmp_path):
    before = traded_worker(tmp_path)
    w = restart(tmp_path)
    assert saved(w)["position"].trade_id == "T1" and saved(w)["realized_pnl"] == -1235.0
    assert w.manual_paused

    calls = []
    w.prepare(LATER, fake_rest(CHAIN, calls), OPEN)
    assert w.position.trade_id == "T1" and w.realized_pnl == -1235.0
    assert strikes(w) == strikes(before) and not calls


def test_a_paused_unprepared_worker_still_counts_its_loss(tmp_path):
    traded_worker(tmp_path)
    assert restart(tmp_path).realized_pnl == -1235.0


def test_changes_are_saved_again_once_the_day_is_loaded(tmp_path):
    traded_worker(tmp_path)
    w = restart(tmp_path)
    w.prepare(LATER, fake_rest(CHAIN, []), OPEN)
    w.strategy.position = None
    w.risk.realized_pnl = -900.0
    w.save_day()
    assert saved(w)["position"] is None and saved(w)["realized_pnl"] == -900.0


def test_a_failed_prepare_does_not_erase_the_saved_position(tmp_path):
    traded_worker(tmp_path, security_id="OTHER")
    w = restart(tmp_path)
    with pytest.raises(BrokerError, match="does not match"):
        w.prepare(LATER, fake_rest(CHAIN, []), OPEN)
    w.save_day()
    assert saved(w)["position"].trade_id == "T1"


def test_a_new_day_starts_at_zero(tmp_path):
    w = traded_worker(tmp_path)
    w.strategy.position = None
    w.reset_day(DAY.replace(day=DAY.day + 1))
    assert w.realized_pnl == 0.0


def test_restored_deployment_keeps_its_day(tmp_path):
    bot = make_bot(tmp_path)
    create(bot, "QS_NIFTY")
    sid, day = "NIFTY_QS1_EXISTING", NOW.date()
    position = Position("T1", "CALL", "1", "CALL", 25000, 65, 1, 100, 110, 90, .05, NOW, strategy_id=sid)
    bot.store.save_day(day, "paper", strategy_id=sid, used_sides=set(), realized_pnl=-1235.0,
                       day_locked=False, position=position, extra={})
    fresh = make_bot(tmp_path, store=bot.store)
    fresh.deployments.restore()
    fresh.deployments.reset_day(day)
    fresh._pause_all_after_restart()
    row = fresh.store.load_day(day, "paper", sid)
    assert row["position"].trade_id == "T1" and row["realized_pnl"] == -1235.0
    assert fresh.deployments.deployed[sid].realized_pnl == -1235.0
