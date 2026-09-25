from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from quick_scalp_live.broker import DhanLiveBroker, PositionSyncPending, _protective_limit_price
from quick_scalp_live.models import EntrySignal, Instrument
from quick_scalp_live.strategy import RiskManager


IST = ZoneInfo("Asia/Kolkata")


class FakeRest:
    client_id = "1100000000"

    def __init__(self):
        self.posts = []
        self.by_correlation = {}
        self.by_id = {}
        self.net_qty = 0
        self.buy_avg = 0.0
        self.sell_avg = 0.0

    def positions(self):
        if self.net_qty == 0 and not self.buy_avg:
            return []
        return [{"securityId": "123", "productType": "INTRADAY",
                 "netQty": self.net_qty, "buyAvg": self.buy_avg,
                 "sellAvg": self.sell_avg}]

    def request(self, method, path, *, payload=None, retry_safe=True, allow_404=False):
        del retry_safe
        if method == "GET" and path.startswith("/orders/external/"):
            key = path.rsplit("/", 1)[1]
            return self.by_correlation.get(key)
        if method == "GET" and path.startswith("/orders/"):
            return self.by_id[path.rsplit("/", 1)[1]]
        if method == "POST" and path == "/orders":
            self.posts.append(payload.copy())
            order_id = f"O{len(self.posts)}"
            if payload["transactionType"] == "BUY":
                row = {"orderId": order_id, "orderStatus": "TRADED",
                       "filledQty": payload["quantity"], "averageTradedPrice": 120.0}
                self.net_qty = payload["quantity"]
                self.buy_avg = 120.0
            elif payload["orderType"] == "STOP_LOSS":
                row = {"orderId": order_id, "orderStatus": "PENDING",
                       "filledQty": 0, "averageTradedPrice": 0.0}
            else:
                row = {"orderId": order_id, "orderStatus": "TRADED",
                       "filledQty": payload["quantity"], "averageTradedPrice": 130.0}
                self.net_qty -= payload["quantity"]
                self.sell_avg = 130.0
            self.by_id[order_id] = row
            self.by_correlation[payload["correlationId"]] = row
            return {"orderId": order_id, "orderStatus": row["orderStatus"]}
        if method == "DELETE" and path.startswith("/orders/"):
            order_id = path.rsplit("/", 1)[1]
            self.by_id[order_id]["orderStatus"] = "CANCELLED"
            return {"orderId": order_id, "orderStatus": "CANCELLED"}
        if method == "PUT" and path.startswith("/orders/"):
            order_id = path.rsplit("/", 1)[1]
            self.by_id[order_id].update(
                quantity=payload["quantity"], price=payload["price"],
                triggerPrice=payload["triggerPrice"], orderStatus="PENDING")
            return {"orderId": order_id, "orderStatus": "PENDING"}
        raise AssertionError((method, path, payload, allow_404))


class SharedContractRest(FakeRest):
    def request(self, method, path, *, payload=None, retry_safe=True, allow_404=False):
        before = self.net_qty
        result = super().request(method, path, payload=payload,
                                 retry_safe=retry_safe, allow_404=allow_404)
        if method == "POST" and path == "/orders" and payload["transactionType"] == "BUY":
            self.net_qty = before + payload["quantity"]
        return result


def test_shared_contract_exits_only_own_quantity_and_reconciles_own_stop():
    rest = SharedContractRest()
    broker = DhanLiveBroker(rest)
    instrument = Instrument("123", "NSE_FNO", "OPTIDX", "NIFTY CALL",
                            23950, "CALL", datetime.now(IST).date(), 65, 0.05)
    signal = EntrySignal("CALL", datetime.now(IST), 118.5, 115)
    positions = []
    broker.tracked_positions = lambda: positions
    first = broker.enter(instrument, signal, lots=1, risk=RiskManager(1000),
                         correlation_id="SHARED-S1", strategy_id="EXISTING")
    positions.append(first)
    second = broker.enter(instrument, signal, lots=2, risk=RiskManager(2000),
                          correlation_id="SHARED-S2", strategy_id="NIFTY_MA_CROSSOVER")
    positions.append(second)
    assert rest.net_qty == 195
    broker.close(first, "Target", 130, "SHARED-S1-X")
    positions.remove(first)
    assert rest.posts[-1]["quantity"] == 65
    assert rest.net_qty == 130
    assert rest.by_id[second.protective_order_id]["orderStatus"] == "PENDING"
    rest.by_id[second.protective_order_id].update(
        orderStatus="TRADED", filledQty=130, averageTradedPrice=112.0)
    assert broker.reconcile(second).exit_fill.quantity == 130
    assert rest.net_qty == 130  # account row can lag the strategy's stop fill


def test_shared_contract_entry_rejects_untracked_account_quantity():
    rest = SharedContractRest()
    rest.net_qty = 65
    broker = DhanLiveBroker(rest)
    instrument = Instrument("123", "NSE_FNO", "OPTIDX", "NIFTY CALL",
                            23950, "CALL", datetime.now(IST).date(), 65, 0.05)
    with pytest.raises(Exception, match="untracked positions"):
        broker.enter(instrument, EntrySignal("CALL", datetime.now(IST), 118.5, 115),
                     lots=1, correlation_id="UNTRACKED")


