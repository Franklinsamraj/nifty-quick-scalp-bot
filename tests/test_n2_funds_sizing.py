from datetime import timedelta
from dataclasses import replace
from types import SimpleNamespace

import pytest

from quick_scalp_live.models import Candle, Tick
from quick_scalp_live.nifty_st_worker import NiftyStWorker, funds_lots
from test_trade_controls import make_worker, NOW


@pytest.mark.parametrize('percent,lots', [(25, 3), (50, 7), (100, 15)])
def test_funds_budget_reserves_costs_and_rounds_down(percent, lots):
    assert funds_lots(100000, percent, 100, 65) == lots
    assert lots * 100 * 65 * 1.01 + 50 <= 100000 * percent / 100
    assert (lots+1) * 100 * 65 * 1.01 + 50 > 100000 * percent / 100


@pytest.mark.parametrize('available', [0, 100, 6500])
def test_insufficient_budget_never_forces_one_lot(available):
    assert funds_lots(available, 100, 100, 65) == 0


@pytest.mark.parametrize('available,premium', [(float('nan'), 100), (10000, 0), (10000, float('inf'))])
def test_invalid_funds_and_prices_fail_closed(available, premium):
    with pytest.raises(ValueError):
        funds_lots(available, 50, premium, 65)


@pytest.mark.parametrize('call_offset,put_offset,strikes', [
    (0, 0, (25000, 25000)), (1, 0, (24950, 25000)),
    (0, 1, (25000, 25050)), (-1, 1, (25050, 25050))])
def test_strike_offset_moves_call_and_put_independently(
        tmp_path, monkeypatch, call_offset, put_offset, strikes):
    worker = make_worker(NiftyStWorker, tmp_path, monkeypatch)
    worker.update_trade_controls({'call_strike_offset': call_offset,
                                  'put_strike_offset': put_offset})
    assert worker._selected_strikes(25000) == strikes


def test_n2_strike_offsets_go_up_to_ten_strikes_each_way(tmp_path, monkeypatch):
    w = make_worker(NiftyStWorker, tmp_path, monkeypatch)
    result = w.update_trade_controls({'call_strike_offset': 3, 'put_strike_offset': -2})
    assert result['settings']['call_strike_offset'] == 3 and result['settings']['put_strike_offset'] == -2
    step = w.settings.strike_step
    # +3 = three strikes in the money for the CE; -2 = two out of the money for the PE
    assert w._selected_strikes(25010) == (25000 - 3 * step, 25000 - 2 * step)
    assert w.update_trade_controls({'call_strike_offset': -10, 'put_strike_offset': 10})['ok']


def test_n2_dynamic_atm_tracks_market_while_armed_and_holds_open_contract(
        tmp_path, monkeypatch):
    w = make_worker(NiftyStWorker, tmp_path, monkeypatch)
    w.update_trade_controls({'call_strike_offset': 1, 'put_strike_offset': -1})
    monkeypatch.setattr(w, '_signal', lambda *args: SimpleNamespace(entry_side='CALL'))
    monkeypatch.setattr(
        'quick_scalp_live.ma_worker.MaCrossoverWorker._contracts',
        lambda self, rest, spot, now, strikes:
        (replace(w.call, strike=strikes[0]), replace(w.put, strike=strikes[1])))
    added = []
    rest = SimpleNamespace(intraday=lambda *args: [])
    for close, expected in [(25100, 25050), (24900, 24850)]:
        w.candles[w.nifty.security_id] = [Candle(
            w.nifty.security_id, NOW - timedelta(minutes=1), close, close, close, close, 1)]
        assert w.check_dynamic_strike_switch(close, NOW, rest, added.extend)
        assert (w.call.strike, w.put.strike) == (expected, expected)
    assert len(added) == 4
    w.position = SimpleNamespace(security_id=w.call.security_id)
    assert not w.check_dynamic_strike_switch(25200, NOW, rest, added.extend)
    assert (w.call.strike, w.put.strike) == (24850, 24850)


