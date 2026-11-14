from datetime import timedelta
from dataclasses import replace
from types import SimpleNamespace

import pytest

from quick_scalp_live.index_consensus_worker import IndexConsensusWorker
from quick_scalp_live.models import Candle, Tick
from test_trade_controls import make_worker, NOW


def test_live_index_exit_rejects_live_candle_when_final_rest_close_did_not_cross(
        tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.enter('CALL', NOW, 100)
    w.mode = 'live'
    start = NOW.replace(hour=10, minute=0, second=0, microsecond=0)
    w.candles[w.nifty.security_id] = [
        Candle(w.nifty.security_id, start+timedelta(minutes=i), 99, 101, 89, 90, 1)
        for i in range(3)]
    # Finalized REST close is above the same ST line even though the live-built
    # last tick briefly put the candle below it.
    final = [Candle(w.nifty.security_id, start+timedelta(minutes=i),
                    99, 111, 89, 110 if i == 2 else 99, 1) for i in range(3)]
    w._rest = SimpleNamespace(intraday=lambda *args: final)
    events = []
    monkeypatch.setattr(w.store, 'event',
                        lambda level, event, **details: events.append((event, details)))
    monkeypatch.setattr('quick_scalp_live.index_consensus_worker.calculate_supertrend',
                        lambda *args: SimpleNamespace(trend='DOWN', supertrend=100))
    w._check_simple_st_exit(start+timedelta(minutes=3), 'INDEX_ST_3M')
    assert w.position is not None
    assert events[-1][0] == 'INDEX_EXIT_LIVE_CANDLE_REJECTED'
    assert events[-1][1]['final_close'] == 110
    assert events[-1][1]['final_supertrend'] == 100


def test_live_index_exit_uses_final_rest_close_and_line_in_reason(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.enter('CALL', NOW, 100)
    w.mode = 'live'
    start = NOW.replace(hour=10, minute=0, second=0, microsecond=0)
    final = [Candle(w.nifty.security_id, start+timedelta(minutes=i),
                    101, 102, 89, 90, 1) for i in range(3)]
    w.candles[w.nifty.security_id] = list(final)
    w._rest = SimpleNamespace(intraday=lambda *args: final)
    monkeypatch.setattr('quick_scalp_live.index_consensus_worker.calculate_supertrend',
                        lambda *args: SimpleNamespace(trend='DOWN', supertrend=100))
    w._check_simple_st_exit(start+timedelta(minutes=3), 'INDEX_ST_3M')
    assert w.position is None
    trade = w.store.status()['trades'][0]
    assert 'close 90.00 below Supertrend 100.00' in trade['exit_reason']


def test_configured_partial_exit_rearms_from_weighted_average(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 3})
    w.enter('CALL', NOW, 100)
    quantity = w.position.remaining_quantity
    w.configure_partial_exit(1, 10)
    w.on_tick(Tick('1001', NOW + timedelta(seconds=1), 109))
    assert w.position.remaining_quantity == quantity
    w.on_tick(Tick('1001', NOW + timedelta(seconds=2), 110))
    # The fill is retained as pending until a newer 1m option candle completes.
    assert w.position.remaining_quantity == quantity - w.call.lot_size
    assert 'pending_partial_reentry' in w.position.exit_plan
    w.position.highest_price = 150  # earlier peak must be discarded at reentry fill
    complete_option_minute(w, NOW, 110)
    monkeypatch.setattr(w, '_partial_reentry_conditions', lambda *args: (True, 'OK'))
    w._check_pending_partial_reentry(NOW + timedelta(minutes=1))
    assert w.position.remaining_quantity == quantity
    assert not w.position.exit_plan['partial_done']
    assert w.position.exit_plan['partial_exit_lots'] == 1
    assert w.position.exit_plan['partial_target_points'] == 10
    assert w.position.exit_plan['partial_exit_price'] == pytest.approx(113.35)
    assert w.position.entry_price == pytest.approx(103.3333333333)
    assert w.position.highest_price == 110
    w.on_tick(Tick('1001', NOW + timedelta(seconds=3), 111))
    assert w.position.remaining_quantity == quantity
    assert w.trade_controls()['partial_exit_lots'] == 0


def test_partial_exit_preserves_high_even_when_reentry_minimum_is_not_met(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 3})
    w.enter('CALL', NOW, 100)
    w.position.highest_price = 125
    w.configure_partial_exit(1, 7)

    w.on_tick(Tick('1001', NOW + timedelta(seconds=1), 107))

    assert w.position.lots == 2
    assert w.position.highest_price == 125
    assert w.position.exit_plan['partial_exit_lots'] == 1
    assert w.position.exit_plan['partial_target_points'] == 7
    assert w.position.exit_plan['partial_done']


@pytest.mark.parametrize('percent,points,trigger', [(0, 10, 110), (10, 0, 108), (20, 0, 96)])
def test_whole_position_retrace_wins_over_reentry_leg_exit(
        tmp_path, monkeypatch, percent, points, trigger):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 3, 'target_points': 0,
                             'retrace_points': points, 'retrace_percent': percent})
    w.enter('CALL', NOW, 100)
    w.on_tick(Tick('1001', NOW + timedelta(seconds=1), 120))
    w.configure_partial_exit(1, 10)
    w.on_tick(Tick('1001', NOW + timedelta(seconds=2), 120))
    assert w.position.highest_price == 120
    monkeypatch.setattr(w, '_partial_reentry_exit_hit',
                        lambda *args: pytest.fail('Full retrace must run before leg exit'))
    w.on_tick(Tick('1001', NOW + timedelta(seconds=3), trigger))
    assert w.position is None
    assert w.store.status()['trades'][0]['exit_reason'] == 'Retrace Exit'


def test_partial_exit_validation_and_disable(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 2})
    w.enter('CALL', NOW, 100)
    for lots, price in [(2, 110), (-1, 110), (0.5, 110), (1, 0), (1, float('nan'))]:
        with pytest.raises(ValueError):
            w.configure_partial_exit(lots, price)
    w.configure_partial_exit(1, 10)
    w.configure_partial_exit(0)
    w.on_tick(Tick('1001', NOW + timedelta(seconds=1), 120))
    assert w.position.lots == 2


def test_failed_partial_is_not_retried_each_tick(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 2})
    w.enter('CALL', NOW, 100)
    calls = []
    def reject(*args):
        calls.append(args)
        return {'ok': False, 'error': 'Rejected'}
    monkeypatch.setattr(w, 'partial_close', reject)
    w.configure_partial_exit(1, 10)
    for seconds in (1, 2, 3):
        w.on_tick(Tick('1001', NOW + timedelta(seconds=seconds), 110))
    assert len(calls) == 1
    assert w.position.exit_plan['partial_result'] == 'Rejected'


