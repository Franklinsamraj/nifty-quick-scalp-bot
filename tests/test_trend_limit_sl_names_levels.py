"""8 Dec 2026 review: entry limit per 5m trend, stop from target / median move, DTE in names,
levels ahead of a trade, the P/L lock after a retirement and buy-back stops filled at Dhan."""
import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from quick_scalp_live import levels, sl_rules
from quick_scalp_live.broker import DhanLiveBroker
from quick_scalp_live.deployment_names import auto_name
from quick_scalp_live.models import Candle
from quick_scalp_live.nifty_st_worker import NiftySt3mWorker
from quick_scalp_live.runner import TradingBot
from quick_scalp_live.store import StateStore
from test_deployment_names import _trade
from test_deployments import NOW as DEPLOY_NOW, create, make_bot
from test_nifty_st import NOW, setup_worker
from test_reentry_sl_race import live_broker, reentered_worker

SID = "NIFTY_N21_INDEX_CONSENSUS"


# ---------------------------------------------------------------- P/L lock and retired deployments
def test_retiring_a_deployment_keeps_its_profit_in_the_daily_lock(tmp_path):
    """8 Dec 2026: +11,271 booked, then retired: the lock saw 315 and closed a live position."""
    bot = make_bot(tmp_path)
    bot.trading_date = date(2026, 12, 8)
    bot.ma_worker = bot.index_consensus_worker = bot.nifty_st_arm_worker = None
    bot.sensex_workers = ()
    _trade(bot.store, "won", "NIFTY 08 DEC 25800 CALL", "2026-12-08", 100, 110, strategy_id="NIFTY_N249_INDEX_CONSENSUS")
    running = SimpleNamespace(strategy_id="NIFTY_N253_INDEX_CONSENSUS", mode="live", realized_pnl=20.0,
                              manual_paused=False, strategy=None, position=SimpleNamespace(
                                  trade_id="t", unrealized_pnl=-50.0, exit_plan={}, remaining_quantity=65))
    retired_twin = SimpleNamespace(strategy_id="NIFTY_N249_INDEX_CONSENSUS", mode="live", realized_pnl=65.0,
                                   position=None)
    bot._all_workers = lambda: (running, retired_twin)
    before = bot._algo_running_pnl()
    bot._all_workers = lambda: (running,)                         # retired
    assert bot._algo_running_pnl() == before == pytest.approx(35.0)

    closed = []
    bot._save_worker_state = lambda worker: None
    bot._persist_global_policy = lambda: None
    bot._close_worker = lambda worker, reason: closed.append(reason)
    bot.global_pnl_lock, bot.global_pnl_lock_triggered = 0.0, False
    bot._enforce_pnl_locks()
    assert not closed and not running.manual_paused
    running.position.unrealized_pnl = -90.0                       # a real fall through the floor
    bot.vwma_worker = bot.sensex_vwma_worker = None
    bot._enforce_pnl_locks()
    assert closed == ["Global Daily P/L Lock"]


def test_paper_profit_of_a_retired_deployment_never_counts(tmp_path):
    store = StateStore(tmp_path / "s.sqlite3")
    _trade(store, "live", "NIFTY 08 DEC 25800 CALL", "2026-12-08", 100, 110)
    with store._connect() as db:
        db.execute("UPDATE trades SET execution_mode='paper'")
    assert store.live_pnl_by_strategy("2026-12-08") == {}


# ------------------------------------------------------------------------- buy-back stop at Dhan
def test_buy_back_stop_filled_at_dhan_is_booked_without_a_tick_at_the_stop(tmp_path, monkeypatch):
    w, leg = reentered_worker(tmp_path, monkeypatch)
    live_broker(w, monkeypatch, lambda _id: pytest.fail("a filled stop must not be cancelled"))
    position, qty = w.position, w.call.lot_size
    held, booked = position.remaining_quantity, w.realized_pnl
    w.broker.filled_stop_order = lambda _id: None                 # still resting
    assert w.settle_filled_reentry_stop() is False and position.remaining_quantity == held

    w.broker.filled_stop_order = w.broker.order_by_id             # Dhan sold the bought-back lot at 104.5
    assert w.settle_filled_reentry_stop() is True
    assert position.remaining_quantity == held - qty and position.lots == 1
    assert w.realized_pnl == pytest.approx(booked + (104.5 - position.entry_price) * qty)
    assert 'partial_reentry' not in position.exit_plan and position.exit_plan['partial_done']
    assert w.settle_filled_reentry_stop() is False                # booked once
    assert w.position is position                                 # the runner lot stays open


