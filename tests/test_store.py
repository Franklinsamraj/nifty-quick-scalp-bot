from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from quick_scalp_live.models import Fill, Position, TradeResult
from quick_scalp_live.store import StateStore


IST = ZoneInfo("Asia/Kolkata")


def test_state_store_round_trips_position_and_total_quantity_pnl(tmp_path):
    store = StateStore(tmp_path / "state.sqlite3")
    opened = datetime(2026, 9, 7, 9, 51, tzinfo=IST)
    position = Position("QS260907CE", "CALL", "123", "NIFTY CALL", 23950,
                        130, 2, 120, 130, 112.35, 0.05, opened,
                        "ENTRY", "STOP", 125, entry_stage=1)
    store.record_entry(position, "paper")
    store.save_day(opened.date(), "paper", used_sides={"CALL"}, realized_pnl=0,
                   day_locked=False, position=position)
    loaded = store.load_day(opened.date(), "paper")
    assert loaded["position"].quantity == 130
    assert loaded["position"].protective_order_id == "STOP"

    fill = Fill("EXIT", "QS260907CX", "123", 130, 130,
                datetime(2026, 9, 7, 10, 2, tzinfo=IST))
    result = TradeResult(fill, "Fixed Target Hit", 1300)
    store.record_exit(position.trade_id, result)
    saved_trade = store.status()["trades"][0]
    assert saved_trade["profit_loss"] == 1300
    assert saved_trade["entry_stage"] == 1


def test_trades_keep_index_level_and_delta_at_entry_and_exit(tmp_path):
    store = StateStore(tmp_path / "state.sqlite3")
    market = {"index_price": 25310.5, "delta": 0.52}
    calls = []
    def context(strategy_id, security_id):
        calls.append((strategy_id, security_id))
        return dict(market)
    store.market_context = context
    opened = datetime(2026, 11, 17, 9, 20, tzinfo=IST)
    position = Position("QS261117CE", "CALL", "45396", "NIFTY 17 NOV 25250 CALL", 25250,
                        130, 2, 133.6, 143.6, 0, 0.05, opened, strategy_id="EXISTING")
    store.record_entry(position, "live")
    market.update(index_price=25290.0, delta=0.41)
    store.record_exit(position.trade_id, TradeResult(
        Fill("X", "QS261117CX", "45396", 130, 116.225, datetime(2026, 11, 17, 9, 22, tzinfo=IST)),
        "1M Close Below VWAP", -2258.75))
    trade = store.status(trading_date="2026-11-17")["trades"][0]
    assert (trade["entry_index_price"], trade["exit_index_price"]) == (25310.5, 25290.0)
    assert (trade["entry_delta"], trade["exit_delta"]) == (0.52, 0.41)
    assert calls == [("EXISTING", "45396"), ("EXISTING", "45396")]
    logged = store.trade_log(start="2026-11-17")[0]
    assert logged["entry_index_price"] == 25310.5 and logged["exit_delta"] == 0.41


def test_missing_or_failing_market_context_never_blocks_a_trade(tmp_path):
    store = StateStore(tmp_path / "state.sqlite3")
    def broken(strategy_id, security_id):
        raise RuntimeError("feed gone")
    store.market_context = broken
    opened = datetime(2026, 11, 17, 9, 20, tzinfo=IST)
    position = Position("T1", "PUT", "9", "PUT", 25300, 65, 1, 90, 100, 0, 0.05, opened)
    store.record_entry(position, "paper")
    store.market_context = lambda s, i: {"index_price": float("nan"), "delta": None}
    store.record_exit("T1", TradeResult(Fill("X", "T1X", "9", 65, 95, opened), "t", 325))
    trade = store.status()["trades"][0]
    assert trade["status"] == "CLOSED" and trade["profit_loss"] == 325
    assert trade["entry_index_price"] is None and trade["exit_index_price"] is None


def test_runtime_dashboard_settings_are_persisted_per_mode(tmp_path):
    store = StateStore(tmp_path / "state.sqlite3")
    values = {"lots": 2, "max_loss_per_trade": 750.0,
              "target_points": 12.0, "manual_paused": True}
    store.save_runtime_settings("paper", values)
    assert store.load_runtime_settings("paper") == values
    assert store.load_runtime_settings("live") is None


