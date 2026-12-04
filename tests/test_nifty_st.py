from datetime import timedelta
from types import SimpleNamespace

import pytest

from quick_scalp_live.models import Candle, Tick
from quick_scalp_live.marketdata import aggregate_1m_to_5m
from quick_scalp_live.nifty_st_worker import NiftySt3mWorker, NiftyStWorker
from test_trade_controls import make_worker, NOW


def setup_worker(tmp_path, monkeypatch, direction='UP', cls=NiftyStWorker):
    w = make_worker(cls, tmp_path, monkeypatch)
    # Exit-unit tests below exercise deterministic in-memory candles. Tests
    # that need REST explicitly attach their own finalized-candle client.
    w._rest = None
    w.manual_paused = False
    for inst in (w.nifty, w.call, w.put):
        w.candles[inst.security_id] = [Candle(inst.security_id, NOW-timedelta(minutes=i),
                                            100, 101, 99, 100, 1) for i in range(10, 0, -1)]
        w._quotes[inst.security_id] = Tick(inst.security_id, NOW, 100)
    def st(bars, period, multiplier):
        assert (period, multiplier) == (21, 1)
        sid = bars[-1].security_id
        trend = direction if sid == w.nifty.security_id else (
            'UP' if (sid == w.call.security_id) == (direction == 'UP') else 'DOWN')
        # Keep the mocked line consistent with its trend: UP is below price,
        # DOWN is above price.
        return SimpleNamespace(trend=trend, supertrend=99 if trend == 'UP' else 101)
    monkeypatch.setattr('quick_scalp_live.index_consensus_worker.calculate_supertrend', st)
    return w


def test_five_minute_aggregation_requires_all_minutes_and_aligns_open():
    start = NOW.replace(hour=9, minute=15)
    bars = [Candle('13', start+timedelta(minutes=i), 100+i, 102+i, 99+i, 101+i, 10)
            for i in range(10)]
    result = aggregate_1m_to_5m(bars)
    assert [c.timestamp for c in result] == [start, start+timedelta(minutes=5)]
    assert (result[0].open, result[0].close, result[0].high, result[0].low, result[0].volume) == (100,105,106,99,50)
    assert len(aggregate_1m_to_5m(bars[:4])) == 0
    assert [c.timestamp for c in aggregate_1m_to_5m(bars[:2]+bars[3:])] == [start+timedelta(minutes=5)]


