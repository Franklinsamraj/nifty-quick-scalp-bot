"""7 Dec 2026, N249: an SL that already had the right size ("Nothing To Modify") left a pending mark
that refused every later exit. Exits now settle such marks with Dhan and sell what is left."""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from quick_scalp_live import broker as broker_module
from quick_scalp_live.broker import DhanLiveBroker, PositionSyncPending
from quick_scalp_live.marketdata import DhanApiError
from quick_scalp_live.models import Fill, Position, TradeResult
from quick_scalp_live.store import StateStore
from test_broker import IST, FakeRest, live_position


class StrictRest(FakeRest):
    """Dhan refuses a modification that changes nothing."""

    def request(self, method, path, *, payload=None, **kwargs):
        if method == "PUT":
            row = self.by_id[path.rsplit("/", 1)[1]]
            if (row.get("quantity"), row.get("triggerPrice")) == (payload["quantity"], payload["triggerPrice"]):
                raise DhanApiError("Dhan PUT returned 400: Nothing To Modify")
        return super().request(method, path, payload=payload, **kwargs)


def reentered(rest):
    """2 lots; 1 sold at the target (the SL now covers 1), then 1 lot bought back."""
    broker, position = live_position(rest)
    broker.partial_close(position, 65, "Target", 130, "P1")
    rest.net_qty += 65
    position.remaining_quantity = 130
    return broker, position


def test_second_target_after_a_reentry_books_again():
    rest = StrictRest()
    broker, position = reentered(rest)
    puts = len(rest.puts)
    result = broker.partial_close(position, 65, "Target", 130, "P2")
    assert result.exit_fill.quantity == 65 and position.remaining_quantity == rest.net_qty == 65
    assert position.execution_pending is None and len(rest.puts) == puts


def test_full_exit_works_with_the_mark_n249_was_stuck_on():
    rest = StrictRest()
    broker, position = reentered(rest)
    position.execution_pending = "SL resize outcome unknown; reconcile before partial exit"
    result = broker.close(position, "Dashboard Emergency Exit", 130, "X")
    assert result.exit_fill.quantity == rest.posts[-1]["quantity"] == 130
    assert rest.net_qty == 0 and position.execution_pending is None
    assert rest.by_id[position.protective_order_id]["orderStatus"] == "CANCELLED"


def test_stop_that_covered_only_some_lots_is_counted_and_the_rest_sold():
    rest = StrictRest()
    broker, position = reentered(rest)
    rest.by_id[position.protective_order_id].update(
        orderStatus="TRADED", filledQty=65, averageTradedPrice=110.0)
    rest.net_qty = 65
    result = broker.close(position, "Exit", 130, "X")
    assert rest.posts[-1]["quantity"] == 65 and rest.net_qty == 0
    assert result.exit_fill.quantity == 130 and result.exit_fill.average_price == pytest.approx(120)


def test_unconfirmed_partial_that_did_fill_is_counted_and_not_sold_twice():
    rest = StrictRest()
    broker, position = live_position(rest)
    position.execution_pending = "Partial exit P-1 requires broker reconciliation"
    rest.by_correlation["P-1"] = rest.by_id["LATE"] = {
        "orderId": "LATE", "orderStatus": "TRADED", "filledQty": 65, "averageTradedPrice": 125.0}
    rest.net_qty = 65
    result = broker.close(position, "Exit", 130, "X")
    assert rest.posts[-1]["quantity"] == 65 and rest.net_qty == 0
    assert result.exit_fill.average_price == pytest.approx(127.5)


def test_an_unlisted_sell_blocks_only_until_it_is_clearly_missing(monkeypatch):
    rest = StrictRest()
    broker, position = live_position(rest)
    clock = [100.0]
    monkeypatch.setattr(broker_module, "time_module", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s)))
    position.execution_pending = "Exit X-0 outcome requires reconciliation before replacement protection or another sell"
    with pytest.raises(PositionSyncPending):
        broker.close(position, "Exit", 130, "X-1")
    assert len(rest.posts) == 2                                          # nothing sold yet
    clock[0] += broker_module.MISSING_ORDER_SECONDS
    assert broker.close(position, "Exit", 130, "X-2").exit_fill.quantity == 130


def test_partly_filled_exit_is_finished_by_the_next_attempt(monkeypatch):
    rest = StrictRest()
    broker, position = live_position(rest)
    real = broker._place_and_wait

    def partly(payload):
        rest.net_qty -= 65
        rest.by_correlation[payload["correlationId"]] = {
            "orderId": "PART", "orderStatus": "CANCELLED", "filledQty": 65, "averageTradedPrice": 126.0}
        raise broker_module.BrokerError("partial fill")

    monkeypatch.setattr(broker, "_place_and_wait", partly)
    with pytest.raises(PositionSyncPending):
        broker.close(position, "Exit", 130, "X-1")
    assert "X-1" in position.execution_pending
    monkeypatch.setattr(broker, "_place_and_wait", real)
    result = broker.close(position, "Exit", 130, "X-2")
    assert rest.posts[-1]["quantity"] == 65 and rest.net_qty == 0
    assert result.exit_fill.average_price == pytest.approx(128)


