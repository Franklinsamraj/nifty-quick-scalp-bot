"""Re-entry delays found on 3 Dec 2026.

N2 re-entries on the same strike pair went out 0.3-0.8 s after the exit; those on a new
pair waited 2-8 s for a contract refresh that only started at the exit (strikes are
frozen while a trade is open) and re-parsed the whole instrument master each time.
"""
import time
from concurrent.futures import Future
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from quick_scalp_live.broker import BrokerError, DhanLiveBroker, SnapshotRefreshing
from quick_scalp_live.index_consensus_worker import IndexConsensusWorker
from quick_scalp_live.marketdata import DhanApiError, DhanRestClient, InstrumentIndex, parse_instrument_csv
from quick_scalp_live.models import Candle
from test_broker import FakeRest
from test_entry_delays import _events, _fill_a_sell
from test_index_consensus import worker_with_signals
from test_trade_controls import NOW

T = NOW + timedelta(seconds=20)   # past the quiet seconds after a minute close


class ManualExecutor:
    """Runs submitted jobs only when the test says so."""

    def __init__(self):
        self.jobs = []

    def submit(self, fn, *args):
        future = Future()
        self.jobs.append((future, fn, args))
        return future

    def run_all(self):
        jobs, self.jobs = self.jobs, []
        for future, fn, args in jobs:
            future.set_result(fn(*args))
        return len(jobs)


def _worker(tmp_path, monkeypatch, close=24011):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.lock_strikes_while_armed = False
    w.call = replace(w.call, strike=23950)
    w.put = replace(w.put, strike=24000)
    w.history_executor = ManualExecutor()
    fetched = []
    monkeypatch.setattr(
        'quick_scalp_live.ma_worker.MaCrossoverWorker._contracts',
        lambda self, rest, spot, now, strikes: fetched.append(strikes) or (
            replace(w.call, strike=strikes[0], security_id=f'C{strikes[0]:g}'),
            replace(w.put, strike=strikes[1], security_id=f'P{strikes[1]:g}')))
    _set_index_close(w, close)
    return w, fetched


def _set_index_close(w, close):
    minute = NOW.replace(second=0, microsecond=0) - timedelta(minutes=1)
    w.candles[w.nifty.security_id] = [Candle(w.nifty.security_id, minute, close, close, close, close, 1)]


def _rest():
    minute = NOW.replace(second=0, microsecond=0) - timedelta(minutes=1)
    return SimpleNamespace(intraday=lambda inst, start, end: [
        Candle(inst.security_id, minute, 50, 50, 50, 50, 1)])


def test_the_next_pair_is_prepared_during_the_trade_and_used_at_the_exit(tmp_path, monkeypatch):
    w, fetched = _worker(tmp_path, monkeypatch)
    w.enter('CALL', NOW, 100)
    added = []
    rest = _rest()
    # Not in the seconds after a minute close, when the trade's exit checks fetch candles.
    assert not w.check_dynamic_strike_switch(24011, NOW, rest, added.extend)
    assert w.history_executor.jobs == []
    # In the trade: the pair the market moved to is fetched, the held pair is kept.
    assert not w.check_dynamic_strike_switch(24011, T, rest, added.extend)
    assert (w.call.strike, w.put.strike) == (23950, 24000)
    assert w.history_executor.run_all() == 1 and fetched == [(24000, 24050)]
    assert not w.check_dynamic_strike_switch(24011, T, rest, added.extend)
    assert [i.security_id for i in added] == ['C24000', 'P24050']          # subscribed for quotes
    assert {i.security_id for i in w.extra_market_instruments()} == {'C24000', 'P24050'}
    assert {'C24000', 'P24050'} <= w._extra_tick_ids()
    # The same pair is not fetched again while the trade continues.
    assert not w.check_dynamic_strike_switch(24011, T + timedelta(seconds=30), rest, added.extend)
    assert w.history_executor.jobs == []

    w.position = None                                                       # the exit filled
    assert w.check_dynamic_strike_switch(24011, T, rest, added.extend)    # same tick: no fetch
    assert (w.call.security_id, w.put.security_id) == ('C24000', 'P24050')
    assert getattr(w, '_strike_refresh_future', None) is None and w.history_executor.jobs == []
    assert w.candles['C24000'] and w.candles['P24050']
    assert w.extra_market_instruments() == []
    assert 'STRIKE_SWITCH_PREWARMED' in _events(w.store)


