"""Manual Exit & Reset on a position that sold a partial and bought it back.

Found 7 Dec 2026: the partial sell was subtracted but the lots bought back were not added, so a
reset of 195 held sold only 65 and recorded all 195 as closed."""

from types import SimpleNamespace

import pytest

from quick_scalp_live.broker import PositionSyncPending
from quick_scalp_live.models import Fill, TradeResult
from quick_scalp_live.runner import TradingBot
from quick_scalp_live.store import StateStore
from test_broker import FakeRest, live_position
from test_index_consensus import NOW
from test_reentry_sl_race import reentered_worker

PARTIAL = {"correlation_id": "PARTIAL", "status": "FILLED"}


def reentered(leg_filled=0, leg_status="PENDING", earlier_stop=0):
    """130 bought at 120, 65 sold at 130, 65 bought back at 126 with its own stop LEG."""
    rest = FakeRest()
    broker, position = live_position(rest)
    sold = broker.partial_close(position, 65, "Partial", 130, "PARTIAL")
    intents = [dict(PARTIAL, broker_order_id=sold.exit_fill.order_id)]
    reentries = [{"correlation_id": "RE1-PR", "quantity": 65}]
    position.entry_price, position.remaining_quantity = 123.0, 130
    row = {"orderId": "LEG", "orderStatus": leg_status, "filledQty": leg_filled,
           "averageTradedPrice": 110.0 if leg_filled else 0.0}
    rest.by_id["LEG"] = rest.by_correlation["RE1-PRS"] = row
    position.exit_plan = {"partial_reentry": {"protective_order_id": "LEG", "quantity": 65}}
    rest.net_qty = 130 - leg_filled
    if earlier_stop:                       # a re-entry before this one, already stopped and booked
        reentries.insert(0, {"correlation_id": "RE0-PR", "quantity": earlier_stop})
        old = {"orderId": "OLD", "orderStatus": "TRADED", "filledQty": earlier_stop,
               "averageTradedPrice": 115.0}
        rest.by_id["OLD"] = rest.by_correlation["RE0-PRS"] = old
    return rest, broker, position, intents, reentries


@pytest.mark.parametrize("earlier_stop", [0, 65])
def test_reset_sells_every_held_lot_and_cancels_both_stops(earlier_stop):
    rest, broker, position, intents, reentries = reentered(earlier_stop=earlier_stop)
    result = broker.reset_close(position, "RESET-1", intents, booked_pnl=650, reentries=reentries)
    assert rest.posts[-1]["quantity"] == 130 and rest.net_qty == 0
    assert result.exit_fill.quantity == 130
    assert result.pnl == pytest.approx((130 - 123) * 130)
    assert rest.by_id["LEG"]["orderStatus"] == "CANCELLED"
    assert rest.by_id[position.protective_order_id]["orderStatus"] == "CANCELLED"


def test_reset_counts_a_reentry_stop_that_already_filled():
    rest, broker, position, intents, reentries = reentered(leg_filled=65, leg_status="TRADED")
    result = broker.reset_close(position, "RESET-1", intents, booked_pnl=650, reentries=reentries)
    assert rest.posts[-1]["quantity"] == 65 and rest.net_qty == 0
    assert result.pnl == pytest.approx((110 - 123) * 65 + (130 - 123) * 65)


def test_both_stops_are_cancelled_before_the_sell():
    rest, broker, position, intents, reentries = reentered()
    seen = []
    broker.reset_close(position, "RESET-1", intents, reentries=reentries, before_submit=lambda: seen.extend(
        rest.by_id[i]["orderStatus"] for i in ("LEG", position.protective_order_id)))
    assert seen == ["CANCELLED", "CANCELLED"]


def test_mismatched_history_refuses_without_touching_any_order():
    rest, broker, position, intents, reentries = reentered()
    posts = len(rest.posts)
    with pytest.raises(PositionSyncPending, match="nothing was changed"):
        broker.reset_close(position, "RESET-1", [], booked_pnl=650, reentries=reentries)
    assert len(rest.posts) == posts and rest.net_qty == 130
    assert rest.by_id["LEG"]["orderStatus"] == "PENDING"
    assert rest.by_id[position.protective_order_id]["orderStatus"] == "PENDING"


def test_store_lists_only_this_trades_confirmed_reentries(tmp_path):
    store = StateStore(tmp_path / "s.sqlite3")
    for corr, trade, status in (("A-PR", "T1", "FILLED"), ("B-PR", "T1", "FAILED"), ("C-PR", "T2", "FILLED")):
        store.record_intent(corr, "PARTIAL_REENTRY", {"trade_id": trade, "lots": 2},
                            strategy_id="X_INDEX_CONSENSUS", product_type="MARGIN", execution_mode="live")
        store.update_order_intent(corr, status)
    assert store.reentry_intents_for_trade("T1") == [{"correlation_id": "A-PR", "lots": 2}]


def test_dashboard_reset_passes_the_bought_back_quantity(tmp_path, monkeypatch):
    w, _ = reentered_worker(tmp_path, monkeypatch)
    position, qty, seen = w.position, w.call.lot_size, {}

    def reset_close(pos, corr, intents, before_submit=None, **kwargs):
        seen.update(kwargs)
        before_submit()
        fill = Fill("X1", corr, pos.security_id, pos.remaining_quantity, 105.0, NOW)
        return TradeResult(fill, "Manual Exit & Reset", (105.0 - pos.entry_price) * fill.quantity)

    w.mode = "live"
    w.broker = SimpleNamespace(reset_close=reset_close, verify_strategy_reset=lambda refs: None,
                               assert_flat=lambda *args: None)
    bot = object.__new__(TradingBot)
    bot.store = w.store
    monkeypatch.setattr(bot, "_all_workers", lambda: (w,), raising=False)
    monkeypatch.setattr(bot, "_save_worker_state", lambda worker: None, raising=False)
    result = bot._exit_and_reset(w.strategy_id)
    assert result["ok"], result
    assert [row["quantity"] for row in seen["reentries"]] == [qty]
    assert position.quantity == 2 * qty and w.position is None