def test_today_trade_actions_expose_partial_exit_and_reentry_without_duplication(tmp_path):
    store = StateStore(tmp_path / 'state.sqlite3')
    opened = datetime.now(IST).replace(hour=9, minute=31, second=0, microsecond=0)
    position = Position(
        'N2-TRADE', 'CALL', '54062', 'NIFTY CALL', 23600,
        325, 5, 70, 0, 0, .05, opened,
        strategy_id='NIFTY_INDEX_CONSENSUS')
    store.record_entry(position, 'live')
    store.event(
        'INFO', 'PARTIAL_EXIT_FILLED', strategy_id=position.strategy_id,
        trade_id=position.trade_id, correlation_id='PARTIAL-1', side='CALL',
        quantity=130, lots=2, entry_price=70, exit_price=78,
        reason='Partial Target Hit', profit_loss=1040)
    store.record_intent(
        'ADD-1', 'POSITION_ADD', {'trade_id': position.trade_id, 'lots': 2},
        strategy_id=position.strategy_id, execution_mode='live')
    store.update_order_intent('ADD-1', 'FILLED', broker_order_id='ORDER-1')
    store.event(
        'INFO', 'POSITION_ADD_FILLED', strategy_id=position.strategy_id,
        trade_id=position.trade_id, correlation_id='ADD-1', side='CALL',
        quantity=130, lots=2, entry_price=75,
        reason='Configured-size re-entry')

    actions = store.status(trading_date=opened.date())['trade_actions']

    assert [action['trade_action'] for action in actions] == ['REENTRY', 'PARTIAL_EXIT']
    assert actions[0]['lots'] == 2 and actions[0]['entry_price'] == 75
    assert actions[1]['quantity'] == 130 and actions[1]['profit_loss'] == 1040
    assert all(action['parent_trade_id'] == position.trade_id for action in actions)


def test_clear_transient_state_backs_up_and_preserves_history_settings(tmp_path):
    store = StateStore(tmp_path / 'state.sqlite3')
    opened = datetime(2026, 10, 1, 11, 0, tzinfo=IST)
    position = Position('STALE', 'CALL', '123', 'NIFTY CALL', 25000,
                        65, 1, 100, 110, 90, .05, opened)
    store.record_entry(position, 'live')
    store.save_day(opened.date(), 'live', strategy_id='NIFTY_SUPERTREND',
                   used_sides=set(), realized_pnl=-500, day_locked=True,
                   position=position, trade_count=3,
                   extra={'manual_paused': False, 'consumed_side': 'CALL'})
    store.record_intent('PENDING', 'EXIT', {'trade_id': 'STALE'},
                        strategy_id='NIFTY_SUPERTREND', execution_mode='live')
    store.save_runtime_settings('live', {'target_points': 12}, 'NIFTY_SUPERTREND_CONTROLS')
    result = store.backup_and_clear_transient_state()
    assert result['open_trades'] == result['pending_intents'] == 1
    assert Path(result['backup']).exists()
    day = store.load_day(opened.date(), 'live', 'NIFTY_SUPERTREND')
    assert day['position'] is None and day['realized_pnl'] == -500
    assert day['trade_count'] == 3 and day['extra']['manual_paused']
    assert store.open_trade_ids('NIFTY_SUPERTREND') == []
    assert store.load_runtime_settings('live', 'NIFTY_SUPERTREND_CONTROLS') == {'target_points': 12}


