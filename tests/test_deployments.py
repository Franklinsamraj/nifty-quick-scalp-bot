from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from quick_scalp_live.broker import PaperBroker
from quick_scalp_live.deployments import (
    ID_PATTERN, MAX_ACTIVE, DeploymentManager, is_deployment_id)
from quick_scalp_live.models import Candle, EntrySignal, Instrument
from quick_scalp_live.runner import TradingBot
from quick_scalp_live.store import StateStore
from quick_scalp_live.telegram import TelegramBot
from quick_scalp_live.workers import ExistingStrategyWorker
from test_dual_workers import make_test_settings

NOW = datetime(2026, 9, 23, 10, 0, tzinfo=ZoneInfo("Asia/Kolkata"))


def make_bot(tmp_path, store=None):
    """A TradingBot with just enough state for DeploymentManager (no network)."""
    settings = make_test_settings(
        tmp_path, ma_crossover_product_type="INTRADAY", ma_crossover_entry_lots=1,
        ma_crossover_exit_lots=1, ma_crossover_target_points=10,
        ma_crossover_nifty_security_id="13", ma_crossover_nifty_exchange_segment="IDX_I",
        ma_crossover_enabled=True, ma_crossover_mandatory_exit_time=NOW.replace(hour=15, minute=15).time(),
        vwma_entry_lots=1, vwma_exit_lots=1, max_loss_per_trade=100000,
        sensex_enabled=True, allow_parallel_strategy_positions=True,
        allow_opposite_strategy_positions=False, global_max_daily_loss_rupees=None)
    bot = object.__new__(TradingBot)
    bot.settings = settings
    bot._paper_settings = settings
    bot._sensex_settings = SimpleNamespace(**{**vars(settings), "index_name": "SENSEX",
                                              "nifty_security_id": "51"})
    bot.store = store or StateStore(tmp_path / "state.sqlite3")
    bot.paper_broker = PaperBroker()
    bot.telegram = TelegramBot("", "", lambda: {}, lambda a, p: {})
    bot.existing_worker = bot.sensex_existing_worker = None
    bot._history_executor = None
    bot._restart_paused_strategy_ids = set()
    bot.latest_prices = {}
    bot.trading_date = NOW.date()
    bot._on_new_instruments = lambda instruments: None
    return bot


def create(bot, kind="QS_NIFTY", name="Test", **extra):
    return bot.deployments.handle(dict(command="create", type=kind, name=name, **extra))


def test_ids_follow_the_load_bearing_format_for_every_type(tmp_path):
    bot = make_bot(tmp_path)
    ids = {kind: create(bot, kind)["deployment"]["strategy_id"]
           for kind in ("QS_NIFTY", "QS_SENSEX", "N2")}
    assert ids == {"QS_NIFTY": "NIFTY_QS1_EXISTING", "QS_SENSEX": "SENSEX_QS2_EXISTING",
                   "N2": "NIFTY_N23_INDEX_CONSENSUS"}
    assert all(ID_PATTERN.match(value) for value in ids.values())
    assert not ids["QS_NIFTY"].startswith("SENSEX_") and ids["QS_SENSEX"].startswith("SENSEX_")
    assert ids["N2"].endswith("_INDEX_CONSENSUS") and not ids["N2"].startswith("SENSEX_")
    # The built-in strategies are never mistaken for deployments.
    for builtin in ("EXISTING", "SENSEX_EXISTING", "NIFTY_INDEX_CONSENSUS", "NIFTY_ST_ARM"):
        assert not is_deployment_id(builtin)