def test_partial_reentry_uses_half_captured_points_for_sl_and_retrace(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 3})
    w.enter('CALL', NOW, 100)
    w.configure_partial_exit(1, 10)
    for security_id in ('13', '51', '25'):
        w.on_tick(Tick(security_id, NOW + timedelta(seconds=1), 25000))
    w.on_tick(Tick('1001', NOW + timedelta(seconds=2), 110))
    complete_option_minute(w, NOW, 110)
    monkeypatch.setattr(w, '_partial_reentry_conditions', lambda *args: (True, 'OK'))
    w._check_pending_partial_reentry(NOW + timedelta(minutes=1))
    leg = w.position.exit_plan['partial_reentry']
    assert w.position.lots == 3
    assert leg['captured_points'] == 10
    assert leg['stop_price'] == 105
    assert leg['retrace_points'] == 5
    # Isolate the re-entry leg's SL/retrace behavior from the recurring target.
    w.position.exit_plan['partial_exit_lots'] = 0
    w.on_tick(Tick('1001', NOW + timedelta(seconds=3), 115))
    w.on_tick(Tick('1001', NOW + timedelta(seconds=4), 110))
    assert w.position.lots == 2
    assert 'partial_reentry' not in w.position.exit_plan


def test_reentry_leg_exit_disarms_partial_when_only_configured_lots_remain(
        tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 2})
    w.enter('CALL', NOW, 100)
    w.configure_partial_exit(1, 10)
    w.on_tick(Tick('1001', NOW + timedelta(seconds=1), 110))
    complete_option_minute(w, NOW, 110)
    monkeypatch.setattr(w, '_partial_reentry_conditions', lambda *args: (True, 'OK'))
    w._check_pending_partial_reentry(NOW + timedelta(minutes=1))
    assert w.position.lots == 2

    leg = w.position.exit_plan['partial_reentry']
    w.on_tick(Tick('1001', NOW + timedelta(minutes=1, seconds=1), leg['stop_price']))

    assert w.position.lots == 1
    assert w.position.exit_plan['partial_done']
    assert 'reentry completed' in w.position.exit_plan['partial_result'].lower()
    # A later price above the retained target must not attempt to sell the last lot.
    previous = w.position.exit_plan['partial_result']
    w.on_tick(Tick('1001', NOW + timedelta(minutes=1, seconds=2), 200))
    assert w.position is not None
    assert w.position.exit_plan['partial_result'] == previous


def test_dashboard_add_reenters_requested_lots_after_validated_conditions(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.enter('CALL', NOW, 100)
    position = w.position
    old_quantity = position.remaining_quantity
    lot_size = w.call.lot_size
    w._quotes[position.security_id] = Tick(position.security_id, NOW + timedelta(seconds=2), 110)
    monkeypatch.setattr(w, '_partial_reentry_conditions', lambda *args: (True, 'OK'))

    result = w.add_position_lots(2)

    assert result['ok']
    assert position.remaining_quantity == old_quantity + 2 * lot_size
    assert position.quantity == old_quantity + 2 * lot_size
    assert position.lots == 3
    assert position.entry_price == pytest.approx((100 * old_quantity + 110 * 2 * lot_size)
                                                 / (old_quantity + 2 * lot_size))


def test_dashboard_add_submits_nothing_when_entry_conditions_fail(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.enter('CALL', NOW, 100)
    position = w.position
    old_quantity = position.remaining_quantity
    monkeypatch.setattr(w, '_partial_reentry_conditions',
                        lambda *args: (False, 'completed 1-minute confirmation is not valid'))

    with pytest.raises(ValueError, match='Add blocked'):
        w.add_position_lots(1)

    assert position.remaining_quantity == old_quantity


@pytest.mark.parametrize('index_name,minimum,captured,expected', [
    ('NIFTY', 8, 7, False), ('NIFTY', 8, 8, True),
    ('SENSEX', 20, 19, False), ('SENSEX', 20, 20, True)])
def test_manual_partial_reentry_minimum(index_name, minimum, captured, expected,
                                        tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.settings.index_name = index_name
    w.update_trade_controls({'entry_lots': 2})
    w.enter('CALL', NOW, 100)
    result = w.partial_close(1, 'Manual Partial Exit', 100 + captured)
    assert ('pending_partial_reentry' in w.position.exit_plan) is expected
    if not expected:
        assert f'minimum is {minimum}' in result['reentry']


def test_partial_reentry_waits_through_invalid_completed_bar_then_uses_next(
        tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 2})
    w.enter('CALL', NOW, 100)
    original_quantity = w.position.remaining_quantity
    w.configure_partial_exit(1, 10)
    w.on_tick(Tick('1001', NOW + timedelta(seconds=1), 110))
    assert w.position.remaining_quantity == original_quantity - w.call.lot_size

    checks = iter([(False, 'option confirmation is not valid'), (True, 'OK')])
    monkeypatch.setattr(w, '_partial_reentry_conditions', lambda *args: next(checks))
    complete_option_minute(w, NOW, 110)
    w._check_pending_partial_reentry(NOW + timedelta(minutes=1))
    assert w.position.remaining_quantity == original_quantity - w.call.lot_size
    assert w.position.exit_plan['pending_partial_reentry']['last_result'] == 'option confirmation is not valid'

    complete_option_minute(w, NOW + timedelta(minutes=1), 111)
    w._check_pending_partial_reentry(NOW + timedelta(minutes=2))
    assert w.position.remaining_quantity == original_quantity
    assert 'pending_partial_reentry' not in w.position.exit_plan


def test_partial_settings_can_be_edited_and_are_retained_during_pending_reentry(
        tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 3})
    w.enter('CALL', NOW, 100)
    w.configure_partial_exit(1, 10)
    w.on_tick(Tick('1001', NOW + timedelta(seconds=1), 110))

    w.configure_partial_exit(1, 15)

    plan = w.position.exit_plan
    assert plan['partial_exit_lots'] == 1
    assert plan['partial_target_points'] == 15
    assert plan['partial_done']  # no duplicate sell while waiting
    assert plan['pending_partial_reentry']['cycle_lots'] == 1
    assert plan['pending_partial_reentry']['cycle_points'] == 15

    complete_option_minute(w, NOW, 110)
    monkeypatch.setattr(w, '_partial_reentry_conditions', lambda *args: (True, 'OK'))
    w._check_pending_partial_reentry(NOW + timedelta(minutes=1))
    assert not plan['partial_done']
    assert plan['partial_exit_lots'] == 1
    assert plan['partial_target_points'] == 15
    assert plan['partial_exit_price'] == pytest.approx(118.35)  # rounded up to tick


@pytest.mark.parametrize('rule,minutes,source', [
    ('INDEX_ST_1M', 1, 'index'), ('INDEX_ST_3M', 3, 'index'),
    ('HELD_ST_1M', 1, 'held'), ('HELD_ST_3M', 3, 'held'),
])
def test_completed_st_reversal_partially_exits_open_position(
        tmp_path, monkeypatch, rule, minutes, source):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 3})
    w.enter('CALL', NOW, 100)
    original = w.position.remaining_quantity
    w.position.last_price = 110
    w.configure_partial_exit(1, 0, rule)
    instrument = w.indices['NIFTY'] if source == 'index' else w.call
    w.candles[instrument.security_id] = [
        Candle(instrument.security_id, NOW, 100, 111, 99, 110, 0)]
    if minutes == 3:
        monkeypatch.setattr(
            'quick_scalp_live.index_consensus_worker.aggregate_1m_to_3m',
            lambda bars: bars)
    monkeypatch.setattr(
        'quick_scalp_live.index_consensus_worker.calculate_supertrend',
        lambda *args: SimpleNamespace(trend='DOWN', supertrend=111))

    assert w._check_partial_st_exit(NOW + timedelta(minutes=minutes))
    assert w.position.remaining_quantity == original - w.call.lot_size
    assert w.position.exit_plan['partial_done']
    assert w.position.exit_plan['partial_exit_rule'] == rule
    assert 'pending_partial_reentry' in w.position.exit_plan


