from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from quick_scalp_live.dashboard import DashboardServer
from quick_scalp_live.supertrend_worker import SupertrendWorker
from quick_scalp_live.ma_worker import MaCrossoverWorker
from quick_scalp_live.models import Instrument, Tick
from test_strategy_revision import histories
from test_trade_controls import make_worker, enter, tick, NOW


@pytest.mark.parametrize('index', ['13', '51'])
@pytest.mark.parametrize('side', ['CALL', 'PUT'])
@pytest.mark.parametrize('count', [72, 73, 74])
def test_six_1m_and_3m_checks_ignore_candle_colour(index, side, count, tmp_path, monkeypatch):
    ids, one, _, now = histories(side, count, index)
    worker = make_worker(SupertrendWorker, tmp_path, monkeypatch)
    worker.nifty = Instrument(index, 'IDX_I', 'INDEX', 'SENSEX' if index == '51' else 'NIFTY')
    worker.candles = one
    result = worker._signal(now)
    assert result.entry_side == side
    assert result.counts[side] == 6
    assert len(result.checks[side]) == 6
    assert one[ids[side]][-1].close < one[ids[side]][-1].open
    for name in ids:
        assert result.values[f'{name}_1M']['multiplier'] == 1
        assert result.values[f'{name}_3M']['multiplier'] == 1


@pytest.mark.parametrize('failure', [
    'stale', 'forming', 'missing_1m', 'misaligned_1m',
    'missing_3m', 'misaligned_3m', 'warmup_3m',
])
def test_invalid_candles_never_enter(failure, tmp_path, monkeypatch):
    ids, one, three, now = histories()
    worker = make_worker(SupertrendWorker, tmp_path, monkeypatch)
    if failure == 'stale': now += timedelta(minutes=2)
    if failure == 'forming': now -= timedelta(seconds=1)
    if failure == 'missing_1m': one['1002'] = []
    if failure == 'misaligned_1m': one['1002'] = one['1002'][:-1]
    if failure == 'missing_3m': three['1002'] = []
    if failure == 'misaligned_3m': three['1002'] = three['1002'][:-1]
    if failure == 'warmup_3m': three = {sec: bars[-5:] for sec, bars in three.items()}
    worker.signal_histories = lambda: (one, three)
    assert worker._signal(now).entry_side is None


@pytest.mark.parametrize('failed', range(6))
def test_each_of_six_conditions_is_required(failed, tmp_path, monkeypatch):
    ids, one, three, now = histories()
    worker = make_worker(SupertrendWorker, tmp_path, monkeypatch)
    worker.signal_histories = lambda: (one, three)
    calls = []
    def reading(bars, period, multiplier):
        direction = 'DOWN' if bars[0].security_id == ids['PUT'] else 'UP'
        if len(calls) == failed:
            direction = 'UP' if direction == 'DOWN' else 'DOWN'
        calls.append((period, multiplier))
        return SimpleNamespace(trend=direction, supertrend=100)
    monkeypatch.setattr('quick_scalp_live.supertrend_worker.calculate_supertrend', reading)
    result = worker._signal(now)
    assert len(calls) == 6
    assert result.counts['CALL'] == 5
    assert result.entry_side is None


def test_worker_enters_only_after_all_six_and_obeys_pause(tmp_path, monkeypatch):
    worker = make_worker(SupertrendWorker, tmp_path, monkeypatch)
    ids, one, three, now = histories()
    worker.candles = one
    worker.manual_paused = True
    worker.evaluate_entry(now, lambda *args: (True, 'OK'))
    assert worker.position is None
    worker.manual_paused = False
    worker.evaluate_entry(now, lambda *args: (False, 'GLOBAL_RISK'))
    assert worker.position is None
    worker.evaluate_entry(now, lambda *args: (True, 'OK'))
    assert worker.position.strategy_id == 'NIFTY_SUPERTREND'
    assert worker.position.side == 'CALL'