def test_new_deployment_is_paper_paused_and_registered_with_the_engine(tmp_path):
    bot = make_bot(tmp_path)
    result = create(bot, "QS_NIFTY", "Scalp A", params=dict(entry_lots=2, target_points=12, sl_points=8))
    assert result["ok"], result
    worker = bot.deployments.deployed["NIFTY_QS1_EXISTING"]
    assert isinstance(worker, ExistingStrategyWorker) and worker.is_s1
    assert worker.mode == "paper" and worker._live_broker is None   # cannot ever go live
    # The typed name is ignored: the system names a deployment from its settings.
    assert worker.manual_paused and worker.strategy_name == "Nifty QS · 2L · T +12 · trail VWAP 1m · SL 8"
    assert bot.deployments.specs["NIFTY_QS1_EXISTING"]["name"] == worker.strategy_name
    assert worker.strategy_id in bot._restart_paused_strategy_ids
    assert worker in bot._all_workers()
    controls = worker.trade_controls()
    assert (controls["entry_lots"], controls["target_points"], controls["sl_points"]) == (2, 12, 8)
    assert worker.runtime_lots == 2 and worker.runtime_target_points == 12


def test_invalid_input_registers_and_persists_nothing(tmp_path):
    bot = make_bot(tmp_path)
    for bad in (dict(type="NOPE", name="x"),
                dict(type="QS_NIFTY", name="x", mode="live"),
                dict(type="QS_NIFTY", name="x", params=dict(entry_lots=0)),
                dict(type="QS_NIFTY", name="x", params=dict(not_a_setting=1)),
                dict(type="N2", name="x", params=dict(exit_rule="NOT_A_RULE"))):
        result = bot.deployments.handle(dict(command="create", **bad))
        assert result["ok"] is False and result["status_code"] in (422, 409), (bad, result)
    assert not bot.deployments.deployed and not bot.deployments.specs
    assert bot.store.load_runtime_settings("system", "DEPLOYMENTS") is None
    # A failed create must not burn the next sequence number either.
    assert create(bot)["deployment"]["strategy_id"] == "NIFTY_QS1_EXISTING"


def test_live_requires_explicit_confirmation(tmp_path):
    result = create(make_bot(tmp_path), mode="live")
    assert result["ok"] is False and 'confirm: "LIVE"' in result["error"]


def test_active_cap_and_retire_frees_a_slot(tmp_path):
    bot = make_bot(tmp_path)
    for index in range(MAX_ACTIVE):
        assert create(bot, name=f"D{index}")["ok"]
    over = create(bot, name="one too many")
    assert over["ok"] is False and over["status_code"] == 409
    assert bot.deployments.handle(dict(command="retire", id="NIFTY_QS1_EXISTING"))["ok"]
    assert create(bot, name="fits now")["ok"]


def test_update_changes_next_entry_settings_and_rejects_bad_values(tmp_path):
    bot = make_bot(tmp_path)
    create(bot, "QS_NIFTY", params=dict(entry_lots=1))
    sid = "NIFTY_QS1_EXISTING"
    first = bot.deployments.deployed[sid].strategy_name
    assert bot.deployments.handle(dict(command="update", id=sid, name="Renamed",
                                       params=dict(entry_lots=3, sl_points=6)))["ok"]
    worker = bot.deployments.deployed[sid]
    # The name follows the new settings (a typed name is ignored); the old one is kept.
    assert worker.strategy_name == "Nifty QS · 3L · T +10 · trail VWAP 1m · SL 6"
    assert worker.trade_controls()["entry_lots"] == 3
    spec = bot.deployments.specs[sid]
    assert spec["previous_names"][-1]["name"] == first
    # Every settings change is logged with its before / after values, for reviews.
    with bot.store._connect() as db:
        row = db.execute("SELECT payload_json FROM events WHERE event='DEPLOYMENT_UPDATED' "
                         "AND strategy_id=?", (sid,)).fetchone()
    import json
    payload = json.loads(row["payload_json"])
    assert payload["changes"]["entry_lots"] == [1, 3] and payload["changes"]["sl_points"] == [None, 6]
    assert payload["name"] == worker.strategy_name and payload["previous_name"] == first
    only_name = bot.deployments.handle(dict(command="update", id=sid, name="Mine"))
    assert only_name["ok"] is False and only_name["status_code"] == 422
    bad = bot.deployments.handle(dict(command="update", id=sid, params=dict(entry_lots=-1)))
    assert bad["ok"] is False and bad["status_code"] == 422
    assert worker.trade_controls()["entry_lots"] == 3          # unchanged by the failed save


