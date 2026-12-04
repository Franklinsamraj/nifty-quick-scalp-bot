from datetime import timedelta
from types import SimpleNamespace

import pytest

from quick_scalp_live.models import Candle, Tick
from quick_scalp_live.nifty_st_arm_worker import NiftyStArmWorker
from test_trade_controls import NOW, make_worker


def worker(tmp_path, monkeypatch, nifty='UP', call='UP', put='DOWN'):
    w = make_worker(NiftyStArmWorker, tmp_path, monkeypatch)
    w.manual_paused = False
    mapping = {'13': nifty, '1001': call, '1002': put}
    for instrument in (w.nifty, w.call, w.put):
        w.candles[instrument.security_id] = [
            Candle(instrument.security_id, NOW-timedelta(minutes=offset),
                   100, 101, 99, 100, 100)
            for offset in (3, 2, 1)]
    def st(bars, period, multiplier):
        return SimpleNamespace(
            trend=mapping.get(bars[-1].security_id, 'NEUTRAL') if bars else 'NEUTRAL',
            supertrend=99)
    monkeypatch.setattr('quick_scalp_live.index_consensus_worker.calculate_supertrend', st)
    monkeypatch.setattr('quick_scalp_live.nifty_st_arm_worker.calculate_supertrend', st)
    w._quotes = {
        security_id: Tick(security_id, NOW, price)
        for security_id, price in [('13', 25000), ('1001', 100), ('1002', 100)]
    }
    w._rest = SimpleNamespace(best_bid=lambda instrument: 100,
                              expiries=lambda *args: [])
    return w


@pytest.mark.parametrize('nifty,call,put,side', [
    ('UP', 'UP', 'DOWN', 'CALL'),
    ('DOWN', 'DOWN', 'UP', 'PUT'),
    ('UP', 'UP', 'UP', None),
    ('DOWN', 'UP', 'DOWN', None),
])
def test_nifty_3m_arms_and_fresh_option_pair_confirms_entry(
        tmp_path, monkeypatch, nifty, call, put, side):
    w = worker(tmp_path, monkeypatch, nifty, call, put)
    w.evaluate_entry(NOW, lambda *args: (True, 'OK'))
    assert (w.position.side if w.position else None) == side


def test_three_lots_books_two_at_ten_points_then_moves_stop_to_cost(
        tmp_path, monkeypatch):
    w = worker(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 3, 'target_points': 10, 'sl_points': 10})
    w.enter('CALL', NOW, 100)
    assert w.position.exit_plan['partial_exit_lots'] == 2
    assert w.position.exit_plan['partial_exit_price'] == 110
    assert w.position.hard_stop_price == 90
    w.on_tick(Tick('1001', NOW+timedelta(seconds=1), 110))
    assert w.position is not None
    assert w.position.lots == 1
    assert w.position.hard_stop_price == 100
    assert w.position.exit_plan['cost_stop_armed']
    assert w.position.exit_plan['partial_done']


def test_entry_requires_at_least_two_lots_and_positive_risk(tmp_path, monkeypatch):
    w = worker(tmp_path, monkeypatch)
    for values in ({'entry_lots': 1}, {'sl_points': 0}, {'target_points': 0}):
        with pytest.raises(ValueError):
            w.update_trade_controls(values)


@pytest.mark.parametrize('spot,expected', [
    (23024.95, (23000, 23000)),
    (23025, (23050, 23050)),
    (23050, (23050, 23050)),
])
def test_call_and_put_use_same_nearest_atm_strike(tmp_path, monkeypatch, spot, expected):
    w = worker(tmp_path, monkeypatch)
    w.settings.strike_step = 50
    assert w._selected_strikes(spot) == expected


@pytest.mark.parametrize('held,opposite,reason', [
    ('DOWN', 'DOWN', 'Held strike 1m Supertrend reversed'),
    ('UP', 'UP', 'Opposite strike 1m Supertrend reversed'),
])
def test_held_or_opposite_one_minute_reversal_exits(
        tmp_path, monkeypatch, held, opposite, reason):
    w = worker(tmp_path, monkeypatch)
    w.enter('CALL', NOW, 100)
    monkeypatch.setattr(
        w, '_option_trend',
        lambda security_id: held if security_id == w.call.security_id else opposite)
    w._check_signal_exit(NOW)
    assert w.position is None
    assert w.message == reason


def test_stale_or_misaligned_option_candles_cannot_exit(tmp_path, monkeypatch):
    w = worker(tmp_path, monkeypatch)
    w.enter('CALL', NOW, 100)
    monkeypatch.setattr(w, '_option_trend', lambda security_id: 'DOWN')
    w.candles[w.put.security_id][-1] = Candle(
        w.put.security_id, NOW-timedelta(minutes=2), 100, 101, 99, 100, 100)
    w._check_signal_exit(NOW)
    assert w.position is not None