def test_buy_back_stop_is_left_alone_while_another_order_is_unsettled(tmp_path, monkeypatch):
    w, _ = reentered_worker(tmp_path, monkeypatch)
    live_broker(w, monkeypatch, lambda _id: 'TRADED')
    w.broker.filled_stop_order = lambda _id: pytest.fail("not asked")
    w.position.execution_pending = 'Exit X outcome requires reconciliation'
    assert w.settle_filled_reentry_stop() is False


def test_filled_stop_order_asks_dhan_only_after_the_feed_shows_the_fill(monkeypatch):
    broker, asked = DhanLiveBroker(SimpleNamespace()), []
    order = {'orderId': 'SL1', 'orderStatus': 'TRADED', 'filledQty': 65, 'averageTradedPrice': 104.5}
    monkeypatch.setattr(broker, '_entry_snapshot_thread', object())
    monkeypatch.setattr(broker, 'order_by_id', lambda oid: asked.append(oid) or order)
    assert broker.filled_stop_order('SL1') is None and not asked
    broker._order_updates['SL1'] = {'orderId': 'SL1', 'orderStatus': 'PENDING'}
    assert broker.filled_stop_order('SL1') is None and not asked
    broker._orders_snapshot = {'orders': [dict(order)], 'captured_at': 0}
    assert broker.filled_stop_order('SL1') == order and asked == ['SL1']
    order['orderStatus'] = 'PART_TRADED'
    assert broker.filled_stop_order('SL1') is None


# ---------------------------------------------------------------------- entries per 5m trend
def limited_worker(tmp_path, monkeypatch, limit=3, **kwargs):
    w = setup_worker(tmp_path, monkeypatch, **kwargs)
    w.update_trade_controls({'max_trend_entries': limit})
    w.start = NOW - timedelta(minutes=30)
    w.opened = []
    monkeypatch.setattr(w, '_index_trend_start', lambda: ('UP', w.start))
    monkeypatch.setattr(w.store, 'entry_times', lambda *args: list(w.opened))
    return w


def try_entry(w, at=NOW):
    w._entry_times = None
    entered = []
    w.enter = lambda side, now, price: entered.append(side)
    w.evaluate_entry(at, lambda *args: (True, 'OK'))
    return entered


def test_entries_stop_at_the_limit_and_start_again_with_a_new_5m_trend(tmp_path, monkeypatch):
    w = limited_worker(tmp_path, monkeypatch)
    w.opened = [('CALL', NOW - timedelta(minutes=m)) for m in (45, 20, 10)] + [('PUT', NOW - timedelta(minutes=5))]
    assert try_entry(w) == ['CALL']                 # one was before this trend, one on the other side
    w.opened.append(('CALL', NOW - timedelta(minutes=2)))
    assert try_entry(w) == []
    assert w.entry_gate_reason == 'TREND_LIMIT_3_OF_3_WAITING_FOR_A_NEW_5M_TREND'
    assert not w.would_enter_now('CALL', NOW)       # nor may it join another deployment's order
    w.start = NOW                                   # the 5m Supertrend turned and turned back
    assert try_entry(w) == ['CALL']


def test_the_override_lasts_until_the_next_5m_trend(tmp_path, monkeypatch):
    w = limited_worker(tmp_path, monkeypatch, limit=1)
    w.start = datetime.now(NOW.tzinfo) - timedelta(minutes=1)
    w.opened = [('CALL', w.start)]
    assert try_entry(w) == []
    assert w.allow_trend_entries(2)['message'].startswith('2 more allowed: 1 of 3')
    assert try_entry(w) == ['CALL']
    w.start = datetime.now(NOW.tzinfo) + timedelta(seconds=1)     # a later trend
    assert w.trend_entries()['allowed'] == 1
    for bad in (0, 1.5, 'x'):
        with pytest.raises(ValueError):
            w.allow_trend_entries(bad)


def test_no_limit_is_the_default_and_costs_nothing(tmp_path, monkeypatch):
    w = limited_worker(tmp_path, monkeypatch, limit=0)
    monkeypatch.setattr(w, '_index_trend_start', lambda: pytest.fail('not needed'))
    w.opened = [('CALL', NOW)] * 20
    assert w.trend_entries() is None and try_entry(w) == ['CALL']
    with pytest.raises(ValueError):
        w.allow_trend_entries(1)


