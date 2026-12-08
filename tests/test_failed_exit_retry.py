"""8 Dec 2026: what happens after an exit order fails. Found by simulating against a strict fake Dhan.

1. Quick Scalp stopped checking the stop and the target after one failed exit.
2. The N2 partial target was used up by a failed sell, even when nothing was sold.
3. Lots just bought were left untracked when their stop could not be confirmed."""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from quick_scalp_live import broker as broker_module
from quick_scalp_live import index_consensus_worker as consensus_module
from quick_scalp_live import trade_controls as controls_module
from quick_scalp_live.broker import BrokerError, DhanLiveBroker, PositionSyncPending
from quick_scalp_live.marketdata import DhanApiError
from quick_scalp_live.models import EntrySignal, Fill, Instrument, Tick, TradeResult
from quick_scalp_live.workers import ExistingStrategyWorker
from test_broker import FakeRest, live_position
from test_index_consensus import worker_with_signals
from test_trade_controls import NOW, enter, make_worker


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    fake = SimpleNamespace(monotonic=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s),
                           perf_counter_ns=lambda: int(now[0] * 1e9))
    monkeypatch.setattr(broker_module, "time_module", fake)
    monkeypatch.setattr(controls_module, "time_module", fake)
    monkeypatch.setattr(consensus_module, "time", fake)
    return now


# ------------------------------------------------------------------ 1. Quick Scalp
class FlakyBroker:
    """close() fails with the given marks (None: nothing was sent), then works."""

    def __init__(self, *marks):
        self.marks, self.reasons = list(marks), []

    def close(self, position, reason, price, correlation):
        self.reasons.append(reason)
        if self.marks:
            position.execution_pending = self.marks.pop(0)
            raise BrokerError("exit failed")
        position.execution_pending = None
        fill = Fill("X", correlation, position.security_id, position.remaining_quantity, price, NOW)
        return TradeResult(fill, reason, (price - position.entry_price) * fill.quantity)


def quick_scalp(tmp_path, monkeypatch, *marks):
    w = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    w.update_trade_controls({"entry_lots": 1, "target_points": 10, "sl_points": 20})
    enter(w)
    w.broker = FlakyBroker(*marks)
    position = w.position

    def tick(price):
        w.on_tick(Tick(position.security_id, NOW + timedelta(seconds=1), price), running_candle=None,
                  feed_safe=True, needs_backfill=False, check_can_enter=lambda *a: (False, "x"))
    return w, position, tick


UNKNOWN = "Exit QS1 outcome requires reconciliation before replacement protection or another sell"


@pytest.mark.parametrize("mark", [None, UNKNOWN])
def test_quick_scalp_stop_is_tried_again_until_it_sells(tmp_path, monkeypatch, clock, mark):
    w, position, tick = quick_scalp(tmp_path, monkeypatch, mark, mark)
    below = position.hard_stop_price - 1
    for _ in range(4):
        tick(below)
        clock[0] += 2.1
    assert w.position is None and w.broker.reasons == ["Fixed SL Hit"] * 3


def test_quick_scalp_retries_are_spaced(tmp_path, monkeypatch, clock):
    w, position, tick = quick_scalp(tmp_path, monkeypatch, *[UNKNOWN] * 50)
    for _ in range(20):
        tick(position.hard_stop_price - 1)
        clock[0] += 0.1
    assert len(w.broker.reasons) == 2            # the first attempt and one retry within 2 seconds


def test_quick_scalp_stop_still_works_after_a_failed_target(tmp_path, monkeypatch, clock):
    w, position, tick = quick_scalp(tmp_path, monkeypatch, None)
    position.exit_plan["retrace_points"] = 0     # the retrace exit would sell first
    tick(position.target_price)
    assert position.exit_plan["pending"]
    tick(position.target_price - 3)              # nothing was sold: back to normal, no sale below the target
    assert w.position is position and not position.exit_plan["pending"]
    tick(position.hard_stop_price - 1)
    assert w.position is None and w.broker.reasons == ["Fixed Target Hit", "Fixed SL Hit"]


# ------------------------------------------------------------------ 2. N2 partial target
class FlakyPartial:
    def __init__(self, failures, mark=None, settles=True):
        self.failures, self.mark, self.settles = failures, mark, settles
        self.sells, self.stops = 0, []

    def partial_close(self, position, quantity, reason, reference_price, correlation_id):
        self.sells += 1
        if self.sells <= self.failures:
            position.execution_pending = self.mark
            raise BrokerError("Dhan did not answer")
        position.remaining_quantity -= quantity
        fill = Fill("P", correlation_id, position.security_id, quantity, reference_price, NOW)
        return TradeResult(fill, reason, (reference_price - position.entry_price) * quantity, is_partial=True)

    def settle_unsold(self, position):
        if self.settles:
            position.execution_pending = None
        return self.settles

    def update_protective_stop(self, position, quantity=None):
        self.stops.append(quantity or position.remaining_quantity)


def n2(tmp_path, monkeypatch, broker):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.update_trade_controls({"entry_lots": 2})
    w.enter("CALL", NOW, 100)
    w.configure_partial_exit(1, 10)
    monkeypatch.setattr(w, "_check_signal_exit", lambda *a, **k: None)
    monkeypatch.setattr(w, "_partial_reentry_conditions", lambda *a: (False, "x"))
    w.mode, w.broker, w.position.protective_order_id = "live", broker, "SL"
    return w, lambda price: w.on_tick(Tick("1001", NOW + timedelta(seconds=1), price))