def test_an_exit_before_the_fetch_finishes_waits_for_that_fetch(tmp_path, monkeypatch):
    w, fetched = _worker(tmp_path, monkeypatch)
    w.enter('CALL', NOW, 100)
    added, rest = [], _rest()
    w.check_dynamic_strike_switch(24011, T, rest, added.extend)          # fetch starts in the trade
    w.position = None
    assert not w.check_dynamic_strike_switch(24011, T, rest, added.extend)
    assert w._strike_refresh_future is not None                             # entries wait, as before
    assert w.history_executor.run_all() == 1 and len(fetched) == 1          # one fetch, not two
    assert w.check_dynamic_strike_switch(24011, T, rest, added.extend)
    assert (w.call.strike, w.put.strike) == (24000, 24050)


def test_a_prepared_pair_the_market_has_left_is_not_used(tmp_path, monkeypatch):
    w, fetched = _worker(tmp_path, monkeypatch)
    w.enter('CALL', NOW, 100)
    rest = _rest()
    w.check_dynamic_strike_switch(24011, T, rest, lambda _: None)
    w.history_executor.run_all()
    w.check_dynamic_strike_switch(24011, T, rest, lambda _: None)        # (24000, 24050) ready
    # Spot moved again within 10 s: no new fetch is chased during the trade.
    _set_index_close(w, 24061)
    w.check_dynamic_strike_switch(24061, T, rest, lambda _: None)
    assert w.history_executor.jobs == []
    w.position = None
    # At the exit the market wants (24050, 24100): the normal refresh runs.
    assert not w.check_dynamic_strike_switch(24061, T, rest, lambda _: None)
    assert w.history_executor.run_all() == 1 and fetched[-1] == (24050, 24100)
    assert w.check_dynamic_strike_switch(24061, T, rest, lambda _: None)
    assert (w.call.strike, w.put.strike) == (24050, 24100)


def test_no_fetch_on_the_tick_thread_during_a_trade(tmp_path, monkeypatch):
    w, fetched = _worker(tmp_path, monkeypatch)
    w.history_executor = None
    w.enter('CALL', NOW, 100)
    assert not w.check_dynamic_strike_switch(24011, T, _rest(), lambda _: None)
    assert fetched == []


def test_pair_history_uses_recent_cached_candles_and_fetches_otherwise():
    minute = NOW.replace(second=0, microsecond=0)
    inst = SimpleNamespace(security_id='C1')
    calls = []
    def cached(instrument, start, end):
        return cached.bars
    rest = SimpleNamespace(_history_service=object(), cached_intraday=cached,
                           intraday=lambda *a: calls.append(a) or ['rest'])
    cached.bars = [Candle('C1', minute - timedelta(minutes=1), 1, 1, 1, 1, 1)]
    assert IndexConsensusWorker._pair_history(rest, inst, NOW, NOW) == cached.bars and calls == []
    cached.bars = [Candle('C1', minute - timedelta(minutes=9), 1, 1, 1, 1, 1)]   # stale cache
    assert IndexConsensusWorker._pair_history(rest, inst, NOW, NOW) == ['rest']
    def refreshing(*args):
        raise DhanApiError('Finalized candles are refreshing in background')
    rest.cached_intraday = refreshing                                          # not cached yet
    assert IndexConsensusWorker._pair_history(rest, inst, NOW, NOW) == ['rest']