# ------------------------------------------------------------------ sold by hand in Dhan
OPENED = datetime(2026, 12, 7, 11, 30, 6, tzinfo=IST)


def hand_sold(monkeypatch, *, orders, stop="CANCELLED", others=(), net=0):
    position = Position("T1", "PUT", "42755", "PUT", 25800, 195, 3, 111.53889, 115.05, 75.95, .05, OPENED,
                        protective_order_id="SL", product_type="MARGIN",
                        execution_pending="SL resize outcome unknown; reconcile before partial exit")
    stop_row = {"orderId": "SL", "orderStatus": stop, "filledQty": 0}
    calls = []

    def request(method, path, **kwargs):
        calls.append((method, path))
        if method == "DELETE":
            stop_row["orderStatus"] = "CANCELLED"
        return dict(stop_row)

    broker = DhanLiveBroker(SimpleNamespace(request=request))
    broker.tracked_positions = lambda: [position, *others]
    monkeypatch.setattr(broker, "_entry_snapshot_thread", object())
    monkeypatch.setattr(broker, "account_snapshot", lambda: {
        "positions": [{"securityId": "42755", "productType": "MARGIN", "netQty": net}], "orders": orders})
    return broker, position, calls


def order(side="SELL", quantity=195, price=105.35, minutes=64, correlation="NA", status="TRADED"):
    stamp = (OPENED + timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")
    return {"orderId": f"{side}{minutes}{quantity}", "correlationId": correlation, "orderStatus": status,
            "transactionType": side, "securityId": "42755", "productType": "MARGIN",
            "filledQty": quantity if status == "TRADED" else 0, "averageTradedPrice": price, "updateTime": stamp}


def test_manual_exit_is_booked_at_its_real_price(monkeypatch):
    rows = [order(), order(status="REJECTED", minutes=63), order(minutes=21, quantity=130, correlation="MAC-P")]
    broker, position, calls = hand_sold(monkeypatch, orders=rows)
    result = broker.reconcile(position)
    assert result.reason == "Manual exit in Dhan" and result.exit_fill.quantity == 195
    assert result.exit_fill.average_price == pytest.approx(105.35)
    assert not any(method == "DELETE" for method, _ in calls)


def test_manual_exit_cancels_a_leftover_stop(monkeypatch):
    broker, position, calls = hand_sold(monkeypatch, orders=[order()], stop="PENDING")
    assert broker.reconcile(position) is not None
    assert ("DELETE", "/orders/SL") in calls


@pytest.mark.parametrize("orders", [
    [order(quantity=130)],                                   # not the whole position
    [order(minutes=-5)],                                     # before this trade
    [order(), order("BUY", minutes=70)],                     # a hand-placed buy too
    [order(correlation="OTHER-X")],                          # placed by a strategy
])
def test_unclear_manual_exits_are_not_guessed(monkeypatch, orders):
    broker, position, _ = hand_sold(monkeypatch, orders=orders)
    with pytest.raises(PositionSyncPending):
        broker.reconcile(position)


def test_manual_exit_is_not_assumed_while_dhan_holds_quantity_or_another_strategy_does(monkeypatch):
    broker, position, _ = hand_sold(monkeypatch, orders=[order()], net=195)
    with pytest.raises(PositionSyncPending):
        broker.reconcile(position)
    other = Position("T2", "PUT", "42755", "PUT", 25800, 65, 1, 100, 110, 90, .05, OPENED, product_type="MARGIN")
    broker, position, _ = hand_sold(monkeypatch, orders=[order()], others=[other])
    with pytest.raises(PositionSyncPending):
        broker.reconcile(position)


def test_closing_the_trade_settles_its_uncertain_exit_so_entries_resume(tmp_path):
    store = StateStore(tmp_path / "s.sqlite3")
    position = Position("T1", "PUT", "1", "PUT", 25800, 65, 1, 100, 110, 90, .05, OPENED, strategy_id="S")
    store.record_entry(position, "live")
    store.record_intent("P-1", "PARTIAL_EXIT", {"trade_id": "T1"}, strategy_id="S",
                        product_type="MARGIN", execution_mode="live")
    store.update_order_intent("P-1", "RECONCILIATION_REQUIRED", reason="Nothing To Modify")
    assert store.has_unknown_execution("S")
    store.record_exit("T1", TradeResult(Fill("X", "X", "1", 65, 105, OPENED), "Manual exit in Dhan", 325))
    assert not store.has_unknown_execution("S")
