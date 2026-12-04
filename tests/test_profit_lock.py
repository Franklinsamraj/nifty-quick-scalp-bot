"""Profit lock (4 Dec 2026): once a trade is up N points its exit floor moves to entry + M.

Since 2 Nov, 71 live Nifty losers had first been up 6+ points (-Rs 1.5 lakh). Off by default;
set per deployment. On N2 a lock exit is followed by the immediate re-entry check, as a target.
"""
import sqlite3
from datetime import timedelta

import pytest

from quick_scalp_live import deployment_names, profit_lock, tick_age
from quick_scalp_live.models import Tick
from quick_scalp_live.workers import ExistingStrategyWorker
from test_nifty_st import setup_worker
from test_trade_controls import NOW, enter, make_worker, tick


@pytest.fixture(autouse=True)
def fresh():
    tick_age.set_age(0.0)
    yield
    tick_age.set_age(0.0)


def _n2_tick(w, price, seconds):
    w.on_tick(Tick(w.call.security_id, NOW + timedelta(seconds=seconds), price))


def _last_reason(store):
    with sqlite3.connect(store.path) as con:
        return con.execute("select exit_reason from trades order by rowid desc limit 1").fetchone()[0]


def _events(store, name):
    with sqlite3.connect(store.path) as con:
        return con.execute("select count(*) from events where event=?", (name,)).fetchone()[0]


# ------------------------------------------------------------------------------ N2

def test_n2_lock_is_off_by_default(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    assert w.trade_controls()['profit_lock_after'] == 0
    w.update_trade_controls({'entry_lots': 1, 'target_points': 9, 'sl_points': 30})
    w.enter('CALL', NOW, 100)
    _n2_tick(w, 108, 1)
    _n2_tick(w, 100.5, 2)                                  # back near entry: still open
    assert w.position is not None and 'profit_lock' not in w.position.exit_plan


def test_n2_lock_arms_after_the_trigger_and_exits_at_entry_plus_1(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 1, 'target_points': 9, 'sl_points': 30,
                             'profit_lock_after': 6, 'profit_lock_points': 1})
    w.enter('CALL', NOW, 100)
    _n2_tick(w, 105.5, 1)
    _n2_tick(w, 100.5, 2)                                  # never +6: no lock, still open
    assert w.position is not None and 'profit_lock' not in w.position.exit_plan
    _n2_tick(w, 106, 3)                                    # +6: armed at 101
    assert w.position.exit_plan['profit_lock']['price'] == 101
    assert _events(w.store, 'PROFIT_LOCK_ARMED') == 1
    _n2_tick(w, 103, 4)
    assert w.position is not None
    _n2_tick(w, 101, 5)
    assert w.position is None and _last_reason(w.store) == profit_lock.REASON


def test_n2_lock_exit_opens_the_immediate_reentry_window(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 1, 'target_points': 9, 'sl_points': 30,
                             'profit_lock_after': 6})
    w.enter('CALL', NOW, 100)
    _n2_tick(w, 107, 1)
    _n2_tick(w, 100.9, 2)
    assert w.position is None
    assert w._target_reentry                               # as after a target exit
    assert w._is_target_exit(profit_lock.REASON)
    assert not w._is_target_exit('Fixed SL Hit')


def test_n2_target_still_wins_over_the_lock(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 1, 'target_points': 9, 'profit_lock_after': 6})
    w.enter('CALL', NOW, 100)
    _n2_tick(w, 109, 1)
    assert w.position is None and _last_reason(w.store) == 'Fixed Target Hit'


def test_n2_lock_rearms_from_a_new_average_entry(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 3, 'target_points': 9, 'sl_points': 20,
                             'runner': True, 'profit_lock_after': 6})
    monkeypatch.setattr(w, '_option_entry_trend', lambda security_id: 'UP')
    w.enter('CALL', NOW, 100)
    p = w.position
    _n2_tick(w, 109, 1)                                    # 2 lots booked and bought back at 109
    assert p.entry_price == pytest.approx((100 + 2 * 109) / 3)
    _n2_tick(w, 105, 2)                                    # the old 101 floor is gone
    assert w.position is p and p.exit_plan.get('profit_lock') is None


@pytest.mark.parametrize('values, error', [
    ({'profit_lock_after': 6, 'profit_lock_points': 6}, 'below the "lock after"'),
    ({'profit_lock_after': 9, 'target_points': 9}, 'below the target'),
    ({'profit_lock_after': -1}, 'negative'),
])
def test_n2_lock_settings_are_validated(tmp_path, monkeypatch, values, error):
    w = setup_worker(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match=error):
        w.update_trade_controls({'target_points': 9, **values})


def test_lock_shows_in_the_name():
    base = {'entry_lots': 1, 'target_points': 9, 'sl_points': 30}
    assert 'lock' not in deployment_names.auto_name('N2', base)
    assert 'lock +1 after +6' in deployment_names.auto_name(
        'N2', {**base, 'profit_lock_after': 6, 'profit_lock_points': 1})


# ---------------------------------------------------------------------- Quick Scalp

def test_quick_scalp_lock_exits_at_entry_plus_1(tmp_path, monkeypatch):
    w = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    w.update_trade_controls(dict(entry_lots=1, target_points=10, sl_points=20,
                                 profit_lock_after=6, profit_lock_points=1))
    enter(w)
    pos = w.position
    entry = pos.entry_price
    tick(w, entry + 7)
    assert w.position is pos and pos.exit_plan['profit_lock']['price'] == pytest.approx(entry + 1)
    tick(w, entry + 0.5)
    assert w.position is None and _last_reason(w.store) == profit_lock.REASON


def test_quick_scalp_lock_off_by_default(tmp_path, monkeypatch):
    w = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    w.update_trade_controls(dict(entry_lots=1, target_points=10, sl_points=20))
    assert w.trade_controls()['profit_lock_after'] == 0
    enter(w)
    pos = w.position
    tick(w, pos.entry_price + 7)
    tick(w, pos.entry_price + 0.5)
    assert w.position is pos


def test_quick_scalp_lock_must_be_below_the_target(tmp_path, monkeypatch):
    w = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    with pytest.raises(ValueError, match='below the target'):
        w.update_trade_controls(dict(entry_lots=1, target_points=10, profit_lock_after=10))