def test_partial_st_rule_allows_zero_points_but_off_does_not(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 2})
    w.enter('CALL', NOW, 100)
    with pytest.raises(ValueError, match='target points'):
        w.configure_partial_exit(1, 0, 'OFF')
    assert w.configure_partial_exit(1, 0, 'HELD_ST_1M')['ok']
    assert w.position.exit_plan['partial_exit_price'] == 0


def complete_option_minute(worker, timestamp, price):
    """Install matching selected/opposite completed 1m bars and fresh quotes."""
    for inst in (worker.call, worker.put):
        worker.candles[inst.security_id].append(
            Candle(inst.security_id, timestamp, price, price, price, price, 0))
        worker._quotes[inst.security_id] = Tick(
            inst.security_id, timestamp + timedelta(minutes=1), price)


@pytest.mark.parametrize('field,value,price', [('target_price', 110, 110), ('stop_price', 95, 94)])
def test_open_position_price_edits_drive_exits(tmp_path, monkeypatch, field, value, price):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.enter('CALL', NOW, 100)
    controls = w.trade_controls().copy()
    assert w.modify_position(**{field: value})['ok']
    assert w.trade_controls() == controls
    w.on_tick(Tick('1001', NOW + timedelta(seconds=1), price))
    assert w.position is None


def test_live_exit_rule_and_retrace_edits(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch, ('DOWN', 'UP', 'UP'))
    w.enter('CALL', NOW, 100)
    w.configure_trailing('ANY_INDEX')
    assert w.trade_controls()['exit_rule'] == 'NIFTY_TWO_OF_THREE_1M'
    w._check_signal_exit(NOW)
    assert w.position is None  # Explicit ANY_INDEX override remains available.
    w.enter('CALL', NOW, 100)
    w.configure_trailing('HELD_OPTION')
    w.modify_position(target_price=110)
    w.modify_position(target_price=0)
    w.modify_retrace_points(5)
    w.on_tick(Tick('1001', NOW + timedelta(seconds=1), 120))
    assert w.position is not None
    w.on_tick(Tick('1001', NOW + timedelta(seconds=2), 115))
    assert w.position is None


