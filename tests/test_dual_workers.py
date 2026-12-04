from datetime import date, datetime, time
from types import SimpleNamespace
from zoneinfo import ZoneInfo
import pytest

from quick_scalp_live.broker import PaperBroker
from quick_scalp_live.config import Settings
from quick_scalp_live.models import Candle, EntrySignal, Instrument, Position
from quick_scalp_live.runner import TradingBot
from quick_scalp_live.ma_worker import MaCrossoverWorker
from quick_scalp_live.store import StateStore
from quick_scalp_live.telegram import TelegramBot
from quick_scalp_live.workers import ExistingStrategyWorker, VwmaStrategyWorker

IST = ZoneInfo("Asia/Kolkata")


def make_test_settings(tmp_path, **overrides) -> SimpleNamespace:
    defaults = {
        "project_root": tmp_path,
        "client_id": "TEST_CLIENT",
        "access_token": "TEST_TOKEN",
        "mode": "paper",
        "lots": 1,
        "max_loss_per_trade": 1000.0,
        "target_points": 10.0,
        "strike_step": 50,
        "entry_start": time(9, 17),
        "entry_end": time(15, 14),
        "square_off": time(15, 15),
        "api_base_url": "https://api.dhan.co/v2",
        "market_feed_url": "wss://api-feed.dhan.co",
        "order_feed_url": "wss://api-order-update.dhan.co",
        "nifty_security_id": "13",
        "nifty_exchange_segment": "IDX_I",
        "nifty_instrument_type": "INDEX",
        "option_exchange_segment": "NSE_FNO",
        "option_instrument_type": "OPTIDX",
        "request_timeout": 5.0,
        "state_database": tmp_path / "test_store.sqlite3",
        "log_file": tmp_path / "test.log",
        "dashboard_host": "127.0.0.1",
        "dashboard_port": 8787,
        "dashboard_username": "",
        "dashboard_password": "",
        "feed_stale_seconds": 12.0,
        "reconcile_seconds": 2.0,
        "startup_history_minutes": 390,
        "live_confirmation": "",
        "telegram_bot_token": "",
        "telegram_chat_id": "",
        "existing_strategy_enabled": True,
        "existing_strategy_product_type": "INTRADAY",
        "vwma_enabled": True,
        "vwma_product_type": "MARGIN",
        "vwma_nifty_security_id": "13",
        "vwma_nifty_exchange_segment": "IDX_I",
        "vwma_call_security_id": "1001",
        "vwma_call_symbol": "NIFTY_CALL",
        "vwma_call_strike": 25000.0,
        "vwma_put_security_id": "1002",
        "vwma_put_symbol": "NIFTY_PUT",
        "vwma_put_strike": 25000.0,
        "vwma_option_expiry": "2026-09-10",
        "vwma_option_lot_size": 65,
        "vwma_entry_lots": 2,
        "vwma_partial_exit_lots": 1,
        "vwma_entry_start": time(9, 31),
        "vwma_entry_end": time(14, 59),
        "vwma_mandatory_exit_time": time(15, 10),
        "vwma_enable_orb_filter": True,
        "vwma_orb_minutes": 5,
        "vwma_length": 20,
        "vwma_enable_fixed_target": True,
        "vwma_entry_order_type": "MARKET",
        "vwma_order_validity": "DAY",
        "vwma_max_order_retries": 2,
        "vwma_order_timeout_seconds": 5.0,
        "vwma_max_spread_percent": 1.0,
        "vwma_max_trades_per_day": 2,
        "vwma_max_consecutive_losses": 2,
        "vwma_max_daily_loss_rupees": None,
        "allow_parallel_strategy_positions": True,
        "allow_opposite_strategy_positions": False,
        "global_max_daily_loss_rupees": 5000.0,
        "global_emergency_exit_all": False,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def test_product_type_separation(tmp_path):
    settings = make_test_settings(tmp_path)
    store = StateStore(settings.state_database)
    broker = PaperBroker()
    tg = TelegramBot("", "", lambda: {}, lambda a, p: {})

    exg_worker = ExistingStrategyWorker(settings, store, broker, tg)
    vwm_worker = VwmaStrategyWorker(settings, store, broker, tg)

    assert exg_worker.product_type == "INTRADAY"
    assert vwm_worker.product_type == "MARGIN"
    assert exg_worker.product_type != vwm_worker.product_type


def test_quick_scalp_prewarm_caches_chain_and_instrument_master(tmp_path):
    settings = make_test_settings(tmp_path)
    worker = ExistingStrategyWorker(
        settings, StateStore(settings.state_database), PaperBroker(),
        TelegramBot('', '', lambda: {}, lambda a, p: {}))
    calls = []
    expiry = date(2026, 10, 22)
    rest = SimpleNamespace(
        expiries=lambda security, segment: calls.append(('expiries', security, segment)) or [expiry],
        option_security_ids=lambda *args: calls.append(('chain', args)) or ('CE-ID', 'PE-ID'),
        instrument_metadata=lambda ids, segment: calls.append(('metadata', ids, segment)) or {
            security_id: dict(symbol=security_id, lot_size=65, tick_size=.05)
            for security_id in ids},
    )
    worker.prewarm_session(datetime(2026, 10, 21, 9, 15, 5, tzinfo=IST), rest, 22811.35)
    assert calls[0] == ('expiries', '13', 'IDX_I')
    assert calls[1][0] == 'chain'
    assert calls[-1] == ('metadata', {'CE-ID', 'PE-ID'}, 'NSE_FNO')


def test_live_completed_0915_high_overrides_early_rest_candle(tmp_path):
    settings = make_test_settings(tmp_path)
    worker = ExistingStrategyWorker(
        settings, StateStore(settings.state_database), PaperBroker(),
        TelegramBot('', '', lambda: {}, lambda a, p: {}))
    stamp = datetime(2026, 10, 22, 9, 15, tzinfo=IST)
    spot = Candle('13', stamp, 22600, 22620, 22580, 22610, 1000)
    rest_call = Candle('CE-ID', stamp, 190, 200, 180, 195, 100)
    rest_put = Candle('PE-ID', stamp, 180, 190, 170, 185, 100)
    live_call = Candle('CE-ID', stamp, 190, 244.2, 180, 240, 400)
    rest = SimpleNamespace(
        intraday=lambda instrument, start, end: {
            '13': [spot], 'CE-ID': [rest_call], 'PE-ID': [rest_put]
        }[instrument.security_id],
        expiries=lambda *args: [date(2026, 10, 27)],
        option_security_ids=lambda *args: ('CE-ID', 'PE-ID'),
        instrument_metadata=lambda ids, segment: {
            'CE-ID': dict(symbol='CALL', lot_size=65, tick_size=.05),
            'PE-ID': dict(symbol='PUT', lot_size=65, tick_size=.05)},
    )
    worker.prepare(stamp.replace(minute=16, second=1), rest, stamp,
                   {'CE-ID': live_call})
    assert worker.strategy.legs['CALL'].opening_high == 244.2
    assert worker.strategy.legs['CALL'].vwap.value == pytest.approx(live_call.typical_price)


def test_quick_scalp_ticks_are_not_blocked_by_slower_strategy_preparation():
    calls = []
    ready = SimpleNamespace(prepared=True, on_tick=lambda *args, **kwargs: calls.append(kwargs))
    waiting = SimpleNamespace(prepared=False, on_tick=lambda *args, **kwargs: pytest.fail('not ready'))
    bot = object.__new__(TradingBot)
    bot.latest_prices, bot.tick_directions = {}, {}
    bot.builder = SimpleNamespace(ingest=lambda tick: [], running=lambda security_id: 'RUNNING')
    bot.prepared = False
    bot.existing_worker, bot.sensex_existing_worker = ready, waiting
    bot.check_can_enter = lambda strategy_id, side: (True, 'OK')
    tick = SimpleNamespace(security_id='CE-ID', price=100.0)
    bot._handle_tick(tick)
    assert len(calls) == 1
    assert calls[0]['running_candle'] == 'RUNNING'
    assert calls[0]['feed_safe'] is True
    assert calls[0]['needs_backfill'] is False


def test_sensex_workers_have_separate_ids_and_bse_underlying(tmp_path):
    settings = make_test_settings(
        tmp_path, index_name="SENSEX", nifty_security_id="51",
        vwma_nifty_security_id="51", option_exchange_segment="BSE_FNO",
        strike_step=100, ma_crossover_product_type="MARGIN",
        ma_crossover_entry_lots=2, ma_crossover_exit_lots=2,
        ma_crossover_target_points=10.0, ma_crossover_enabled=True,
        ma_crossover_nifty_security_id="51",
        ma_crossover_nifty_exchange_segment="IDX_I",
    )
    store = StateStore(settings.state_database)
    broker = PaperBroker()
    telegram = TelegramBot("", "", lambda: {}, lambda _action, _payload: {})
    workers = (
        ExistingStrategyWorker(settings, store, broker, telegram),
        VwmaStrategyWorker(settings, store, broker, telegram),
        MaCrossoverWorker(settings, store, broker, telegram),
    )
    assert [worker.strategy_id for worker in workers] == [
        "SENSEX_EXISTING", "SENSEX_VWMA", "SENSEX_MA_CROSSOVER",
    ]
    assert [workers[0].spot.security_id, *(worker.nifty.security_id for worker in workers[1:])] == ["51"] * 3
    assert all(worker.settings.option_exchange_segment == "BSE_FNO" for worker in workers)
    workers[0].trading_date = date(2026, 9, 7)
    workers[1].trading_date = date(2026, 9, 7)
    assert workers[0]._entry_correlation("CALL").startswith("SPQS")
    assert workers[1]._correlation("E").startswith("SPVWM")


def test_existing_worker_enforces_one_entry_despite_legacy_unlimited_setting(tmp_path):
    settings = make_test_settings(tmp_path, max_trades_per_strike=1)
    store = StateStore(settings.state_database)
    store.save_runtime_settings("paper", {"max_trades_per_strike": 0}, strategy_id="EXISTING")

    worker = ExistingStrategyWorker(settings, store, PaperBroker(),
                                    TelegramBot("", "", lambda: {}, lambda a, p: {}))

    assert worker.runtime_max_trades_per_strike == 1
    assert worker.strategy.max_trades_per_strike == 1


def test_cross_strategy_policy_opposite_blocked(tmp_path):
    settings = make_test_settings(tmp_path, allow_opposite_strategy_positions=False)
    bot = object.__new__(TradingBot)
    bot.settings = settings
    bot.store = StateStore(settings.state_database)
    bot.broker = PaperBroker()
    bot.telegram = TelegramBot("", "", lambda: {}, lambda a, p: {})
    bot.existing_worker = ExistingStrategyWorker(settings, bot.store, bot.broker, bot.telegram)
    bot.ma_worker = VwmaStrategyWorker(settings, bot.store, bot.broker, bot.telegram)

    # Simulate existing worker holding a CALL position
    call_pos = Position(
        trade_id="EXG-1", side="CALL", security_id="1001", symbol="NIFTY_CALL", strike=25000,
        lots=1, quantity=65, entry_price=100.0, target_price=110.0,
        hard_stop_price=80.0, tick_size=0.05, opened_at=datetime.now(IST),
        strategy_id="EXISTING", product_type="INTRADAY"
    )
    bot.existing_worker.strategy.position = call_pos

    # VWMA wants to enter PUT (opposite direction) -> must be BLOCKED
    allowed, reason = bot.check_can_enter("NIFTY_VWMA", "PUT")
    assert allowed is False
    assert "OPPOSITE_STRATEGY_POSITION_OPEN" in reason

    # VWMA wants to enter CALL (same direction) -> must be ALLOWED
    allowed_same, reason_same = bot.check_can_enter("NIFTY_VWMA", "CALL")
    assert allowed_same is True
    assert reason_same == "OK"


def test_global_max_daily_loss_enforcement(tmp_path):
    settings = make_test_settings(tmp_path, global_max_daily_loss_rupees=3000.0)
    bot = object.__new__(TradingBot)
    bot.settings = settings
    bot.store = StateStore(settings.state_database)
    bot.broker = PaperBroker()
    bot.telegram = TelegramBot("", "", lambda: {}, lambda a, p: {})
    bot.existing_worker = ExistingStrategyWorker(settings, bot.store, bot.broker, bot.telegram)
    bot.ma_worker = VwmaStrategyWorker(settings, bot.store, bot.broker, bot.telegram)
    bot.existing_worker.mode = "live"
    bot.ma_worker.mode = "live"

    # Set existing worker realized loss to -2000
    bot.existing_worker.risk.realized_pnl = -2000.0
    # Set the second active worker loss to -1500 (total = -3500 <= -3000)
    bot.ma_worker.strategy.realized_pnl = -1500.0

    allowed, reason = bot.check_can_enter("EXISTING", "CALL")
    assert allowed is False
    assert reason == "GLOBAL_DAILY_LOSS_LIMIT_REACHED"
    assert bot.existing_worker.day_locked is False
    assert bot.ma_worker.day_locked is False


def test_global_max_daily_loss_does_not_stop_paper_entries(tmp_path):
    settings = make_test_settings(tmp_path, global_max_daily_loss_rupees=3000.0)
    bot = object.__new__(TradingBot)
    bot.settings = settings
    bot.store = StateStore(settings.state_database)
    bot.broker = PaperBroker()
    bot.telegram = TelegramBot("", "", lambda: {}, lambda a, p: {})
    bot.existing_worker = ExistingStrategyWorker(settings, bot.store, bot.broker, bot.telegram)
    bot.vwma_worker = VwmaStrategyWorker(settings, bot.store, bot.broker, bot.telegram)
    bot.existing_worker.risk.realized_pnl = -2000.0
    bot.vwma_worker.strategy.realized_pnl = -5000.0

    assert bot.check_can_enter("EXISTING", "CALL") == (True, "OK")


def test_global_loss_and_position_policy_do_not_mix_live_and_paper(tmp_path):
    settings = make_test_settings(tmp_path, global_max_daily_loss_rupees=3000.0)
    bot = object.__new__(TradingBot)
    bot.settings = settings
    bot.store = StateStore(settings.state_database)
    bot.broker = PaperBroker()
    bot.telegram = TelegramBot("", "", lambda: {}, lambda a, p: {})
    bot.existing_worker = ExistingStrategyWorker(settings, bot.store, bot.broker, bot.telegram)
    bot.vwma_worker = VwmaStrategyWorker(settings, bot.store, bot.broker, bot.telegram)
    bot.existing_worker.mode = "live"
    bot.vwma_worker.mode = "paper"
    bot.existing_worker.risk.realized_pnl = -2000.0
    bot.vwma_worker.strategy.realized_pnl = -5000.0
    bot.vwma_worker.strategy.position = Position(
        "PAPER-OPEN", "PUT", "2002", "NIFTY PAPER PUT", 25000, 65, 1,
        100.0, 110.0, 90.0, 0.05, datetime.now(IST), strategy_id="NIFTY_VWMA")

    allowed, reason = bot.check_can_enter("EXISTING", "CALL")
    assert allowed is True
    assert reason == "OK"
    assert bot.existing_worker.day_locked is False


def test_zerodha_entry_uses_selected_broker_snapshot_not_dhan(tmp_path):
    settings = make_test_settings(tmp_path, global_max_daily_loss_rupees=None)
    bot = object.__new__(TradingBot)
    bot.settings = settings
    bot.store = StateStore(settings.state_database)
    bot.telegram = TelegramBot("", "", lambda: {}, lambda a, p: {})
    bot.existing_worker = ExistingStrategyWorker(settings, bot.store, PaperBroker(), bot.telegram)
    bot.existing_worker.mode = "live"
    bot.existing_worker.execution_broker = "zerodha"
    bot.existing_worker.broker = SimpleNamespace(entry_snapshot=lambda: {
        "funds": {"availabelBalance": 50000}, "positions": []})
    bot.live_broker = SimpleNamespace(entry_snapshot=lambda: (_ for _ in ()).throw(
        AssertionError("Dhan snapshot must not be read for Zerodha entry")))
    bot.operational_halted = False
    bot.feed_safe = True
    bot.needs_backfill = False
    bot._restart_paused_strategy_ids = set()
    bot.settings.allow_parallel_strategy_positions = True
    bot.settings.allow_opposite_strategy_positions = False
    assert bot.check_can_enter("EXISTING", "CALL") == (True, "OK")


def test_strategy_correlation_id_formats(tmp_path):
    settings = make_test_settings(tmp_path)
    store = StateStore(settings.state_database)
    broker = PaperBroker()
    tg = TelegramBot("", "", lambda: {}, lambda a, p: {})

    exg_worker = ExistingStrategyWorker(settings, store, broker, tg)
    exg_worker.trading_date = date(2026, 9, 7)

    vwm_worker = VwmaStrategyWorker(settings, store, broker, tg)
    vwm_worker.trading_date = date(2026, 9, 7)

    corr_exg_e = exg_worker._entry_correlation("CALL")
    corr_exg_x = exg_worker._exit_correlation("CALL")
    assert len(corr_exg_e) <= 30
    assert corr_exg_e.startswith("PQS") or corr_exg_e.startswith("QS")

    corr_vwm_e = vwm_worker._correlation("E")
    corr_vwm_p = vwm_worker._correlation("P")
    corr_vwm_x = vwm_worker._correlation("X")

    assert len(corr_vwm_e) <= 30
    assert len(corr_vwm_p) <= 30
    assert len(corr_vwm_x) <= 30
    assert corr_vwm_e.startswith("PVWM-20260907-") and corr_vwm_e.endswith("-E")
    assert len({corr_vwm_e, corr_vwm_p, corr_vwm_x}) == 3


def test_vwma_auto_strike_resolution_and_dynamic_switch(tmp_path):
    settings = make_test_settings(tmp_path, vwma_auto_strike=True)
    store = StateStore(settings.state_database)
    broker = PaperBroker()
    tg = TelegramBot("", "", lambda: {}, lambda a, p: {})
    vwm_worker = VwmaStrategyWorker(settings, store, broker, tg)

    class MockRestClient:
        def expiries(self, sec_id, seg):
            return [date(2026, 9, 10)]

        def option_security_ids(self, expiry, call_k, put_k, nifty_id, nifty_seg):
            return str(int(call_k)), str(int(put_k))

        def instrument_metadata(self, ids, seg):
            return {
                sid: {"symbol": f"NIFTY_{sid}", "lot_size": 65, "tick_size": 0.05}
                for sid in ids
            }

        def intraday(self, inst, start, end):
            from quick_scalp_live.models import Candle
            ts = datetime(2026, 9, 7, 9, 15, tzinfo=IST)
            price = 23995.0 if inst.security_id == "13" else 100.0
            return [Candle(inst.security_id, ts, price, price, price, price, 100)]

    mock_rest = MockRestClient()
    now_prep = datetime(2026, 9, 7, 9, 16, tzinfo=IST)
    instruments = vwm_worker.prepare(now_prep, mock_rest, now_prep)

    # Spot was 23995 -> CALL strike 23950, PUT strike 24000
    assert vwm_worker.call is not None and vwm_worker.call.strike == 23950.0
    assert vwm_worker.put is not None and vwm_worker.put.strike == 24000.0
    assert vwm_worker.call.security_id == "23950"
    assert vwm_worker.put.security_id == "24000"

    # Now test dynamic strike switch:
    new_sub_calls = []
    def on_new_inst(new_insts):
        new_sub_calls.append(new_insts)

    # 1. Before 09:30, strike switch must NOT trigger even if spot crosses boundary
    now_925 = datetime(2026, 9, 7, 9, 25, tzinfo=IST)
    res_early = vwm_worker.check_dynamic_strike_switch(24060.0, now_925, mock_rest, on_new_inst)
    assert res_early is False
    assert vwm_worker.call.strike == 23950.0
    assert len(new_sub_calls) == 0

    # 2. After 09:30, spot crosses to 24060 -> CALL 24050, PUT 24100
    now_935 = datetime(2026, 9, 7, 9, 35, tzinfo=IST)
    # Dynamic selection is confirmed by the completed 09:34 index candle,
    # not by the currently moving spot tick.
    vwm_worker.strategy.on_candle_1m_completed(Candle(
        vwm_worker.nifty.security_id, now_935.replace(minute=34),
        24055, 24065, 24050, 24060, 100))
    res_switch = vwm_worker.check_dynamic_strike_switch(24060.0, now_935, mock_rest, on_new_inst)
    assert res_switch is True
    assert vwm_worker.call.strike == 24050.0
    assert vwm_worker.put.strike == 24100.0
    assert len(new_sub_calls) == 1
    assert [i.security_id for i in new_sub_calls[0]] == ["24050", "24100"]

    # 3. Same boundary -> does NOT trigger again
    res_same = vwm_worker.check_dynamic_strike_switch(24070.0, now_935, mock_rest, on_new_inst)
    assert res_same is False
    assert len(new_sub_calls) == 1

    # 4. While holding open position -> strike switch MUST NOT trigger
    vwm_worker.strategy.position = Position(
        trade_id="VWM-1", side="CALL", security_id="24050", symbol="NIFTY_24050",
        strike=24050.0, lots=2, quantity=130, entry_price=100.0, target_price=120.0,
        hard_stop_price=80.0, tick_size=0.05, opened_at=now_935,
    )
    res_blocked_by_pos = vwm_worker.check_dynamic_strike_switch(24160.0, now_935, mock_rest, on_new_inst)
    assert res_blocked_by_pos is False
    assert vwm_worker.call.strike == 24050.0
    assert len(new_sub_calls) == 1


def test_worker_mode_controls_and_safety(tmp_path):
    settings = make_test_settings(tmp_path)
    settings.live_confirmation = "I_UNDERSTAND_REAL_ORDERS"
    store = StateStore(settings.state_database)
    paper_broker = PaperBroker()
    live_broker = PaperBroker()  # mock live broker instance
    telegram = TelegramBot("", "", lambda: {}, lambda a, p: {})

    ex_worker = ExistingStrategyWorker(
        settings, store, paper_broker, telegram,
        live_broker=live_broker, paper_broker=paper_broker
    )
    vw_worker = VwmaStrategyWorker(
        settings, store, paper_broker, telegram,
        live_broker=live_broker, paper_broker=paper_broker
    )

    # Initial modes should match settings
    assert ex_worker.mode == "paper"
    assert vw_worker.mode == "paper"
    assert ex_worker.broker is paper_broker
    assert vw_worker.broker is paper_broker

    # Switch ex_worker to live
    ex_worker.set_mode("live")
    assert ex_worker.mode == "live"
    assert ex_worker.broker is live_broker
    assert vw_worker.mode == "paper"  # vw_worker unaffected

    # Switch vw_worker to live
    vw_worker.set_mode("live")
    assert vw_worker.mode == "live"
    assert vw_worker.broker is live_broker

    # Cannot switch mode while in active position
    now = datetime(2026, 9, 7, 10, 0, tzinfo=IST)
    vw_worker.strategy.position = Position(
        trade_id="VWM-TEST", side="CALL", security_id="24050", symbol="NIFTY_24050",
        strike=24050.0, lots=2, quantity=130, entry_price=100.0, target_price=120.0,
        hard_stop_price=80.0, tick_size=0.05, opened_at=now,
    )
    with pytest.raises(ValueError, match="Cannot change mode while position is open"):
        vw_worker.set_mode("paper")
    assert vw_worker.mode == "live"

    # Reset position and test switching back to paper
    vw_worker.strategy.position = None
    vw_worker.set_mode("paper")
    assert vw_worker.mode == "paper"
    assert vw_worker.broker is paper_broker


def test_worker_defaults_persistence_and_reset(tmp_path):
    settings = make_test_settings(tmp_path)
    store = StateStore(settings.state_database)
    broker = PaperBroker()
    telegram = TelegramBot("", "", lambda: {}, lambda a, p: {})

    ex_worker = ExistingStrategyWorker(settings, store, broker, telegram)
    vw_worker = VwmaStrategyWorker(settings, store, broker, telegram)

    # 1. Strategy 1 Save Defaults
    s1_res = ex_worker.save_defaults({
        "lots": 4,
        "target_points": 15.0,
    })
    assert s1_res["ok"] is True
    assert ex_worker.get_defaults()["lots"] == 4

    # 2. Strategy 2 Save Defaults
    s2_res = vw_worker.save_defaults({
        "entry_lots": 3,
        "points_sl": 12.0,
        "points_target": 20.0,
        "enable_partial_exit": False,
    })
    assert s2_res["ok"] is True
    assert vw_worker.get_defaults()["entry_lots"] == 3
    assert vw_worker.get_defaults()["enable_partial_exit"] is False

    # 3. Modify runtime settings away from defaults
    ex_worker.update_runtime_settings({"lots": 1, "target_points": 5.0})
    assert ex_worker.runtime_lots == 1
    vw_worker.update_runtime_settings({"entry_lots": 1, "points_target": 5.0})
    assert vw_worker.runtime_entry_lots == 1

    # 4. Reset runtime settings -> must restore saved defaults!
    ex_worker.reset_runtime_settings()
    assert ex_worker.runtime_lots == 4
    assert ex_worker.runtime_trailing_sl_points == 10.0
    assert ex_worker.runtime_target_points == 15.0

    vw_worker.reset_runtime_settings()
    assert vw_worker.runtime_entry_lots == 3
    assert vw_worker.runtime_points_sl == 12.0
    assert vw_worker.runtime_enable_partial_exit is False

    # 5. New worker instance on restart should load saved defaults
    new_ex = ExistingStrategyWorker(settings, store, broker, telegram)
    assert new_ex.runtime_lots == 4
    assert new_ex.runtime_trailing_sl_points == 10.0

    new_vw = VwmaStrategyWorker(settings, store, broker, telegram)
    assert new_vw.runtime_entry_lots == 3
    assert new_vw.runtime_points_sl == 12.0


def test_existing_worker_day_lock_is_disabled(tmp_path):
    settings = make_test_settings(tmp_path)
    store = StateStore(settings.state_database)
    broker = PaperBroker()
    telegram = TelegramBot("", "", lambda: {}, lambda a, p: {})

    worker = ExistingStrategyWorker(settings, store, broker, telegram)
    c0915 = Candle("1001", datetime(2026, 9, 7, 9, 15, tzinfo=IST), 140.0, 150.0, 135.0, 145.0, 1000.0)
    worker.strategy.configure_leg(
        "CALL", Instrument("1001", "NSE", "OPT", "CALL_SYM", 25000.0, "CALL"),
        150.0, [c0915]
    )
    worker.strategy.legs["CALL"].used = True
    worker.lock_day("TEST_LOCK")
    assert worker.day_locked is False
    assert worker.strategy.legs["CALL"].used is True

    # Call unlock
    worker.unlock()
    assert worker.day_locked is False
    assert worker.strategy.legs["CALL"].used is False


def test_rich_telegram_notifications(tmp_path, monkeypatch):
    sent = []
    telegram = TelegramBot("", "", lambda: {}, lambda a, p: {})
    # Override send to capture rendered messages
    telegram.send = lambda msg: sent.append(msg)
    now = datetime(2026, 9, 7, 10, 15, 30, tzinfo=IST)

    # 1. Entry fills are not notified (only booked losses are); the format is kept for the switch.
    entry_args = dict(
        side="CALL",
        strike=25000.0,
        lots=2,
        quantity=130,
        entry_price=100.0,
        target_price=110.0,
        hard_stop_price=90.0,
        mode="live",
        strategy_name="09:15 Quick Scalp",
        symbol="NIFTY 25000 CE",
        entry_time=now,
    )
    telegram.notify_entry_filled(**entry_args)
    assert sent == []
    monkeypatch.setattr("quick_scalp_live.telegram.ORDER_NOTIFY_ENTRIES", True)
    telegram.notify_entry_filled(**entry_args)
    assert len(sent) == 1
    m1 = sent.pop()
    assert "LIVE TRADE OPENED | 09:15 Quick Scalp" in m1
    assert "NIFTY 25000 CE" in m1
    assert "2 lot(s), 130 qty" in m1
    assert "₹100.00" in m1
    assert "07 Sep 2026, 10:15:30 IST" in m1
    assert "Target:</b> ₹110.00 (+10.00 points)" in m1
    assert "Initial stop:</b> ₹90.00 (-10.00 points)" in m1

    # 2. Exit notification: a target / profit exit is silent, a loss is sent
    exit_time = datetime(2026, 9, 7, 10, 20, 15, tzinfo=IST)
    telegram.notify_exit_filled(side="CALL", strike=25000.0, quantity=130, exit_price=112.50,
                                reason="Fixed Target Hit", trade_pnl=1625.0, day_pnl=2500.0, mode="live")
    telegram.notify_exit_filled(side="CALL", strike=25000.0, quantity=130, exit_price=100.0,
                                reason="Retrace", trade_pnl=0.0, day_pnl=2500.0, mode="live")
    assert sent == []
    telegram.notify_exit_filled(
        side="CALL",
        strike=25000.0,
        quantity=130,
        exit_price=92.50,
        reason="Fixed SL Hit",
        trade_pnl=-975.0,
        day_pnl=-500.0,
        mode="live",
        strategy_name="NIFTY VWMA (S2)",
        symbol="NIFTY 25000 CE",
        entry_price=100.0,
        entry_time=now,
        exit_time=exit_time,
    )
    assert len(sent) == 1
    m2 = sent[-1]
    assert "LIVE TRADE CLOSED | NIFTY VWMA (S2)" in m2
    assert "Fixed SL Hit" in m2
    assert "10:15:30" in m2
    assert "10:20:15" in m2
    assert "₹92.50" in m2
    assert "Gross P/L (before charges):</b> ₹-975.00" in m2
    assert "Strategy live day gross P/L:</b> ₹-500.00" in m2
    assert "Held:</b> 4m 45s" in m2

    # 3. Partial exit notification: a profitable partial is silent, a losing one is sent
    telegram.notify_partial_exit_filled(side="CALL", strike=25000.0, sold_quantity=65, remaining_quantity=65,
                                        exit_price=110.0, reason="Partial Target 1 Hit", trade_pnl=650.0, mode="live")
    assert len(sent) == 1
    telegram.notify_partial_exit_filled(
        side="CALL",
        strike=25000.0,
        sold_quantity=65,
        remaining_quantity=65,
        exit_price=90.0,
        reason="Manual Partial Exit",
        trade_pnl=-650.0,
        mode="live",
        strategy_name="NIFTY VWMA (S2)",
        symbol="NIFTY 25000 CE",
        entry_price=100.0,
        entry_time=now,
        exit_time=exit_time,
        trade_id="trade-123",
        sold_lots=1,
        remaining_lots=1,
        day_pnl=3150.0,
        exit_order_id="exit-456",
    )
    assert len(sent) == 2
    m3 = sent[-1]
    assert "🔴 <b>PARTIAL EXIT FILLED | NIFTY VWMA (S2)</b>" in m3
    assert "Result:</b> LOSS · <b>LIVE" in m3
    assert "Exited:</b> 1 lot(s) / 65 qty" in m3
    assert "Position remaining:</b> 1 lot(s) / 65 qty" in m3
    assert "Move captured:</b> -10.00 points" in m3
    assert "Gross partial P/L:</b> ₹-650.00" in m3
    assert "Strategy live day gross P/L:</b> ₹+3150.00" in m3
    assert "Held:</b> 4m 45s" in m3
    assert "Exit order:</b> exit-456" in m3

    telegram.notify_partial_exit_filled(
        side="PUT", strike=25000.0, sold_quantity=65, remaining_quantity=65,
        exit_price=95.0, reason="Manual Partial Exit", trade_pnl=-325.0,
        mode="live", strategy_name="NIFTY VWMA (S2)", entry_price=100.0,
    )
    assert sent[-1].startswith("🔴 <b>PARTIAL EXIT FILLED")
    assert "Result:</b> LOSS" in sent[-1]


def test_existing_worker_entry_correlation_and_recovery(tmp_path):
    settings = make_test_settings(tmp_path)
    store = StateStore(settings.state_database)
    telegram = TelegramBot(settings.telegram_bot_token, settings.telegram_chat_id, lambda: {}, lambda a, p: {})
    broker = PaperBroker()
    worker = ExistingStrategyWorker(settings, store, broker, telegram)
    worker.trading_date = date(2026, 9, 18)
    worker.mode = "live"

    # Stable routing prefix plus a reset-safe unique suffix.
    corr1 = worker._entry_correlation("CALL", count=1, attempt=1)
    assert corr1.startswith("QS260918CE")
    assert len(corr1) <= 30

    # A retry also receives a distinct broker correlation ID.
    corr2 = worker._entry_correlation("CALL", count=1, attempt=2)
    assert corr2.startswith("QS260918CEA2")
    assert len(corr2) <= 30
    assert corr1 != corr2

    # Verify ENTRY_FAILED phase recovery on completed candle
    worker.set_phase("ENTRY_FAILED", "insufficient margin")
    assert worker.phase == "ENTRY_FAILED"
    c = Candle("13", datetime(2026, 9, 18, 9, 20, tzinfo=IST), 100, 105, 95, 102, 500)
    worker.on_completed_candle(c, from_rest=True)
    assert worker.phase == "READY"


@pytest.mark.parametrize("sl_points,expected_stop", [(8.0, 118.5), (20.0, 106.5)])
def test_existing_worker_uses_optional_fixed_stop(tmp_path, sl_points, expected_stop):
    settings = make_test_settings(tmp_path)
    store = StateStore(settings.state_database)
    telegram = TelegramBot(settings.telegram_bot_token, settings.telegram_chat_id, lambda: {}, lambda a, p: {})
    worker = ExistingStrategyWorker(settings, store, PaperBroker(), telegram)
    worker.trading_date = date(2026, 9, 22)
    instrument = Instrument("57030", "NSE_FNO", "OPTIDX", "NIFTY PUT", 23550.0,
                            "PUT", lot_size=65, tick_size=0.05)
    worker.contracts["PUT"] = instrument
    worker.strategy.configure_leg(
        "PUT", instrument, 126.5,
        [Candle("57030", datetime(2026, 9, 22, 9, 15, tzinfo=IST),
                120, 126.5, 119, 125, 100)],
    )

    worker.update_runtime_settings({"target_points": 17.0, "sl_points": sl_points})
    assert worker.strategy.reentry_vwap_gap == sl_points
    worker.enter(EntrySignal("PUT", datetime(2026, 9, 22, 9, 17, tzinfo=IST),
                             126.5, 113.4063))

    assert worker.strategy.position is not None
    # S1 retains its VWAP exit and adds a hard option stop only when configured.
    assert worker.strategy.position.hard_stop_price == expected_stop
    assert worker.strategy.position.protective_order_id is None
    assert worker.strategy.position.target_price == 143.5
    assert worker.phase == "POSITION_OPEN"


def test_s1_target_sl_settings_persist_and_reset(tmp_path):
    settings = make_test_settings(tmp_path)
    store = StateStore(settings.state_database)
    telegram = TelegramBot("", "", lambda: {}, lambda a, p: {})
    worker = ExistingStrategyWorker(settings, store, PaperBroker(), telegram)
    worker.save_defaults({"target_points": 18, "sl_points": 9})
    worker.update_runtime_settings({"target_points": 25, "sl_points": 7})
    restored = ExistingStrategyWorker(settings, store, PaperBroker(), telegram)
    assert restored.runtime_target_points == 25
    assert restored.risk.trailing_sl_points == 7
    restored.reset_day(date(2026, 9, 22))
    assert restored.risk.trailing_sl_points == 7
    # Zero intentionally means no fixed option stop; VWAP remains the default exit.
    for invalid in (-1, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            restored.update_runtime_settings({"target_points": 30, "sl_points": invalid})
        assert restored.runtime_target_points == 25
    restored.reset_runtime_settings()
    assert restored.runtime_target_points == 18
    assert restored.risk.trailing_sl_points == 9


@pytest.mark.parametrize("kind", ["s3"])
def test_ma_target_sl_settings_persist_and_execute(tmp_path, kind):
    from quick_scalp_live.ma_worker import MaCrossoverWorker
    settings = make_test_settings(tmp_path, ma_crossover_product_type="INTRADAY",
        ma_crossover_entry_lots=1, ma_crossover_exit_lots=1,
        ma_crossover_target_points=10, ma_crossover_nifty_security_id="13",
        ma_crossover_nifty_exchange_segment="IDX_I", ma_crossover_enabled=True)
    cls = MaCrossoverWorker
    store = StateStore(settings.state_database)
    telegram = TelegramBot("", "", lambda: {}, lambda a, p: {})
    worker = cls(settings, store, PaperBroker(), telegram)
    worker.update_runtime_settings({"target_points": 22, "sl_points": 6})
    restored = cls(settings, store, PaperBroker(), telegram)
    restored.reset_day(date(2026, 9, 22))
    assert restored.runtime_target_points == 22
    assert restored.runtime_sl_points == 6
    for invalid in (0, -1, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            restored.update_runtime_settings({"target_points": 30, "sl_points": invalid})
        assert restored.runtime_target_points == 22
    inst = Instrument("57030", "NSE_FNO", "OPTIDX", "NIFTY CALL", 23550.0,
                      "CALL", lot_size=65, tick_size=0.05)
    restored.call = inst
    now = datetime(2026, 9, 22, 9, 30, tzinfo=IST)
    bars = [Candle(inst.security_id, now, 100, 102, 99, 100, 500)]
    if kind == "s3":
        restored.candles[inst.security_id] = bars
    else:
        restored.candles_1m[inst.security_id] = bars
    restored.enter("CALL", now)
    assert restored.position is not None
    assert restored.position.target_price == 109
    assert restored.position.hard_stop_price == 94
