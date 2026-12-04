"""Entry delays found on 2 Dec 2026.

1. Built-in Quick Scalp's 09:16 fast path was refused by the shared entry gate
   (FEED_RECOVERY_OR_STALE_DATA) until the whole prepare and backfill finished.
2. A target re-entry fired ~0.3 s after its exit filled, read a balance taken before
   the sell, found funds short and paused the strategy until a manual Resume.
3. Resume clicks were not logged, so the delay could not be measured.
"""
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from quick_scalp_live.broker import (DhanLiveBroker, FundsSettling, PositionSyncPending,
                                     is_local_funds_shortfall)
from quick_scalp_live.models import EntrySignal, Instrument
from quick_scalp_live.runner import IST
from quick_scalp_live.workers import ExistingStrategyWorker
from test_broker import FakeRest
from test_fresh_ticks import _bot
from test_trade_controls import make_worker


INSTRUMENT = Instrument("123", "NSE_FNO", "OPTIDX", "NIFTY CALL", 25600, "CALL",
                        datetime.now(IST).date(), 65, 0.05)


def _snapshot(balance, started):
    return {"funds": {"availabelBalance": balance}, "positions": [],
            "request_started_at": started, "captured_at": time.monotonic()}


def _events(store):
    with store._connect() as db:
        return [row["event"] for row in db.execute("SELECT event FROM events ORDER BY id")]


def _broker(balance=100000.0, started=None):
    broker = DhanLiveBroker(FakeRest())
    broker._entry_snapshot_thread = object()          # entry reads use the snapshot
    broker._entry_snapshot = _snapshot(balance, time.monotonic() if started is None else started)
    return broker


def _enter(broker, price=250.0, lots=2):
    return broker.enter(INSTRUMENT, EntrySignal("CALL", datetime.now(IST), price, price),
                        lots=lots, correlation_id="NICL-TEST-E",
                        strategy_id="NIFTY_N230_INDEX_CONSENSUS",
                        stop_price=0.0, with_protective_stop=False)


def _fill_a_sell(broker, monkeypatch):
    monkeypatch.setattr(broker, "_place_once_or_recover", lambda payload, corr: {"orderId": "X1"})
    monkeypatch.setattr(broker, "_wait_order", lambda order_id: {
        "orderStatus": "TRADED", "filledQty": 130, "averageTradedPrice": 256.5})
    broker._place_and_wait(broker._order_payload(
        correlation_id="NICL-TEST-X", transaction="SELL", security_id="123", quantity=130))


# ------------------------------------------------------------------ broker

def test_a_balance_read_from_before_our_own_fill_is_refused(monkeypatch):
    broker = _broker(started=time.monotonic() - 0.2)
    assert broker.entry_snapshot()["funds"]["availabelBalance"] == 100000.0
    _fill_a_sell(broker, monkeypatch)
    with pytest.raises(RuntimeError, match="after the last fill"):
        broker.entry_snapshot()
    # The dashboard/reconcile view (account_snapshot) is not held back.
    assert broker.entry_snapshot(max_age=3, after_own_fills=False)
    broker._entry_snapshot = _snapshot(100000.0, time.monotonic() + 0.05)   # the next read
    assert broker.entry_snapshot()["funds"]["availabelBalance"] == 100000.0


def test_short_funds_right_after_a_sell_retry_without_pausing(monkeypatch):
    broker = _broker()
    _fill_a_sell(broker, monkeypatch)
    broker._entry_snapshot = _snapshot(5649.14, time.monotonic() + 0.05)   # Dhan has not credited it yet
    with pytest.raises(FundsSettling, match="settling") as caught:
        _enter(broker)
    assert isinstance(caught.value, PositionSyncPending)   # workers do not pause on these
    assert broker.rest.posts == []                         # no order was sent
    # The same short balance is not tried again on every tick ...
    with pytest.raises(RuntimeError, match="stale"):
        broker.entry_snapshot()
    # ... and the next balance read, with the money credited, is used.
    broker._entry_snapshot = _snapshot(100000.0, time.monotonic() + 0.1)
    assert broker.entry_snapshot()["funds"]["availabelBalance"] == 100000.0


def test_a_real_shortfall_is_reported_for_a_skip_not_a_pause():
    broker = _broker(balance=24828.60)
    with pytest.raises(RuntimeError) as caught:
        _enter(broker)
    assert not isinstance(caught.value, PositionSyncPending)
    assert is_local_funds_shortfall(caught.value)
    assert "retrying next minute" in str(caught.value)
    assert broker.rest.posts == []