def test_start_pause_and_unknown_ids(tmp_path):
    bot = make_bot(tmp_path)
    create(bot)
    sid = "NIFTY_QS1_EXISTING"
    worker = bot.deployments.deployed[sid]
    assert bot.deployments.handle(dict(command="start", id=sid))["ok"]
    assert worker.manual_paused is False and sid not in bot._restart_paused_strategy_ids
    assert bot.deployments.handle(dict(command="pause", id=sid))["ok"]
    assert worker.manual_paused is True
    missing = bot.deployments.handle(dict(command="start", id="NIFTY_QS99_EXISTING"))
    assert missing["ok"] is False and missing["status_code"] == 404


def test_restart_restores_deployments_paused_with_their_parameters(tmp_path):
    store = StateStore(tmp_path / "state.sqlite3")
    bot = make_bot(tmp_path, store)
    create(bot, "QS_NIFTY", "Keep me", params=dict(entry_lots=4, target_points=15, sl_points=7))
    create(bot, "N2", "Super", params=dict(entry_lots=3, target_points=20, sl_points=9, funds_percent=0))
    bot.deployments.handle(dict(command="start", id="NIFTY_QS1_EXISTING"))   # was running

    reborn = make_bot(tmp_path, StateStore(tmp_path / "state.sqlite3"))     # simulated restart
    reborn.deployments.restore()
    assert set(reborn.deployments.deployed) == {"NIFTY_QS1_EXISTING", "NIFTY_N22_INDEX_CONSENSUS"}
    qs = reborn.deployments.deployed["NIFTY_QS1_EXISTING"]
    assert (qs.runtime_lots, qs.runtime_target_points, qs.runtime_trailing_sl_points) == (4, 15, 7)
    assert qs.strategy_name == "Nifty QS · 4L · T +15 · trail VWAP 1m · SL 7"
    n2 = reborn.deployments.deployed["NIFTY_N22_INDEX_CONSENSUS"]
    assert n2.trade_controls()["entry_lots"] == 3 and n2.trade_controls()["sl_points"] == 9
    # The next id never reuses an old one (trade history stays attributable).
    assert create(reborn, "QS_NIFTY")["deployment"]["strategy_id"] == "NIFTY_QS3_EXISTING"


def test_retire_is_refused_while_holding_and_keeps_history_after(tmp_path):
    bot = make_bot(tmp_path)
    create(bot)
    sid = "NIFTY_QS1_EXISTING"
    worker = bot.deployments.deployed[sid]
    call = Instrument("1001", "NSE_FNO", "OPTIDX", "CALL", 25000, "CALL", NOW.date(), 65, 0.05)
    worker.contracts = {"CALL": call}
    worker.security_to_side = {"1001": "CALL"}
    opening = Candle("1001", NOW.replace(hour=9, minute=15), 98, 99, 97, 98, 100)
    worker.strategy.configure_leg("CALL", call, 99, [opening, Candle(
        "1001", NOW - timedelta(minutes=1), 99, 101, 98, 100, 100)])
    worker.enter(EntrySignal("CALL", NOW, 100, 99))
    assert worker.position is not None
    refused = bot.deployments.handle(dict(command="retire", id=sid))
    assert refused["ok"] is False and refused["status_code"] == 409

    assert bot.deployments.handle(dict(command="exit", id=sid))["ok"] and worker.position is None
    assert bot.deployments.handle(dict(command="retire", id=sid))["ok"]
    assert sid not in bot.deployments.deployed and worker not in bot._all_workers()
    assert bot.deployments.specs[sid]["status"] == "retired"
    reborn = make_bot(tmp_path, StateStore(tmp_path / "state.sqlite3"))
    reborn.deployments.restore()
    assert sid not in reborn.deployments.deployed               # retired stays retired