@pytest.mark.parametrize('percent', range(1, 101))
def test_custom_funds_percentage_is_saved(tmp_path, monkeypatch, percent):
    worker = make_worker(NiftyStWorker, tmp_path, monkeypatch)
    result = worker.update_trade_controls({'funds_percent': percent})
    assert result['settings']['funds_percent'] == percent
    assert worker.trade_controls()['funds_percent'] == percent


@pytest.mark.parametrize('settings', [{'funds_percent': 1.5}, {'funds_percent': 101},
    {'funds_percent': -1}, {'call_strike_offset': 11}, {'put_strike_offset': -11},
    {'put_strike_offset': 0.5}])
def test_invalid_sizing_does_not_mutate_saved_settings(tmp_path, monkeypatch, settings):
    worker = make_worker(NiftyStWorker, tmp_path, monkeypatch)
    before = worker.trade_controls()
    with pytest.raises(ValueError):
        worker.update_trade_controls(settings)
    assert worker.trade_controls() == before


def test_dynamic_entry_uses_selected_premium_and_preserves_initial_lots(tmp_path, monkeypatch):
    worker = make_worker(NiftyStWorker, tmp_path, monkeypatch)
    worker.update_trade_controls({'funds_percent': 25})
    monkeypatch.setattr(worker, '_available_entry_funds', lambda: 100000)
    assert worker.entry_lots_for_order('CALL', 100) == 3
    assert worker.entry_lots_for_order('PUT', 50) == 7
    worker.enter('CALL', NOW, 100)
    assert worker.position.lots == 3
    assert worker.position.exit_plan['funds_initial_lots'] == 3
    assert worker.trade_controls()['entry_lots'] == 1  # fixed-lot fallback retained


def test_n2_can_reenter_after_retrace_without_signal_reset(tmp_path, monkeypatch):
    worker = make_worker(NiftyStWorker, tmp_path, monkeypatch)
    worker.update_trade_controls({'retrace_points': 5})
    worker.enter('CALL', NOW, 100)
    worker.on_tick(Tick('1001', NOW + timedelta(seconds=1), 110))
    worker.on_tick(Tick('1001', NOW + timedelta(seconds=2), 105))
    assert worker.position is None
    assert worker.cycle_allows_entry('CALL', True)
    assert not worker.cycle_allows_entry('CALL', False)
    worker.enter('CALL', NOW + timedelta(minutes=1), 105)
    assert worker.position.highest_price == 105
    assert worker.position.lots == worker.trade_controls()['entry_lots']


def test_confirmed_add_resets_retrace_high_to_latest_fill(tmp_path, monkeypatch):
    worker = make_worker(NiftyStWorker, tmp_path, monkeypatch)
    worker.enter('CALL', NOW, 100)
    worker.position.highest_price = 150
    worker._quotes['1001'] = Tick('1001', NOW, 110)
    monkeypatch.setattr(worker, '_partial_reentry_conditions', lambda *args: (True, 'OK'))
    worker.add_position_lots(1)
    assert worker.position.highest_price == 110


def test_partial_exit_reentry_uses_exact_exited_lots_not_funds_size(tmp_path, monkeypatch):
    worker = make_worker(NiftyStWorker, tmp_path, monkeypatch)
    worker.update_trade_controls({'funds_percent': 100})
    monkeypatch.setattr(worker, '_available_entry_funds', lambda: 100000)
    worker.enter('CALL', NOW, 100)
    worker.position.exit_plan.update(partial_exit_lots=2, partial_target_points=10,
                                     partial_exit_price=110, partial_done=False)
    monkeypatch.setattr(worker, '_partial_reentry_conditions',
                        lambda *args: (False, 'wait for fresh confirmation'))

    result = worker.partial_close(2, 'Configured Partial Target', 110)

    assert result['ok']
    assert worker.position.exit_plan['pending_partial_reentry']['quantity'] == 2 * worker.call.lot_size
    remaining = worker.position.remaining_quantity
    worker._quotes[worker.position.security_id] = Tick(
        worker.position.security_id, NOW + timedelta(minutes=1), 120)
    worker.candles[worker.position.security_id] = [Candle(
        worker.position.security_id, NOW, 120, 120, 120, 120, 1)]
    monkeypatch.setattr(worker, '_partial_reentry_conditions', lambda *args: (True, 'OK'))

    worker._check_pending_partial_reentry(NOW + timedelta(minutes=1))

    expected_average = (100 * remaining + 120 * 2 * worker.call.lot_size) / (
        remaining + 2 * worker.call.lot_size)
    assert worker.position.entry_price == pytest.approx(expected_average)
    assert worker.position.highest_price == 120
    assert worker.position.exit_plan['partial_reentry']['highest_price'] == 120
    worker.on_tick(Tick(worker.position.security_id,
                        NOW + timedelta(minutes=1, seconds=1), 125))
    assert worker.position.highest_price == 125
    assert worker.position.exit_plan['partial_reentry']['highest_price'] == 125


