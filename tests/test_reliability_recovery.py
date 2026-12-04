from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from quick_scalp_live.models import Candle, Instrument
from quick_scalp_live.runner import IST, TradingBot


@pytest.mark.parametrize('cached', [True, False])
def test_reconnect_backfills_both_option_legs_and_indices(cached):
    bot = object.__new__(TradingBot)
    now = datetime(2026, 11, 11, 10, 0, 15, tzinfo=IST)
    instruments = [Instrument(str(i), 'NSE_FNO', 'OPTIDX', str(i)) for i in range(6)]
    received, requested = [], []
    def fetch(inst, start, end, **kwargs):
        requested.append(inst.security_id)
        return [Candle(inst.security_id, now.replace(second=0) - timedelta(minutes=1), 100, 110, 90, 105, 10),
                Candle(inst.security_id, now.replace(second=0), 100, 110, 90, 105, 10)]
    bot.rest = SimpleNamespace(**({'cached_intraday': fetch} if cached else {'intraday': fetch}))
    def worker(spot, call, put):
        return SimpleNamespace(spot=spot, contracts={'CALL': call, 'PUT': put}, last_completed={},
                               settings=SimpleNamespace(existing_strategy_enabled=True),
                               on_completed_candle=lambda candle, **kw: received.append(candle),
                               set_phase=lambda *args: None)
    bot.spot = instruments[0]
    bot.existing_worker = worker(*instruments[:3])
    bot.sensex_existing_worker = worker(*instruments[3:])
    skipped = SimpleNamespace(prepared=False, backfill_indices=lambda *args: None)
    bot.ma_worker = bot.sensex_ma_worker = skipped
    bot.index_consensus_worker = bot.nifty_st_arm_worker = bot.sensex_index_consensus_worker = skipped
    bot.market_feed = SimpleNamespace(connected=True)
    bot.needs_backfill = True
    bot._backfill(now)
    assert requested == [str(i) for i in range(6)]
    assert len(received) == 6
    assert all(c.timestamp < now.replace(second=0) for c in received)
    assert bot.feed_safe and not bot.needs_backfill


def test_backfill_failure_blocks_entries_retries_and_recovers(monkeypatch):
    bot = object.__new__(TradingBot)
    clock = [10]
    monkeypatch.setattr('quick_scalp_live.runner.time_module.monotonic', lambda: clock[0])
    attempts, events = [], []
    def backfill(now):
        attempts.append(now)
        if len(attempts) == 1:
            raise TypeError('bad history response')
        bot.feed_safe, bot.needs_backfill = True, False
    bot._backfill = backfill
    bot.existing_worker = SimpleNamespace(set_phase=lambda *args: None)
    bot.store = SimpleNamespace(event=lambda *a, **k: events.append(k))
    now = datetime(2026, 11, 11, 10, tzinfo=IST)
    bot._try_backfill(now)
    assert not bot.feed_safe and bot.needs_backfill
    assert 'TypeError' in bot._backfill_error
    bot._try_backfill(now)
    assert len(attempts) == 1
    clock[0] = 15
    bot._try_backfill(now)
    assert bot.feed_safe and not bot.needs_backfill
    assert bot._backfill_error is None


def test_selected_live_mode_restores_even_without_open_position():
    bot = object.__new__(TradingBot)
    worker = SimpleNamespace(strategy_id='NIFTY_INDEX_CONSENSUS', mode='paper')
    worker.set_mode = lambda mode: setattr(worker, 'mode', mode)
    bot._all_workers = lambda: (worker,)
    bot.store = SimpleNamespace(load_runtime_settings=lambda *a: {'NIFTY_INDEX_CONSENSUS': 'live'})
    bot._restore_selected_modes()
    assert worker.mode == 'live'


def test_expired_token_blocks_new_entries():
    bot = object.__new__(TradingBot)
    bot._token_validity = '2020-01-01T09:15:00+05:30'
    assert bot.check_can_enter('EXISTING', 'CALL') == (False, 'DHAN_TOKEN_EXPIRED')