def test_the_limit_counts_real_positions_from_the_trade_records(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls({'max_trend_entries': 2})
    monkeypatch.setattr(w, '_index_trend_start', lambda: ('UP', NOW - timedelta(days=3650)))
    w.trading_date = datetime.now(NOW.tzinfo).date()
    assert w.trend_entries()['used'] == 0
    w.enter('CALL', NOW, 100)
    w.trading_date = w.position.opened_at.date()
    w._entry_times = None
    assert w.trend_entries()['used'] == 1


def test_trend_start_is_the_close_of_the_candle_that_turned_the_supertrend(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch, cls=NiftySt3mWorker)
    first, bars, price = NOW.replace(hour=9, minute=15), [], 25000.0
    for minute in range(240):
        price += 4 if minute < 150 else -4          # up, then down from 11:45
        bars.append(Candle(w.nifty.security_id, first + timedelta(minutes=minute),
                           price, price + 2, price - 2, price, 1))
    w.candles[w.nifty.security_id] = bars
    trend, start = w._index_trend_start()
    assert trend == 'DOWN'
    assert first + timedelta(minutes=150) < start <= first + timedelta(minutes=170)
    assert (start - first).seconds % 300 == 0
    w.candles[w.nifty.security_id] = bars[:140]
    assert w._index_trend_start()[0] == 'UP'


# ------------------------------------------------------------------------- stop-loss from a rule
def test_stop_is_three_times_the_target_and_follows_it(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls({'target_points': 9, 'sl_rule': 'TARGET'})
    assert w.trade_controls()['sl_points'] == 27 and w.runtime_sl_points == 27
    w.update_trade_controls({'target_points': 8})
    assert w.trade_controls()['sl_points'] == 24
    w.enter('CALL', NOW, 100)
    assert w.position.hard_stop_price == pytest.approx(w.position.entry_price - 24, abs=0.1)
    w.position = None
    with pytest.raises(ValueError, match='Final target in points'):
        w.update_trade_controls({'target_points': 0})
    assert w.trade_controls()['sl_points'] == 24                  # a refused change keeps the old stop
    w.update_trade_controls({'sl_rule': 'POINTS', 'sl_points': 0})
    assert w.trade_controls()['sl_points'] == 0


@pytest.mark.parametrize('values', [{'sl_rule': 'X'}, {'sl_multiple': 0}, {'sl_multiple': 11}, {'sl_multiple': 'x'}])
def test_bad_stop_rules_are_refused(tmp_path, monkeypatch, values):
    w = setup_worker(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        w.update_trade_controls({'target_points': 9, 'sl_rule': 'TARGET', **values})


def reference(store, dte_counts):
    buckets = [dict(key=key, label=label, legs=len(dte_counts.get(key, [])), moves=sorted(dte_counts.get(key, [])),
                    median_move=(sorted(dte_counts[key])[len(dte_counts[key]) // 2] if dte_counts.get(key) else None))
               for key, label, _, _ in StateStore.MOVE_BUCKETS]
    store.move_reference = lambda **kwargs: dict(buckets=buckets)


def test_median_stop_uses_the_same_days_to_expiry_and_updates_each_day(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.trading_date, w.expiry = date(2026, 12, 8), date(2026, 12, 8)
    reference(w.store, {'0': [12.0] * 25, '4+': [10.0] * 30})
    w.update_trade_controls({'sl_rule': 'MEDIAN_MOVE'})
    assert w.trade_controls()['sl_points'] == 36                  # 3 x 12 on expiry day
    w.trading_date, w.expiry = date(2026, 12, 9), date(2026, 12, 15)
    assert w.refresh_sl_from_data() and w.trade_controls()['sl_points'] == 30
    reference(w.store, {'0': [12.0] * 3})                         # the data is gone: keep the stop
    assert not w.refresh_sl_from_data() and w.trade_controls()['sl_points'] == 30


def test_median_needs_enough_trades_and_falls_back_to_all_days():
    store = SimpleNamespace(MOVE_BUCKETS=StateStore.MOVE_BUCKETS)
    reference(store, {'0': [20.0] * 5, '4+': [10.0] * 30})
    assert sl_rules.median_best_move(store, 'NIFTY', 0) == dict(points=10.0, legs=35, basis='all days to expiry')
    reference(store, {'0': [20.0] * 5})
    assert sl_rules.median_best_move(store, 'NIFTY', 0) is None
    with pytest.raises(ValueError, match='at least 20'):
        sl_rules.points('MEDIAN_MOVE', 3, typed=0, target_points=9, target_percent=0, median=None)


# ----------------------------------------------------------------------------------------- names
def test_name_shows_dte_limit_and_the_whole_stop():
    controls = dict(entry_lots=3, target_points=8.8, call_strike_offset=2, put_strike_offset=2, runner=True,
                    option_3m_selected=True, option_3m_opposite=True, exit_rule='INDEX_ST_ADAPTIVE_15M',
                    sl_points=26.4, sl_rule='TARGET', sl_multiple=3, max_trend_entries=3,
                    profit_lock_after=6, profit_lock_points=1)
    assert auto_name('N2', controls, 0) == (
        'Nifty ST 0DTE · 3L · ITM2 · 3m pair · T +8.8 · runner · trail 15m-adaptive · lock +1 after +6 · '
        'max 3/trend · SL 26.4 (3×T)')
    assert auto_name('ST3_NIFTY', dict(controls, sl_rule='MEDIAN_MOVE'), 1).startswith('Nifty ST 3m 1DTE · 3L')


def test_the_days_to_expiry_in_a_name_follow_the_trading_day(tmp_path):
    bot = make_bot(tmp_path)
    bot.existing_worker = SimpleNamespace(expiry=None, strategy_id='EXISTING')
    create(bot, 'N2', params=dict(entry_lots=3, target_points=9, sl_rule='TARGET', max_trend_entries=3))
    manager, worker = bot.deployments, bot.deployments.deployed[SID]
    plain = manager.specs[SID]['name']
    assert 'DTE' not in plain and plain.endswith('max 3/trend · SL 27 (3×T)')
    assert manager.specs[SID]['params']['sl_points'] == 27
    bot.existing_worker.expiry = bot.trading_date + timedelta(days=1)
    assert manager._refresh_day(SID, worker) and not manager._refresh_day(SID, worker)
    assert worker.strategy_name == plain.replace('Nifty ST', 'Nifty ST 1DTE')
    assert not manager.specs[SID].get('previous_names')           # kept for real settings changes
    bot.trading_date += timedelta(days=1)
    bot.existing_worker.expiry = None                             # a new day, the expiry not read yet
    manager.reset_day(bot.trading_date)
    assert manager.specs[SID]['name'] == plain
    bot.existing_worker.expiry = bot.trading_date
    manager._refresh_day(SID, worker)
    assert manager.specs[SID]['name'].startswith('Nifty ST 0DTE · 3L')
    saved = bot.store.load_runtime_settings('system', 'DEPLOYMENTS')
    assert saved['items'][0]['name'] == manager.specs[SID]['name']


def test_dashboard_override_reaches_the_worker(tmp_path, monkeypatch):
    bot = make_bot(tmp_path)
    create(bot, 'N2', params=dict(max_trend_entries=1))
    create(bot, 'QS_NIFTY')
    worker = bot.deployments.deployed[SID]
    worker._index_trend_start = lambda: ('UP', datetime.now(DEPLOY_NOW.tzinfo) - timedelta(minutes=5))
    handled = bot.deployments.handle(dict(command='allow-entries', id=SID, count=2))
    assert handled['ok'] and worker.trend_entries()['allowed'] == 3
    refused = bot.deployments.handle(dict(command='allow-entries', id='NIFTY_QS2_EXISTING', count=2))
    assert refused['status_code'] == 422


def test_each_trade_keeps_its_own_name_and_days_to_expiry(tmp_path):
    store = StateStore(tmp_path / 's.sqlite3')
    store.entry_config = lambda sid: {'name': 'Nifty ST 0DTE · 3L'}
    _trade(store, 'a', 'NIFTY 08 DEC 25800 CALL', '2026-12-08', 100, 110)
    store.entry_config = None
    _trade(store, 'old', 'NIFTY 08 DEC 25800 CALL', '2026-12-07', 100, 110)
    with store._connect() as db:
        db.execute("UPDATE trades SET entry_config_json=NULL WHERE trade_id='old'")
    assert json.loads(store.trade('a')['entry_config_json'])['dte'] == 0
    rows = {row['trade_id']: row for row in store.trade_log()}
    assert (rows['a']['strategy_name'], rows['a']['dte']) == ('Nifty ST 0DTE · 3L', 0)
    assert (rows['old']['strategy_name'], rows['old']['dte']) == (None, 1)
    # The dashboard's lists use the trade's own name as well, and read it once.
    today = store.status(trading_date='2026-12-08')['trades']
    assert [row['strategy_name'] for row in today] == ['Nifty ST 0DTE · 3L']
    reads = []
    assert store._trade_names(['a']) == {'a': 'Nifty ST 0DTE · 3L'}
    store._connect = lambda: reads.append(1)
    assert store._trade_names(['a']) == {'a': 'Nifty ST 0DTE · 3L'} and not reads


# ---------------------------------------------------------------------------------- levels ahead
def session(day, high, low, close, minutes=60, sid='13'):
    start = datetime(2026, 12, day, 9, 15, tzinfo=NOW.tzinfo)
    bars = [Candle(sid, start + timedelta(minutes=i), close, close + 1, close - 1, close, 1) for i in range(minutes)]
    bars[20] = Candle(sid, bars[20].timestamp, close, high, low, close, 1)
    return bars


def test_levels_ahead_of_a_call_and_a_put():
    now = datetime(2026, 12, 8, 10, 15, tzinfo=NOW.tzinfo)
    found = levels.base_levels(session(4, 26300, 25700, 26000) + session(7, 26108, 25890, 25950)
                               + session(8, 26060, 25985, 26020), now)
    prices = {level['name']: level['price'] for level in found}
    assert prices['prev day high'] == 26108 and prices['2-day high'] == 26300
    assert prices["today's high"] == 26060 and prices['first 15m high'] == 26021
    call = levels.for_trade('CALL', 26098, 150, found, [], None, 100)['index']
    assert call == dict(name='round number', price=26100, distance=2, near=True)
    call = levels.for_trade('CALL', 26101, 150, found, [], None, 100)['index']
    assert call['name'] == 'prev day high' and call['near'] and call['distance'] == 7
    put = levels.for_trade('PUT', 25975, 150, found, [], dict(support=dict(strike=25950)), 100)['index']
    assert put['name'] == 'most put OI + prev day close' and put['price'] == 25950 and not put['near']


def test_the_strikes_own_highs_are_ahead_for_calls_and_puts_and_a_fresh_high_is_not_a_level():
    now = datetime(2026, 12, 8, 10, 15, tzinfo=NOW.tzinfo)
    bars = session(8, 172, 120, 150, sid='1')
    found = levels.base_levels(bars, now)
    strike = levels.for_trade('PUT', None, 169, [], found, None, 100)['strike']
    assert strike['name'] == "today's high" and strike['near']
    bars[-2] = Candle('1', bars[-2].timestamp, 170, 185, 169, 184, 1)      # made two minutes ago
    assert max(level['price'] for level in levels.base_levels(bars, now)) == 172
    assert levels.for_trade('PUT', None, 184, [], found, None, 100)['strike'] is None


def test_levels_never_stop_the_status_snapshot():
    bot = object.__new__(TradingBot)
    bot._all_workers = lambda: (_ for _ in ()).throw(RuntimeError('boom'))
    assert bot._position_levels() == {}


def test_levels_are_read_from_the_candle_cache_once_a_minute():
    now, reads = datetime(2026, 12, 8, 10, 15, 5, tzinfo=NOW.tzinfo), []
    bot = object.__new__(TradingBot)
    bot.settings = SimpleNamespace(nifty_security_id='13', sensex_security_id='51')
    bot.latest_prices = {'13': 26101.0}
    bot._subscribed_instruments = {'13': 'index', '1': 'option'}
    bars = session(7, 26108, 25890, 25950) + session(8, 26060, 25985, 26020)
    bot.rest = SimpleNamespace(_history_service=object(),
                               cached_intraday=lambda inst, start, end: reads.append(inst) or bars)
    position = SimpleNamespace(trade_id='t', side='CALL', security_id='1', last_price=150.0, entry_price=140.0)
    bot._all_workers = lambda: (SimpleNamespace(strategy_id=SID, position=position),)
    first = bot._position_levels(now)
    assert first['t']['index']['name'] == 'prev day high'
    bot._position_levels(now + timedelta(seconds=10))
    assert reads == ['index', 'option']
