from datetime import time
from types import SimpleNamespace

from quick_scalp_live.broker import PaperBroker
from quick_scalp_live.runner import TradingBot
from quick_scalp_live.store import StateStore
from quick_scalp_live.telegram import TelegramBot
from quick_scalp_live.workers import ExistingStrategyWorker, VwmaStrategyWorker


def bare_bot(tmp_path):
    bot = object.__new__(TradingBot)
    bot.settings = SimpleNamespace(
        mode="paper", lots=1, max_loss_per_trade=1000.0,
        target_points=10.0, existing_strategy_enabled=True,
        existing_strategy_product_type="INTRADAY",
        vwma_enabled=False, vwma_product_type="MARGIN",
        entry_start=time(9, 17), entry_end=time(15, 14), square_off=time(15, 15),
        vwma_entry_start=time(9, 31), vwma_entry_end=time(14, 59),
        vwma_mandatory_exit_time=time(15, 10),
        vwma_nifty_security_id="13", vwma_nifty_exchange_segment="IDX_I",
        nifty_security_id="13", nifty_exchange_segment="IDX_I", nifty_instrument_type="INDEX",
        vwma_orb_minutes=5, vwma_enable_orb_filter=True, vwma_length=20,
        vwma_enable_fixed_target=True, vwma_entry_lots=2, vwma_partial_exit_lots=1,
        vwma_max_trades_per_day=2, vwma_max_consecutive_losses=2,
        vwma_max_daily_loss_rupees=None,
        live_confirmation="I_UNDERSTAND_REAL_ORDERS",
    )
    bot.store = StateStore(tmp_path / "state.sqlite3")
    bot.paper_broker = PaperBroker()
    bot.live_broker = PaperBroker()
    bot.broker = bot.paper_broker
    bot.telegram = TelegramBot("", "", lambda: {}, lambda a, p: {})
    bot.existing_worker = ExistingStrategyWorker(
        bot.settings, bot.store, bot.broker, bot.telegram,
        live_broker=bot.live_broker, paper_broker=bot.paper_broker
    )
    bot.vwma_worker = VwmaStrategyWorker(
        bot.settings, bot.store, bot.broker, bot.telegram,
        live_broker=bot.live_broker, paper_broker=bot.paper_broker
    )
    bot.strategy = bot.existing_worker.strategy
    bot.risk = bot.existing_worker.risk
    bot.latest_prices = {}
    bot.trading_date = None
    bot.order_feed = None
    bot.market_feed = SimpleNamespace(connected=False)
    bot.feed_safe = False
    bot.needs_backfill = False
    return bot


def test_dashboard_settings_update_future_trade_values_and_persist(tmp_path):
    bot = bare_bot(tmp_path)
    result = bot._handle_control("settings", {
        "lots": 2, "target_points": 12.5})
    assert result["ok"]
    assert bot.runtime_lots == 2
    assert bot.risk.max_loss_per_trade == 0
    assert bot.store.load_runtime_settings("paper")["target_points"] == 12.5


def test_pause_persists_and_stale_day_lock_does_not_block_resume(tmp_path):
    bot = bare_bot(tmp_path)
    assert bot._handle_control("pause", {})["ok"]
    assert bot.manual_paused
    assert bot.store.load_runtime_settings("paper")["manual_paused"] is True

    bot.strategy.day_locked = True
    result = bot._handle_control("resume", {})
    assert result["ok"]
    assert not bot.manual_paused


def test_cross_strategy_settings_apply_and_persist(tmp_path):
    bot = bare_bot(tmp_path)
    bot.settings.allow_parallel_strategy_positions = True
    bot.settings.allow_opposite_strategy_positions = False

    result = bot._handle_control("cross_strategy_settings", {
        "allow_parallel_strategy_positions": False,
        "allow_opposite_strategy_positions": True,
    })

    assert result["ok"] is True
    assert bot.settings.allow_parallel_strategy_positions is False
    assert bot.settings.allow_opposite_strategy_positions is True
    assert bot.store.load_runtime_settings(
        "global", strategy_id="GLOBAL") == {
            "allow_parallel_strategy_positions": False,
            "allow_opposite_strategy_positions": True,
            "global_max_daily_loss_rupees": None,
        }


def test_runner_mode_controls(tmp_path):
    bot = bare_bot(tmp_path)
    res1 = bot._handle_control("existing_set_mode", {"mode": "live"})
    assert res1["ok"] is True
    assert bot.existing_worker.mode == "live"

    res2 = bot._handle_control("vwma_set_mode", {"mode": "live"})
    assert res2["ok"] is True
    assert bot.vwma_worker.mode == "live"

    status = bot.status()
    assert status["existing_mode"] == "live"
    assert status["vwma_mode"] == "live"