def test_position_command_edits_only_the_open_position(tmp_path):
    bot = make_bot(tmp_path)
    create(bot, params={"target_points": 10})
    sid = "NIFTY_QS1_EXISTING"
    worker = bot.deployments.deployed[sid]
    flat = bot.deployments.handle(dict(command="position", id=sid, target_price=90))
    assert flat["ok"] is False and flat["status_code"] == 409
    call = Instrument("1001", "NSE_FNO", "OPTIDX", "CALL", 25000, "CALL", NOW.date(), 65, 0.05)
    worker.contracts = {"CALL": call}
    worker.security_to_side = {"1001": "CALL"}
    opening = Candle("1001", NOW.replace(hour=9, minute=15), 98, 99, 97, 98, 100)
    worker.strategy.configure_leg("CALL", call, 99, [opening, Candle(
        "1001", NOW - timedelta(minutes=1), 99, 101, 98, 100, 100)])
    worker.enter(EntrySignal("CALL", NOW, 100, 99))
    assert worker.position is not None
    empty = bot.deployments.handle(dict(command="position", id=sid))
    assert empty["ok"] is False and empty["status_code"] == 422
    result = bot.deployments.handle(dict(command="position", id=sid, target_price=104.5))
    assert result["ok"], result
    assert worker.position.target_price == pytest.approx(104.5)
    assert worker.trade_controls()["target_points"] == 10       # saved settings untouched
    bad = bot.deployments.handle(dict(command="position", id=sid, target_price=-1))
    assert bad["ok"] is False and worker.position.target_price == pytest.approx(104.5)

    # The other open-position exit controls, as on the built-in strategies.
    retrace = bot.deployments.handle(dict(command="position", id=sid, retrace_points=6, retrace_percent=0))
    assert retrace["ok"], retrace
    assert worker.position.exit_plan["retrace_points"] == 6 and worker.position.exit_plan["retrace_percent"] == 0
    assert bot.deployments.handle(dict(command="position", id=sid, retrace_points=0, retrace_percent=20))["ok"]
    assert worker.position.exit_plan["retrace_percent"] == 20
    trail = bot.deployments.handle(dict(command="trail", id=sid, mode="VWAP_1M", lots=1))
    assert trail["ok"], trail
    assert worker.position.exit_plan["trailing_mode"] == "VWAP_1M" and worker.position.exit_plan["trailing_lots"] == 1
    bad_trail = bot.deployments.handle(dict(command="trail", id=sid, mode="NOT_A_RULE", lots=1))
    assert bad_trail["ok"] is False and bad_trail["status_code"] == 422
    no_partial = bot.deployments.handle(dict(command="position", id=sid, partial_exit_lots=1, partial_exit_price=110))
    assert no_partial["ok"] is False and no_partial["status_code"] == 422      # Quick Scalp has no partial exit
    assert worker.trade_controls()["target_points"] == 10                       # saved settings still untouched


def test_sensex_st_deploys_n2_rules_on_sensex(tmp_path):
    from quick_scalp_live.nifty_st_worker import NiftyStWorker
    bot = make_bot(tmp_path)
    # the engine's Sensex settings: Sensex index, BSE options, 100-point strikes
    bot._sensex_settings = SimpleNamespace(**{**vars(bot.settings), "index_name": "SENSEX",
                                              "nifty_security_id": "51", "ma_crossover_nifty_security_id": "51",
                                              "option_exchange_segment": "BSE_FNO", "strike_step": 100})
    created = create(bot, "ST_SENSEX", "Sensex ST weekly",
                     params={"strike_mode": "DELTA", "target_delta": 0.4, "premium_use": "BOTH"})
    sid = created["deployment"]["strategy_id"]
    assert sid == "SENSEX_ST1_INDEX_CONSENSUS" and is_deployment_id(sid)
    worker = bot.deployments.deployed[sid]
    assert isinstance(worker, NiftyStWorker) and worker.mode == "paper" and worker.manual_paused
    assert worker.settings.index_name == "SENSEX" and worker.settings.option_exchange_segment == "BSE_FNO"
    assert worker.index_key == "SENSEX" and list(worker.indices) == ["SENSEX", "NIFTY"]
    assert worker.indices["NIFTY"].security_id == "13"
    assert worker.nifty.security_id == "51"
    assert worker._selected_strikes(83012) == (83000, 83000)                 # ATM on 100-point strikes
    controls = worker.trade_controls()
    assert (controls["strike_mode"], controls["target_delta"], controls["premium_use"]) == ("DELTA", 0.4, "BOTH")
    signal = worker._signal()
    assert set(signal.checks["CALL"]) == {"SENSEX_5M", "SENSEX_3M", "NIFTY_3M"}
    assert "WAITING" in signal.blocking_reason and "SENSEX" in signal.blocking_reason
    assert worker.entry_signature()[1] == "SENSEX"                          # never combined with Nifty N2
    from quick_scalp_live.broker import DhanLiveBroker
    assert DhanLiveBroker._position_exchange(SimpleNamespace(_exchange_by_security={}),
                                             SimpleNamespace(strategy_id=sid, security_id="9")) == "BSE_FNO"