def test_stop_update_failure_keeps_previous_values(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.enter('CALL', NOW, 100)
    old_stop, old_target = w.position.hard_stop_price, w.position.target_price
    w.mode = 'live'
    def fail(*args):
        raise RuntimeError('Broker rejected update')
    monkeypatch.setattr(w.broker, 'update_protective_stop', fail)
    with pytest.raises(RuntimeError):
        w.modify_position(target_price=120, stop_price=90)
    assert w.position.hard_stop_price == old_stop
    assert w.position.target_price == old_target


@pytest.mark.parametrize('value', [-1, float('nan'), float('inf')])
def test_invalid_position_edits_leave_trade_unchanged(tmp_path, monkeypatch, value):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.enter('CALL', NOW, 100)
    old_target = w.position.target_price
    with pytest.raises(ValueError):
        w.modify_position(target_price=value)
    assert w.position.target_price == old_target


def worker_with_signals(tmp_path, monkeypatch, trends=('UP', 'UP', 'UP')):
    worker = make_worker(IndexConsensusWorker, tmp_path, monkeypatch)
    worker.manual_paused = False
    mapping = {}
    for inst, trend in zip(worker.indices.values(), trends):
        worker.candles[inst.security_id] = [Candle(inst.security_id, NOW-timedelta(minutes=3), 100, 101, 99, 100, 0), Candle(inst.security_id, NOW-timedelta(minutes=2), 100, 101, 99, 100, 0), Candle(inst.security_id, NOW-timedelta(minutes=1), 100, 101, 99, 100, 0)]

        mapping[inst.security_id] = trend
    armed_side = ('CALL' if trends[0] == trends[2] == 'UP' else
                  'PUT' if trends[0] == trends[2] == 'DOWN' else None)
    for side, inst in (('CALL', worker.call), ('PUT', worker.put)):
        worker.candles[inst.security_id] = [Candle(inst.security_id, NOW-timedelta(minutes=3), 100, 101, 99, 100, 0), Candle(inst.security_id, NOW-timedelta(minutes=2), 100, 101, 99, 100, 0), Candle(inst.security_id, NOW-timedelta(minutes=1), 100, 101, 99, 100, 0)]

        mapping[inst.security_id] = ('UP' if side == armed_side else
                                     'DOWN' if armed_side else 'UP')
    def st(bars, period, multiplier):
        assert (period, multiplier) == (21, 1)
        return SimpleNamespace(trend=mapping[bars[-1].security_id] if bars else 'NEUTRAL', supertrend=99)
    monkeypatch.setattr('quick_scalp_live.index_consensus_worker.calculate_supertrend', st)
    worker._quotes = {sec: Tick(sec, NOW, price) for sec, price in
                      [('13', 25000), ('1001', 100), ('1002', 100)]}
    return worker


@pytest.mark.parametrize('side,opposite,trend', [('CALL', 'PUT', 'DOWN'), ('PUT', 'CALL', 'UP')])
def test_unanimous_reversal_exits_then_enters_immediately(tmp_path, monkeypatch, side, opposite, trend):
    w = worker_with_signals(tmp_path, monkeypatch, (trend,) * 3)
    w.update_trade_controls({'exit_rule': 'TWO_INDICES'})
    w.enter(side, NOW, 100)
    old_trade = w.position.trade_id
    gate_calls = []
    def gate(strategy_id, entry_side):
        assert w.position is None
        gate_calls.append(entry_side)
        return True, 'OK'
    w._can_enter_callback = gate
    w._check_signal_exit(NOW)
    assert gate_calls == [opposite]
    assert w.position.side == opposite
    assert w.position.trade_id != old_trade
    assert w.position.entry_stage == 0


def test_fixed_target_reenters_in_same_running_minute(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch, ('UP',) * 3)
    w.update_trade_controls({'target_points': 10})
    w.enter('CALL', NOW, 100)
    old_trade = w.position.trade_id
    w._can_enter_callback = lambda *args: (True, 'OK')
    for security_id in ('13', '51', '25'):
        w.on_tick(Tick(security_id, NOW + timedelta(seconds=4), 25000))
    w.on_tick(Tick('1001', NOW + timedelta(seconds=5), 110))
    assert w.position is not None
    assert w.position.side == 'CALL'
    assert w.position.trade_id != old_trade
    assert w.position.is_reentry
    assert w.position.entry_stage == 1


@pytest.mark.parametrize('percent,above,trigger', [(10, 109, 108), (20, 97, 96)])
def test_percent_retrace_exit_uses_rising_high(tmp_path, monkeypatch, percent, above, trigger):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.update_trade_controls({'target_points': 0, 'retrace_percent': percent, 'retrace_points': 1})
    w.enter('CALL', NOW, 100)
    w.on_tick(Tick('1001', NOW + timedelta(seconds=1), 120))
    w.on_tick(Tick('1001', NOW + timedelta(seconds=2), above))
    assert w.position is not None
    assert w.position.highest_price == 120
    w.on_tick(Tick('1001', NOW + timedelta(seconds=3), trigger))
    assert w.position is None


@pytest.mark.parametrize('block', ['exit_failed', 'paused', 'stale_quote', 'risk', 'two_indices'])
def test_reversal_respects_exit_confirmation_and_entry_gates(tmp_path, monkeypatch, block):
    trends = ('DOWN', 'UP', 'DOWN') if block == 'two_indices' else ('DOWN',) * 3
    w = worker_with_signals(tmp_path, monkeypatch, trends)
    w.enter('CALL', NOW, 100)
    w.position.exit_plan['exit_rule'] = 'TWO_INDICES'
    old_trade = w.position.trade_id
    w._can_enter_callback = lambda *args: (block != 'risk', 'BLOCKED')
    if block == 'exit_failed':
        monkeypatch.setattr(w, 'close', lambda *args: None)
    if block == 'paused':
        w.manual_paused = True
    if block == 'stale_quote':
        w._quotes['1002'] = Tick('1002', NOW - timedelta(seconds=11), 100)
    w._check_signal_exit(NOW)
    if block == 'exit_failed':
        assert w.position.trade_id == old_trade
    else:
        assert w.position is None


@pytest.mark.parametrize('trends,side', [
    (('UP', 'UP', 'UP'), 'CALL'), (('DOWN', 'DOWN', 'DOWN'), 'PUT'),
    (('UP', 'UP', 'DOWN'), None), (('DOWN', 'UP', 'DOWN'), None),
    (('UP', 'NEUTRAL', 'UP'), None),
])
def test_three_index_entry(tmp_path, monkeypatch, trends, side):
    w = worker_with_signals(tmp_path, monkeypatch, trends)
    w.evaluate_entry(NOW, lambda *args: (True, 'OK'))
    assert (w.position.side if w.position else None) == side
    if side:
        assert w.position.security_id in {'1001', '1002'}
        assert w.position.hard_stop_price == 0
        assert not w.position.exit_plan['target_enabled']


@pytest.mark.parametrize('failure', ['stale', 'forming', 'misaligned', 'missing', 'paused', 'gate', 'quote'])
def test_entry_blocks_invalid_data(tmp_path, monkeypatch, failure):
    w = worker_with_signals(tmp_path, monkeypatch)
    now = NOW
    if failure == 'stale': now += timedelta(minutes=1)
    if failure == 'forming': now -= timedelta(seconds=1)
    if failure == 'misaligned': w.candles['25'][-1] = replace(w.candles['25'][-1], timestamp=NOW-timedelta(minutes=2))
    if failure == 'missing': w.candles['25'] = []
    if failure == 'paused': w.manual_paused = True
    if failure == 'quote': w._quotes.pop('1001')
    w.evaluate_entry(now, lambda *args: (failure != 'gate', 'BLOCKED'))
    assert w.position is None


@pytest.mark.parametrize('side', ['CALL', 'PUT'])
@pytest.mark.parametrize('opposing', [0, 1, 2, 3])
def test_two_opposing_signals_exit_all_lots(tmp_path, monkeypatch, side, opposing):
    same, against = ('UP', 'DOWN') if side == 'CALL' else ('DOWN', 'UP')
    w = worker_with_signals(tmp_path, monkeypatch, (against,) * opposing + (same,) * (3-opposing))
    w.update_trade_controls({'entry_lots': 3, 'exit_rule': 'TWO_INDICES'})
    w.enter(side, NOW, 100)
    w.manual_paused = True  # Pausing entry must not pause exits.
    w._check_signal_exit(NOW)
    # In this fixture the first two names are NIFTY and SENSEX. N2 exits only
    # when NIFTY and BANK NIFTY (the first and third names) both oppose.
    assert (w.position is None) == (opposing == 3)
    if w.position:
        assert w.position.lots == 3


@pytest.mark.parametrize('target,sl,price,exited', [
    (0, 0, 500, False), (0, 0, 1, False), (10, 0, 110, True),
    (0, 8, 92, True), (10, 8, 105, False),
])
def test_independent_optional_overrides(tmp_path, monkeypatch, target, sl, price, exited):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.update_trade_controls({'target_points': target, 'sl_points': sl})
    w.enter('CALL', NOW, 100)
    w.on_tick(Tick('1001', NOW + timedelta(seconds=1), price))
    assert (w.position is None) == exited


def test_settings_and_open_trade_restore(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 2, 'target_points': 15, 'sl_points': 7})
    w.enter('CALL', NOW, 100)
    trade_id = w.position.trade_id
    w.reset_day(NOW.date())
    assert w.position.trade_id == trade_id
    assert w.position.exit_plan['target_enabled']
    assert w.trade_controls()['sl_points'] == 7


def test_open_partial_accepts_absolute_price(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 2})
    w.enter('CALL', NOW, 100)
    result = w.configure_partial_exit(1, 117)
    assert result['partial_exit_price'] == 117
    assert result['partial_target_points'] == 17
    assert w.position.exit_plan['partial_exit_price'] == 117


def test_restore_migrates_absolute_partial_saved_as_points(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 2})
    w.enter('CALL', NOW, 100)
    w.position.exit_plan.update(partial_exit_lots=1,
                                partial_target_points=117,
                                partial_exit_price=217)
    w.save_day()
    w.reset_day(NOW.date())
    assert w.position.exit_plan['partial_target_points'] == 17
    assert w.position.exit_plan['partial_exit_price'] == 117


@pytest.mark.parametrize('spot,step,expected', [
    (23075, 50, (23050, 23100)), (23050.05, 50, (23050, 23100)),
    (23099.95, 50, (23050, 23100)), (23100, 50, (23050, 23150)),
    (74650, 100, (74600, 74700)), (74700, 100, (74600, 74800)),
])
def test_itm_strike_selection(tmp_path, monkeypatch, spot, step, expected):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.settings.strike_step = step
    monkeypatch.setattr('quick_scalp_live.ma_worker.MaCrossoverWorker._contracts',
                        lambda self, rest, spot, now, strikes: strikes)
    assert w._contracts(None, spot, NOW) == expected


