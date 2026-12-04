from datetime import timedelta

import pytest

from quick_scalp_live.models import Fill, Position, TradeResult
from quick_scalp_live.store import StateStore
from test_trade_controls import NOW, CLASSES, make_worker, enter
from quick_scalp_live.workers import ExistingStrategyWorker


def closed_trade(store, i, side, pnl=-10, mode='paper', strategy='TEST', day=None, partial=0):
    stamp = (day or NOW) + timedelta(minutes=i)
    pos = Position(f'{strategy}-{mode}-{stamp.isoformat()}', side, '1001', 'OPTION',
                   25000, 65, 1, 100, 110, 90, .05, stamp, strategy_id=strategy)
    store.record_entry(pos, mode)
    fill = Fill(str(i), '', '1001', 65, 99, stamp + timedelta(seconds=1))
    if partial:
        store.record_partial_exit(pos.trade_id, 30, fill, partial)
    store.record_exit(pos.trade_id, TradeResult(fill, 'Exit', pnl))
    return pos


@pytest.mark.parametrize('sides,pnls,expected', [
    ('CPC', [-1, -2, -3], True), ('PCP', [-1, -2, -3], True),
    ('CCC', [-1, -2, -3], False), ('PPP', [-1, -2, -3], False),
    ('CCP', [-1, -2, -3], False), ('CPP', [-1, -2, -3], False),
    ('CPC', [-1, 0, -3], False), ('CPC', [-1, 1, -3], False),
    ('CP', [-1, -2], False), ('CCPC', [-1, -2, -3, -4], True),
])
def test_pattern(store_path, sides, pnls, expected):
    store = StateStore(store_path)
    for i, (side, pnl) in enumerate(zip(sides, pnls)):
        closed_trade(store, i, 'CALL' if side == 'C' else 'PUT', pnl)
    assert bool(store.alternating_loss_trades(NOW.date(), 'paper', 'TEST')) is expected


@pytest.fixture
def store_path(tmp_path):
    return tmp_path / 'losses.sqlite3'


def test_partial_pnl_and_day_mode_strategy_isolation(store_path):
    store = StateStore(store_path)
    closed_trade(store, 0, 'CALL')
    closed_trade(store, 1, 'PUT')
    closed_trade(store, 2, 'CALL', pnl=-10, partial=20)
    assert not store.alternating_loss_trades(NOW.date(), 'paper', 'TEST')
    for i, side in enumerate(['CALL', 'PUT', 'CALL']):
        closed_trade(store, i + 3, side, mode='live')
    assert store.alternating_loss_trades(NOW.date(), 'live', 'TEST')
    assert not store.alternating_loss_trades(NOW.date(), 'paper', 'TEST')
    assert not store.alternating_loss_trades(NOW.date(), 'live', 'OTHER')
    assert not store.alternating_loss_trades((NOW + timedelta(days=1)).date(), 'live', 'TEST')


@pytest.mark.parametrize('cls', CLASSES)
def test_worker_pauses_on_final_loss_and_persists_acknowledgement(cls, tmp_path, monkeypatch):
    worker = make_worker(cls, tmp_path, monkeypatch)
    worker.manual_paused = False
    for i, side in enumerate(['CALL', 'PUT']):
        closed_trade(worker.store, i, side, strategy=worker.strategy_id,
                     mode=worker.mode, day=NOW - timedelta(minutes=10))
    enter(worker)
    if isinstance(worker, ExistingStrategyWorker):
        worker.close('Manual exit', 80, NOW + timedelta(seconds=1))
    else:
        worker.close('Manual exit', 80)
    assert worker.position is None
    assert worker.manual_paused
    assert not worker._target_reentry
    key = worker.strategy_id + '_ALTERNATING_LOSS_PAUSE'
    marker = StateStore(worker.store.path).load_runtime_settings(worker.mode, key)
    assert marker['sequence'] == 'CALL -> PUT -> CALL'
    # Explicit resume can acknowledge this sequence; repeated checks don't repause it.
    worker.manual_paused = False
    assert not worker.pause_after_alternating_losses()
    assert not worker.manual_paused
