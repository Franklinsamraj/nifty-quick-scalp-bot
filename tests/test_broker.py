from datetime import datetime
import time
from zoneinfo import ZoneInfo

import pytest

from quick_scalp_live.broker import DhanLiveBroker, PositionSyncPending, _protective_limit_price
from quick_scalp_live.models import EntrySignal, Instrument, Position
from quick_scalp_live.strategy import RiskManager


IST = ZoneInfo("Asia/Kolkata")


def test_protective_stop_reason_distinguishes_fixed_and_ratcheted_stop():
    now = datetime.now(IST)
    fixed = Position("F", "CALL", "1", "CALL", 25000, 65, 1,
                     100, 110, 90, .05, now,
                     exit_plan={"original_stop_price": 90})
    assert DhanLiveBroker._stop_exit_reason(fixed) == "Fixed SL Hit"
    fixed.hard_stop_price = 96
    assert DhanLiveBroker._stop_exit_reason(fixed) == "Trailing SL Hit"
    fixed.exit_plan["fixed_sl_overrides_vwap"] = True
    assert DhanLiveBroker._stop_exit_reason(fixed) == "Fixed SL Hit"


@pytest.mark.parametrize('balance', [0, 100, None, float('nan')])
def test_insufficient_or_unknown_funds_never_submit_buy(balance):
    rest = FakeRest()
    rest.fund_limits = lambda: {'availabelBalance': balance}
    broker = DhanLiveBroker(rest)
    instrument = Instrument('123', 'NSE_FNO', 'OPTIDX', 'CALL',
                            23950, 'CALL', datetime.now(IST).date(), 65, 0.05)
    signal = EntrySignal('CALL', datetime.now(IST), 118.5, 115)
    with pytest.raises(RuntimeError, match='[Ff]unds'):
        broker.enter(instrument, signal, lots=1, correlation_id='FUNDS-TEST')
    assert rest.posts == []


class FailingMarginBudget:
    """Dhan /margincalculator answering 400, as at the 17 Nov 2026 open."""
    def __init__(self):
        self.estimates, self.settled = 0, []

    def estimate(self, *args):
        self.estimates += 1
        raise ValueError('Broker margin estimate unavailable: Dhan POST /margincalculator returned 400')

    def reserve(self, *args):
        raise AssertionError('reserve needs an estimate first')

    def settle(self, correlation):
        self.settled.append(correlation)

    def reject(self, correlation):
        pass


@pytest.mark.parametrize('strategy_id', ['EXISTING', 'SENSEX_EXISTING', 'NIFTY_QS3_EXISTING'])
def test_quick_scalp_entry_is_not_blocked_by_the_margin_calculator(strategy_id):
    rest = FakeRest()
    broker = DhanLiveBroker(rest)
    broker.execution_budget = budget = FailingMarginBudget()
    instrument = Instrument('123', 'NSE_FNO', 'OPTIDX', 'CALL',
                            23950, 'CALL', datetime.now(IST).date(), 65, 0.05)
    signal = EntrySignal('CALL', datetime.now(IST), 118.5, 115)
    position = broker.enter(instrument, signal, lots=2, correlation_id='QS-FAST',
                            strategy_id=strategy_id, stop_price=0.0, with_protective_stop=False)
    assert position.quantity == 130 and budget.estimates == 0
    assert [p['transactionType'] for p in rest.posts] == ['BUY']


def test_quick_scalp_still_refuses_a_buy_the_balance_cannot_cover():
    rest = FakeRest()
    rest.fund_limits = lambda: {'availabelBalance': 1000}
    broker = DhanLiveBroker(rest)
    broker.execution_budget = FailingMarginBudget()
    instrument = Instrument('123', 'NSE_FNO', 'OPTIDX', 'CALL',
                            23950, 'CALL', datetime.now(IST).date(), 65, 0.05)
    with pytest.raises(RuntimeError, match='Insufficient funds'):
        broker.enter(instrument, EntrySignal('CALL', datetime.now(IST), 118.5, 115), lots=1,
                     correlation_id='QS-POOR', strategy_id='EXISTING', stop_price=0.0,
                     with_protective_stop=False)
    assert rest.posts == []


@pytest.mark.parametrize('strategy_id', ['NIFTY_INDEX_CONSENSUS', 'NIFTY_N211_INDEX_CONSENSUS',
                                         'SENSEX_ST13_INDEX_CONSENSUS'])