def test_selected_pair_is_not_reloaded_or_switched_while_open(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.call = replace(w.call, strike=23050)
    w.put = replace(w.put, strike=23100)
    def unexpected(*args):
        pytest.fail('Contracts must not be reloaded')
    monkeypatch.setattr(w, '_contracts', unexpected)
    assert not w.check_dynamic_strike_switch(23075, NOW, None, unexpected)
    w.enter('CALL', NOW, 100)
    assert not w.check_dynamic_strike_switch(23275, NOW, None, unexpected)
    assert w.call.strike == 23050


def test_dynamic_strike_switch_uses_completed_close_and_ten_point_hysteresis(
        tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch, trends=('UP', 'DOWN', 'UP'))
    w.call = replace(w.call, strike=23950)
    w.put = replace(w.put, strike=24000)
    monkeypatch.setattr(w, '_signal', lambda *args, **kwargs:
                        SimpleNamespace(entry_side=None))
    monkeypatch.setattr(
        'quick_scalp_live.ma_worker.MaCrossoverWorker._contracts',
        lambda self, rest, spot, now, strikes:
        (replace(w.call, strike=strikes[0]), replace(w.put, strike=strikes[1])))
    added = []
    minute = NOW.replace(second=0, microsecond=0) - timedelta(minutes=1)

    # A live tick beyond the boundary is ignored while the completed close is
    # still inside the +10 point buffer.
    w.candles[w.nifty.security_id] = [
        Candle(w.nifty.security_id, minute, 24000, 24020, 23990, 24009, 1)]
    assert not w.check_dynamic_strike_switch(24025, NOW, None, added.extend)
    assert (w.call.strike, w.put.strike) == (23950, 24000)

    # 24011 is beyond the band and confirms the next pair.
    w.candles[w.nifty.security_id] = [
        Candle(w.nifty.security_id, minute, 24000, 24020, 23990, 24011, 1)]
    rest = SimpleNamespace(intraday=lambda *args: [])
    assert w.check_dynamic_strike_switch(23995, NOW, rest, added.extend)
    assert (w.call.strike, w.put.strike) == (24000, 24050)
    assert len(added) == 2


def test_dynamic_strikes_are_locked_while_index_entry_is_armed(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.call = replace(w.call, strike=23950)
    w.put = replace(w.put, strike=24000)
    minute = NOW.replace(second=0, microsecond=0) - timedelta(minutes=1)
    w.candles[w.nifty.security_id] = [
        Candle(w.nifty.security_id, minute, 24000, 24030, 23990, 24020, 1)]
    monkeypatch.setattr(w, '_signal', lambda *args, **kwargs:
                        SimpleNamespace(entry_side='CALL'))
    monkeypatch.setattr(w, '_contracts', lambda *args: pytest.fail(
        'Armed option pair must remain locked'))
    assert not w.check_dynamic_strike_switch(24020, NOW, None, lambda _: None)


def test_explicit_offset_change_can_refresh_an_armed_pair_once(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.call = replace(w.call, strike=23950)
    w.put = replace(w.put, strike=24000)
    minute = NOW.replace(second=0, microsecond=0) - timedelta(minutes=1)
    w.candles[w.nifty.security_id] = [
        Candle(w.nifty.security_id, minute, 24000, 24030, 23990, 24020, 1)]
    w._force_strike_refresh = True
    w._quotes[w.nifty.security_id] = Tick(w.nifty.security_id, NOW, 24020)
    monkeypatch.setattr(w, '_signal', lambda *args, **kwargs:
                        SimpleNamespace(entry_side='CALL'))
    monkeypatch.setattr(
        'quick_scalp_live.ma_worker.MaCrossoverWorker._contracts',
        lambda self, rest, spot, now, strikes:
        (replace(w.call, strike=strikes[0]), replace(w.put, strike=strikes[1])))
    added = []
    rest = SimpleNamespace(intraday=lambda *args: [])

    assert w.check_dynamic_strike_switch(24020, NOW, rest, added.extend)
    assert (w.call.strike, w.put.strike) == (24000, 24050)
    assert w._force_strike_refresh is False
    assert len(added) == 2


def test_stale_index_quote_reuses_recent_finalized_history_without_second_rest_call(
        tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    minute = NOW.replace(second=0, microsecond=0) - timedelta(minutes=1)
    w.candles[w.nifty.security_id] = [
        Candle(w.nifty.security_id, minute, 24000, 24010, 23990, 24005, 1)]
    w._last_finalized_index_refresh = NOW
    w._rest = SimpleNamespace(intraday=lambda *args: pytest.fail(
        'Finalized history should be reused without another REST call'))

    quote = w._refresh_stale_index_quote(NOW)

    assert quote.price == 24005
    assert quote.timestamp == NOW
    assert w._quotes[w.nifty.security_id] == quote


def test_selected_option_histories_are_reconciled_from_finalized_rest(
        tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    minute = NOW.replace(second=0, microsecond=0) - timedelta(minutes=1)
    call_bar = Candle(w.call.security_id, minute, 100, 110, 99, 108, 1)
    put_bar = Candle(w.put.security_id, minute, 100, 101, 90, 92, 1)
    w._rest = SimpleNamespace(intraday=lambda instrument, *args:
                              [call_bar] if instrument.side == 'CALL' else [put_bar])
    w._option_entry_cache = {'stale': (('stale',), 'UP', [])}

    w._refresh_finalized_option_histories(NOW)

    assert w.candles[w.call.security_id] == [call_bar]
    assert w.candles[w.put.security_id] == [put_bar]
    assert w._option_entry_cache == {}


def test_scheduled_finalized_evaluation_runs_at_three_and_six_seconds(
        tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(w, '_refresh_finalized_index_histories',
                        lambda now: calls.append(('index', now.second)))
    monkeypatch.setattr(w, '_refresh_finalized_option_histories',
                        lambda now: calls.append(('options', now.second)))
    monkeypatch.setattr(w, 'evaluate_entry',
                        lambda now, can_enter: calls.append(('entry', now.second)))

    assert not w.scheduled_finalized_evaluation(NOW.replace(second=2), lambda *_: (True, 'OK'))
    assert w.scheduled_finalized_evaluation(NOW.replace(second=3), lambda *_: (True, 'OK'))
    assert not w.scheduled_finalized_evaluation(NOW.replace(second=5), lambda *_: (True, 'OK'))
    assert w.scheduled_finalized_evaluation(NOW.replace(second=6), lambda *_: (True, 'OK'))
    assert [item for item in calls if item[0] == 'entry'] == [('entry', 3), ('entry', 6)]


@pytest.mark.parametrize('key,value', [('sl_points',-1),('target_points',float('nan')),('entry_lots',1.5)])
def test_invalid_settings_rejected(tmp_path, monkeypatch, key, value):
    w = worker_with_signals(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        w.update_trade_controls({key: value})


def test_real_supertrend_and_warmup(tmp_path, monkeypatch):
    from quick_scalp_live.indicators import calculate_supertrend
    w = worker_with_signals(tmp_path, monkeypatch)
    monkeypatch.setattr('quick_scalp_live.index_consensus_worker.calculate_supertrend', calculate_supertrend)
    assert not w._signal(NOW).valid
    prior = NOW.replace(hour=9, minute=15) - timedelta(days=1)
    for inst in w.indices.values():
        previous = [Candle(inst.security_id, prior+timedelta(minutes=i),
                           100+i, 102+i, 99+i, 101+i, 0) for i in range(63)]
        current = [Candle(inst.security_id, NOW-timedelta(minutes=offset),
                          200, 202, 199, 201, 0) for offset in (3, 2, 1)]
        w.candles[inst.security_id] = previous + current
    assert w._signal(NOW).entry_side == 'CALL'


def test_stale_reversals_do_not_exit(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch, ('DOWN', 'DOWN', 'DOWN'))
    w.enter('CALL', NOW, 100)
    w._check_signal_exit(NOW + timedelta(minutes=3))
    assert w.position is not None


def test_target_exit_reenters_on_next_fresh_alignment_with_same_lots(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 3, 'target_points': 10})
    w.evaluate_entry(NOW, lambda *args: (True, 'OK'))
    w.on_tick(Tick('1001', NOW+timedelta(seconds=1), 110))
    w.evaluate_entry(NOW+timedelta(seconds=2), lambda *args: (True, 'OK'))
    assert w.position is None
    assert w._entry_cycle()['reentry_allowed'] is True
    # Paper fills use wall-clock timestamps; pin the exit to this simulated
    # market minute before checking the next completed-minute entry gate.
    w.last_exit_at = NOW + timedelta(seconds=1)
    reentry_at = NOW + timedelta(minutes=1)
    for inst in (w.call, w.put):
        w.candles[inst.security_id][-1] = replace(
            w.candles[inst.security_id][-1], timestamp=NOW)
    for security_id in ('13', '1001', '1002'):
        w._quotes[security_id] = Tick(security_id, reentry_at, 100)
    monkeypatch.setattr(w, '_signal', lambda now=None, **kwargs: SimpleNamespace(
        valid=True, entry_side='CALL', blocking_reason='ENTRY_READY'))
    w.evaluate_entry(reentry_at, lambda *args: (True, 'OK'))
    assert w.position is not None, w.entry_gate_reason
    assert w.position.lots == 3
    assert w.position.is_reentry


def test_non_target_exit_does_not_reenter_same_alignment(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.enter('CALL', NOW, 100)
    w.close('Dashboard Manual Exit', 101)
    assert w.position is None
    assert w._entry_cycle()['reentry_allowed'] is False
    later = NOW + timedelta(minutes=1)
    for inst in (w.call, w.put):
        w.candles[inst.security_id][-1] = replace(w.candles[inst.security_id][-1], timestamp=NOW)
    for security_id in ('13', '1001'):
        w._quotes[security_id] = Tick(security_id, later, 100)
    monkeypatch.setattr(w, '_signal', lambda now=None, **kwargs: SimpleNamespace(
        valid=True, entry_side='CALL', blocking_reason='ENTRY_READY'))
    w.evaluate_entry(later, lambda *args: (True, 'OK'))
    assert w.position is None
    assert w.entry_gate_reason == 'REENTRY_LOCKED_WAITING_FOR_FRESH_SIGNAL'


@pytest.mark.parametrize('strategy', ['N2', 'S2', 'N4'])
@pytest.mark.parametrize('side', ['CALL', 'PUT'])
@pytest.mark.parametrize('break_leg', ['selected', 'opposite'])
def test_option_break_then_confirmation_reenters_unchanged_index_arm(
        tmp_path, monkeypatch, strategy, side, break_leg):
    if strategy == 'N4':
        from test_nifty_st_arm import worker
        w = worker(tmp_path, monkeypatch)
        w._rest = None
    elif strategy == 'N2':
        from test_nifty_st import setup_worker
        w = setup_worker(tmp_path, monkeypatch)
    else:
        from test_sensex_st import setup_sensex_worker
        w = setup_sensex_worker(tmp_path, monkeypatch)
    monkeypatch.setattr(w, '_signal', lambda *args, **kwargs: SimpleNamespace(
        valid=True, entry_side=side, blocking_reason='ENTRY_READY'))
    selected = w.call if side == 'CALL' else w.put
    opposite = w.put if side == 'CALL' else w.call
    trends = {selected.security_id: 'UP', opposite.security_id: 'DOWN'}
    monkeypatch.setattr(w, '_option_entry_trend', lambda sid: trends[sid])
    w.enter(side, NOW, 100)
    w.close('Retrace Exit', 99)
    w.last_exit_at = NOW

    def evaluate(minute, allowed=True):
        at = NOW+timedelta(minutes=minute)
        for inst in (w.call, w.put):
            w.candles[inst.security_id][-1] = replace(
                w.candles[inst.security_id][-1], timestamp=at-timedelta(minutes=1))
            w._quotes[inst.security_id] = Tick(inst.security_id, at, 100)
        w._quotes[w.nifty.security_id] = Tick(w.nifty.security_id, at, 25000)
        w.evaluate_entry(at, lambda *args: (allowed, 'OK' if allowed else 'RISK_BLOCKED'))

    if strategy == 'N2':
        evaluate(1, allowed=False)
        assert w.position is None
        evaluate(1)
        assert w.position is not None  # current valid conditions permit N2 reentry
        assert w.position.side == side
        return
    evaluate(1)
    assert w.position is None  # unchanged confirmation is not a new signal
    trends[selected.security_id if break_leg == 'selected' else opposite.security_id] = 'DOWN' if break_leg == 'selected' else 'UP'
    evaluate(2)
    assert w.position is None
    trends[selected.security_id] = 'UP'
    trends[opposite.security_id] = 'DOWN'
    evaluate(2)
    assert w.position is None  # edits to the same completed bar cannot unlock
    evaluate(3, allowed=False)
    assert w.position is None  # a fresh signal never bypasses the risk gate
    evaluate(3)
    assert w.position is not None
    assert w.position.side == side
    assert w._entry_cycle()['option_reset_bar'] is None


@pytest.mark.parametrize('invalid', ['NEUTRAL', 'STALE'])
def test_invalid_option_data_does_not_reset_reentry_lock(tmp_path, monkeypatch, invalid):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.enter('CALL', NOW, 100)
    w.close('Retrace Exit', 99)
    w.last_exit_at = NOW
    monkeypatch.setattr(w, '_signal', lambda *args, **kwargs: SimpleNamespace(
        valid=True, entry_side='CALL', blocking_reason='ENTRY_READY'))
    at = NOW+timedelta(minutes=1)
    for inst in (w.nifty, w.call, w.put):
        w._quotes[inst.security_id] = Tick(inst.security_id, at, 100)
    if invalid == 'NEUTRAL':
        for inst in (w.call, w.put):
            w.candles[inst.security_id][-1] = replace(w.candles[inst.security_id][-1], timestamp=NOW)
        monkeypatch.setattr(w, '_option_entry_trend', lambda sid: 'NEUTRAL')
    w.evaluate_entry(at, lambda *args: (True, 'OK'))
    assert w.position is None
    assert not w._entry_cycle().get('option_reset_bar')


@pytest.mark.parametrize('path,action', [
    ('/strategies/index-consensus/trade-controls', 'index_consensus_control'),
    ('/strategies/sensex/s7/trade_controls', 'sensex_control'),
])
def test_card_api_controls(path, action):
    from fastapi.testclient import TestClient
    from quick_scalp_live.dashboard import DashboardServer
    calls = []
    def control(name, payload):
        calls.append((name, payload))
        return {'ok': True}
    server = DashboardServer('127.0.0.1', 8787, 'operator', 'test-password-long-enough',
                             lambda: {}, control)
    client = TestClient(server.app)
    response = client.post(path, json={'settings': {'target_points': 10, 'sl_points': 0}},
                           auth=('operator', 'test-password-long-enough'),
                           headers={'X-Requested-With': 'quick-scalp-dashboard'})
    assert response.status_code == 200
    assert calls[-1][0] == action
    assert calls[-1][1]['settings']['sl_points'] == 0


@pytest.mark.parametrize('side', ['CALL', 'PUT'])
@pytest.mark.parametrize('rule,opposing,exit_expected', [
    ('TWO_INDICES', 1, False), ('TWO_INDICES', 2, False),
    ('ANY_INDEX', 0, False), ('ANY_INDEX', 1, True),
])
def test_selected_index_exit_rule(tmp_path, monkeypatch, side, rule, opposing, exit_expected):
    same, against = ('UP', 'DOWN') if side == 'CALL' else ('DOWN', 'UP')
    w = worker_with_signals(tmp_path, monkeypatch, (against,) * opposing + (same,) * (3-opposing))
    w.update_trade_controls({'exit_rule': rule})
    w.enter(side, NOW, 100)
    w._check_signal_exit(NOW)
    assert (w.position is None) == exit_expected


@pytest.mark.parametrize('side', ['CALL', 'PUT'])
def test_current_strike_exit_requires_post_entry_green_to_red(tmp_path, monkeypatch, side):
    w = worker_with_signals(tmp_path, monkeypatch, ('DOWN', 'DOWN', 'DOWN'))
    trend = ['DOWN']
    monkeypatch.setattr(w, '_option_trend', lambda security_id: trend[0])
    w.update_trade_controls({'exit_rule': 'HELD_OPTION'})
    w.enter(side, NOW, 100)
    security_id = w.position.security_id
    def bar(minute):
        return Candle(security_id, NOW+timedelta(minutes=minute), 100, 101, 99, 100, 0)
    w.on_completed_candle(bar(0), NOW+timedelta(minutes=1), lambda *a: (False, 'TEST'))
    assert w.position is not None  # Initially red is not a reversal.
    trend[0] = 'UP'
    w.on_completed_candle(bar(1), NOW+timedelta(minutes=2), lambda *a: (False, 'TEST'))
    assert w.position.exit_plan['option_seen_green']
    w.save_day()
    w.restore_day()
    assert w.position.exit_plan['exit_rule'] == 'HELD_OPTION'
    trend[0] = 'DOWN'
    w.on_completed_candle(bar(2), NOW+timedelta(minutes=3), lambda *a: (False, 'TEST'))
    assert w.position is None


def test_exit_rule_settings_apply_only_to_next_entry(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch, ('UP', 'UP', 'UP'))
    assert w.trade_controls()['exit_rule'] == 'NIFTY_TWO_OF_THREE_1M'
    w.enter('CALL', NOW, 100)
    w.update_trade_controls({'exit_rule': 'ANY_INDEX'})
    w._check_signal_exit(NOW)
    assert w.position.exit_plan['exit_rule'] == 'NIFTY_TWO_OF_THREE_1M'
    with pytest.raises(ValueError):
        w.update_trade_controls({'exit_rule': 'INVALID'})
    assert w.trade_controls()['exit_rule'] == 'ANY_INDEX'


@pytest.mark.parametrize('trends,exit_expected', [
    (('UP', 'UP', 'DOWN'), True),
    (('DOWN', 'DOWN', 'UP'), False),
])
def test_default_exit_uses_designated_completed_three_minute_index(
        tmp_path, monkeypatch, trends, exit_expected):
    w = worker_with_signals(tmp_path, monkeypatch, trends)
    w.settings.index_name = 'SENSEX'
    assert w.trade_controls()['exit_rule'] == 'PRIMARY_INDEX_3M'
    w.enter('CALL', NOW, 100)
    w._check_signal_exit(NOW)
    assert (w.position is None) == exit_expected


@pytest.mark.parametrize('side,index_against,current_against,opposite_against', [
    ('CALL', True, True, False),
    ('CALL', True, False, True),
    ('CALL', False, True, True),
    ('PUT', True, True, False),
    ('PUT', True, False, True),
    ('PUT', False, True, True),
])
def test_nifty_default_exits_when_two_of_three_one_minute_signals_turn_against(
        tmp_path, monkeypatch, side, index_against, current_against, opposite_against):
    against_index = 'DOWN' if side == 'CALL' else 'UP'
    same_index = 'UP' if side == 'CALL' else 'DOWN'
    w = worker_with_signals(
        tmp_path, monkeypatch,
        (against_index if index_against else same_index,) * 3)
    w.settings.index_name = 'NIFTY'
    assert w.trade_controls()['exit_rule'] == 'NIFTY_TWO_OF_THREE_1M'
    w.enter(side, NOW, 100)
    current = w.call if side == 'CALL' else w.put
    opposite = w.put if side == 'CALL' else w.call
    monkeypatch.setattr(
        w, '_option_trend',
        lambda security_id: ('DOWN' if current_against else 'UP')
        if security_id == current.security_id else
        ('UP' if opposite_against else 'DOWN'))
    w._check_signal_exit(NOW)
    assert w.position is None


def test_nifty_default_does_not_exit_with_only_one_opposing_signal(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch, ('DOWN', 'DOWN', 'DOWN'))
    w.settings.index_name = 'NIFTY'
    w.enter('CALL', NOW, 100)
    monkeypatch.setattr(w, '_option_trend', lambda security_id: 'UP' if security_id == w.call.security_id else 'DOWN')
    w._check_signal_exit(NOW)
    assert w.position is not None


@pytest.mark.parametrize('offset', [-1, 1])
def test_option_reversal_rejects_forming_or_stale_bar(tmp_path, monkeypatch, offset):
    w = worker_with_signals(tmp_path, monkeypatch)
    monkeypatch.setattr(w, '_option_trend', lambda sec: 'UP')
    w.update_trade_controls({'exit_rule': 'HELD_OPTION'})
    w.enter('CALL', NOW, 100)
    monkeypatch.setattr(w, '_option_trend', lambda sec: 'DOWN')
    w.candles['1001'] = [Candle('1001', NOW+timedelta(minutes=1), 100, 101, 99, 100, 0)]
    w._check_signal_exit(NOW+timedelta(minutes=2, seconds=offset*60))
    assert w.position is not None


@pytest.mark.parametrize('index', ['NIFTY', 'SENSEX'])
def test_card_exit_defaults_persist_and_drive_ticks(tmp_path, monkeypatch, index):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.strategy_id = index + '_INDEX_CONSENSUS'
    w.settings.index_name = index
    values = dict(entry_lots=3, partial_exit_lots=1, partial_exit_price=10,
                  retrace_points=5)
    w.update_trade_controls(values)
    w.load_trade_controls()
    assert all(w.trade_controls()[key] == value for key, value in values.items())
    w.enter('CALL', NOW, 100)
    quantity = w.position.remaining_quantity
    w.update_trade_controls(dict(partial_exit_lots=0, retrace_points=0))
    assert w.position.exit_plan['retrace_points'] == 5
    w.on_tick(Tick('1001', NOW + timedelta(seconds=1), 110))
    expected = quantity * 2 // 3
    assert w.position.remaining_quantity == expected
    w.on_tick(Tick('1001', NOW + timedelta(seconds=2), 106))
    assert w.position is not None
    w.on_tick(Tick('1001', NOW + timedelta(seconds=3), 105))
    assert w.position is None


@pytest.mark.parametrize('values', [
    dict(partial_exit_lots=1),
    dict(entry_lots=2, partial_exit_lots=2, partial_exit_price=110),
    dict(entry_lots=2, partial_exit_lots=1, partial_exit_price=0),
    dict(partial_exit_lots=-1), dict(partial_exit_lots=0.5),
    dict(partial_exit_price=float('nan')), dict(retrace_points=-1),
    dict(retrace_points=float('inf')),
])
def test_invalid_card_exit_defaults_are_not_saved(tmp_path, monkeypatch, values):
    w = worker_with_signals(tmp_path, monkeypatch)
    before = w.trade_controls()
    with pytest.raises(ValueError):
        w.update_trade_controls(values)
    assert w.trade_controls() == before


@pytest.mark.parametrize('valid', [True, False])
@pytest.mark.parametrize('side', ['CALL', 'PUT'])
def test_fresh_loss_of_alignment_resets_closed_cycle(tmp_path, monkeypatch, valid, side):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.enter(side, NOW, 100)
    w.close('Retrace Exit', 95)
    w.last_exit_at = NOW
    later = NOW + timedelta(minutes=1)
    monkeypatch.setattr(w, '_signal', lambda now=None, **kwargs: SimpleNamespace(
        valid=valid, entry_side=None, blocking_reason='WAITING_FOR_ALL_THREE_INDICES'))
    w.evaluate_entry(later, lambda *args: (True, 'OK'))
    assert w.position is None
    # Fresh mixed signals end the old cycle; stale/missing data cannot unlock it.
    assert w._entry_cycle()['fills'] == (0 if valid else 1)
    for inst in (w.call, w.put):
        w.candles[inst.security_id][-1] = replace(
            w.candles[inst.security_id][-1], timestamp=NOW)
    for inst in (w.nifty, w.call, w.put):
        w._quotes[inst.security_id] = Tick(inst.security_id, later, 100)
    selected = w.call if side == 'CALL' else w.put
    monkeypatch.setattr(
        w, '_option_entry_trend',
        lambda security_id: 'UP' if security_id == selected.security_id else 'DOWN')
    monkeypatch.setattr(w, '_signal', lambda now=None, **kwargs: SimpleNamespace(
        valid=True, entry_side=side, blocking_reason='ENTRY_READY'))
    w.evaluate_entry(later, lambda *args: (True, 'OK'))
    if valid:
        assert w.position is not None, w.entry_gate_reason
        assert not w.position.is_reentry
    else:
        assert w.position is None
        assert w.entry_gate_reason == 'REENTRY_LOCKED_WAITING_FOR_FRESH_SIGNAL'


@pytest.mark.parametrize('index', ['NIFTY', 'SENSEX'])
@pytest.mark.parametrize('side,direction', [('CALL', 'UP'), ('PUT', 'DOWN')])
@pytest.mark.parametrize('selected_trend,opposite_trend,enters,reason', [
    ('UP', 'DOWN', True, None),
    ('DOWN', 'DOWN', False, 'WAITING_FOR_SELECTED_OPTION_GREEN'),
    ('UP', 'UP', False, 'WAITING_FOR_OPPOSITE_OPTION_RED'),
])
def test_one_minute_selected_green_and_opposite_red_for_both_indices(
        tmp_path, monkeypatch, index, side, direction,
        selected_trend, opposite_trend, enters, reason):
    w = worker_with_signals(tmp_path, monkeypatch, (direction,) * 3)
    w.settings.index_name = index
    selected = w.call if side == 'CALL' else w.put
    opposite = w.put if side == 'CALL' else w.call
    checked = []
    def trend(security_id):
        checked.append(security_id)
        return selected_trend if security_id == selected.security_id else opposite_trend
    monkeypatch.setattr(w, '_option_entry_trend', trend)
    w.evaluate_entry(NOW, lambda *args: (True, 'OK'))
    # Both readings must be valid before recording a fresh confirmation reset.
    expected_checks = [selected.security_id, opposite.security_id]
    assert checked == expected_checks
    assert bool(w.position) == enters
    if not w.position:
        assert w.entry_gate_reason == reason


@pytest.mark.parametrize('index,required', [('NIFTY', 5), ('SENSEX', 5)])
def test_status_counts_both_one_minute_option_checks(tmp_path, monkeypatch, index, required):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.settings.index_name = index
    matrix = w.status({})['index_signals']
    assert matrix['entry_required_count'] == required
    assert matrix['entry_timeframe'] == 'INDEX_3M_OPTION_1M'
    assert matrix['option_signals']['CALL']['trend'] == 'UP'
    assert matrix['option_signals']['PUT']['trend'] == 'DOWN'


def test_stale_option_supertrend_blocks_entry(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.candles[w.call.security_id][-1] = replace(w.candles[w.call.security_id][-1], timestamp=NOW-timedelta(minutes=2))
    w.evaluate_entry(NOW, lambda *args: (True, 'OK'))
    assert w.position is None
    assert w.entry_gate_reason == 'WAITING_FOR_FRESH_OPTION_SUPERTREND'


def test_option_trend_cache_survives_alternating_securities(tmp_path, monkeypatch):
    """Held/opposite lookups alternate; neither should evict the other."""
    w = worker_with_signals(tmp_path, monkeypatch)
    calls = []
    import quick_scalp_live.index_consensus_worker as module
    stub = module.calculate_supertrend

    def counting(bars, period, multiplier):
        calls.append(bars[-1].security_id)
        return stub(bars, period, multiplier)
    monkeypatch.setattr(module, 'calculate_supertrend', counting)
    call_id, put_id = w.call.security_id, w.put.security_id

    for _ in range(5):
        w._option_trend(call_id)
        w._option_trend(put_id)
        w._option_entry_trend(call_id)
        w._option_entry_trend(put_id)
    assert sorted(calls) == sorted([call_id, put_id] * 2)  # trend + entry trend, once each

    # A genuinely new last bar must invalidate only that security.
    calls.clear()
    last = w.candles[call_id][-1]
    w.candles[call_id] = [*w.candles[call_id], replace(last, timestamp=last.timestamp + timedelta(minutes=1))]
    w._option_trend(call_id)
    w._option_trend(put_id)
    assert calls == [call_id]
