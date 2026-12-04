"""Trailing profit floor: arms at a live P&L level, then keeps a share of the day's peak."""
from datetime import date
from types import SimpleNamespace

import pytest

from quick_scalp_live.runner import TradingBot

TODAY = date(2026, 11, 23)


class FakeStore:
    def __init__(self):
        self.booked = {"live": 0.0, "paper": 0.0}
        self.events, self.saved = [], {}

    def pnl_by_mode(self, trading_date):
        return {mode: {"realized_pnl": value, "trade_count": 0, "open_count": 0}
                for mode, value in self.booked.items()}

    def event(self, level, kind, **fields):
        self.events.append((level, kind, fields))

    def save_runtime_settings(self, name, values, strategy_id=None):
        self.saved = dict(values)


def worker(strategy_id, mode, pnl=None, trade_id="t1", qty=75):
    position = None if pnl is None else SimpleNamespace(
        trade_id=trade_id, remaining_quantity=qty, unrealized_pnl=pnl)
    return SimpleNamespace(strategy_id=strategy_id, mode=mode, position=position,
                           manual_paused=False, strategy=None)


def make_bot(*workers, activate=20000.0, keep=60.0):
    bot = object.__new__(TradingBot)
    bot.settings = SimpleNamespace(allow_parallel_strategy_positions=True,
                                   allow_opposite_strategy_positions=False,
                                   global_max_daily_loss_rupees=None)
    bot.store = FakeStore()
    bot.trading_date = TODAY
    bot.trailing_floor_activate_rupees, bot.trailing_floor_keep_pct = activate, keep
    bot.trailing_floor_date, bot.trailing_floor_peak = None, None
    bot.trailing_floor_triggered, bot._trailing_floor_saved_peak = False, None
    bot._all_workers = lambda: workers
    bot._save_worker_state = lambda item: None
    bot.closes = []

    def close(item, reason):
        bot.closes.append((item.strategy_id, reason))
        bot.store.booked[item.mode] += item.position.unrealized_pnl
        item.position = None
        return True
    bot._close_worker = close
    return bot


def tick(bot, live, pnl):
    live.position.unrealized_pnl = pnl
    bot._enforce_trailing_profit_floor()


def kinds(bot):
    return [kind for _, kind, _ in bot.store.events]


def test_floor_does_nothing_until_peak_reaches_activation():
    live = worker("EXISTING", "live", 0.0)
    bot = make_bot(live)
    for pnl in (5000, 19999, 2000, -3000):
        tick(bot, live, pnl)
    assert not bot.closes and not bot.trailing_floor_triggered
    assert bot._trailing_floor_level() is None


def test_armed_floor_trails_the_peak_and_fires_at_keep_share():
    live = worker("EXISTING", "live", 0.0)
    paper = worker("NIFTY_QS3_EXISTING", "paper", 500.0, trade_id="p1")
    bot = make_bot(live, paper)
    tick(bot, live, 20000)
    assert bot._trailing_floor_level() == pytest.approx(12000)
    assert "TRAILING_PROFIT_FLOOR_ARMED" in kinds(bot)
    tick(bot, live, 35000)                       # trend continues: floor rises to 21,000
    assert bot._trailing_floor_level() == pytest.approx(21000)
    tick(bot, live, 21000.01)
    assert not bot.closes
    tick(bot, live, 21000)
    assert bot.closes == [("EXISTING", "Trailing Profit Floor")]
    assert live.manual_paused and not paper.manual_paused and paper.position is not None
    assert bot.trailing_floor_triggered and bot.store.saved["trailing_floor_triggered"]
    assert kinds(bot)[-1] == "TRAILING_PROFIT_FLOOR_TRIGGERED"
    bot._enforce_trailing_profit_floor()       # fires once per day
    assert len(bot.closes) == 1


def test_booked_profit_counts_and_a_closing_trade_does_not_dip_the_total():
    live = worker("EXISTING", "live", 0.0)
    bot = make_bot(live)
    tick(bot, live, 30000)
    # The trade exits at its own target: open P&L moves into booked P&L.
    bot.store.booked["live"] = 30000.0
    live.position = None
    bot._enforce_trailing_profit_floor()
    assert not bot.closes and not bot.trailing_floor_triggered
    assert bot._live_running_pnl() == pytest.approx(30000)
    # A later live trade loses back to 60% of the peak.
    live.position = SimpleNamespace(trade_id="t2", remaining_quantity=75, unrealized_pnl=-11999)
    bot._enforce_trailing_profit_floor()
    assert not bot.closes
    tick(bot, live, -12000)
    assert bot.closes == [("EXISTING", "Trailing Profit Floor")]


