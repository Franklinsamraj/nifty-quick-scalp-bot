"""Generated deployment names, the settings snapshot on each trade, the move reference and
parked built-ins (1 Dec 2026)."""
import json
from datetime import date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from quick_scalp_live.deployment_names import auto_name, unique_name
from quick_scalp_live.deployments import AUTO_NAMES_FLAG, MAX_LIVE_ACTIVE
from quick_scalp_live.models import Fill, Position, TradeResult
from quick_scalp_live.runner import TradingBot
from quick_scalp_live.store import StateStore
from test_deployments import NOW, create, make_bot

IST = ZoneInfo("Asia/Kolkata")
N223 = dict(entry_lots=3, funds_percent=0, target_points=0, target_percent=0, sl_points=0,
            exit_rule="INDEX_ST_5M", partial_exit_lots=0, retrace_points=0, retrace_percent=0,
            exit_ladder=[dict(trigger="points", value=10, qty="lots", amount=3)],
            strike_mode="ATM", call_strike_offset=3, put_strike_offset=3)


def test_names_describe_what_the_deployment_trades():
    # The live deployment that was called "Nifty ST 15pts T1 5m Trailing" but booked +10.
    assert auto_name("N2", N223) == "Nifty ST · 3L · ITM3 · T +10 all · trail 5m · no SL"
    sensex = dict(N223, strike_mode="PREMIUM", target_premium=250, exit_rule="INDEX_ST_3M",
                  exit_ladder=[dict(trigger="points", value=30, qty="lots", amount=3)])
    assert auto_name("ST_SENSEX", sensex) == "Sensex ST · 3L · ₹250 · T +30 all · trail 3m · no SL"
    runner = dict(N223, call_strike_offset=0, put_strike_offset=0, exit_rule="INDEX_ST_ADAPTIVE_15M",
                  sl_points=15, exit_ladder=[dict(trigger="points", value=10, qty="lots", amount=2),
                                             dict(trigger="points", value=20, qty="lots", amount=1)])
    assert auto_name("N2", runner) == "Nifty ST · 3L · T1 +10 ×2 · T2 +20 ×1 · trail 15m-adaptive · SL 15"
    funds = dict(N223, funds_percent=50, retrace_points=25)
    # Funds sizing has no fixed lot count, so a level names its lots rather than "all".
    assert auto_name("N2", funds) == "Nifty ST · 50% funds · ITM3 · T +10 ×3 · trail 5m · retrace 25 · no SL"
    qs = dict(entry_lots=1, target_points=10, sl_points=20, trailing_mode="VWAP_1M", exit_ladder=[],
              st_exit_rule="OFF", strike_premium_min=200, strike_premium_max=400, strike_rank="VOLUME")
    assert auto_name("QS_NIFTY", qs) == "Nifty QS · 1L · ₹200-400 · T +10 · trail VWAP 1m · SL 20"


def test_names_stay_unique_within_a_book():
    assert unique_name("Nifty ST · 3L", []) == "Nifty ST · 3L"
    assert unique_name("Nifty ST · 3L", ["Nifty ST · 3L"]) == "Nifty ST · 3L #2"
    assert unique_name("Nifty ST · 3L", ["Nifty ST · 3L", "Nifty ST · 3L #2"]) == "Nifty ST · 3L #3"


def test_a_copy_in_the_same_book_gets_a_number_and_the_live_cap_is_five(tmp_path):
    bot = make_bot(tmp_path)
    create(bot, "N2", params=dict(entry_lots=2))
    sid = "NIFTY_N21_INDEX_CONSENSUS"
    copy = bot.deployments.handle(dict(command="clone", id=sid, mode="paper"))
    assert copy["ok"], copy
    names = [spec["name"] for spec in bot.deployments.specs.values()]
    assert names[1] == names[0] + " #2"
    assert MAX_LIVE_ACTIVE == 5