def test_offset_save_immediately_updates_monitored_contracts_at_boundary(tmp_path, monkeypatch):
    worker = make_worker(NiftyStWorker, tmp_path, monkeypatch)
    monkeypatch.setattr('quick_scalp_live.nifty_st_worker.datetime',
                        SimpleNamespace(now=lambda tz: NOW))
    worker._rest = SimpleNamespace(intraday=lambda *args: [])
    worker._quotes[worker.nifty.security_id] = Tick(worker.nifty.security_id, NOW, 25025)
    monkeypatch.setattr(
        'quick_scalp_live.ma_worker.MaCrossoverWorker._contracts',
        lambda self, rest, spot, now, strikes:
        (replace(worker.call, strike=strikes[0], symbol=f'{strikes[0]} CE'),
         replace(worker.put, strike=strikes[1], symbol=f'{strikes[1]} PE')))
    added = []
    worker.subscribe = added.extend
    result = worker.update_trade_controls({'call_strike_offset': 1, 'put_strike_offset': 0})
    assert (worker.call.strike, worker.put.strike) == (25000, 25050)
    assert worker.call.symbol == '25000 CE'
    assert len(added) == 2
    assert not worker._force_strike_refresh
    assert 'updated' in result['message']
    worker.update_trade_controls({'call_strike_offset': 0, 'put_strike_offset': 0})
    assert (worker.call.strike, worker.put.strike) == (25050, 25050)


def test_offset_save_without_fresh_data_remains_pending(tmp_path, monkeypatch):
    worker = make_worker(NiftyStWorker, tmp_path, monkeypatch)
    result = worker.update_trade_controls({'call_strike_offset': 1})
    assert worker._force_strike_refresh
    assert 'waiting for fresh index data' in result['message']
    assert (worker.call.strike, worker.put.strike) == (25000, 25000)


def test_n2_status_includes_atm_and_staged_index_metadata(tmp_path, monkeypatch):
    worker = make_worker(NiftyStWorker, tmp_path, monkeypatch)
    worker._quotes[worker.nifty.security_id] = Tick(worker.nifty.security_id, NOW, 25080)
    monkeypatch.setattr('quick_scalp_live.index_consensus_worker.IndexConsensusWorker.status',
                        lambda *args: {'index_signals': {}})
    status = worker.status({})
    assert status['atm_strike'] == 25100
    assert status['index_signals']['index_timeframes_minutes'] == [5, 3]


def test_n2_tick_does_not_repeat_scheduled_flat_entry_work(tmp_path, monkeypatch):
    worker = make_worker(NiftyStWorker, tmp_path, monkeypatch)
    worker._can_enter_callback = lambda *args: (True, 'OK')
    monkeypatch.setattr(worker, 'evaluate_entry',
                        lambda *args: pytest.fail('Flat entries use finalized scheduled evaluation'))
    for price in (100, 101, 99):
        worker.on_tick(Tick('1001', NOW, price))
    assert worker._quotes['1001'].price == 99


def test_zero_budget_blocks_buy_without_order_intent(tmp_path, monkeypatch):
    worker = make_worker(NiftyStWorker, tmp_path, monkeypatch)
    worker.update_trade_controls({'funds_percent': 100})
    monkeypatch.setattr(worker, '_available_entry_funds', lambda: 100)
    worker.enter('CALL', NOW, 100)
    assert worker.position is None
    assert worker.entry_gate_reason == 'FUNDS_BELOW_ONE_LOT'
    assert worker.entry_attempts_today == 0