def test_paper_profit_never_arms_the_floor():
    live = worker("EXISTING", "live", 1000.0)
    paper = worker("SENSEX_EXISTING", "paper", 90000.0, trade_id="p1")
    bot = make_bot(live, paper)
    bot.store.booked["paper"] = 50000.0
    bot._enforce_trailing_profit_floor()
    assert bot._trailing_floor_level() is None
    assert bot._live_running_pnl() == pytest.approx(1000)


def test_turned_off_floor_is_inert():
    live = worker("EXISTING", "live", 50000.0)
    bot = make_bot(live, activate=None)
    tick(bot, live, 50000)
    tick(bot, live, 0)
    assert not bot.closes and bot.trailing_floor_peak is None


def test_new_trading_day_clears_peak_and_trigger():
    live = worker("EXISTING", "live", 0.0)
    bot = make_bot(live)
    tick(bot, live, 30000)
    tick(bot, live, 10000)
    assert bot.trailing_floor_triggered
    bot.store.booked["live"] = 0.0
    bot.trading_date = date(2026, 11, 24)
    live.position = SimpleNamespace(trade_id="t3", remaining_quantity=75, unrealized_pnl=500.0)
    bot._enforce_trailing_profit_floor()
    assert not bot.trailing_floor_triggered
    assert bot.trailing_floor_peak == pytest.approx(500)
    assert bot.store.saved["trailing_floor_date"] == "2026-11-24"


@pytest.mark.parametrize("payload", [
    {"activate_rupees": -5}, {"activate_rupees": "abc"}, {"activate_rupees": 20000, "keep_pct": 0},
    {"activate_rupees": 20000, "keep_pct": 100}, {"activate_rupees": 20000, "keep_pct": float("nan")},
])
def test_settings_reject_bad_values(payload):
    bot = make_bot(worker("EXISTING", "live", 0.0))
    result = bot._handle_control("set_trailing_profit_floor", payload)
    assert result["status_code"] == 422
    assert bot.trailing_floor_activate_rupees == 20000 and bot.trailing_floor_keep_pct == 60


def test_settings_save_persist_and_can_turn_off():
    bot = make_bot(worker("EXISTING", "live", 0.0))
    result = bot._handle_control("set_trailing_profit_floor", {"activate_rupees": 25000, "keep_pct": 70})
    assert result["ok"]
    assert bot.store.saved["trailing_floor_activate_rupees"] == 25000
    assert bot.store.saved["trailing_floor_keep_pct"] == 70
    assert bot._handle_control("set_trailing_profit_floor", {"activate_rupees": None})["ok"]
    assert bot.trailing_floor_activate_rupees is None
    assert bot.store.saved["trailing_floor_activate_rupees"] is None


def test_settings_refuse_a_floor_that_would_fire_at_once_and_rearm_from_current_pnl():
    live = worker("EXISTING", "live", 0.0)
    bot = make_bot(live)
    tick(bot, live, 40000)
    live.position.unrealized_pnl = 26000           # floor is 24,000; 70% would be 28,000
    result = bot._handle_control("set_trailing_profit_floor", {"activate_rupees": 20000, "keep_pct": 70})
    assert result["status_code"] == 422 and "fire at once" in result["error"]
    tick(bot, live, 24000)
    assert bot.trailing_floor_triggered
    # Re-arming after the trigger measures the peak again from the current P&L.
    bot.store.booked["live"] = 24000.0
    result = bot._handle_control("set_trailing_profit_floor", {"activate_rupees": 20000, "keep_pct": 60})
    assert result["ok"] and not bot.trailing_floor_triggered
    assert bot.trailing_floor_peak == pytest.approx(24000)
    assert result["trailing_floor"]["floor"] == pytest.approx(14400)


def test_status_reports_progress():
    live = worker("EXISTING", "live", 0.0)
    bot = make_bot(live)
    tick(bot, live, 8000)
    status = bot._trailing_floor_status()
    assert status["armed"] is False and status["live_pnl"] == pytest.approx(8000)
    tick(bot, live, 25000)
    status = bot._trailing_floor_status()
    assert status["armed"] and status["floor"] == pytest.approx(15000) and status["peak"] == pytest.approx(25000)