def test_typed_names_are_replaced_once_with_history_kept(tmp_path):
    store = StateStore(tmp_path / "state.sqlite3")
    bot = make_bot(tmp_path, store)
    create(bot, "N2", params=dict(entry_lots=3))
    registry = store.load_runtime_settings("system", "DEPLOYMENTS")
    registry["items"][0]["name"] = "Nifty ST 15pts T1 5m Trailing"      # a typed name from before
    registry.pop(AUTO_NAMES_FLAG, None)
    store.save_runtime_settings("system", registry, "DEPLOYMENTS")

    reborn = make_bot(tmp_path, StateStore(tmp_path / "state.sqlite3"))
    reborn.deployments.restore()
    spec = reborn.deployments.specs["NIFTY_N21_INDEX_CONSENSUS"]
    assert spec["name"].startswith("Nifty ST · 3L")
    assert spec["previous_names"][0]["name"] == "Nifty ST 15pts T1 5m Trailing"
    saved = reborn.store.load_runtime_settings("system", "DEPLOYMENTS")
    assert saved[AUTO_NAMES_FLAG] is True
    # A later typed name (from an old client) is not re-migrated on the next start.
    saved["items"][0]["name"] = "Something else"
    reborn.store.save_runtime_settings("system", saved, "DEPLOYMENTS")
    again = make_bot(tmp_path, StateStore(tmp_path / "state.sqlite3"))
    again.deployments.restore()
    assert again.deployments.specs["NIFTY_N21_INDEX_CONSENSUS"]["name"] == "Something else"


def test_days_to_expiry_from_the_option_symbol():
    assert StateStore.days_to_expiry("NIFTY 01 DEC 26100 PUT", "2026-12-01") == 0
    assert StateStore.days_to_expiry("SENSEX 03 DEC 84100 PUT", "2026-12-01") == 2
    assert StateStore.days_to_expiry("NIFTY 05 JAN 26000 CALL", "2026-12-30") == 6
    assert StateStore.days_to_expiry("NIFTY-Dec2026-25900-CE", "2026-12-01") is None


def _trade(store, trade_id, symbol, day, entry, high, low=None, strategy_id="NIFTY_N21_INDEX_CONSENSUS"):
    opened = datetime.fromisoformat(f"{day}T10:00:00+05:30")
    position = Position(trade_id=trade_id, side="CALL", security_id="1", symbol=symbol, strike=26000,
                        quantity=65, lots=1, entry_price=entry, target_price=0, hard_stop_price=0,
                        tick_size=0.05, opened_at=opened, strategy_id=strategy_id)
    store.record_entry(position, "live")
    if low is not None:
        store.price_extremes = lambda tid: {"low": low, "high": high}
    fill = Fill("o", "c", "1", 65, entry + 1, opened.replace(minute=20), strategy_id=strategy_id)
    store.record_exit(trade_id, TradeResult(fill, "Ladder T1 Target", 65.0, strategy_id=strategy_id), high)
    store.price_extremes = None


def test_move_reference_groups_the_best_move_by_days_to_expiry(tmp_path):
    store = StateStore(tmp_path / "s.sqlite3")
    _trade(store, "a", "NIFTY 01 DEC 26000 CALL", "2026-12-01", 100, 115)     # expiry day: +15
    _trade(store, "b", "NIFTY 01 DEC 26000 CALL", "2026-12-01", 100, 112)     # expiry day: +12
    _trade(store, "c", "NIFTY 08 DEC 26000 CALL", "2026-12-01", 200, 206)     # 7 days: +6
    _trade(store, "d", "SENSEX 03 DEC 84000 CALL", "2026-12-01", 300, 340,
           strategy_id="SENSEX_ST2_INDEX_CONSENSUS")                         # another index
    _trade(store, "e", "NIFTY 01 DEC 26000 CALL", "2026-12-01", 100, 130, strategy_id="NIFTY_QS3_EXISTING")
    ref = store.move_reference(index="NIFTY", family="ST", days=30, today=date(2026, 12, 2))
    buckets = {b["key"]: b for b in ref["buckets"]}
    assert ref["legs"] == 3
    assert buckets["0"]["legs"] == 2 and buckets["0"]["moves"] == [12.0, 15.0]
    assert buckets["0"]["median_move"] == 13.5 and buckets["0"]["median_premium"] == 100
    assert buckets["4+"]["moves"] == [6.0]
    qs = store.move_reference(index="NIFTY", family="QS", days=30, today=date(2026, 12, 2))
    assert qs["legs"] == 1 and qs["buckets"][0]["moves"] == [30.0]


