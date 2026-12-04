from datetime import date
from types import SimpleNamespace
import pytest

from quick_scalp_live.store import StateStore
from quick_scalp_live.trade_controls import TradeControls


@pytest.mark.parametrize('n,expected', [(1, [1,1,1]), (2, [2,1,1]),
                                     (3, [3,2,1]), (5, [5,4,3])])
def test_cycle_lots_reduce_with_floor_and_reset(tmp_path, n, expected):
    worker = TradeControls()
    worker.store = StateStore(tmp_path / 'lots.sqlite3')
    worker.mode = 'paper'
    worker.strategy_id = 'NIFTY_VWMA'
    worker.trading_date = date(2026, 10, 5)
    assert worker.cycle_allows_entry('CALL')
    for i, lots in enumerate(expected):
        # Mid-cycle settings edits must not change the original cycle baseline.
        assert worker.cycle_entry_lots(n if i == 0 else 9) == lots
        worker.position = SimpleNamespace(side='CALL', lots=lots)
        worker.record_cycle_entry()
        worker.record_cycle_exit('Fixed Target Hit')
    worker.cycle_allows_entry(None)
    assert worker.cycle_allows_entry('CALL')
    assert worker.cycle_entry_lots(4) == 4


def test_targets_allow_unlimited_reentries_while_signal_remains_valid(tmp_path):
    worker = TradeControls()
    worker.store = StateStore(tmp_path / 'cycle.sqlite3')
    worker.mode = 'paper'
    worker.strategy_id = 'SENSEX_VWMA'
    worker.trading_date = date(2026, 10, 5)
    worker.position = SimpleNamespace(side='CALL', lots=1)
    assert worker.cycle_allows_entry('CALL')
    for _ in range(8):
        worker.record_cycle_entry()
        assert not worker.cycle_allows_entry('CALL')
        worker.record_cycle_exit('Fixed Target Hit')
        assert worker.cycle_allows_entry('CALL')
    assert worker._entry_cycle()['fills'] == 8
    assert worker._entry_cycle()['consecutive_reentry_sl'] == 0
    # Reload persisted state; stale/misaligned snapshots must not enter.
    assert not worker.cycle_allows_entry(None, valid=False)


def test_two_consecutive_reentry_sl_hits_lock_until_fresh_signal(tmp_path):
    worker = TradeControls()
    worker.store = StateStore(tmp_path / 'sl-streak.sqlite3')
    worker.mode = 'paper'
    worker.strategy_id = 'SENSEX_VWMA'
    worker.trading_date = date(2026, 10, 5)
    worker.position = SimpleNamespace(side='CALL', lots=1, is_reentry=False)
    assert worker.cycle_allows_entry('CALL')
    worker.record_cycle_entry()
    worker.record_cycle_exit('Fixed Target Hit')
    assert worker.cycle_allows_entry('CALL')

    worker.position = SimpleNamespace(side='CALL', lots=1, is_reentry=True)
    worker.record_cycle_entry()
    worker.record_cycle_exit('Fixed SL Hit')
    assert worker._entry_cycle()['consecutive_reentry_sl'] == 1
    assert worker.cycle_allows_entry('CALL')

    worker.position = SimpleNamespace(side='CALL', lots=1, is_reentry=True)
    worker.record_cycle_entry()
    worker.record_cycle_exit('Trailing SL Hit')
    assert worker._entry_cycle()['consecutive_reentry_sl'] == 2
    assert not worker.cycle_allows_entry('CALL')

    # A genuinely fresh signal cycle resets the lock.
    assert not worker.cycle_allows_entry(None, valid=True)
    assert worker.cycle_allows_entry('CALL')


def test_target_after_one_reentry_sl_resets_the_streak(tmp_path):
    worker = TradeControls()
    worker.store = StateStore(tmp_path / 'sl-reset.sqlite3')
    worker.mode = 'paper'
    worker.strategy_id = 'NIFTY_MA_CROSSOVER'
    worker.trading_date = date(2026, 10, 5)
    worker.position = SimpleNamespace(side='CALL', lots=1, is_reentry=False)
    worker.cycle_allows_entry('CALL')
    worker.record_cycle_entry()
    worker.record_cycle_exit('Fixed Target Hit')
    worker.position = SimpleNamespace(side='CALL', lots=1, is_reentry=True)
    worker.record_cycle_entry()
    worker.record_cycle_exit('Fixed SL Hit')
    assert worker._entry_cycle()['consecutive_reentry_sl'] == 1
    worker.record_cycle_entry()
    worker.record_cycle_exit('Fixed Target Hit')
    assert worker._entry_cycle()['consecutive_reentry_sl'] == 0
    assert worker.cycle_allows_entry('CALL')
