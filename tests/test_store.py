from datetime import datetime
from zoneinfo import ZoneInfo

from quick_scalp_live.models import Fill, Position, TradeResult
from quick_scalp_live.store import StateStore


IST = ZoneInfo("Asia/Kolkata")


def test_state_store_round_trips_position_and_total_quantity_pnl(tmp_path):
    store = StateStore(tmp_path / "state.sqlite3")
    opened = datetime(2026, 9, 7, 9, 51, tzinfo=IST)
    position = Position("QS260907CE", "CALL", "123", "NIFTY CALL", 23950,
                        130, 2, 120, 130, 112.35, 0.05, opened,
                        "ENTRY", "STOP", 125)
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
    assert store.status()["trades"][0]["profit_loss"] == 1300


def test_runtime_dashboard_settings_are_persisted_per_mode(tmp_path):
    store = StateStore(tmp_path / "state.sqlite3")
    values = {"lots": 2, "max_loss_per_trade": 750.0,
              "target_points": 12.0, "manual_paused": True}
    store.save_runtime_settings("paper", values)
    assert store.load_runtime_settings("paper") == values
    assert store.load_runtime_settings("live") is None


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