def test_settings_and_position_are_independent_of_ma(tmp_path, monkeypatch):
    st = make_worker(SupertrendWorker, tmp_path, monkeypatch)
    ma = make_worker(MaCrossoverWorker, tmp_path, monkeypatch)
    st.update_trade_controls(dict(target_points=15, sl_points=7, trailing_mode='OFF'))
    enter(st)
    pos = st.position
    assert (pos.target_price, pos.hard_stop_price) == (110.5, 93)
    st.update_trade_controls(dict(target_points=22, sl_points=4))
    assert (pos.target_price, pos.hard_stop_price) == (110.5, 93)
    assert ma.trade_controls()['target_points'] == 15
    st.save_day()
    st.restore_day()
    assert st.position.trade_id == pos.trade_id
    assert st.position.exit_plan == pos.exit_plan
    assert ma.store.load_day(NOW.date(), 'paper', ma.strategy_id)['position'] is None
    tick(st, 92)
    assert st.position is None


def test_only_completed_candle_invalidation_exit_is_supported(tmp_path, monkeypatch):
    worker = make_worker(SupertrendWorker, tmp_path, monkeypatch)
    assert worker.trailing_modes() == {'OFF', 'SUPERTREND_INVALIDATION'}
    worker.update_trade_controls(dict(trailing_mode='SUPERTREND_3M', trailing_lots=1,
                                      exit_confirmation_timeframe='30S'))
    enter(worker)
    assert worker.position.exit_plan['trailing_mode'] == 'SUPERTREND_INVALIDATION'
    assert worker.position.exit_plan['trailing_lots'] == 1
    assert worker.position.exit_plan['exit_confirmation_timeframe'] == '30S'
    with pytest.raises(ValueError): worker.configure_trailing('SMA14_3M', 1)
    with pytest.raises(ValueError): worker.configure_trailing('SUPERTREND', 1)


def test_target_exits_fixed_lots_and_invalidation_exits_reserved_lot(tmp_path, monkeypatch):
    worker = make_worker(SupertrendWorker, tmp_path, monkeypatch)
    worker.update_trade_controls({'entry_lots': 3, 'trailing_lots': 1,
                                  'exit_confirmation_timeframe': '1M'})
    enter(worker)
    position = worker.position
    lot_size = position.remaining_quantity // 3
    tick(worker, position.target_price)
    assert worker.position is position
    assert position.remaining_quantity == lot_size
    _, one, _, now = histories()
    monkeypatch.setattr('quick_scalp_live.supertrend_worker.calculate_supertrend',
                        lambda bars, *args: SimpleNamespace(
                            trend='DOWN', supertrend=100))
    history = {worker.nifty.security_id: one['13'], position.security_id: one['1001']}
    assert worker._exit_confirmation(history, '1M', now)
    assert worker.position is None


@pytest.mark.parametrize('timeframe', ['1M', '30S'])
def test_invalid_exit_requires_both_index_and_held_option(timeframe, tmp_path, monkeypatch):
    worker = make_worker(SupertrendWorker, tmp_path, monkeypatch)
    worker.update_trade_controls({'exit_confirmation_timeframe': timeframe,
                                  'trailing_lots': 1})
    enter(worker)
    _, one, _, now = histories()
    state = {'option': 'UP'}
    def supertrend(bars, period, multiplier):
        trend = 'DOWN' if bars[0].security_id == worker.nifty.security_id else state['option']
        return SimpleNamespace(trend=trend, supertrend=100)
    monkeypatch.setattr('quick_scalp_live.supertrend_worker.calculate_supertrend', supertrend)
    history = {worker.nifty.security_id: one['13'], worker.position.security_id: one['1001']}
    assert not worker._exit_confirmation(history, timeframe, now)
    assert worker.position is not None
    state['option'] = 'DOWN'
    assert worker._exit_confirmation(history, timeframe, now)
    assert worker.position is None