def test_n2_and_sensex_st_entries_do_not_wait_for_the_margin_calculator(strategy_id):
    rest = FakeRest()
    broker = DhanLiveBroker(rest)
    broker.execution_budget = budget = FailingMarginBudget()
    instrument = Instrument('123', 'NSE_FNO', 'OPTIDX', 'CALL',
                            23950, 'CALL', datetime.now(IST).date(), 65, 0.05)
    position = broker.enter(instrument, EntrySignal('CALL', datetime.now(IST), 118.5, 115), lots=2,
                            correlation_id='N2-FAST', strategy_id=strategy_id,
                            stop_price=0.0, with_protective_stop=False)
    assert position.quantity == 130 and budget.estimates == 0
    assert [p['transactionType'] for p in rest.posts] == ['BUY']


def test_n2_still_refuses_a_buy_the_balance_cannot_cover():
    rest = FakeRest()
    rest.fund_limits = lambda: {'availabelBalance': 1000}
    broker = DhanLiveBroker(rest)
    broker.execution_budget = FailingMarginBudget()
    instrument = Instrument('123', 'NSE_FNO', 'OPTIDX', 'CALL',
                            23950, 'CALL', datetime.now(IST).date(), 65, 0.05)
    with pytest.raises(RuntimeError, match='Insufficient funds'):
        broker.enter(instrument, EntrySignal('CALL', datetime.now(IST), 118.5, 115), lots=1,
                     correlation_id='N2-POOR', strategy_id='NIFTY_N211_INDEX_CONSENSUS',
                     stop_price=0.0, with_protective_stop=False)
    assert rest.posts == []


def test_other_strategies_keep_the_margin_check():
    rest = FakeRest()
    broker = DhanLiveBroker(rest)
    broker.execution_budget = budget = FailingMarginBudget()
    instrument = Instrument('123', 'NSE_FNO', 'OPTIDX', 'CALL',
                            23950, 'CALL', datetime.now(IST).date(), 65, 0.05)
    with pytest.raises(PositionSyncPending, match='margin'):
        broker.enter(instrument, EntrySignal('CALL', datetime.now(IST), 118.5, 115), lots=1,
                     correlation_id='MA-ENTRY', strategy_id='NIFTY_MA_CROSSOVER',
                     stop_price=110.0)
    assert budget.estimates == 1 and rest.posts == []


def test_entry_snapshot_is_fresh_and_fails_closed_when_stale():
    broker = DhanLiveBroker(FakeRest())
    broker._entry_snapshot = {
        "funds": {"availabelBalance": 100000}, "positions": [],
        "captured_at": time.monotonic(),
    }
    assert broker.entry_snapshot()["positions"] == []
    broker._entry_snapshot["captured_at"] = time.monotonic() - 2
    with pytest.raises(RuntimeError, match="stale"):
        broker.entry_snapshot()


def test_cached_reconcile_uses_confirmed_stop_fill_without_http(monkeypatch):
    broker = DhanLiveBroker(FakeRest())
    broker._entry_snapshot_thread = object()
    position = Position('T', 'CALL', '123', 'CALL', 25000, 65, 1, 100, 0, 90, .05,
                        datetime.now(IST), protective_order_id='STOP')
    broker.account_snapshot = lambda: dict(positions=[], orders=[dict(
        orderId='STOP', orderStatus='TRADED', filledQty=65, averageTradedPrice=95)])
    monkeypatch.setattr(broker, 'order_by_id', lambda *args: pytest.fail('Reconcile must not wait for HTTP'))
    result = broker.reconcile(position)
    assert result.exit_fill.quantity == 65
    assert result.pnl == -325


def test_zero_broker_quantity_without_attributable_fill_stays_blocked():
    broker = DhanLiveBroker(FakeRest())
    broker._entry_snapshot_thread = object()
    position = Position('T', 'CALL', '123', 'CALL', 25000, 65, 1, 100, 0, 0, .05, datetime.now(IST))
    broker.account_snapshot = lambda: dict(positions=[], orders=[])
    with pytest.raises(PositionSyncPending, match='awaiting confirmed'):
        broker.reconcile(position)
    assert position.remaining_quantity == 65


def test_late_pending_order_update_cannot_overwrite_a_confirmed_fill():
    broker = DhanLiveBroker(FakeRest())
    broker.observe_order_update(dict(orderId='O', orderStatus='TRADED', filledQty=65, averageTradedPrice=100))
    broker.observe_order_update(dict(orderId='O', orderStatus='PENDING', filledQty=0))
    assert broker._order_updates['O']['orderStatus'] == 'TRADED'


