"""Dashboard Reconcile: settle a stuck live position against fresh Dhan data, without buying or selling."""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from quick_scalp_live.broker import IST, DhanLiveBroker, PositionSyncPending
from quick_scalp_live.models import Position
from quick_scalp_live.runner import TradingBot
from test_index_consensus import NOW, worker_with_signals

OPENED = datetime(2026, 12, 7, 11, 30, tzinfo=IST)
MARK = "SL resize outcome unknown; reconcile before partial exit"


def order(order_id, quantity, *, reference="NA", side="SELL", status="TRADED", price=105.0, minutes=30, size=None):
    return {"orderId": order_id, "correlationId": reference, "orderStatus": status, "transactionType": side,
            "securityId": "42755", "productType": "MARGIN", "filledQty": quantity, "quantity": size or quantity,
            "averageTradedPrice": price if quantity else 0,
            "updateTime": (OPENED + timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")}


def stop(quantity=195, order_id="SL", reference="T1S"):
    return order(order_id, 0, reference=reference, status="PENDING", size=quantity)


class Rest:
    """Any order other than a cancellation fails the test."""

    def __init__(self, net, orders):
        self.net, self.rows, self.deleted = net, {row["orderId"]: row for row in orders}, []

    def orders(self):
        return [dict(row) for row in self.rows.values()]

    def positions(self):
        return [{"securityId": "42755", "productType": "MARGIN", "netQty": self.net},
                {"securityId": "42755", "productType": "INTRADAY", "netQty": 999}]

    def request(self, method, path, **kwargs):
        order_id = path.rsplit("/", 1)[1]
        assert method in ("GET", "DELETE"), (method, path)
        if method == "DELETE":
            self.deleted.append(order_id)
            self.rows[order_id]["orderStatus"] = "CANCELLED"
        return dict(self.rows[order_id])


def setup(net, orders, *, mark=MARK, others=()):
    position = Position("T1", "PUT", "42755", "PUT", 25800, 195, 3, 111.0, 120.0, 81.0, .05, OPENED,
                        protective_order_id="SL", product_type="MARGIN", execution_pending=mark)
    rest = Rest(net, orders)
    broker = DhanLiveBroker(rest)
    broker.tracked_positions = lambda: [position, *others]
    return broker, position, rest


def test_matching_position_is_unblocked_only_when_applied():
    broker, position, rest = setup(195, [stop()])
    assert broker.manual_reconcile(position, [], [])["action"] == "clear_mark"
    assert position.execution_pending == MARK                                 # the check changes nothing
    outcome = broker.manual_reconcile(position, [], [], apply=True)
    assert outcome["stop_quantity"] == 195 and position.execution_pending is None and rest.deleted == []


def test_the_exit_plans_own_pending_sell_is_cleared_too():
    broker, position, _ = setup(195, [stop()], mark=None)
    position.exit_plan = {"pending": {"kind": "target", "before": 195, "quantity": 195}}
    assert broker.manual_reconcile(position, [], [])["action"] == "clear_mark" and position.exit_plan["pending"]
    broker.manual_reconcile(position, [], [], apply=True)
    assert position.exit_plan["pending"] is None


def test_a_healthy_position_has_nothing_to_settle():
    broker, position, _ = setup(195, [stop()], mark=None)
    assert broker.manual_reconcile(position, [], [], apply=True)["action"] == "in_sync"


def test_sells_by_stop_and_by_hand_are_booked_together_and_the_leftover_stop_is_cancelled():
    rows = [order("SL", 65, reference="T1S", price=90.0), order("H1", 130, price=105.0),
            stop(130, "LEG", "R-PRS"), order("OLD", 65, minutes=-10)]
    broker, position, rest = setup(0, rows)
    position.exit_plan = {"partial_reentry": {"protective_order_id": "LEG"}}
    reentries = [{"correlation_id": "R-PR", "quantity": 130}]
    outcome = broker.manual_reconcile(position, [], reentries)
    assert outcome["action"] == "book_exit" and rest.deleted == [] and position.execution_pending
    result = broker.manual_reconcile(position, [], reentries, apply=True)["result"]
    assert rest.deleted == ["LEG"] and position.execution_pending is None
    assert result.exit_fill.quantity == 195 and result.exit_fill.average_price == pytest.approx(100.0)
    assert result.pnl == pytest.approx((100 - 111) * 195)


def test_a_sell_already_in_the_pnl_is_not_counted_again():
    rows = [order("P", 65, reference="MAC-P", price=130.0), order("H1", 130, price=105.0)]
    broker, position, _ = setup(0, rows)
    position.remaining_quantity = 130
    booked = [{"correlation_id": "MAC-P", "status": "FILLED", "broker_order_id": "P"}]
    assert broker.manual_reconcile(position, booked, [])["exit_price"] == pytest.approx(105.0)


def test_an_unconfirmed_exit_that_filled_is_booked():
    broker, position, _ = setup(0, [order("X", 195, reference="MAC-X", price=104.0)],
                                mark="Reset exit MAC-X requires reconciliation")
    intents = [{"correlation_id": "MAC-X", "status": "UNKNOWN", "created_at": OPENED.isoformat()}]
    assert broker.manual_reconcile(position, intents, [])["exit_price"] == pytest.approx(104.0)


OTHER = Position("T2", "PUT", "42755", "PUT", 25800, 65, 1, 100, 110, 90, .05, OPENED, product_type="MARGIN")


@pytest.mark.parametrize("net,orders,others,why", [
    (130, [stop(), order("H1", 65)], (), "bot has 195, Dhan has 130"),           # part sold by hand
    (325, [stop()], (), "bot has 195, Dhan has 325"),                            # more than the bot knows
    (0, [], (), "bot has 195, Dhan has 0"),                                      # flat, but no sell found
    (195, [stop(), order("X", 0, status="PENDING", size=195)], (), "still open"),
    (0, [order("H1", 195), order("B1", 65, side="BUY")], (), "hand-placed BUY"),
    (65, [order("H1", 195)], (OTHER,), "Another strategy"),
])
def test_anything_unclear_is_refused_and_changes_nothing(net, orders, others, why):
    broker, position, rest = setup(net, orders, others=others)
    with pytest.raises(PositionSyncPending, match=why):
        broker.manual_reconcile(position, [], [], apply=True)
    assert position.execution_pending == MARK and rest.deleted == []


def test_a_sell_sent_moments_ago_must_be_listed_first():
    broker, position, _ = setup(195, [stop()])
    intent = {"correlation_id": "X-1", "status": "UNKNOWN", "created_at": datetime.now(IST).isoformat()}
    with pytest.raises(PositionSyncPending, match="10 seconds"):
        broker.manual_reconcile(position, [intent], [], apply=True)
    intent["created_at"] = (datetime.now(IST) - timedelta(seconds=30)).isoformat()
    assert broker.manual_reconcile(position, [intent], [], apply=True)["action"] == "clear_mark"


# ------------------------------------------------------------------ the dashboard command
def bot_with_position(tmp_path, monkeypatch, *, net_lots, sold):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.update_trade_controls({"entry_lots": 2})
    w.enter("CALL", NOW, 100)
    position, quantity = w.position, 2 * w.call.lot_size
    position.execution_pending = MARK
    row = order("H1", quantity, price=108.0)
    row.update(securityId=position.security_id, productType=position.product_type,
               updateTime=(position.opened_at + timedelta(minutes=5)).isoformat())
    rest = Rest(0, [row] if sold else [])
    rest.positions = lambda: [{"securityId": position.security_id, "productType": position.product_type,
                               "netQty": net_lots * w.call.lot_size}]
    w.mode, w.broker = "live", DhanLiveBroker(rest)
    w.store.record_intent("P-1", "PARTIAL_EXIT", {"trade_id": position.trade_id}, strategy_id=w.strategy_id,
                          product_type=position.product_type, execution_mode="live")
    w.store.update_order_intent("P-1", "RECONCILIATION_REQUIRED")
    with w.store._connect() as db:
        db.execute("UPDATE order_intents SET created_at=? WHERE correlation_id='P-1'", (OPENED.isoformat(),))
    bot = object.__new__(TradingBot)
    bot.store = w.store
    monkeypatch.setattr(bot, "_all_workers", lambda: (w,), raising=False)
    monkeypatch.setattr(bot, "_save_worker_state", lambda worker: worker.save_day(), raising=False)
    return bot, w, position


def test_command_unblocks_the_strategy(tmp_path, monkeypatch):
    bot, w, position = bot_with_position(tmp_path, monkeypatch, net_lots=2, sold=False)
    preview = bot._reconcile_position(w.strategy_id, position.trade_id, False)
    assert preview["ok"] and preview["can_apply"] and position.execution_pending == MARK
    assert w.store.has_unknown_execution(w.strategy_id)
    applied = bot._reconcile_position(w.strategy_id, position.trade_id, True)
    assert applied["ok"] and not applied["can_apply"] and w.position is position
    assert position.execution_pending is None and not w.store.has_unknown_execution(w.strategy_id)


def test_command_books_a_hand_exit_once(tmp_path, monkeypatch):
    bot, w, position = bot_with_position(tmp_path, monkeypatch, net_lots=0, sold=True)
    assert bot._reconcile_position(w.strategy_id, position.trade_id, False)["can_apply"]
    assert w.position is position
    assert bot._reconcile_position(w.strategy_id, position.trade_id, True)["ok"]
    assert w.position is None
    assert w.store.booked_trade_pnl(position.trade_id) == pytest.approx(
        (108 - position.entry_price) * 2 * w.call.lot_size)
    assert bot._reconcile_position(w.strategy_id, position.trade_id, True)["status_code"] == 409


def test_command_refuses_a_stale_click_paper_and_zerodha(tmp_path, monkeypatch):
    bot, w, position = bot_with_position(tmp_path, monkeypatch, net_lots=2, sold=False)
    assert bot._reconcile_position(w.strategy_id, "OTHER", True)["status_code"] == 409
    position.execution_broker = "zerodha"
    assert bot._reconcile_position(w.strategy_id, position.trade_id, True)["status_code"] == 422
    position.execution_broker, w.mode = "dhan", "paper"
    assert bot._reconcile_position(w.strategy_id, position.trade_id, True)["status_code"] == 409
    assert position.execution_pending == MARK