def test_live_entry_uses_market_plus_option_compatible_stop_limit_not_super_order():
    rest = FakeRest()
    broker = DhanLiveBroker(rest)
    instrument = Instrument("123", "NSE_FNO", "OPTIDX", "NIFTY CALL",
                            23950, "CALL", datetime.now(IST).date(), 65, 0.05)
    signal = EntrySignal("CALL", datetime.now(IST), 118.5, 115.0)
    position = broker.enter(instrument, signal, lots=2, target_points=10,
                            risk=RiskManager(1000),
                            correlation_id="QS260907CE")

    assert len(rest.posts) == 2
    entry, stop = rest.posts
    assert entry["productType"] == "INTRADAY"
    assert entry["orderType"] == "MARKET" and entry["transactionType"] == "BUY"
    assert entry["quantity"] == 130
    assert stop["orderType"] == "STOP_LOSS"
    assert stop["transactionType"] == "SELL" and stop["quantity"] == 130
    assert stop["triggerPrice"] == pytest.approx(112.35)
    assert stop["price"] == pytest.approx(112.25)
    assert all("super" not in str(value).lower() for value in rest.posts)
    assert position.target_price == 130
    assert position.protective_order_id == "O2"


def test_strategy_exit_cancels_protective_sl_before_market_sell():
    rest = FakeRest()
    broker = DhanLiveBroker(rest)
    instrument = Instrument("123", "NSE_FNO", "OPTIDX", "NIFTY CALL",
                            23950, "CALL", datetime.now(IST).date(), 65, 0.05)
    position = broker.enter(
        instrument, EntrySignal("CALL", datetime.now(IST), 118.5, 115),
        lots=1, target_points=10, risk=RiskManager(1000),
        correlation_id="QS260907CE")
    result = broker.close(position, "Fixed Target Hit", 130,
                          "QS260907CX")
    assert rest.by_id[position.protective_order_id]["orderStatus"] == "CANCELLED"
    assert rest.posts[-1]["transactionType"] == "SELL"
    assert rest.posts[-1]["orderType"] == "MARKET"
    assert result.pnl == pytest.approx(650)


def test_protective_exit_uses_exact_order_fill_not_blended_position_average():
    rest = FakeRest()
    broker = DhanLiveBroker(rest)
    instrument = Instrument("123", "NSE_FNO", "OPTIDX", "NIFTY CALL",
                            23950, "CALL", datetime.now(IST).date(), 65, 0.05)
    position = broker.enter(
        instrument, EntrySignal("CALL", datetime.now(IST), 118.5, 115),
        lots=1, target_points=10, risk=RiskManager(1000),
        correlation_id="QS260907CE")
    rest.net_qty = 0
    rest.sell_avg = 80.0  # deliberately unrelated/blended account-level value
    rest.by_id[position.protective_order_id].update(
        orderStatus="TRADED", filledQty=65, averageTradedPrice=112.0)

    result = broker.reconcile(position)
    assert result is not None
    assert result.exit_fill.average_price == 112.0
    assert result.pnl == pytest.approx(-520.0)


class FakeRestListOrders(FakeRest):
    def request(self, method, path, *, payload=None, retry_safe=True, allow_404=False):
        res = super().request(method, path, payload=payload, retry_safe=retry_safe, allow_404=allow_404)
        if method == "GET" and path.startswith("/orders/") and not path.startswith("/orders/external/"):
            return [res]
        return res


def test_live_entry_handles_dhan_list_response_for_order_by_id():
    rest = FakeRestListOrders()
    broker = DhanLiveBroker(rest)
    instrument = Instrument("123", "NSE_FNO", "OPTIDX", "NIFTY CALL",
                            23950, "CALL", datetime.now(IST).date(), 65, 0.05)
    signal = EntrySignal("CALL", datetime.now(IST), 118.5, 115.0)
    position = broker.enter(instrument, signal, lots=1, target_points=10,
                            risk=RiskManager(1000),
                            correlation_id="QS260907CE")
    assert position.broker_order_id == "O1"
    assert position.protective_order_id == "O2"
    assert position.quantity == 65


def test_protective_stop_limit_cushion_is_capped_near_trigger():
    assert _protective_limit_price(90.0, 0.5, 100) == pytest.approx(85.5)


def test_two_tick_stop_limit_gap_is_ten_paise():
    assert _protective_limit_price(140.75, 0.05, 2) == pytest.approx(140.65)


def test_quantity_check_retries_delayed_position_response(monkeypatch):
    rest = FakeRest()
    broker = DhanLiveBroker(rest)
    responses = iter([[{"securityId": "123", "productType": "INTRADAY", "netQty": 65}], []])
    monkeypatch.setattr(rest, "positions", lambda: next(responses))
    monkeypatch.setattr("quick_scalp_live.broker.time_module.sleep", lambda _: None)
    broker.assert_flat("123")
    assert rest.posts == []