def test_sensex_st_needs_sensex_enabled(tmp_path):
    bot = make_bot(tmp_path)
    object.__setattr__(bot.settings, "sensex_enabled", False) if not isinstance(bot.settings, SimpleNamespace) \
        else setattr(bot.settings, "sensex_enabled", False)
    refused = create(bot, "ST_SENSEX", "Sensex ST")
    assert refused["ok"] is False and refused["status_code"] == 422


def test_paper_deployments_never_feed_the_live_pnl_lock_or_policy(tmp_path):
    bot = make_bot(tmp_path)
    create(bot, "QS_NIFTY")
    deployed = bot.deployments.deployed["NIFTY_QS1_EXISTING"]
    deployed.risk.realized_pnl = -5000.0
    builtin = SimpleNamespace(strategy_id="EXISTING", realized_pnl=100.0, position=None, mode="paper")
    bot.existing_worker = builtin
    bot.sensex_existing_worker = bot.ma_worker = bot.index_consensus_worker = None
    bot.nifty_st_arm_worker = None
    bot.sensex_workers = ()
    assert bot._algo_running_pnl() == 100.0                       # deployment excluded


def test_deployments_do_not_block_or_get_blocked_by_opposite_positions(tmp_path):
    bot = make_bot(tmp_path)
    create(bot, "QS_NIFTY")
    deployed = bot.deployments.deployed["NIFTY_QS1_EXISTING"]
    bot._restart_paused_strategy_ids.clear()
    bot.feed_safe, bot.needs_backfill, bot.operational_halted = True, False, False
    bot.store.has_unknown_execution = lambda strategy_id: False
    bot._strategy_data_degraded = lambda strategy_id: False
    holder = SimpleNamespace(strategy_id="EXISTING", position=SimpleNamespace(side="CALL"),
                             mode="paper", realized_pnl=0.0)
    bot.existing_worker = holder
    bot.sensex_existing_worker = bot.ma_worker = bot.index_consensus_worker = None
    bot.nifty_st_arm_worker, bot.sensex_workers = None, ()
    # Policy still applies between the built-in strategies...
    other = SimpleNamespace(strategy_id="SENSEX_EXISTING", position=None, mode="paper", realized_pnl=0.0)
    bot.sensex_workers = (other,)
    assert bot.check_can_enter("SENSEX_EXISTING", "PUT")[0] is False
    # ...but a deployment may take the opposite side, and vice versa.
    assert bot.check_can_enter(deployed.strategy_id, "PUT") == (True, "OK")
    deployed.strategy.position = SimpleNamespace(side="PUT")
    bot.existing_worker.position = SimpleNamespace(side="CALL")
    assert bot.check_can_enter("EXISTING", "CALL") == (True, "OK")


def test_n2_zero_lots_means_size_from_available_funds(tmp_path):
    bot = make_bot(tmp_path)
    refused = create(bot, kind="N2", name="Funds", params={"entry_lots": 0})
    assert refused["ok"] is False and "% of available funds" in refused["error"]
    result = create(bot, kind="N2", name="Funds", params={"entry_lots": 0, "funds_percent": 40})
    assert result["ok"], result
    sid = result["deployment"]["deployment"]["id"]
    worker = bot.deployments.deployed[sid]
    assert worker.trade_controls()["funds_percent"] == 40
    assert "entry_lots" not in bot.deployments.specs[sid]["params"]
    # a fixed lot count switches funds sizing off again
    bot.deployments.handle(dict(command="update", id=sid, params={"entry_lots": 2}))
    assert worker.trade_controls()["funds_percent"] == 0 and worker.trade_controls()["entry_lots"] == 2
    # and back to funds: the stale lot count is dropped so a clone keeps funds sizing
    bot.deployments.handle(dict(command="update", id=sid, params={"entry_lots": 0, "funds_percent": 25}))
    clone = bot.deployments.handle(dict(command="clone", id=sid, mode="paper"))
    copy = bot.deployments.deployed[clone["deployment"]["deployment"]["id"]]
    assert copy.trade_controls()["funds_percent"] == 25