def test_pnl_and_order_audit_are_separated_by_execution_mode(tmp_path):
    store = StateStore(tmp_path / "state.sqlite3")
    opened = datetime.now(tz=IST)
    for mode, trade_id, pnl in (("live", "LIVE-1", 650), ("paper", "PAPER-1", -325)):
        position = Position(trade_id, "CALL", trade_id, f"NIFTY {mode}", 25000,
                            65, 1, 100, 110, 90, 0.05, opened)
        store.record_entry(position, mode)
        fill = Fill(f"{trade_id}-X", f"{trade_id}-CX", trade_id, 65,
                    100 + pnl / 65, opened)
        store.record_exit(trade_id, TradeResult(fill, "test", pnl))
        store.record_intent(f"{trade_id}-E", "ENTRY", {"trade_id": trade_id},
                            execution_mode=mode)

    summary = store.pnl_by_mode(opened.date())
    assert summary["live"] == {"realized_pnl": 650.0, "trade_count": 1, "open_count": 0}
    assert summary["paper"] == {"realized_pnl": -325.0, "trade_count": 1, "open_count": 0}
    audit = {row["correlation_id"]: row for row in store.order_audit(opened.date())}
    assert audit["LIVE-1-E"]["execution_mode"] == "live"
    assert audit["PAPER-1-E"]["execution_mode"] == "paper"


def test_performance_analytics_reconciles_partial_parent_and_daily_curve(tmp_path):
    store = StateStore(tmp_path / "state.sqlite3")
    samples = [
        ("WIN", datetime(2026, 11, 10, 10, 0, tzinfo=IST), 1000, "live", "N2"),
        ("LOSS", datetime(2026, 11, 11, 10, 0, tzinfo=IST), -400, "live", "N2"),
        ("PAPER", datetime(2026, 11, 12, 10, 0, tzinfo=IST), 200, "paper", "N1"),
    ]
    for trade_id, opened, pnl, mode, strategy in samples:
        position = Position(trade_id, "CALL", trade_id, "NIFTY 17 NOV CALL", 25000,
                            65, 1, 100, 110, 90, .05, opened,
                            strategy_id=strategy)
        store.record_entry(position, mode)
        if trade_id == "WIN":
            partial = Fill("P", "PC", trade_id, 20, 105,
                           opened.replace(hour=10, minute=5))
            store.record_partial_exit(trade_id, 45, partial, 300)
            pnl = 700
        fill = Fill("X", "XC", trade_id, 65, 100 + pnl / 65,
                    opened.replace(hour=10, minute=30))
        store.record_exit(trade_id, TradeResult(fill, "test", pnl))

    result = store.performance_analytics(start="2026-11-10", end="2026-11-12")

    assert result["metrics"]["gross_pnl"] == 800
    assert result["metrics"]["best_day"] == 1000
    assert result["metrics"]["worst_day"] == -400
    assert result["metrics"]["trade_count"] == 3
    assert round(result["metrics"]["win_rate"], 2) == 66.67
    assert result["metrics"]["profit_factor"] == 3
    assert result["metrics"]["average_win"] == 600
    assert result["metrics"]["average_loss"] == -400
    assert result["metrics"]["maximum_drawdown"] == 400
    assert result["daily"][-1]["cumulative"] == sum(day["pnl"] for day in result["daily"])
    assert store.performance_analytics(execution_mode="live")["metrics"]["trade_count"] == 2


def test_trade_log_filters_by_date_and_mode(tmp_path):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from quick_scalp_live.models import Position
    from quick_scalp_live.store import StateStore
    store = StateStore(tmp_path / "s.sqlite3")
    ist = ZoneInfo("Asia/Kolkata")
    for trade_id, day, mode in (("A", 10, "live"), ("B", 11, "paper"), ("C", 12, "live")):
        pos = Position(trade_id, "CALL", "1", "NIFTY CE", 25000, 65, 1, 100, 110, 90, 0.05,
                       datetime(2026, 11, day, 10, 0, tzinfo=ist), strategy_id="NIFTY_N21_INDEX_CONSENSUS")
        store.record_entry(pos, mode)
    assert [t["trade_id"] for t in store.trade_log()] == ["C", "B", "A"]
    assert [t["trade_id"] for t in store.trade_log(execution_mode="live")] == ["C", "A"]
    assert [t["trade_id"] for t in store.trade_log(start="2026-11-11", end="2026-11-11")] == ["B"]
    import pytest
    with pytest.raises(ValueError):
        store.trade_log(execution_mode="demo")