def test_each_trade_keeps_its_settings_and_its_lowest_price(tmp_path):
    store = StateStore(tmp_path / "s.sqlite3")
    store.entry_config = lambda sid: {"name": "Nifty ST · 3L · T +10 all", "type": "N2", "mode": "live",
                                      "controls": {"entry_lots": 3, "exit_ladder": N223["exit_ladder"]}}
    _trade(store, "t1", "NIFTY 01 DEC 26000 CALL", "2026-12-01", 150, 162, low=131.5)
    row = store.trade("t1")
    config = json.loads(row["entry_config_json"])
    assert config["name"] == "Nifty ST · 3L · T +10 all" and config["controls"]["entry_lots"] == 3
    assert row["lowest_price"] == 131.5
    # No extremes provider: the low falls back to the entry or exit, whichever is lower.
    store.entry_config = lambda sid: (_ for _ in ()).throw(RuntimeError("boom"))   # never blocks a trade
    _trade(store, "t2", "NIFTY 01 DEC 26000 CALL", "2026-12-01", 150, 152)
    assert store.trade("t2")["lowest_price"] == 150 and store.trade("t2")["entry_config_json"] in (None, '{"lots":1}')


def _parking_bot(tmp_path):
    bot = object.__new__(TradingBot)
    bot.store = StateStore(tmp_path / "s.sqlite3")
    worker = SimpleNamespace(strategy_id="EXISTING", manual_paused=False, position=None)
    bot._all_workers = lambda: (worker,)
    bot._restart_paused_strategy_ids = set()
    bot._save_worker_state = lambda w: None
    return bot, worker


def test_built_ins_are_parked_by_default_and_can_come_back_paused(tmp_path):
    bot, worker = _parking_bot(tmp_path)
    bot._parked_builtins = bot._load_parked_builtins()
    assert bot._parked_builtins == {"EXISTING", "SENSEX_EXISTING", "NIFTY_INDEX_CONSENSUS"}
    # The choice is saved: a later start reads it instead of parking again.
    assert bot.store.load_runtime_settings("system", "PARKED_BUILTINS")["parked"] == sorted(bot._parked_builtins)
    result = bot._set_builtin_parked("EXISTING", False)
    assert result["ok"] and "EXISTING" not in bot._parked_builtins
    assert worker.manual_paused is True and "EXISTING" in bot._restart_paused_strategy_ids
    assert bot._load_parked_builtins() == {"SENSEX_EXISTING", "NIFTY_INDEX_CONSENSUS"}
    assert bot._set_builtin_parked("NIFTY_QS1_EXISTING", True)["ok"] is False   # deployments retire instead


def test_a_parked_built_in_takes_no_entries(tmp_path):
    bot = make_bot(tmp_path)
    bot.feed_safe, bot.needs_backfill, bot.operational_halted = True, False, False
    bot.store.has_unknown_execution = lambda strategy_id: False
    bot._strategy_data_degraded = lambda strategy_id: False
    bot.existing_worker = SimpleNamespace(strategy_id="EXISTING", position=None, mode="paper", realized_pnl=0.0)
    bot.sensex_existing_worker = bot.ma_worker = bot.index_consensus_worker = None
    bot.nifty_st_arm_worker, bot.sensex_workers = None, ()
    bot._parked_builtins = {"EXISTING"}
    assert bot.check_can_enter("EXISTING", "CALL") == (False, "BUILTIN_PARKED")
    bot._parked_builtins = set()
    assert bot.check_can_enter("EXISTING", "CALL") == (True, "OK")
