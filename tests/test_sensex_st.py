from datetime import timedelta
from types import SimpleNamespace

import pytest

from quick_scalp_live.models import Candle, Tick
from quick_scalp_live.sensex_st_worker import SensexStWorker
from test_trade_controls import make_worker, NOW


def setup_sensex_worker(tmp_path, monkeypatch, direction='UP'):
    def factory(settings, *args, **kwargs):
        settings.index_name = 'SENSEX'
        settings.ma_crossover_nifty_security_id = '51'
        return SensexStWorker(settings, *args, **kwargs)
    w = make_worker(factory, tmp_path, monkeypatch)
    w.manual_paused = False
    for inst in (*w.indices.values(), w.call, w.put):
        w.candles[inst.security_id] = [Candle(inst.security_id, NOW-timedelta(minutes=i),
            100, 101, 99, 100, 1) for i in range(10,0,-1)]
        w._quotes[inst.security_id] = Tick(inst.security_id, NOW, 100)
    def st(bars, period, multiplier):
        assert (period,multiplier) == (21,1)
        sid = bars[-1].security_id
        trend = direction if sid in {'13','25','51'} else (
            'UP' if (sid == w.call.security_id) == (direction=='UP') else 'DOWN')
        return SimpleNamespace(trend=trend, supertrend=100)
    monkeypatch.setattr('quick_scalp_live.index_consensus_worker.calculate_supertrend',st)
    return w


@pytest.mark.parametrize('direction,side',[('UP','CALL'),('DOWN','PUT')])
def test_sensex_and_banknifty_use_only_five_and_three_minute_direction(
        tmp_path,monkeypatch,direction,side):
    w=setup_sensex_worker(tmp_path,monkeypatch,direction)
    s=w._signal(NOW)
    assert s.valid and s.entry_side==side and s.armed_side==side and s.required_count==4
    assert s.counts[side]==4
    assert set(s.values)=={name+'_'+str(m)+'M'
                           for name in ('SENSEX','BANKNIFTY') for m in (5,3)}
    w.evaluate_entry(NOW,lambda *args:(True,'OK'))
    assert w.position.side==side


@pytest.mark.parametrize('index_id',['25','51'])
@pytest.mark.parametrize('minutes,length',[(5,2),(3,3)])
def test_any_conflicting_sensex_or_banknifty_stage_blocks_entry(
        tmp_path,monkeypatch,index_id,minutes,length):
    w=setup_sensex_worker(tmp_path,monkeypatch)
    def st(bars,*args):
        sid=bars[-1].security_id
        bad=sid==index_id and len(bars)==length
        return SimpleNamespace(trend='DOWN' if bad or sid==w.put.security_id else 'UP',supertrend=100)
    monkeypatch.setattr('quick_scalp_live.index_consensus_worker.calculate_supertrend',st)
    s=w._signal(NOW)
    assert s.entry_side is None and s.counts['CALL']==3
    assert not s.valid and s.armed_side is None
    assert s.blocking_reason == 'WAITING_FOR_SENSEX_5M_3M_ALIGNMENT'
    w.evaluate_entry(NOW,lambda *args:(True,'OK'))
    assert w.position is None


def test_s2_does_not_request_sensex_or_banknifty_one_minute_signal(
        tmp_path, monkeypatch):
    w = setup_sensex_worker(tmp_path, monkeypatch)
    def staged(self, now=None, *, include_running=False, timeframe_minutes=None):
        assert timeframe_minutes in (5, 3)
        return SimpleNamespace(
            valid=True, entry_side='CALL',
            checks={'CALL': {'SENSEX': True, 'BANKNIFTY': True},
                    'PUT': {'SENSEX': False, 'BANKNIFTY': False}},
            values={'SENSEX': {'trend': 'UP', 'value': 100},
                    'BANKNIFTY': {'trend': 'UP', 'value': 100}},
        )

    monkeypatch.setattr(
        'quick_scalp_live.index_consensus_worker.IndexConsensusWorker._signal',
        staged,
    )
    signal = w._signal(NOW)
    assert signal.valid and signal.armed_side == 'CALL' and signal.entry_side == 'CALL'
    assert signal.blocking_reason == 'ENTRY_READY'
    w.evaluate_entry(NOW, lambda *args: (True, 'OK'))
    assert w.position and w.position.side == 'CALL'


def test_conflicting_sensex_one_minute_state_does_not_block_entry(
        tmp_path, monkeypatch):
    w = setup_sensex_worker(tmp_path, monkeypatch)

    def st(bars, *_args):
        sid = bars[-1].security_id
        one_minute_index = sid == '51' and len(bars) == 10
        trend = 'DOWN' if one_minute_index or sid == w.put.security_id else 'UP'
        return SimpleNamespace(trend=trend, supertrend=100)

    monkeypatch.setattr(
        'quick_scalp_live.index_consensus_worker.calculate_supertrend', st)
    signal = w._signal(NOW)
    assert signal.valid and signal.entry_side == 'CALL'
    assert signal.blocking_reason == 'ENTRY_READY'
    w.evaluate_entry(NOW, lambda *args: (True, 'OK'))
    assert w.position and w.position.side == 'CALL'