# ---------------------------------------------------------------- instrument master

CSV = ("SECURITY_ID,DISPLAY_NAME,INSTRUMENT,LOT_SIZE,TICK_SIZE,SM_EXPIRY_DATE\n"
       "42749,NIFTY 08 DEC 25650 PUT,OPTIDX,65,5,2026-12-08 14:30:00\n"
       '42751,"NIFTY 08 DEC, 25700 PUT",OPTIDX,65,0.05,2026-12-08 14:30:00\n'
       "42753,NIFTY 08 DEC 25750 PUT,OPTIDX,65,0.05,2026-12-08 14:30:00\n")


def test_instrument_index_matches_the_full_parse():
    index = InstrumentIndex("﻿" + CSV)
    wanted = {'42749', '42751'}
    assert index.metadata(wanted) == parse_instrument_csv(CSV, wanted)
    assert index.metadata({'42751'})['42751']['symbol'] == 'NIFTY 08 DEC, 25700 PUT'
    with pytest.raises(DhanApiError, match='missing security IDs'):
        index.metadata({'99999'})


def test_instrument_master_is_downloaded_once_and_reloaded_for_a_new_contract():
    texts = [CSV, CSV + "42755,NIFTY 08 DEC 25800 PUT,OPTIDX,65,0.05,2026-12-08 14:30:00\n"]
    gets = []
    def get(url, headers, timeout):
        gets.append(url)
        return SimpleNamespace(status_code=200, text=texts[min(len(gets), len(texts)) - 1])
    rest = DhanRestClient('id', 'token', 'https://example.invalid', session=SimpleNamespace(get=get))
    assert rest.instrument_metadata({'42749'})['42749']['lot_size'] == 65
    assert rest.instrument_metadata({'42753'})['42753']['tick_size'] == 0.05
    assert len(gets) == 1
    assert rest.instrument_metadata({'42755'})['42755']['lot_size'] == 65   # listed later today
    assert len(gets) == 2


# ---------------------------------------------------------- balance read after a fill

def test_a_fill_wakes_the_balance_reader(monkeypatch):
    broker = DhanLiveBroker(FakeRest())
    broker._entry_snapshot_wake.clear()
    _fill_a_sell(broker, monkeypatch)
    assert broker._entry_snapshot_wake.is_set()


def test_the_balance_reader_starts_its_next_read_when_woken():
    started = []
    class Rest:
        def fund_limits(self):
            started.append(time.monotonic())
            return {'availabelBalance': 1}
        def positions(self):
            return []
        def orders(self):
            return []
    broker = DhanLiveBroker(FakeRest())
    broker.start_entry_snapshot_refresh(Rest(), interval=30)
    try:
        deadline = time.monotonic() + 2
        while not started and time.monotonic() < deadline:
            time.sleep(0.01)
        broker._wake_entry_snapshot()
        while len(started) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(started) >= 2                         # not 30 s later
    finally:
        broker.stop_entry_snapshot_refresh()


def test_reconcile_right_after_our_fill_retries_quietly():
    broker = DhanLiveBroker(FakeRest())
    broker._entry_snapshot_thread = object()
    broker.invalidate_entry_snapshot()                   # what a fill does
    with pytest.raises(SnapshotRefreshing):
        broker._reconcile_cached(None)
    # A broker or network problem is still reported.
    broker._entry_snapshot_error = 'Dhan GET /fundlimit returned 500'
    with pytest.raises(BrokerError) as caught:
        broker._reconcile_cached(None)
    assert not isinstance(caught.value, SnapshotRefreshing)
    # So is a snapshot that never came back.
    broker._entry_snapshot_error = None
    broker._entry_snapshot_invalidated_at = time.monotonic() - 60
    with pytest.raises(BrokerError) as caught:
        broker._reconcile_cached(None)
    assert not isinstance(caught.value, SnapshotRefreshing)