def test_put_invalid_exit_requires_index_up_and_held_put_down(tmp_path, monkeypatch):
    worker = make_worker(SupertrendWorker, tmp_path, monkeypatch)
    worker.update_trade_controls({'trailing_lots': 1})
    worker.candles['1002'] = worker.candles['1001']
    worker.enter('PUT', NOW)
    _, one, _, now = histories('PUT')
    directions = {'13': 'DOWN', '1002': 'DOWN'}
    monkeypatch.setattr('quick_scalp_live.supertrend_worker.calculate_supertrend',
                        lambda bars, *args: SimpleNamespace(
                            trend=directions[bars[0].security_id], supertrend=100))
    history = {'13': one['13'], '1002': one['1002']}
    assert not worker._exit_confirmation(history, '1M', now)
    directions['13'] = 'UP'
    assert worker._exit_confirmation(history, '1M', now)


def test_exit_timeframe_is_frozen_into_open_trade(tmp_path, monkeypatch):
    worker = make_worker(SupertrendWorker, tmp_path, monkeypatch)
    worker.update_trade_controls({'exit_confirmation_timeframe': '30S',
                                  'trailing_lots': 1})
    enter(worker)
    assert worker.position.exit_plan['exit_confirmation_timeframe'] == '30S'
    worker.update_trade_controls({'exit_confirmation_timeframe': '1M'})
    assert worker.trade_controls()['exit_confirmation_timeframe'] == '1M'
    assert worker.position.exit_plan['exit_confirmation_timeframe'] == '30S'
    with pytest.raises(ValueError, match='1M or 30S'):
        worker.update_trade_controls({'exit_confirmation_timeframe': '3M'})


def test_target_reentry_uses_its_own_distances(tmp_path, monkeypatch):
    worker = make_worker(SupertrendWorker, tmp_path, monkeypatch)
    _, one, _, now = histories()
    worker.candles = one
    worker.manual_paused = False
    worker.update_trade_controls(dict(target_points=10, sl_points=7,
                                     reentry_target_points=14, reentry_sl_points=4))
    worker._can_enter_callback = lambda *args: (True, 'OK')
    worker.evaluate_entry(now, worker._can_enter_callback)
    old = worker.position
    worker.on_tick(Tick('1001', now + timedelta(seconds=1), old.target_price))
    assert worker.position is None
    price = old.target_price + 1
    worker.on_tick(Tick('1001', now + timedelta(seconds=2), price))
    assert worker.position.is_reentry
    assert worker.position.target_price == price + 8.75
    assert worker.position.hard_stop_price == price - 7


def test_disabled_strategy_does_not_reenter(tmp_path, monkeypatch):
    worker = make_worker(SupertrendWorker, tmp_path, monkeypatch)
    _, one, _, now = histories()
    worker.candles = one
    worker.manual_paused = False
    worker.settings.ma_crossover_enabled = False
    worker.evaluate_entry(now, lambda *args: (True, 'OK'))
    assert worker.position is None


def test_supertrend_routes_require_control_header_and_route_to_right_worker():
    calls = []
    def control(action, payload):
        calls.append((action, payload))
        return {'ok': True}
    client = TestClient(DashboardServer('127.0.0.1', 8787, '', '', lambda: {}, control).app)
    assert client.post('/strategies/supertrend/start', json={}).status_code == 403
    headers = {'X-Requested-With': 'quick-scalp-dashboard'}
    for index, route, action in [('NIFTY', '/strategies/supertrend/start', 'supertrend_control')]:
        assert client.post(route, json={}, headers=headers).status_code == 200
        assert calls[-1][0] == action
    assert client.post('/strategies/sensex/s4/resume', json={}, headers=headers).status_code == 404
    assert client.put('/strategies/supertrend/trade-controls', json={'target_points': 12}, headers=headers).status_code == 200
    assert calls[-1] == ('supertrend_control', {'target_points': 12, 'action': 'trade-controls'})