# ------------------------------------------------------------------ workers

def test_a_local_shortfall_skips_to_the_next_minute_without_pausing(tmp_path, monkeypatch):
    worker = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    worker.mode = "live"
    worker.entry_resume_at = datetime.now(IST) - timedelta(minutes=5)
    error = ("Insufficient funds: estimated premium Rs.33267.00; available Rs.5649.14. "
             "Entry skipped; retrying next minute.")
    assert worker.pause_for_funds(error) is False          # first skip: alert
    assert worker.manual_paused is False
    assert worker.funds_retry_pending()
    retry_at = worker.funds_retry_at
    assert retry_at.second == 0 and retry_at > datetime.now(IST)
    assert worker.entry_resume_at == retry_at              # Quick Scalp stays quiet till then
    assert not worker.funds_retry_pending(retry_at)
    assert worker.pause_for_funds(error) is True           # a repeat within 15 min: no alert
    events = _events(worker.store)
    assert events.count("FUNDS_ENTRY_SKIPPED") == 2 and "FUNDS_ENTRY_PAUSED" not in events


def test_a_broker_rejection_for_funds_still_pauses(tmp_path, monkeypatch):
    worker = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    worker.mode = "live"
    worker.pause_for_funds("order did not fill completely (0/130): RMS:322261202230106:"
                           "You have insufficient funds. Please add Rs.1631.31 to trade.")
    assert worker.manual_paused is True and not worker.funds_retry_pending()


def test_the_entry_gate_holds_a_funds_skip_until_the_next_minute(tmp_path):
    bot = _bot(tmp_path)
    worker = bot.existing_worker
    worker.mode = "live"
    worker.funds_retry_at = datetime.now(IST) + timedelta(seconds=30)
    assert bot.check_can_enter("EXISTING", "CALL") == (False, "FUNDS_SHORT_RETRY_NEXT_MINUTE")
    worker.funds_retry_at = datetime.now(IST) - timedelta(seconds=1)
    assert bot.check_can_enter("EXISTING", "CALL") == (True, "OK")


# ------------------------------------------------------------- 09:16 fast path

def test_quick_scalp_fast_path_is_not_refused_by_the_pending_backfill(tmp_path):
    bot = _bot(tmp_path)
    bot.prepared = False                       # the rest of the 09:16 prepare is still running
    bot.feed_safe, bot.needs_backfill = False, False
    bot.market_feed = SimpleNamespace(connected=True)
    assert bot.check_can_enter("EXISTING", "PUT") == (False, "FEED_RECOVERY_OR_STALE_DATA")
    assert bot._check_can_enter_before_prepare("EXISTING", "PUT") == (True, "OK")
    # Other gates still apply on the fast path.
    bot._consumer_lag_seconds = 5
    assert bot._check_can_enter_before_prepare("EXISTING", "PUT") == (
        False, "MARKET_EVENT_CONSUMER_BEHIND")
    bot._consumer_lag_seconds = 0
    # A disconnected feed, or a prepared bot recovering its feed, is still refused.
    bot.market_feed.connected = False
    assert bot._check_can_enter_before_prepare("EXISTING", "PUT")[1] == "FEED_RECOVERY_OR_STALE_DATA"
    bot.market_feed.connected, bot.prepared = True, True
    assert bot._check_can_enter_before_prepare("EXISTING", "PUT")[1] == "FEED_RECOVERY_OR_STALE_DATA"


# ------------------------------------------------------------- resume logging

def test_resume_and_pause_commands_are_logged(tmp_path):
    bot = _bot(tmp_path)
    worker = SimpleNamespace(strategy_id="NIFTY_N230_INDEX_CONSENSUS", manual_paused=True, mode="live")
    bot._all_workers = lambda: (worker,)
    bot._restart_paused_strategy_ids = set()
    before = bot._paused_snapshot()
    worker.manual_paused = False
    bot._record_pause_changes(before, "deployment_control", {"command": "start"})
    before = bot._paused_snapshot()
    bot._record_pause_changes(before, "deployment_control", {"command": "update"})   # no change
    worker.manual_paused = True
    bot._record_pause_changes(before, "deployment_control", {"command": "pause"})
    rows = [event for event in _events(bot.store) if event.startswith("STRATEGY_")]
    assert rows == ["STRATEGY_RESUMED", "STRATEGY_PAUSED"]