MARK = "SL resize outcome unknown; reconcile before partial exit"


@pytest.mark.parametrize("mark", [None, MARK])
def test_n2_target_is_tried_again_when_nothing_was_sold(tmp_path, monkeypatch, clock, mark):
    broker = FlakyPartial(1, mark)
    w, tick = n2(tmp_path, monkeypatch, broker)
    target, held = w.position.exit_plan["partial_exit_price"], w.position.remaining_quantity
    tick(target)
    assert broker.sells == 1 and broker.stops == [held]           # every lot is covered again
    tick(target)
    assert broker.sells == 1                                      # not on every tick
    clock[0] += 2.1
    tick(target - 1)
    assert broker.sells == 1                                      # and never below the target
    tick(target)
    assert broker.sells == 2 and w.position.remaining_quantity == held // 2
    clock[0] += 100
    tick(target)
    assert broker.sells == 2


def test_n2_target_is_not_repeated_while_its_sell_is_uncertain(tmp_path, monkeypatch, clock):
    broker = FlakyPartial(1, "Partial exit P-1 requires broker reconciliation", settles=False)
    w, tick = n2(tmp_path, monkeypatch, broker)
    for _ in range(10):
        tick(w.position.exit_plan["partial_exit_price"])
        clock[0] += 5
    assert broker.sells == 1 and broker.stops == []


def test_n2_repeated_rejections_wait_longer_each_time(tmp_path, monkeypatch, clock):
    broker = FlakyPartial(1000)
    w, tick = n2(tmp_path, monkeypatch, broker)
    for _ in range(600):
        tick(w.position.exit_plan["partial_exit_price"])
        clock[0] += 1
    assert 8 <= broker.sells <= 16


# ------------------------------------------------------------------ the Dhan check behind the retry
def test_settle_unsold_clears_only_what_dhan_confirms():
    rest = FakeRest()
    broker, position = live_position(rest)
    position.execution_pending = MARK
    assert broker.settle_unsold(position) and position.execution_pending is None

    position.execution_pending = "Partial exit P-1 requires broker reconciliation"
    rest.by_correlation["P-1"] = {"orderId": "L", "orderStatus": "TRADED", "filledQty": 65, "averageTradedPrice": 125}
    assert not broker.settle_unsold(position) and position.execution_pending

    position.execution_pending = MARK
    rest.net_qty = 65
    assert not broker.settle_unsold(position) and position.execution_pending == MARK
    rest.net_qty = 130
    rest.by_id[position.protective_order_id]["orderStatus"] = "TRADED"
    assert not broker.settle_unsold(position)


# ------------------------------------------------------------------ 3. lots just bought stay tracked
class StopTrouble(FakeRest):
    def __init__(self, *, status_lost=False, stop_refused=False, sell_refused=False):
        super().__init__()
        self.status_lost, self.stop_refused, self.sell_refused = status_lost, stop_refused, sell_refused

    def request(self, method, path, *, payload=None, **kwargs):
        if method == "POST" and payload["orderType"] == "STOP_LOSS" and self.stop_refused:
            raise DhanApiError("stop refused")
        if method == "POST" and payload["transactionType"] == "SELL" and payload["orderType"] == "MARKET" and self.sell_refused:
            raise DhanApiError("network down")
        if method == "GET" and path == "/orders/O2" and self.status_lost:
            raise DhanApiError("timeout")
        return super().request(method, path, payload=payload, **kwargs)


def buy(rest):
    broker = DhanLiveBroker(rest, fill_timeout=0.5)
    instrument = Instrument("123", "NSE_FNO", "OPTIDX", "INDEX CALL", 25000, "CALL", lot_size=65)
    return broker, lambda: broker.enter(instrument, EntrySignal("CALL", NOW, 118.5, 115), lots=2,
                                        correlation_id="BUY1", strategy_id="NIFTY_VWMA")


def test_an_accepted_stop_is_kept_when_its_status_cannot_be_read(clock):
    broker, enter_now = buy(StopTrouble(status_lost=True))
    position = enter_now()
    assert position.protective_order_id == "O2" and position.remaining_quantity == 130


def test_entry_is_undone_when_the_stop_is_refused(clock):
    rest = StopTrouble(stop_refused=True)
    _, enter_now = buy(rest)
    with pytest.raises(BrokerError):
        enter_now()
    assert rest.net_qty == 0


def test_lots_stay_tracked_when_the_undo_sell_fails_and_the_next_exit_sells_them(clock):
    rest = StopTrouble(stop_refused=True, sell_refused=True)
    broker, enter_now = buy(rest)
    position = enter_now()
    assert rest.net_qty == position.remaining_quantity == 130 and "BUY1F" in position.execution_pending
    rest.sell_refused = False
    with pytest.raises(PositionSyncPending):
        broker.close(position, "Fixed SL Hit", 110, "X1")          # Dhan may still list the first sell
    clock[0] += broker_module.MISSING_ORDER_SECONDS
    assert broker.close(position, "Fixed SL Hit", 110, "X2").exit_fill.quantity == 130
    assert rest.net_qty == 0


def test_lots_stay_tracked_when_dhans_position_list_lags_the_buy(clock, monkeypatch):
    rest = StopTrouble(stop_refused=True)
    _, enter_now = buy(rest)
    monkeypatch.setattr(rest, "positions", lambda: [])
    position = enter_now()
    assert rest.net_qty == 130 and position.remaining_quantity == 130 and position.execution_pending