def test_reentry_uses_current_funds_and_never_exceeds_original_size(tmp_path, monkeypatch):
    worker = make_worker(NiftyStWorker, tmp_path, monkeypatch)
    worker.update_trade_controls({'funds_percent': 100})
    monkeypatch.setattr(worker, '_available_entry_funds', lambda: 100000)
    worker.enter('CALL', NOW, 100)
    position = worker.position
    assert position.lots == 15
    position.remaining_quantity = 12*65
    worker._quotes[position.security_id] = Tick(position.security_id, NOW, 100)
    monkeypatch.setattr(worker, '_available_entry_funds', lambda: 14000)
    assert worker.configured_target_lots(position, NOW) == 14
    monkeypatch.setattr(worker, '_available_entry_funds', lambda: 1000000)
    assert worker.configured_target_lots(position, NOW) == 15
    position.remaining_quantity = 15*65
    assert worker.configured_target_lots(position, NOW) == 15


def test_reentry_with_stale_price_is_blocked(tmp_path, monkeypatch):
    worker = make_worker(NiftyStWorker, tmp_path, monkeypatch)
    worker.update_trade_controls({'funds_percent': 100})
    monkeypatch.setattr(worker, '_available_entry_funds', lambda: 100000)
    worker.enter('CALL', NOW, 100)
    position = worker.position
    position.remaining_quantity = 13*65
    worker._quotes[position.security_id] = Tick(position.security_id, NOW-timedelta(seconds=11), 100)
    with pytest.raises(ValueError, match='fresh'):
        worker.configured_target_lots(position, NOW)


def test_sizing_settings_do_not_add_lots_immediately(tmp_path, monkeypatch):
    worker = make_worker(NiftyStWorker, tmp_path, monkeypatch)
    worker.enter('CALL', NOW, 100)
    original = worker.position.remaining_quantity
    monkeypatch.setattr(worker, 'add_position_lots', lambda *args: pytest.fail('Unexpected immediate add'))
    worker.update_trade_controls({'funds_percent': 50, 'call_strike_offset': 1})
    assert worker.position.remaining_quantity == original


def test_funds_lookup_uses_execution_broker_not_market_data_account(tmp_path, monkeypatch):
    from types import SimpleNamespace
    worker = make_worker(NiftyStWorker, tmp_path, monkeypatch)
    worker.broker = SimpleNamespace(rest=SimpleNamespace(fund_limits=lambda: {'availabelBalance': 12345}))
    worker._rest = SimpleNamespace(fund_limits=lambda: pytest.fail('Wrong account'))
    assert worker._available_entry_funds() == 12345


def test_partial_lots_are_clamped_to_actual_funds_sized_fill(tmp_path, monkeypatch):
    worker = make_worker(NiftyStWorker, tmp_path, monkeypatch)
    worker.update_trade_controls({'funds_percent': 25, 'partial_exit_lots': 2,
                                  'partial_exit_price': 10})
    monkeypatch.setattr(worker, '_available_entry_funds', lambda: 30000)
    worker.enter('CALL', NOW, 100)
    assert worker.position.lots == 1
    assert worker.position.exit_plan['partial_exit_lots'] == 0


def test_n2_funds_sizing_never_asks_the_broker_margin_calculator(tmp_path, monkeypatch):
    worker = make_worker(NiftyStWorker, tmp_path, monkeypatch)
    worker.update_trade_controls({'funds_percent': 100})
    def no_margin(*args, **kwargs):
        raise AssertionError('N2 must not use the margin calculator')
    worker.broker.affordable_lots = no_margin
    worker.broker.prewarm_entry_budget = no_margin
    monkeypatch.setattr(worker, '_available_entry_funds', lambda: 26000.0)
    # 26000 - Rs 50 reserve, at premium 100 x lot (incl. 1% buffer) => whole lots only
    assert worker.entry_lots_for_order('CALL', 100.0) == funds_lots(26000.0, 100, 100.0, worker.call.lot_size)