def test_order_feed_update_normalizes_fill_for_immediate_wait():
    broker = DhanLiveBroker(FakeRest())
    broker.observe_order_update({"Data": {
        "OrderNo": "O-FEED", "Status": "TRADED", "TradedQty": 65,
        "AvgTradedPrice": 121.25,
    }})
    order = broker._wait_order("O-FEED")
    assert order["orderStatus"] == "TRADED"
    assert order["filledQty"] == 65
    assert order["averageTradedPrice"] == 121.25


class FakeRest:
    client_id = "1100000000"

    def fund_limits(self):
        return {'availabelBalance': 1000000}

    def __init__(self):
        self.posts = []
        self.puts = []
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

    def orders(self):
        return [dict(row, correlationId=correlation) for correlation, row in self.by_correlation.items()]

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
            self.puts.append(payload.copy())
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


def test_n4_bid_limit_uses_explicit_price_and_fill_relative_stop():
    rest = FakeRest()
    broker = DhanLiveBroker(rest)
    instrument = Instrument('123', 'NSE_FNO', 'OPTIDX', 'CALL', 23950,
                            'CALL', datetime.now(IST).date(), 65, .05)
    signal = EntrySignal('CALL', datetime.now(IST), 121, 121, limit_price=121)
    pos = broker.enter(instrument, signal, lots=1, correlation_id='N4-BID',
                       strategy_id='NIFTY_ST_ARM', stop_price=111)
    assert rest.posts[0]['orderType'] == 'LIMIT'
    assert rest.posts[0]['price'] == 121
    assert pos.entry_price == 120
    assert pos.hard_stop_price == 110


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
    assert "legName" not in rest.puts[-1]


def test_first_manual_stop_creates_protection_without_redundant_modify():
    rest = FakeRest()
    broker = DhanLiveBroker(rest)
    instrument = Instrument("123", "NSE_FNO", "OPTIDX", "NIFTY CALL",
                            23950, "CALL", datetime.now(IST).date(), 65, 0.05)
    position = broker.enter(
        instrument, EntrySignal("CALL", datetime.now(IST), 118.5, 115),
        lots=1, target_points=10, risk=None, stop_price=0,
        with_protective_stop=False, correlation_id="TEST-MANUAL-SL",
        strategy_id="EXISTING")
    position.hard_stop_price = 110

    broker.update_protective_stop(position)

    assert position.protective_order_id == "O2"
    assert rest.posts[-1]["triggerPrice"] == pytest.approx(110)
    assert rest.puts == []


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


def live_position(rest, strategy_id="NIFTY_VWMA"):
    broker = DhanLiveBroker(rest, fill_timeout=0.05)
    instrument = Instrument("123", "BSE_FNO" if strategy_id.startswith("SENSEX") else "NSE_FNO",
                            "OPTIDX", "INDEX CALL", 25000, "CALL", lot_size=65)
    position = broker.enter(instrument, EntrySignal("CALL", datetime.now(IST), 118.5, 115),
                            lots=2, correlation_id="REGRESSION", strategy_id=strategy_id)
    return broker, position


def test_partial_resizes_existing_sl_before_sell(monkeypatch):
    rest = FakeRest()
    broker, position = live_position(rest)
    original = rest.request
    def request(method, path, **kwargs):
        if method == "POST" and kwargs["payload"]["orderType"] == "MARKET":
            assert rest.by_id[position.protective_order_id]["quantity"] == 65
        assert method != "DELETE"
        return original(method, path, **kwargs)
    monkeypatch.setattr(rest, "request", request)
    result = broker.partial_close(position, 65, "Partial", 130, "PARTIAL")
    assert result.exit_fill.quantity == 65
    assert position.remaining_quantity == rest.net_qty == 65
    assert position.execution_pending is None


def reject_market_sells(rest, monkeypatch):
    original = rest.request
    def request(method, path, **kwargs):
        payload = kwargs.get("payload") or {}
        if method == "POST" and payload.get("orderType") == "MARKET":
            row = {"orderId": "REJECT", "orderStatus": "REJECTED", "filledQty": 0,
                   "omsErrorDescription": "RMS insufficient funds"}
            rest.by_id["REJECT"] = row
            rest.by_correlation[payload["correlationId"]] = row
            return row
        return original(method, path, **kwargs)
    monkeypatch.setattr(rest, "request", request)


def test_rejected_partial_restores_original_sl_quantity(monkeypatch):
    rest = FakeRest()
    broker, position = live_position(rest)
    reject_market_sells(rest, monkeypatch)
    with pytest.raises(Exception, match="RMS insufficient funds"):
        broker.partial_close(position, 65, "Partial", 130, "PARTIAL")
    assert rest.by_id[position.protective_order_id]["quantity"] == 130
    assert position.remaining_quantity == 130
    assert position.execution_pending is None