def test_n2_replenishment_uses_3m_even_when_5m_disagrees(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.enter('CALL', NOW, 100)
    def signal(*args, timeframe_minutes=None, **kwargs):
        trend = 'UP' if timeframe_minutes == 3 else 'DOWN'
        return SimpleNamespace(valid=True, values={'NIFTY': {'trend': trend}})
    monkeypatch.setattr(w, '_signal', signal)
    monkeypatch.setattr(w, '_option_entry_trend', lambda *args: 'UP')
    assert w._partial_reentry_conditions(w.position, NOW)[0]


def test_n2_retrace_remains_active_after_1515(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls({'retrace_points': 10})
    w.enter('CALL', NOW, 100)
    w.position.highest_price = 130
    monkeypatch.setattr(w, '_check_signal_exit', lambda *args: None)
    monkeypatch.setattr(w, 'late_session_exit', lambda *args: pytest.fail('Retrace already triggered'))
    w.on_tick(Tick(w.position.security_id, NOW.replace(hour=15, minute=16), 120))
    assert w.position is None
    assert w.store.status()['trades'][0]['exit_reason'] == 'Retrace Exit'


@pytest.mark.parametrize('direction,side', [('UP','CALL'), ('DOWN','PUT')])
def test_n2_five_minute_arm_has_no_other_index_dependency(tmp_path, monkeypatch, direction, side):
    w = setup_worker(tmp_path, monkeypatch, direction)
    assert tuple(w.indices) == ('NIFTY',)
    signal = w._signal(NOW)
    assert signal.valid and signal.entry_side == side
    assert signal.required_count == 2
    assert set(signal.checks[side]) == {'NIFTY_5M', 'NIFTY_3M'}
    assert w._signal(NOW-timedelta(seconds=1)).valid
    assert w._signal(NOW+timedelta(minutes=5)).valid
    w.evaluate_entry(NOW, lambda *args: (True, 'OK'))
    assert w.position and w.position.side == side
    assert w.strategy_name == 'Nifty ST'
    assert w.strategy_id == 'NIFTY_INDEX_CONSENSUS'


def test_n2_still_requires_opposite_one_minute_confirmation(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    monkeypatch.setattr(w, '_option_entry_trend', lambda sid: 'UP')
    w.evaluate_entry(NOW, lambda *args: (True, 'OK'))
    assert not w.position
    assert w.entry_gate_reason == 'WAITING_FOR_OPPOSITE_OPTION_RED'


def test_n2_refreshes_stale_index_quote_from_recent_finalized_rest_candle(
        tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    stale = Tick(w.nifty.security_id, NOW - timedelta(minutes=5), 25000)
    w._quotes[w.nifty.security_id] = stale
    latest = Candle(w.nifty.security_id, NOW.replace(second=0, microsecond=0)
                    - timedelta(minutes=1), 23680, 23690, 23670, 23682, 1)
    w._rest = SimpleNamespace(intraday=lambda *_args: [latest])
    switched = []
    monkeypatch.setattr(
        w, 'check_dynamic_strike_switch',
        lambda spot, now, rest, subscribe: switched.append(spot) or False)

    refreshed = w._refresh_stale_index_quote(NOW, stale)

    assert refreshed.price == 23682
    assert refreshed.timestamp == NOW
    assert w._quotes[w.nifty.security_id] == refreshed
    assert switched == [23682]


def test_n2_rejects_rest_index_candle_older_than_two_minutes(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    stale = Tick(w.nifty.security_id, NOW - timedelta(minutes=5), 25000)
    old = Candle(w.nifty.security_id, NOW.replace(second=0, microsecond=0)
                 - timedelta(minutes=4), 23680, 23690, 23670, 23682, 1)
    w._rest = SimpleNamespace(intraday=lambda *_args: [old])

    assert w._refresh_stale_index_quote(NOW, stale) is stale


def test_n2_has_no_clock_entry_window(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    assert w._entry_time_allowed(NOW.replace(hour=9, minute=0))
    assert w._entry_time_allowed(NOW.replace(hour=9, minute=15))
    assert w._entry_time_allowed(NOW.replace(hour=15, minute=30))


def test_n2_reentry_restores_exact_partial_quantity_from_current_alignment(
        tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 5})
    w.enter('CALL', NOW, 100)
    original = w.position.remaining_quantity
    # Opposite strike is deliberately invalid; N2/S2 partial re-entry only
    # needs retained 5m/3m direction plus the selected strike entry ST.
    monkeypatch.setattr(
        w, '_option_entry_trend',
        lambda security_id: 'UP')

    result = w.partial_close(2, 'Partial Target Hit', 105)

    assert result['ok']
    assert w.position.remaining_quantity == original
    assert 'pending_partial_reentry' not in w.position.exit_plan
    assert w.position.exit_plan['partial_reentry']['quantity'] == 2 * w.call.lot_size
    assert 'Reentered 2 lot(s)' in result['reentry']


def test_n2_open_position_is_not_resized_when_next_entry_lots_change(
        tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 3})
    w.enter('CALL', NOW, 100)

    original = w.position.remaining_quantity
    w.update_trade_controls({'entry_lots': 5})
    assert w.position.remaining_quantity == original

    w.update_trade_controls({'entry_lots': 2})
    assert w.position.remaining_quantity == original


def test_n2_partial_reentry_is_not_blocked_by_clock_at_1500(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.enter('CALL', NOW, 100)
    allowed, reason = w._partial_reentry_conditions(
        w.position, NOW.replace(hour=15, minute=0))
    assert 'outside' not in reason.lower()


def test_n2_entry_supertrends_use_previous_day_warmup_with_fresh_current_candle(
        tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    today = NOW.replace(hour=9, minute=20, second=0, microsecond=0)
    previous = today - timedelta(days=1)
    for inst in (w.nifty, w.call, w.put):
        w.candles[inst.security_id] = [
            *[Candle(inst.security_id, previous.replace(hour=15, minute=i),
                     100, 101, 99, 100, 1) for i in range(5)],
            *[Candle(inst.security_id, today.replace(hour=9, minute=15) + timedelta(minutes=i),
                     100, 101, 99, 100, 1) for i in range(5)],
        ]
    seen = []
    def st(bars, *_args):
        seen.append(list(bars))
        assert bars and bars[0].timestamp.date() == previous.date()
        assert bars[-1].timestamp.date() == today.date()
        return SimpleNamespace(
            trend='DOWN' if bars[-1].security_id == w.put.security_id else 'UP',
            supertrend=99)
    monkeypatch.setattr('quick_scalp_live.index_consensus_worker.calculate_supertrend', st)

    assert w._signal(today).entry_side == 'CALL'
    assert w._option_entry_trend(w.call.security_id) == 'UP'
    assert w._option_entry_trend(w.put.security_id) == 'DOWN'
    assert seen


@pytest.mark.parametrize('legacy', ['TWO_INDICES','ANY_INDEX','PRIMARY_INDEX_3M',
                                    'PRIMARY_INDEX_5M','NIFTY_TWO_OF_THREE_1M','HELD_OPTION'])
def test_n2_migrates_removed_exit_rules_to_the_default(tmp_path, monkeypatch, legacy):
    w = setup_worker(tmp_path, monkeypatch)
    w.store.save_runtime_settings(w.mode, {'exit_rule': legacy, 'exit_rule_version': 3},
                                  w.strategy_id+'_CONTROLS')
    assert w.trade_controls()['exit_rule'] == 'INDEX_ST_ADAPTIVE_15M'
    assert len(w.EXIT_RULES) == 10          # 9 simple ST rules + adaptive 15m


def test_n2_five_minute_exit_uses_nifty_only(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch, 'DOWN')
    w.update_trade_controls({'exit_rule':'INDEX_ST_5M'})
    w.enter('CALL', NOW-timedelta(minutes=1), 100)
    w._check_signal_exit(NOW)
    assert w.position is None


@pytest.mark.parametrize('five,three,side', [('UP','UP','CALL'), ('DOWN','DOWN','PUT'),
                                             ('UP','DOWN',None), ('DOWN','UP',None),
                                             ('UP','NEUTRAL',None)])
def test_n2_uses_aligned_five_and_three_minute_arm_then_option_entry(
        tmp_path, monkeypatch, five, three, side):
    w = setup_worker(tmp_path, monkeypatch)
    def st(bars, period, multiplier):
        sid = bars[-1].security_id
        if sid == w.nifty.security_id:
            gap = (bars[-1].timestamp-bars[-2].timestamp).total_seconds()
            trend = five if gap == 300 else three
        else:
            trend = 'UP' if (sid == w.call.security_id) == (five == 'UP') else 'DOWN'
        return SimpleNamespace(trend=trend, supertrend=99)
    monkeypatch.setattr('quick_scalp_live.index_consensus_worker.calculate_supertrend', st)
    assert w._signal(NOW).entry_side == side
    w.evaluate_entry(NOW, lambda *args: (True, 'OK'))
    assert (w.position.side if w.position else None) == side


def test_five_minute_exit_does_not_wait_for_three_minute_agreement(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls({'exit_rule':'INDEX_ST_5M'})
    w.enter('CALL', NOW-timedelta(minutes=1), 100)
    monkeypatch.setattr('quick_scalp_live.index_consensus_worker.calculate_supertrend',
        lambda bars, *args: SimpleNamespace(trend='DOWN' if len(bars) == 2 else 'UP', supertrend=99))
    assert w._signal(NOW).entry_side is None
    w._check_signal_exit(NOW)
    assert w.position is None


def test_n2_does_not_require_a_new_index_bar_when_latest_five_and_three_align(
        tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    # Make only the 3m reading stale to verify that a fresh 5m signal is insufficient.
    from quick_scalp_live.index_consensus_worker import IndexConsensusWorker
    original = IndexConsensusWorker._signal
    def signal(self, now=None, **kwargs):
        result = original(self, now, **kwargs)
        if kwargs.get('timeframe_minutes') == 3:
            result.valid = False
        return result
    monkeypatch.setattr(IndexConsensusWorker, '_signal', signal)
    signal = w._signal(NOW)
    assert signal.valid and signal.entry_side == 'CALL'
    assert signal.checks['CALL'] == {'NIFTY_5M': True, 'NIFTY_3M': True}


@pytest.mark.parametrize('side,against', [('CALL','DOWN'), ('PUT','UP')])
def test_three_minute_exit_ignores_five_minute_direction(tmp_path, monkeypatch, side, against):
    w = setup_worker(tmp_path, monkeypatch)
    assert w.trade_controls()['exit_rule'] == 'INDEX_ST_ADAPTIVE_15M'      # the default since 20 Nov 2026
    w.update_trade_controls({'exit_rule': 'INDEX_ST_3M'})
    w.enter(side, NOW-timedelta(minutes=1), 100)
    assert w.position.exit_plan['exit_rule'] == 'INDEX_ST_3M'
    w.configure_trailing('INDEX_ST_5M')
    w.configure_trailing('INDEX_ST_3M')
    monkeypatch.setattr('quick_scalp_live.index_consensus_worker.calculate_supertrend',
        lambda bars, *args: SimpleNamespace(trend=against if len(bars) == 3 else ('UP' if against=='DOWN' else 'DOWN'), supertrend=100))
    assert w._signal(NOW).entry_side is None
    w._check_signal_exit(NOW)
    assert w.position is None


def test_removed_rule_migrates_but_new_explicit_alternative_is_preserved(tmp_path, monkeypatch):
    w=setup_worker(tmp_path,monkeypatch)
    w.store.save_runtime_settings(w.mode, {'exit_rule':'NIFTY_TWO_OF_THREE_1M','exit_rule_version':3},w.strategy_id+'_CONTROLS')
    assert w.trade_controls()['exit_rule']=='INDEX_ST_ADAPTIVE_15M'
    w.update_trade_controls({'exit_rule':'HELD_ST_5M'})
    assert w.trade_controls()['exit_rule']=='HELD_ST_5M'


@pytest.mark.parametrize('source', ['INDEX','HELD','OPPOSITE'])
@pytest.mark.parametrize('minutes', [1,3,5])
@pytest.mark.parametrize('side', ['CALL','PUT'])
def test_all_nine_supertrend_exit_choices_use_correct_source_timeframe_and_direction(
        tmp_path, monkeypatch, source, minutes, side):
    w = setup_worker(tmp_path, monkeypatch)
    rule=f'{source}_ST_{minutes}M'
    w.update_trade_controls({'exit_rule':rule})
    w.enter(side, NOW-timedelta(minutes=6), 100)
    held=w.call if side=='CALL' else w.put
    opposite=w.put if side=='CALL' else w.call
    expected=w.nifty.security_id if source=='INDEX' else held.security_id if source=='HELD' else opposite.security_id
    captured=[]
    against=('DOWN' if side=='CALL' else 'UP') if source=='INDEX' else 'DOWN' if source=='HELD' else 'UP'
    def st(bars,period,multiplier):
        captured.append((bars[-1].security_id,period,multiplier,len(bars)))
        return SimpleNamespace(trend=against,supertrend=100)
    monkeypatch.setattr('quick_scalp_live.index_consensus_worker.calculate_supertrend',st)
    w._check_signal_exit(NOW)
    assert w.position is None
    assert captured[-1][:3] == (expected,21,1.0)
    assert captured[-1][3] == {1:10,3:3,5:2}[minutes]


def test_supertrend_exit_rejects_removed_rule_and_ignores_pre_entry_bar(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        w.update_trade_controls({'exit_rule':'NIFTY_TWO_OF_THREE_1M'})
    w.update_trade_controls({'exit_rule':'HELD_ST_5M'})
    w.enter('CALL', NOW, 100)
    monkeypatch.setattr('quick_scalp_live.index_consensus_worker.calculate_supertrend',
                        lambda *args:SimpleNamespace(trend='DOWN',supertrend=100))
    w._check_signal_exit(NOW)
    assert w.position is not None


def make_sensex_st(tmp_path, monkeypatch, trends):
    """Sensex ST worker whose index/option Supertrends come from ``trends`` by security id."""
    from quick_scalp_live.broker import PaperBroker
    from quick_scalp_live.models import Instrument
    from quick_scalp_live.store import StateStore
    from quick_scalp_live.telegram import TelegramBot
    from test_dual_workers import make_test_settings
    settings = make_test_settings(
        tmp_path, index_name='SENSEX', strike_step=100, ma_crossover_nifty_security_id='51',
        ma_crossover_nifty_exchange_segment='IDX_I', ma_crossover_product_type='INTRADAY',
        ma_crossover_entry_lots=1, ma_crossover_exit_lots=1, ma_crossover_target_points=20,
        ma_crossover_enabled=True, max_loss_per_trade=100000,
        ma_crossover_mandatory_exit_time=NOW.replace(hour=15, minute=15).time())
    w = NiftyStWorker(settings, StateStore(settings.state_database), PaperBroker(),
                      TelegramBot('', '', lambda: {}, lambda a, p: {}))
    w.reset_day(NOW.date())
    w.call = Instrument('2001', 'BSE_FNO', 'OPTIDX', 'SENSEX CALL', 83000, 'CALL', NOW.date(), 20, 0.05)
    w.put = Instrument('2002', 'BSE_FNO', 'OPTIDX', 'SENSEX PUT', 83000, 'PUT', NOW.date(), 20, 0.05)
    w._rest, w.manual_paused, w.prepared = None, False, True
    for sid in ('51', '13', '2001', '2002'):
        w.candles[sid] = [Candle(sid, NOW-timedelta(minutes=i), 100, 101, 99, 100, 1)
                          for i in range(10, 0, -1)]
        w._quotes[sid] = Tick(sid, NOW, 100)

    def st(bars, period, multiplier):
        trend = trends[bars[-1].security_id]
        return SimpleNamespace(trend=trend, supertrend=99 if trend == 'UP' else 101)
    monkeypatch.setattr('quick_scalp_live.index_consensus_worker.calculate_supertrend', st)
    return w


@pytest.mark.parametrize('direction,side', [('UP', 'CALL'), ('DOWN', 'PUT')])
def test_sensex_st_entry_also_needs_nifty_3m(tmp_path, monkeypatch, direction, side):
    against = 'DOWN' if direction == 'UP' else 'UP'
    options = {'2001': direction, '2002': against}
    trends = {'51': direction, '13': against, **options}
    w = make_sensex_st(tmp_path, monkeypatch, trends)
    assert tuple(w.indices) == ('SENSEX', 'NIFTY') and w.strategy_name == 'Sensex ST'
    signal = w._signal(NOW)
    assert set(signal.checks[side]) == {'SENSEX_5M', 'SENSEX_3M', 'NIFTY_3M'}
    assert signal.required_count == 3 and signal.counts[side] == 2
    assert signal.entry_side is None
    assert signal.blocking_reason == 'WAITING_FOR_SENSEX_5M_3M_NIFTY_3M_ALIGNMENT'
    assert signal.values['NIFTY_3M']['timeframe_minutes'] == 3
    assert 'NIFTY_5M' not in signal.values and 'BANKNIFTY_3M' not in signal.values  # only Nifty 3m
    w.evaluate_entry(NOW, lambda *args: (True, 'OK'))
    assert w.position is None                                   # Nifty 3m disagrees

    trends['13'] = direction
    w.__dict__.pop('_readings_cache', None)                     # readings are memoised per bar list
    signal = w._signal(NOW)
    assert signal.entry_side == side and signal.blocking_reason == 'ENTRY_READY'
    w.evaluate_entry(NOW, lambda *args: (True, 'OK'))
    assert w.position and w.position.side == side


def test_nifty_st_still_ignores_bank_nifty(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    assert w.confirm_index_names == () and tuple(w.indices) == ('NIFTY',)
    assert w._signal(NOW).blocking_reason == 'ENTRY_READY'


def test_fifteen_minute_aggregation_aligns_to_0915():
    from quick_scalp_live.marketdata import aggregate_1m_to_15m
    start = NOW.replace(hour=9, minute=15)
    bars = [Candle('13', start+timedelta(minutes=i), 100+i, 102+i, 99+i, 101+i, 1) for i in range(40)]
    result = aggregate_1m_to_15m(bars)
    assert [c.timestamp for c in result] == [start, start+timedelta(minutes=15)]   # 09:45 group incomplete
    assert (result[0].open, result[0].close, result[0].high, result[0].low) == (100, 115, 116, 99)


def adaptive_worker(tmp_path, monkeypatch, trends, side='CALL'):
    """N2 with a position and per-(security, minutes) Supertrend trends; NOW (10:00) closes 3m/5m/15m bars."""
    w = setup_worker(tmp_path, monkeypatch, 'UP' if side == 'CALL' else 'DOWN')
    start = NOW.replace(hour=9, minute=15)
    for inst in (w.nifty, w.call, w.put):
        w.candles[inst.security_id] = [Candle(inst.security_id, start+timedelta(minutes=i), 100, 101, 99, 100, 1)
                                       for i in range(45)]
    w.update_trade_controls({'exit_rule': 'INDEX_ST_ADAPTIVE_15M'})
    w.enter(side, NOW-timedelta(minutes=20), 100)
    assert w.position.exit_plan['exit_rule'] == 'INDEX_ST_ADAPTIVE_15M'

    def st(bars, period, multiplier):
        minutes = int((bars[-1].timestamp - bars[-2].timestamp).total_seconds() // 60) if len(bars) > 1 else 1
        trend = trends.get((bars[-1].security_id, minutes), 'UP' if side == 'CALL' else 'DOWN')
        return SimpleNamespace(trend=trend, supertrend=99 if trend == 'UP' else 101)
    monkeypatch.setattr('quick_scalp_live.index_consensus_worker.calculate_supertrend', st)
    for key in ('_simple_st_cache', '_index_st_cache', '_readings_cache'):
        w.__dict__.pop(key, None)
    return w


def test_adaptive_exit_trails_5m_while_15m_agrees(tmp_path, monkeypatch):
    # 15m green for a CALL: the 3m reversal is ignored, the 5m one exits.
    trends = {('13', 15): 'UP', ('13', 3): 'DOWN', ('13', 5): 'UP'}
    w = adaptive_worker(tmp_path, monkeypatch, trends)
    w._check_signal_exit(NOW)
    assert w.position is not None
    assert w.position.exit_plan['adaptive_rule'] == 'INDEX_ST_5M'
    assert w.position.exit_plan['adaptive_15m_trend'] == 'UP'
    trends[('13', 5)] = 'DOWN'
    w.__dict__.pop('_simple_st_cache', None)
    w._check_signal_exit(NOW)
    assert w.position is None
    assert '5m close' in w.store.status()['trades'][0]['exit_reason']


@pytest.mark.parametrize('side', ['CALL', 'PUT'])
def test_adaptive_exit_tightens_to_3m_when_15m_disagrees_and_loosens_back(tmp_path, monkeypatch, side):
    up, down = ('UP', 'DOWN') if side == 'CALL' else ('DOWN', 'UP')
    trends = {('13', 15): up, ('13', 3): up, ('13', 5): up}
    w = adaptive_worker(tmp_path, monkeypatch, trends, side)
    w._check_signal_exit(NOW)
    assert w.position.exit_plan['adaptive_rule'] == 'INDEX_ST_5M'
    trends[('13', 15)] = down                      # 15m turns against the position
    w.__dict__.pop('_index_st_cache', None)
    w._check_signal_exit(NOW)
    assert w.position.exit_plan['adaptive_rule'] == 'INDEX_ST_3M'     # 3m still agrees: hold
    trends[('13', 15)] = up                        # 15m agrees again: back to 5m
    w.__dict__.pop('_index_st_cache', None)
    w._check_signal_exit(NOW)
    assert w.position.exit_plan['adaptive_rule'] == 'INDEX_ST_5M'
    trends[('13', 15)] = down                      # against again, and 3m has already reversed: exit now
    trends[('13', 3)] = down
    for key in ('_index_st_cache', '_simple_st_cache'):
        w.__dict__.pop(key, None)
    w._check_signal_exit(NOW)
    assert w.position is None
    assert '3m close' in w.store.status()['trades'][0]['exit_reason']


def test_adaptive_exit_uses_3m_without_a_15m_reading(tmp_path, monkeypatch):
    w = adaptive_worker(tmp_path, monkeypatch, {('13', 15): 'NEUTRAL'})
    w._check_signal_exit(NOW)
    assert w.position.exit_plan['adaptive_rule'] == 'INDEX_ST_3M'
    assert w.position.exit_plan['adaptive_15m_trend'] is None


def test_adaptive_exit_is_an_n2_option_and_status_shows_15m(tmp_path, monkeypatch):
    w = adaptive_worker(tmp_path, monkeypatch, {('13', 15): 'UP'})
    assert 'INDEX_ST_ADAPTIVE_15M' in w.EXIT_RULES
    status = w.status({})
    assert status['index_15m']['trend'] == 'UP' and status['index_15m']['index'] == 'NIFTY'
    assert w.configure_trailing('INDEX_ST_3M')['ok']
    assert w.configure_trailing('INDEX_ST_ADAPTIVE_15M')['ok']
    assert w.position.exit_plan['exit_rule'] == 'INDEX_ST_ADAPTIVE_15M'


def stale_sensex(tmp_path, monkeypatch, call_age=90, put_age=0, index_age=0):
    """Sensex ST at NOW (10:00) whose CALL/PUT/index last ticked ``*_age`` seconds ago."""
    from dataclasses import replace
    w = make_sensex_st(tmp_path, monkeypatch, {'51': 'UP', '13': 'UP', '2001': 'UP', '2002': 'DOWN'})
    w._quotes['51'] = Tick('51', NOW - timedelta(seconds=index_age), 83020)
    w._quotes['2001'] = Tick('2001', NOW - timedelta(seconds=call_age), 150)
    w._quotes['2002'] = Tick('2002', NOW - timedelta(seconds=put_age), 150)
    w._option_watch_since = {'2001': NOW - timedelta(minutes=5), '2002': NOW - timedelta(minutes=5)}
    call, put = w.call, w.put
    monkeypatch.setattr(
        'quick_scalp_live.ma_worker.MaCrossoverWorker._contracts',
        lambda self, rest, spot, now, strikes:
        (replace(call, strike=strikes[0], security_id=f'C{strikes[0]:.0f}'),
         replace(put, strike=strikes[1], security_id=f'P{strikes[1]:.0f}')))
    w.logged = []
    monkeypatch.setattr(w.store, 'event', lambda level, event, **payload: w.logged.append((event, payload)))
    return w


def test_sensex_stale_strike_moves_one_strike_itm_until_one_trades(tmp_path, monkeypatch):
    w = stale_sensex(tmp_path, monkeypatch)
    added, rest = [], SimpleNamespace(intraday=lambda *args: [])
    assert w.check_dynamic_strike_switch(83020, NOW, rest, added.extend)
    assert (w.call.strike, w.put.strike) == (82900, 83000)       # CE one strike ITM, PE unchanged
    assert w._stale_strikes == {'CALL': {83000}, 'PUT': set()}
    assert [c.security_id for c in added] == ['C82900', 'P83000']
    events = [payload for event, payload in w.logged if event == 'STALE_STRIKE_MOVED_ITM']
    assert len(events) == 1 and events[0]['next_strike'] == 82900 and events[0]['security_id'] == '2001'

    # 82900 is quiet too: after its own 60 s grace (from when it became watched) it is skipped as well.
    for seconds in (1, 62):
        later = NOW + timedelta(seconds=seconds)
        w._quotes['51'] = Tick('51', later, 83020)
        w._quotes[w.put.security_id] = Tick(w.put.security_id, later, 150)
        w._check_stale_strikes(later)
        assert w._stale_strikes['CALL'] == ({83000} if seconds == 1 else {83000, 82900})
    assert w.check_dynamic_strike_switch(83020, later, rest, added.extend)
    assert w.call.strike == 82800 and w._stale_strikes['CALL'] == {83000, 82900}
    assert w.status({})['stale_strikes'] == {'CALL': [82900, 83000], 'PUT': []}

    w.reset_day(NOW.date())
    assert w._stale_strikes == {'CALL': set(), 'PUT': set()}


def test_sensex_put_moves_up_when_stale(tmp_path, monkeypatch):
    w = stale_sensex(tmp_path, monkeypatch, call_age=0, put_age=120)
    assert w.check_dynamic_strike_switch(83020, NOW, SimpleNamespace(intraday=lambda *a: []), lambda _: None)
    assert (w.call.strike, w.put.strike) == (83000, 83100)


@pytest.mark.parametrize('ages', [
    dict(call_age=90, put_age=90),            # every option is quiet: feed problem, not a strike problem
    dict(call_age=90, index_age=30),          # index feed not live
    dict(call_age=30),                        # inside the 60 s grace
])
def test_sensex_stale_check_needs_a_live_feed_and_the_full_grace(tmp_path, monkeypatch, ages):
    w = stale_sensex(tmp_path, monkeypatch, **ages)
    w._check_stale_strikes(NOW)
    assert w._stale_strikes == {'CALL': set(), 'PUT': set()}
    assert not getattr(w, '_force_strike_refresh', False)


def test_stale_grace_restarts_when_a_contract_is_watched_again(tmp_path, monkeypatch):
    w = stale_sensex(tmp_path, monkeypatch)
    w._option_watch_since = {}                # 2001 just became watched
    w._check_stale_strikes(NOW)
    assert not w._stale_strikes['CALL']
    w._quotes['51'] = Tick('51', NOW + timedelta(seconds=60), 83020)
    w._quotes['2002'] = Tick('2002', NOW + timedelta(seconds=60), 150)
    w._check_stale_strikes(NOW + timedelta(seconds=60))
    assert w._stale_strikes['CALL'] == {83000}


def test_stale_check_is_sensex_only_and_never_with_a_position(tmp_path, monkeypatch):
    w = stale_sensex(tmp_path, monkeypatch)
    w.position = SimpleNamespace(security_id='2001')
    w._check_stale_strikes(NOW)
    assert not w._stale_strikes['CALL']
    n2 = setup_worker(tmp_path / 'n2', monkeypatch)
    assert n2.stale_strike_itm_fallback is False


def test_picked_strikes_step_itm_past_stale_strikes(tmp_path, monkeypatch):
    w = stale_sensex(tmp_path, monkeypatch, call_age=0)
    w.update_trade_controls({'strike_mode': 'DELTA', 'target_delta': 0.35, 'premium_use': 'BOTH'})
    w._premium_picks = {'CALL': 82500.0, 'PUT': 81900.0}
    w._stale_strikes['PUT'].add(81900.0)
    assert w._selected_strikes(83020) == (82500.0, 82000.0)
    w.call, w.put = (SimpleNamespace(strike=82500.0, security_id='C'),
                     SimpleNamespace(strike=82000.0, security_id='P'))
    w._force_strike_refresh = False
    w._apply_premium(dict(w._premium_picks), None, 'BOTH', lambda _: None)
    assert not w._force_strike_refresh        # the ITM replacement counts as the picked strike

    # TRADE: the order contract is resolved past the stale strike too.
    w.update_trade_controls({'strike_mode': 'PREMIUM', 'target_premium': 200, 'premium_use': 'TRADE'})
    w._stale_strikes['CALL'].add(82500.0)
    w.expiry = NOW.date()
    chain = {'82500': {'ce': {'last_price': 200, 'volume': 5}, 'pe': {'last_price': 900, 'volume': 5}},
             '81900': {'ce': {'last_price': 900, 'volume': 5}, 'pe': {'last_price': 200, 'volume': 5}}}
    rest = SimpleNamespace(fresh_option_chain=lambda *args: chain)
    added = []
    w._premium_maintain(NOW, rest, added.extend)
    assert {side: c.strike for side, c in w._trade_contracts.items()} == {'CALL': 82400.0, 'PUT': 82000.0}


# ------------------------------------------------- Nifty ST 3m (ST3_NIFTY): no 5m gate

def _index_trends(w, monkeypatch, five, three, side):
    """Nifty 5m / 3m trends by bar spacing; the option pair agrees with ``side``."""
    def st(bars, period, multiplier):
        sid = bars[-1].security_id
        if sid == w.nifty.security_id:
            gap = (bars[-1].timestamp-bars[-2].timestamp).total_seconds()
            trend = five if gap == 300 else three
        else:
            trend = 'UP' if (sid == w.call.security_id) == (side == 'CALL') else 'DOWN'
        return SimpleNamespace(trend=trend, supertrend=99 if trend == 'UP' else 101)
    monkeypatch.setattr('quick_scalp_live.index_consensus_worker.calculate_supertrend', st)


@pytest.mark.parametrize('three,side', [('UP', 'CALL'), ('DOWN', 'PUT')])
def test_nifty_st_3m_enters_on_the_3m_alone_when_5m_disagrees(tmp_path, monkeypatch, three, side):
    five = 'DOWN' if three == 'UP' else 'UP'
    w = setup_worker(tmp_path, monkeypatch, cls=NiftySt3mWorker)
    _index_trends(w, monkeypatch, five, three, side)
    signal = w._signal(NOW)
    assert set(signal.checks[side]) == {'NIFTY_3M'} and signal.required_count == 1
    assert 'NIFTY_5M' not in signal.values
    assert signal.entry_side == side and signal.blocking_reason == 'ENTRY_READY'
    w.evaluate_entry(NOW, lambda *args: (True, 'OK'))
    assert w.position and w.position.side == side


def test_n2_still_needs_the_5m_where_nifty_st_3m_does_not(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    _index_trends(w, monkeypatch, 'DOWN', 'UP', 'CALL')
    signal = w._signal(NOW)
    assert set(signal.checks['CALL']) == {'NIFTY_5M', 'NIFTY_3M'}
    assert signal.entry_side is None and signal.blocking_reason == 'WAITING_FOR_NIFTY_5M_3M_ALIGNMENT'


def test_nifty_st_3m_waits_for_3m_and_the_option_pair(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch, cls=NiftySt3mWorker)
    _index_trends(w, monkeypatch, 'UP', 'DOWN', 'CALL')           # 3m against the CALL pair
    signal = w._signal(NOW)
    assert signal.entry_side == 'PUT' and signal.blocking_reason == 'ENTRY_READY'
    w.evaluate_entry(NOW, lambda *args: (True, 'OK'))
    assert w.position is None                                     # PUT pair is not green/red
    assert w.strategy_name == 'Nifty ST 3m'
    status = w.status({})
    assert status['index_signals']['index_timeframes_minutes'] == [3]
    assert status['index_signals']['entry_timeframe'] == 'INDEX_3M_ARM_OPTION_1M_ENTRY'
    assert w.entry_signature() != setup_worker(tmp_path / 'n2', monkeypatch).entry_signature()


# ------------------------------------- n-1 lots at the target, one runner (4 Dec 2026)

def _tick(w, price, seconds):
    w.on_tick(Tick(w.call.security_id, NOW + timedelta(seconds=seconds), price))


def test_n2_books_n_minus_1_at_target_reenters_and_aims_from_the_reentry_price(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 3, 'target_points': 9, 'sl_points': 20, 'runner': True})
    monkeypatch.setattr(w, '_option_entry_trend', lambda security_id: 'UP')
    w.enter('CALL', NOW, 100)
    p, lot = w.position, w.call.lot_size
    assert p.exit_plan['partial_exit_lots'] == 2                     # n-1 of 3
    assert p.exit_plan['partial_exit_price'] == 109 and not p.exit_plan['target_enabled']

    _tick(w, 109, 1)                                   # 2 lots booked at +9, re-entered at once
    leg = p.exit_plan['partial_reentry']
    assert w.position is p and p.remaining_quantity == 3 * lot
    assert leg['entry_price'] == 109 and leg['quantity'] == 2 * lot
    assert leg['stop_price'] == 89 and leg['retrace_points'] == 0     # own SL 20, no retrace
    assert p.exit_plan['partial_exit_price'] == 118                  # 109 + 9, not average + 9
    assert not p.exit_plan['partial_done']

    _tick(w, 112, 2)
    _tick(w, 107, 3)                                   # a dip no longer exits the re-entered lots
    assert p.remaining_quantity == 3 * lot and p.exit_plan.get('partial_reentry')

    _tick(w, 118, 4)                                   # the next cycle: books 2 lots, re-enters
    assert p.exit_plan['partial_reentry']['entry_price'] == 118
    assert p.exit_plan['partial_exit_price'] == 127
    assert p.remaining_quantity == 3 * lot

    _tick(w, 98, 5)                                    # re-entered lots' own SL (118 - 20)
    assert w.position is p and p.remaining_quantity == lot            # the runner stays
    assert not p.exit_plan.get('partial_reentry')


def test_n2_reentered_lots_without_an_sl_keep_the_half_captured_protection(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 3, 'target_points': 9, 'sl_points': 0, 'runner': True})
    monkeypatch.setattr(w, '_option_entry_trend', lambda security_id: 'UP')
    w.enter('CALL', NOW, 100)
    _tick(w, 109, 1)
    leg = w.position.exit_plan['partial_reentry']
    assert leg['stop_price'] == 104.5 and leg['retrace_points'] == 4.5


# ------------------------------------------- optional strike 3m ST entry check (4 Dec 2026)

def _option_3m(w, monkeypatch, call, put):
    trends = {w.call.security_id: call, w.put.security_id: put}
    monkeypatch.setattr(w, '_option_entry_trend_3m', lambda sid, now: trends.get(sid, 'NEUTRAL'))
    return trends


def test_strike_3m_checks_are_off_by_default(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    _option_3m(w, monkeypatch, 'DOWN', 'UP')                 # 3m against the CALL: ignored
    c = w.trade_controls()
    assert c['option_3m_selected'] is False and c['option_3m_opposite'] is False
    w.evaluate_entry(NOW, lambda *args: (True, 'OK'))
    assert w.position and w.position.side == 'CALL'


@pytest.mark.parametrize('selected,opposite,call_3m,put_3m,reason', [
    # only the armed (CALL) strike: the opposite's 3m is not looked at
    (True, False, 'UP', 'UP', None),
    (True, False, 'DOWN', 'DOWN', 'WAITING_FOR_SELECTED_OPTION_3M_GREEN'),
    (True, False, 'NEUTRAL', 'DOWN', 'WAITING_FOR_FRESH_SELECTED_OPTION_3M_SUPERTREND'),
    # only the opposite (PUT) strike: the armed strike's 3m is not looked at
    (False, True, 'DOWN', 'DOWN', None),
    (False, True, 'UP', 'UP', 'WAITING_FOR_OPPOSITE_OPTION_3M_RED'),
    (False, True, 'UP', 'NEUTRAL', 'WAITING_FOR_FRESH_OPPOSITE_OPTION_3M_SUPERTREND'),
    # both
    (True, True, 'UP', 'DOWN', None),
    (True, True, 'UP', 'UP', 'WAITING_FOR_OPPOSITE_OPTION_3M_RED'),
    (True, True, 'DOWN', 'DOWN', 'WAITING_FOR_SELECTED_OPTION_3M_GREEN'),
])
def test_each_strike_3m_check_can_be_on_alone_or_both(tmp_path, monkeypatch, selected, opposite,
                                                       call_3m, put_3m, reason):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls({'option_3m_selected': selected, 'option_3m_opposite': opposite})
    _option_3m(w, monkeypatch, call_3m, put_3m)
    assert w.would_enter_now('CALL', NOW) is (reason is None)
    w.evaluate_entry(NOW, lambda *args: (True, 'OK'))
    if reason is None:
        assert w.position and w.position.side == 'CALL'
    else:
        assert w.position is None and w.entry_gate_reason == reason
        assert w.status({})['index_signals']['option_signals_3m']['required'] == {
            'selected': selected, 'opposite': opposite}


def test_strike_3m_settings_show_in_name_and_signature(tmp_path, monkeypatch):
    from quick_scalp_live.deployment_names import auto_name
    w = setup_worker(tmp_path, monkeypatch)
    before = w.entry_signature()
    w.update_trade_controls({'option_3m_opposite': 'true'})
    assert w.trade_controls()['option_3m_opposite'] is True and w.entry_signature() != before
    assert '3m opp' in auto_name('N2', w.trade_controls())
    w.update_trade_controls({'option_3m_selected': True})
    assert '3m pair' in auto_name('N2', w.trade_controls())
    with pytest.raises(ValueError):
        w.update_trade_controls({'option_3m_selected': 'maybe'})
    w.update_trade_controls({'option_3m_selected': False, 'option_3m_opposite': False})
    assert w.status({})['index_signals']['option_signals_3m'] == {}
    assert w.entry_signature() == before


@pytest.mark.parametrize('selected,blocked', [(True, True), (False, False)])
def test_partial_reentry_needs_the_strike_3m_green_only_when_that_box_is_on(
        tmp_path, monkeypatch, selected, blocked):
    w = setup_worker(tmp_path, monkeypatch)
    w.enter('CALL', NOW, 100)
    w.update_trade_controls({'option_3m_selected': selected, 'option_3m_opposite': True})
    _option_3m(w, monkeypatch, 'DOWN', 'UP')
    allowed, reason = w._partial_reentry_conditions(w.position, NOW)
    assert (not allowed and '3m' in reason) if blocked else allowed


def test_option_3m_trend_uses_only_the_latest_completed_3m_candle(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    sid, open_ = w.call.security_id, NOW.replace(hour=9, minute=15, second=0, microsecond=0)
    w.candles[sid] = [Candle(sid, open_ + timedelta(minutes=i), 100, 101, 99, 100, 1) for i in range(48)]  # to 10:02
    at = open_.replace(hour=10, minute=3, second=3)
    assert w._option_entry_trend_3m(sid, at) == 'UP'                      # 10:00-10:03 closed 3 s ago
    assert w._option_entry_trend_3m(sid, at + timedelta(minutes=3)) == 'NEUTRAL'   # 10:03-10:06 missing
    w.candles[sid] = [bar for bar in w.candles[sid] if bar.timestamp.minute != 1 or bar.timestamp.hour != 10]
    assert w._option_entry_trend_3m(sid, at) == 'NEUTRAL'                 # a missing minute drops that 3m


def test_n2_runner_is_off_by_default_and_a_plain_partial_keeps_the_average_levels(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    assert w.trade_controls()['runner'] is False
    w.update_trade_controls({'entry_lots': 3, 'target_points': 0, 'sl_points': 20,
                             'partial_exit_lots': 2, 'partial_exit_price': 9})
    monkeypatch.setattr(w, '_option_entry_trend', lambda security_id: 'UP')
    w.enter('CALL', NOW, 100)
    p, lot = w.position, w.call.lot_size
    assert not p.exit_plan['runner']
    _tick(w, 109, 1)
    leg = p.exit_plan['partial_reentry']
    assert p.remaining_quantity == 3 * lot
    assert leg['stop_price'] == 104.5 and leg['retrace_points'] == 4.5   # half the captured 9
    assert p.exit_plan['partial_exit_price'] == round(p.entry_price + 9, 2)   # from the average
    assert not p.exit_plan['partial_done']                            # the cycle still re-arms


def test_n2_without_the_runner_a_1_lot_deployment_takes_the_plain_target(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 1, 'target_points': 9, 'sl_points': 20})
    w.enter('CALL', NOW, 100)
    p = w.position
    assert p.exit_plan['target_enabled'] and p.target_price == 109
    assert not p.exit_plan['partial_exit_lots']


@pytest.mark.parametrize('values, error', [
    ({'entry_lots': 1, 'target_points': 9}, 'at least 2 lots'),
    ({'entry_lots': 3, 'target_points': 0}, 'target points'),
    ({'entry_lots': 3, 'target_points': 9, 'target_percent': 20}, 'not target %'),
    ({'entry_lots': 3, 'target_points': 9, 'partial_exit_lots': 1, 'partial_exit_price': 5}, 'partial exit'),
    ({'entry_lots': 3, 'target_points': 9, 'exit_ladder': [{'points': 5, 'lots': 1}]}, 'ladder'),
])
def test_n2_runner_refuses_settings_it_cannot_run(tmp_path, monkeypatch, values, error):
    w = setup_worker(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match=error):
        w.update_trade_controls({**values, 'runner': True})
    assert w.trade_controls()['runner'] is False


def test_n2_runner_with_2_lots_books_1_and_with_funds_sizing_1_lot_takes_the_target(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 2, 'target_points': 9, 'runner': True})
    w.enter('CALL', NOW, 100)
    assert w.position.exit_plan['partial_exit_lots'] == 1
    assert not w.position.exit_plan['target_enabled']

    w2 = setup_worker(tmp_path / 'funds', monkeypatch)
    w2.update_trade_controls({'entry_lots': 1, 'funds_percent': 10, 'target_points': 9, 'runner': True})
    monkeypatch.setattr(w2, 'entry_lots_for_order', lambda side, price: 1)
    w2.enter('CALL', NOW, 100)
    plan = w2.position.exit_plan
    assert w2.position.lots == 1 and not plan['runner']
    assert plan['target_enabled'] and w2.position.target_price == 109 and not plan['partial_exit_lots']


def test_n2_runner_shows_in_the_name():
    from quick_scalp_live.deployment_names import auto_name
    base = {'entry_lots': 3, 'target_points': 9, 'sl_points': 20, 'exit_rule': 'INDEX_ST_ADAPTIVE_15M'}
    assert 'runner' not in auto_name('N2', base)
    assert 'runner' in auto_name('N2', {**base, 'runner': True})