def test_funds_sizing_example_from_the_dashboard_help():
    from quick_scalp_live.nifty_st_worker import funds_lots
    # 26k available, premium 100, lot 65 (6,500 per lot + 1% buffer, Rs 50 reserve)
    assert funds_lots(26000, 100, 100, 65) == 3
    assert funds_lots(26000, 60, 100, 65) == 2
    assert funds_lots(26000, 50, 100, 65) == 1


def test_quick_scalp_zero_lots_uses_funds_and_paper_reads_live_funds(tmp_path):
    bot = make_bot(tmp_path)
    bot.live_broker = SimpleNamespace(available_entry_funds=lambda: 26000.0)
    result = create(bot, kind="QS_NIFTY", name="QS funds", params={"entry_lots": 0, "funds_percent": 60})
    assert result["ok"], result
    worker = bot.deployments.deployed[result["deployment"]["deployment"]["id"]]
    assert worker.mode == "paper" and worker.broker is bot.paper_broker
    assert worker.runtime_funds_percent == 60
    assert worker._available_entry_funds() == 26000.0       # read-only funds, paper fills
    assert create(bot, kind="QS_NIFTY", name="bad", params={"entry_lots": 0})["ok"] is False


def test_deployment_status_reports_monitored_strikes_with_ltp_and_security_id(tmp_path):
    bot = make_bot(tmp_path)
    sid = create(bot, kind="N2", name="Mon")["deployment"]["deployment"]["id"]
    worker = bot.deployments.deployed[sid]
    worker.call = Instrument("1001", "NSE_FNO", "OPTIDX", "NIFTY-25000-CE", 25000, "CALL", NOW.date(), 65, 0.05)
    worker.put = Instrument("1002", "NSE_FNO", "OPTIDX", "NIFTY-25000-PE", 25000, "PUT", NOW.date(), 65, 0.05)
    row = bot.deployments.describe(sid, {"1001": 151.5, "1002": 98.0})
    assert row["contracts"]["CALL"] == dict(security_id="1001", symbol="NIFTY-25000-CE", strike=25000,
                                            lot_size=65, ltp=151.5)
    assert row["contracts"]["PUT"]["ltp"] == 98.0
    assert "checks" in row["index_signals"] and "option_signals" in row["index_signals"]


def test_nifty_st_3m_deployment_builds_the_3m_only_worker(tmp_path):
    from quick_scalp_live.deployment_names import auto_name
    from quick_scalp_live.nifty_st_worker import NiftySt3mWorker
    bot = make_bot(tmp_path)
    result = create(bot, "ST3_NIFTY", params=dict(entry_lots=2, target_points=9))
    assert result["ok"], result
    sid = result["deployment"]["strategy_id"]
    assert sid == "NIFTY_ST3M1_INDEX_CONSENSUS" and ID_PATTERN.match(sid)
    assert sid.endswith("_INDEX_CONSENSUS") and not sid.startswith("SENSEX_")
    worker = bot.deployments.deployed[sid]
    assert isinstance(worker, NiftySt3mWorker) and worker.index_entry_timeframes == (3,)
    assert worker.manual_paused and worker.mode == "paper"
    assert worker.strategy_name.startswith("Nifty ST 3m · 2L")
    assert auto_name("ST3_NIFTY", worker.trade_controls()).startswith("Nifty ST 3m")
    # It survives a restart as the same 3m-only worker.
    reborn = make_bot(tmp_path, bot.store)
    reborn.deployments.restore()
    assert isinstance(reborn.deployments.deployed[sid], NiftySt3mWorker)