def test_unconfirmed_sl_resize_blocks_the_partial_but_not_a_full_exit(monkeypatch):
    from quick_scalp_live.models import Position
    rest = FakeRest()
    broker, position = live_position(rest)
    original = rest.request
    def request(method, path, **kwargs):
        if method == "PUT":
            return {"orderStatus": "TRANSIT"}
        return original(method, path, **kwargs)
    monkeypatch.setattr(rest, "request", request)
    with pytest.raises(PositionSyncPending):
        broker.partial_close(position, 65, "Partial", 130, "PARTIAL")
    assert len(rest.posts) == 2                      # the partial sell was not sent
    # A full exit still works: it cancels that SL, whatever its size, and sells everything.
    restored = Position.from_dict(position.to_dict())
    assert restored.execution_pending
    result = broker.close(restored, "Exit", 130, "EXIT")
    assert rest.by_id[position.protective_order_id]["orderStatus"] == "CANCELLED"
    assert result.exit_fill.quantity == rest.posts[-1]["quantity"] == 130
    assert rest.net_qty == 0 and restored.execution_pending is None


def test_failed_sensex_exit_rearms_stop_on_bse(monkeypatch):
    rest = FakeRest()
    broker, position = live_position(rest, "SENSEX_VWMA")
    reject_market_sells(rest, monkeypatch)
    with pytest.raises(Exception, match="RMS insufficient funds"):
        broker.close(position, "Exit", 130, "EXIT")
    assert rest.posts[-1]["orderType"] == "STOP_LOSS"
    assert rest.posts[-1]["exchangeSegment"] == "BSE_FNO"
    assert rest.posts[-1]["quantity"] == 130


def test_immediate_protective_fill_does_not_send_another_sell(monkeypatch):
    rest = FakeRest()
    original = rest.request
    def request(method, path, **kwargs):
        response = original(method, path, **kwargs)
        if method == "POST" and kwargs["payload"]["orderType"] == "STOP_LOSS":
            rest.by_id[response["orderId"]].update(
                orderStatus="TRADED", filledQty=130, averageTradedPrice=110)
        return response
    monkeypatch.setattr(rest, "request", request)
    broker, position = live_position(rest)
    assert len(rest.posts) == 2
    assert broker.reconcile(position).exit_fill.average_price == 110


def test_close_zero_broker_quantity_requires_exact_exit_fill():
    rest = FakeRest()
    broker, position = live_position(rest)
    rest.net_qty = 0
    rest.sell_avg = 150
    with pytest.raises(PositionSyncPending):
        broker.close(position, "Exit", 150, "EXIT")
    assert position.remaining_quantity == 130


def test_partial_unknown_outcome_blocks_subsequent_exit(monkeypatch):
    rest = FakeRest()
    broker, position = live_position(rest)
    def timeout(payload):
        raise TimeoutError("unknown broker outcome")
    monkeypatch.setattr(broker, "_place_and_wait", timeout)
    with pytest.raises(PositionSyncPending):
        broker.partial_close(position, 65, "Partial", 130, "PARTIAL")
    with pytest.raises(PositionSyncPending):
        broker.close(position, "Exit", 130, "EXIT")
    assert position.remaining_quantity == 130
    assert len(rest.posts) == 2


def test_stop_filling_during_resize_prevents_partial_sell(monkeypatch):
    rest = FakeRest()
    broker, position = live_position(rest)
    original = rest.request
    def request(method, path, **kwargs):
        result = original(method, path, **kwargs)
        if method == "PUT":
            rest.by_id[position.protective_order_id].update(
                orderStatus="TRADED", filledQty=65, averageTradedPrice=110)
        return result
    monkeypatch.setattr(rest, "request", request)
    with pytest.raises(PositionSyncPending):
        broker.partial_close(position, 65, "Partial", 130, "PARTIAL")
    assert len(rest.posts) == 2
    assert position.execution_pending


def test_smaller_stop_fill_cannot_close_entire_position():
    rest = FakeRest()
    broker, position = live_position(rest)
    rest.by_id[position.protective_order_id].update(
        orderStatus="TRADED", filledQty=65, averageTradedPrice=110)
    with pytest.raises(PositionSyncPending):
        broker.reconcile(position)
    assert position.remaining_quantity == 130