def test_zero_position_without_exit_fill_does_not_fabricate_close():
    rest = FakeRest()
    broker = DhanLiveBroker(rest)
    instrument = Instrument("123", "NSE_FNO", "OPTIDX", "NIFTY CALL",
                            23950, "CALL", datetime.now(IST).date(), 65, 0.05)
    position = broker.enter(instrument, EntrySignal("CALL", datetime.now(IST), 118.5, 115),
                            lots=1, target_points=10, risk=RiskManager(1000), correlation_id="TEST")
    rest.net_qty = 0
    with pytest.raises(PositionSyncPending):
        broker.reconcile(position)
    assert position.remaining_quantity == 65


@pytest.mark.parametrize("strategy_id", ["EXISTING", "NIFTY_VWMA", "NIFTY_MA_CROSSOVER"])
def test_modified_protective_stop_uses_ten_paise_gap(strategy_id):
    rest = FakeRest()
    broker = DhanLiveBroker(rest)
    instrument = Instrument("123", "NSE_FNO", "OPTIDX", "NIFTY CALL",
                            23950, "CALL", datetime.now(IST).date(), 65, 0.05)
    position = broker.enter(
        instrument, EntrySignal("CALL", datetime.now(IST), 118.5, 115),
        lots=1, target_points=10, risk=RiskManager(1000),
        correlation_id="TEST-ENTRY", strategy_id=strategy_id)
    position.hard_stop_price = 140.75
    broker.update_protective_stop(position)
    order = rest.by_id[position.protective_order_id]
    assert order["triggerPrice"] == pytest.approx(140.75)
    assert order["price"] == pytest.approx(140.65)


def test_place_once_rejects_terminal_failed_existing_order():
    from quick_scalp_live.broker import BrokerError
    rest = FakeRest()
    rest.by_correlation["QS260918CE"] = {
        "orderId": "O_REJ",
        "orderStatus": "REJECTED",
        "omsErrorDescription": "Insufficient funds"
    }
    broker = DhanLiveBroker(rest)
    instrument = Instrument("123", "NSE_FNO", "OPTIDX", "NIFTY CALL",
                            23950, "CALL", datetime.now(IST).date(), 65, 0.05)
    signal = EntrySignal("CALL", datetime.now(IST), 118.5, 115)
    with pytest.raises(BrokerError, match="previously REJECTED"):
        broker.enter(instrument, signal, lots=1, target_points=10,
                     risk=RiskManager(1000), correlation_id="QS260918CE")

@pytest.mark.parametrize("strategy_id,segment,target", [
    ("EXISTING", "NSE_FNO", 10), ("SENSEX_EXISTING", "BSE_FNO", 20)])
def test_s1_live_and_recovered_partial_exits_never_create_a_standard_stop(strategy_id, segment, target):
    rest = FakeRest()
    broker = DhanLiveBroker(rest)
    instrument = Instrument("123", segment, "OPTIDX", "INDEX CALL", 25000, "CALL",
                            datetime.now(IST).date(), 65, .05)
    position = broker.enter(instrument, EntrySignal("CALL", datetime.now(IST), 118.5, 115),
                            lots=2, target_points=target, stop_price=0,
                            with_protective_stop=False, strategy_id=strategy_id,
                            correlation_id="CANDLE-ONLY")
    assert len(rest.posts) == 1
    assert position.protective_order_id is None and position.hard_stop_price == 0
    assert position.target_price == 120 + target
    # Simulate a restarted broker with no in-memory exchange registration.
    broker = DhanLiveBroker(rest)
    broker.partial_close(position, quantity=65, reason="Fixed Target Hit",
                         reference_price=130, correlation_id="CANDLE-PARTIAL")
    assert len(rest.posts) == 2 and rest.posts[-1]["orderType"] == "MARKET"
    broker.close(position, "1M Close Below VWAP", 130, "CANDLE-FINAL")
    assert len(rest.posts) == 3
    assert all(order["exchangeSegment"] == segment for order in rest.posts)
    assert all(order["orderType"] == "MARKET" for order in rest.posts)


def test_sensex_fixed_stop_and_partial_exit_use_bse():
    rest = FakeRest()
    broker = DhanLiveBroker(rest)
    instrument = Instrument("123", "BSE_FNO", "OPTIDX", "SENSEX CALL", 80000, "CALL",
                            datetime.now(IST).date(), 65, .05)
    position = broker.enter(instrument, EntrySignal("CALL", datetime.now(IST), 118.5, 115),
                            lots=2, stop_price=108.5, target_points=20,
                            strategy_id="SENSEX_VWMA", correlation_id="SENSEX-ENTRY")
    assert position.hard_stop_price == 110
    assert position.target_price == 140
    broker.partial_close(position, quantity=65, reason="Partial",
                         reference_price=130, correlation_id="SENSEX-PARTIAL")
    broker.close(position, "Exit", 130, "SENSEX-EXIT")
    assert all(order["exchangeSegment"] == "BSE_FNO" for order in rest.posts)