def test_s2_has_no_clock_entry_window(tmp_path, monkeypatch):
    w = setup_sensex_worker(tmp_path, monkeypatch)
    assert w._entry_time_allowed(NOW.replace(hour=9, minute=0))
    assert w._entry_time_allowed(NOW.replace(hour=9, minute=31))
    assert w._entry_time_allowed(NOW.replace(hour=15, minute=30))


def test_s2_reentry_restores_dynamic_configured_size_without_fresh_full_alignment(
        tmp_path, monkeypatch):
    w = setup_sensex_worker(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 5})
    w.enter('CALL', NOW, 100)
    original = w.position.remaining_quantity
    monkeypatch.setattr(w, '_option_entry_trend', lambda security_id: 'UP')

    result = w.partial_close(2, 'Partial Target Hit', 105)

    assert result['ok']
    assert w.position.remaining_quantity == original
    assert 'pending_partial_reentry' not in w.position.exit_plan
    assert w.position.exit_plan['configured_size_reentry']['target_lots'] == 5
    assert w.position.exit_plan['configured_size_reentry']['missing_lots'] == 0
    assert 'Added 2 lot(s)' in result['reentry']


def test_sensex_default_exit_uses_sensex_index_three_minute(tmp_path,monkeypatch):
    w=setup_sensex_worker(tmp_path,monkeypatch)
    assert w.trade_controls()['exit_rule']=='INDEX_ST_3M'
    w.enter('CALL',NOW-timedelta(minutes=1),100)
    monkeypatch.setattr('quick_scalp_live.index_consensus_worker.calculate_supertrend',
        lambda bars,*args:SimpleNamespace(trend='DOWN' if bars[-1].security_id=='51' and len(bars)==3 else 'UP',supertrend=100))
    assert w._signal(NOW).entry_side is None
    w._check_signal_exit(NOW)
    assert w.position is None


def _hold_put_then_index_turns_up(tmp_path, monkeypatch):
    """A PUT held while Sensex 3m turns up and the CALL side is fully aligned."""
    w = setup_sensex_worker(tmp_path, monkeypatch, direction='UP')
    w.enter('PUT', NOW-timedelta(minutes=1), 100)
    w.cycle_allows_entry = lambda side, valid: True
    w._can_enter_callback = lambda *args: (True, 'OK')
    return w


def _fresh_quotes(w, at):
    for inst in (*w.indices.values(), w.call, w.put):
        w._quotes[inst.security_id] = Tick(inst.security_id, at, 100)


def test_index_st_exit_reverses_into_the_opposite_side_in_the_same_minute(
        tmp_path, monkeypatch):
    w = _hold_put_then_index_turns_up(tmp_path, monkeypatch)
    w._check_signal_exit(NOW)
    assert w.position is not None and w.position.side == 'CALL'
    assert w.last_exit_at is not None                 # the PUT really closed first


def test_index_st_reversal_stays_armed_for_the_rest_of_the_exit_minute(
        tmp_path, monkeypatch):
    w = _hold_put_then_index_turns_up(tmp_path, monkeypatch)
    green = {'ready': False}
    real = w._option_entry_trend
    monkeypatch.setattr(w, '_option_entry_trend', lambda sid: (
        real(sid) if green['ready'] or sid != w.call.security_id else 'DOWN'))
    w._check_signal_exit(NOW)
    assert w.position is None                         # CE not green yet: no entry
    assert w.entry_gate_reason == 'WAITING_FOR_SELECTED_OPTION_GREEN'
    w.last_exit_at = NOW
    green['ready'] = True
    _fresh_quotes(w, NOW+timedelta(seconds=20))
    w.evaluate_entry(NOW+timedelta(seconds=20), w._can_enter_callback)
    assert w.position is not None and w.position.side == 'CALL'


def test_without_an_index_reversal_the_exit_minute_still_waits(tmp_path, monkeypatch):
    w = setup_sensex_worker(tmp_path, monkeypatch, direction='UP')
    w.cycle_allows_entry = lambda side, valid: True
    w.enter('PUT', NOW-timedelta(minutes=1), 100)
    w.close('Manual exit', 100)                       # not an index ST exit
    w.last_exit_at = NOW
    _fresh_quotes(w, NOW+timedelta(seconds=20))
    w.evaluate_entry(NOW+timedelta(seconds=20), lambda *args: (True, 'OK'))
    assert w.position is None
    assert w.entry_gate_reason == 'WAITING_FOR_NEXT_COMPLETED_CANDLE'
    # an armed reversal is for its own minute only
    w._index_st_reversal = ('CALL', NOW.replace(second=0, microsecond=0) - timedelta(minutes=1))
    _fresh_quotes(w, NOW+timedelta(seconds=30))
    w.evaluate_entry(NOW+timedelta(seconds=30), lambda *args: (True, 'OK'))
    assert w.position is None
    assert w.entry_gate_reason == 'WAITING_FOR_NEXT_COMPLETED_CANDLE'


def test_held_strike_st_exit_does_not_arm_a_reversal(tmp_path, monkeypatch):
    w = _hold_put_then_index_turns_up(tmp_path, monkeypatch)
    w.position.exit_plan['exit_rule'] = 'HELD_ST_1M'
    w._check_signal_exit(NOW)
    assert w.position is None
    assert getattr(w, '_index_st_reversal', None) is None