def test_failed_exit_with_partial_fill_does_not_rearm_full_stop(monkeypatch):
    from quick_scalp_live.broker import BrokerError
    rest = FakeRest()
    broker, position = live_position(rest)
    def partial_fill(payload):
        rest.by_correlation[payload["correlationId"]] = {
            "orderId": "PART", "orderStatus": "CANCELLED", "filledQty": 65,
            "averageTradedPrice": 130}
        raise BrokerError("partial fill")
    monkeypatch.setattr(broker, "_place_and_wait", partial_fill)
    with pytest.raises(PositionSyncPending):
        broker.close(position, "Exit", 130, "EXIT")
    assert len(rest.posts) == 2
    assert position.execution_pending


def test_manual_reset_resolves_unbooked_partial_fill_and_exits_only_balance():
    rest = FakeRest()
    broker, position = live_position(rest)
    position.execution_pending = "unconfirmed partial"
    rest.net_qty = 65
    order = {"orderId": "PART", "orderStatus": "CANCELLED", "filledQty": 65, "averageTradedPrice": 125}
    rest.by_id["PART"] = rest.by_correlation["PARTIAL"] = order
    result = broker.reset_close(position, "RESET-1", [{"correlation_id": "PARTIAL", "status": "SUBMITTED"}])
    assert rest.posts[-1]["quantity"] == 65
    assert rest.net_qty == 0
    assert rest.by_id[position.protective_order_id]["orderStatus"] == "CANCELLED"
    assert result.exit_fill.quantity == 130
    assert result.pnl == pytest.approx(65 * 5 + 65 * 10)
    assert position.execution_pending is None


def test_manual_reset_missing_exit_outcome_does_not_sell():
    rest = FakeRest()
    broker, position = live_position(rest)
    with pytest.raises(PositionSyncPending, match="no confirmed broker outcome"):
        broker.reset_close(position, "RESET-1", [{"correlation_id": "MISSING", "status": "SUBMITTED"}])
    assert len(rest.posts) == 2


def test_manual_reset_preserves_other_strategy_quantity():
    rest = FakeRest()
    broker, position = live_position(rest)
    rest.net_qty += 65
    result = broker.reset_close(position, "RESET-1", [])
    assert result.exit_fill.quantity == 130
    assert rest.net_qty == 65


def test_manual_reset_ignores_already_booked_partial_fill():
    rest = FakeRest()
    broker, position = live_position(rest)
    partial = broker.partial_close(position, 65, "Partial", 130, "PARTIAL")
    result = broker.reset_close(position, "RESET-1", [{"correlation_id": "PARTIAL", "status": "FILLED", "broker_order_id": partial.exit_fill.order_id}])
    assert result.exit_fill.quantity == 65
    assert rest.net_qty == 0


def test_manual_reset_handles_legacy_submitted_but_booked_partial():
    rest = FakeRest()
    broker, position = live_position(rest)
    broker.partial_close(position, 65, "Partial", 130, "PARTIAL")
    result = broker.reset_close(position, "RESET-1",
                               [{"correlation_id": "PARTIAL", "status": "SUBMITTED"}], booked_pnl=650)
    assert result.exit_fill.quantity == 65
    assert result.pnl == 650
    assert rest.net_qty == 0


@pytest.mark.parametrize('strategy_id', [
    'NIFTY_INDEX_CONSENSUS', 'SENSEX_INDEX_CONSENSUS',
    'NIFTY_MA_CROSSOVER', 'SENSEX_MA_CROSSOVER'])
@pytest.mark.parametrize('reference', [118.5, 123.5])
@pytest.mark.parametrize('enabled', [True, False])
def test_fixed_premium_stop_uses_fill_not_signal(strategy_id, reference, enabled):
    rest = FakeRest()
    broker = DhanLiveBroker(rest)
    segment = 'BSE_FNO' if strategy_id.startswith('SENSEX') else 'NSE_FNO'
    instrument = Instrument('123', segment, 'OPTIDX', 'INDEX CALL', 25000,
                            'CALL', datetime.now(IST).date(), 65, .05)
    position = broker.enter(
        instrument, EntrySignal('CALL', datetime.now(IST), reference, reference),
        lots=1, stop_price=reference - 30, target_points=40,
        strategy_id=strategy_id, correlation_id='FILL-STOP',
        with_protective_stop=enabled)
    assert position.entry_price == 120
    assert position.target_price == 160
    assert position.hard_stop_price == (90 if enabled else 0)
    stops = [order for order in rest.posts if order['orderType'] == 'STOP_LOSS']
    if enabled:
        assert len(stops) == 1
        assert stops[0]['triggerPrice'] == 90
    else:
        assert not stops