def test_dashboard_market_entry_uses_defaults_without_partial_target(tmp_path, monkeypatch):
    w = worker(tmp_path, monkeypatch)
    result = w.dashboard_enter('CALL', NOW)
    assert result['ok']
    assert w.position.exit_plan['entry_source'] == 'DASHBOARD'
    assert w.position.exit_plan['partial_exit_lots'] == 0
    assert not w.position.exit_plan['target_enabled']
    assert w.position.hard_stop_price == w.position.entry_price - 10
    assert w._dashboard_limit_price is None


def test_dashboard_entry_fetches_bid_on_click_and_resets_limit_flag(tmp_path, monkeypatch):
    w = worker(tmp_path, monkeypatch)
    calls = []
    w._rest.best_bid = lambda instrument: calls.append(instrument.security_id) or 99.5
    w.dashboard_enter('CALL', NOW)
    assert calls == ['1001']
    assert w.position.entry_price == 99.5
    assert w._dashboard_limit_price is None


def test_missing_bid_does_not_submit_entry(tmp_path, monkeypatch):
    w = worker(tmp_path, monkeypatch)
    def missing(instrument):
        raise ValueError('Fresh best bid unavailable')
    w._rest.best_bid = missing
    monkeypatch.setattr(w, 'enter', lambda *args: pytest.fail('must not submit'))
    with pytest.raises(ValueError, match='best bid'):
        w.dashboard_enter('CALL', NOW)
    assert not w._dashboard_entry
    assert w._dashboard_limit_price is None


@pytest.mark.parametrize('dashboard,percent', [(False, 0), (True, 0), (False, 10), (True, 10),
                                                (False, 20), (True, 20)])
def test_retrace_settings_persist_and_exit_on_post_entry_high(tmp_path, monkeypatch, dashboard, percent):
    w = worker(tmp_path, monkeypatch)
    w.update_trade_controls({'retrace_points': 5, 'retrace_percent': percent,
                             'target_points': 50})
    assert w.trade_controls()['retrace_points'] == 5
    assert w.trade_controls()['retrace_percent'] == percent
    if dashboard:
        w.dashboard_enter('CALL', NOW)
    else:
        w.enter('CALL', NOW, 100)
    w.on_tick(Tick('1001', NOW+timedelta(seconds=1), 120))
    assert w.position.highest_price == 120
    threshold = 120 * (1-percent/100) if percent else 115
    w.on_tick(Tick('1001', NOW+timedelta(seconds=2), threshold+.05))
    assert w.position is not None
    reasons = []
    close = w.close
    def record(reason, price):
        reasons.append(reason)
        return close(reason, price)
    monkeypatch.setattr(w, 'close', record)
    w.on_tick(Tick('1001', NOW+timedelta(seconds=3), threshold))
    assert w.position is None
    assert reasons == ['Retrace Exit']


def test_retrace_can_be_changed_for_open_position_and_sl_wins_tie(tmp_path, monkeypatch):
    w = worker(tmp_path, monkeypatch)
    w.enter('CALL', NOW, 100)
    assert w.modify_retrace_points(10)['ok']
    reasons = []
    monkeypatch.setattr(w, 'close', lambda reason, price: reasons.append(reason))
    w.on_tick(Tick('1001', NOW+timedelta(seconds=1), 90))
    assert reasons == ['Fixed SL Hit']


def test_invalid_retrace_does_not_overwrite_saved_settings(tmp_path, monkeypatch):
    w = worker(tmp_path, monkeypatch)
    w.update_trade_controls({'retrace_points': 5})
    for values in ({'retrace_points': -1}, {'retrace_percent': 15}):
        with pytest.raises(ValueError):
            w.update_trade_controls(values)
    assert w.trade_controls()['retrace_points'] == 5


def test_retrace_remains_active_after_partial_target(tmp_path, monkeypatch):
    w = worker(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 3, 'retrace_points': 8})
    w.enter('CALL', NOW, 100)
    w.on_tick(Tick('1001', NOW+timedelta(seconds=1), 110))
    assert w.position.lots == 1
    assert w.position.hard_stop_price == 100
    assert w.position.exit_plan['retrace_points'] == 8
    w.on_tick(Tick('1001', NOW+timedelta(seconds=2), 102))
    assert w.position is None


@pytest.mark.parametrize('side,nifty', [('CALL', 'DOWN'), ('PUT', 'UP')])
def test_completed_nifty_three_minute_reversal_exits_every_entry_source(
        tmp_path, monkeypatch, side, nifty):
    w = worker(tmp_path, monkeypatch, nifty=nifty,
               call='UP' if side == 'CALL' else 'DOWN',
               put='DOWN' if side == 'CALL' else 'UP')
    w.enter(side, NOW, 100)
    w._check_signal_exit(NOW)
    assert w.position is None
