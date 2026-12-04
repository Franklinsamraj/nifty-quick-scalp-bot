from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from quick_scalp_live.broker import DhanLiveBroker, PositionSyncPending
from quick_scalp_live.manual_positions import (ManualPositions, TRAILING_MODES, IST,
                                                default_manual_trail)
from quick_scalp_live.models import Candle, Instrument, Position, Tick
from quick_scalp_live.store import StateStore
from test_broker import FakeRest


@pytest.fixture(autouse=True)
def daytime_manual_rules(monkeypatch):
    # These existing cases exercise daytime exits regardless of wall clock.
    # Session handover is tested explicitly in test_session_exits.py.
    monkeypatch.setattr('quick_scalp_live.manual_positions.late_session', lambda now: False)


class ManualRest(FakeRest):
    def __init__(self):
        super().__init__()
        self.net_qty, self.buy_avg = 195, 100
        self.segment, self.kind, self.side = 'NSE_FNO', 'OPTIDX', 'CALL'
        self.fail = False

    def positions(self):
        if self.fail:
            raise RuntimeError('Broker unavailable')
        return [dict(securityId='123', netQty=self.net_qty, buyAvg=self.buy_avg,
                     costPrice=self.buy_avg, exchangeSegment=self.segment, productType='INTRADAY',
                     tradingSymbol='INDEX CALL', drvOptionType=self.side, drvStrikePrice=25000)]

    def instrument_metadata(self, ids, segment):
        return {'123': dict(lot_size=65, tick_size=.05, symbol='INDEX CALL', instrument_type=self.kind)}

    def intraday(self, instrument, start, end):
        return [Candle(instrument.security_id, end.replace(second=0, microsecond=0)-timedelta(minutes=i),
                       100, 101, 99, 100, 10) for i in range(90, 0, -1)]


def manager(tmp_path, owned=()):
    rest = ManualRest()
    broker = DhanLiveBroker(rest, fill_timeout=.01)
    subscribed = []
    indices = [Instrument(sec, 'IDX_I', 'INDEX', sec) for sec in ('13', '25', '51')]
    m = ManualPositions(rest, broker, StateStore(tmp_path/'manual.sqlite3'),
                        lambda: owned, lambda instruments: subscribed.extend(instruments), indices)
    m.refresh(force=True)
    m.on_tick(Tick('123', datetime.now(IST), 105))
    return m, rest, subscribed


@pytest.mark.parametrize('segment,symbol,mode', [
    ('NSE_FNO', 'NIFTY-Nov2026-23800-CE', 'NIFTY_INDEX_3M'),
    ('NSE_FNO', 'BANKNIFTY-Nov2026-52000-PE', 'BANK_NIFTY_INDEX_3M'),
    ('BSE_FNO', 'SENSEX-Nov2026-80000-CE', 'SENSEX_INDEX_3M'),
])
def test_default_manual_trail_uses_contract_underlying(segment, symbol, mode):
    assert default_manual_trail(segment, 3, symbol)['trailing_mode'] == mode


def current(m):
    row = m.status()['positions'][0]
    return row['key'], row['trade_id']


@pytest.mark.parametrize('percent,above,trigger', [(10, 109, 108), (20, 97, 96)])
def test_percent_retrace_tracks_high_and_exits_at_threshold(tmp_path, percent, above, trigger):
    m, rest, _ = manager(tmp_path)
    m.configure(*current(m), dict(retrace_percent=percent, retrace_points=1))
    m.on_tick(Tick('123', datetime.now(IST), 120))
    m.on_tick(Tick('123', datetime.now(IST), above))
    assert m.status()['positions'][0]['highest_price'] == 120
    assert rest.posts == []
    m.on_tick(Tick('123', datetime.now(IST), trigger))
    assert not m.status()['positions']
    assert m.history[-1]['reason'] == 'Manual retrace exit'


def test_manual_high_recovery_excludes_entry_minute(tmp_path):
    m, rest, _ = manager(tmp_path)
    entry = datetime.now(IST).replace(second=30, microsecond=0) - timedelta(minutes=4)
    rest.orders = lambda: [dict(securityId='123', exchangeSegment='NSE_FNO',
        productType='INTRADAY', orderId='manual-buy', orderStatus='TRADED',
        transactionType='BUY', filledQty=195, averageTradedPrice=100,
        exchangeTime=entry.isoformat(), correlationId='NA')]
    def candles(inst, start, end):
        return [Candle('123', entry.replace(second=0), 100, 999, 90, 100, 1),
                Candle('123', entry.replace(second=0)+timedelta(minutes=1), 100, 125, 99, 110, 1)]
    rest.intraday = candles
    m.refresh(force=True)
    assert m.status()['positions'][0]['highest_price'] == 125


def test_reopened_manual_position_excludes_closed_trade_cost(tmp_path):
    m, rest, _ = manager(tmp_path)
    row = dict(rest.positions()[0], netQty=130, buyQty=260, sellQty=130,
               costPrice=238.425, buyAvg=238.425)
    orders = [dict(securityId='123', exchangeSegment='NSE_FNO', productType='INTRADAY',
                   orderId=str(i), orderStatus='TRADED', filledQty=130,
                   averageTradedPrice=price, transactionType=side,
                   exchangeTime=f'2026-10-21 09:{minute}:02')
              for i, (side, price, minute) in enumerate([
                  ('BUY', 228.85, '17'), ('SELL', 228.35, '17'), ('BUY', 248, '20')])]
    rest.positions = lambda: [row]
    rest.orders = lambda: list(reversed(orders))
    m.refresh(force=True)
    m.on_tick(Tick('123', datetime.now(IST), 254))
    position = m.status()['positions'][0]
    assert position['entry_price'] == 248
    assert position['pnl'] == 780
    assert m._open_average(row, orders[:2], []) == 238.425
    assert m._open_average(row, orders, [object()]) == 238.425
    orders[-1]['exchangeTime'] = orders[-2]['exchangeTime']
    assert m._open_average(row, orders, []) == 238.425


def test_discovery_arms_default_index_exit_without_immediate_order(tmp_path):
    m, rest, subscribed = manager(tmp_path)
    assert len(subscribed) == 1
    assert m.status()['positions'][0]['lots'] == 3
    assert m.status()['positions'][0]['armed']
    m.on_tick(Tick('123', datetime.now(IST), 200))
    assert rest.posts == []
    assert m.store.pnl_by_mode(datetime.now(IST).date())['live']['trade_count'] == 0


def test_manual_exit_has_trade_details_and_separate_mode(tmp_path):
    m, rest, _ = manager(tmp_path)
    m.sell(*current(m), lots=1)
    history = m.history[-1]
    assert history['entry_price'] == 100
    assert history['quantity'] == 65
    assert history['lots'] == 1
    assert history['is_partial'] is True
    assert history['exit_order_id']
    assert history['exit_time']
    assert history['entry_time'] is None  # Detection time is not a broker fill time.
    assert history['highest_price'] == 105
    assert 'exit_plan' in history
    trades = m.status()['trades']
    assert {t['status'] for t in trades} == {'OPEN', 'CLOSED'}
    assert all(t['execution_mode'] == 'manual' for t in trades)
    assert m.store.pnl_by_mode(datetime.now(IST).date())['live']['trade_count'] == 0
    m.history.extend(dict(history) for _ in range(105))
    m._save()
    assert len(m.store.load_runtime_settings('live', 'MANUAL_POSITIONS')['history']) == 106


def test_legacy_manual_history_recovers_order_book_entry_and_pnl(tmp_path):
    m, rest, _ = manager(tmp_path)
    day = datetime.now(IST).date().isoformat()
    orders = [dict(securityId='123', exchangeSegment='NSE_FNO', productType='INTRADAY',
                   tradingSymbol='INDEX CALL', orderId=str(i), orderStatus='TRADED',
                   filledQty=130, averageTradedPrice=price, transactionType=side,
                   correlationId=correlation, exchangeTime=day+' '+stamp)
              for i, (side, price, correlation, stamp) in enumerate([
                  ('BUY', 228.85, 'QS-ENTRY', '09:17:02'),
                  ('SELL', 228.35, 'QS-EXIT', '09:17:02'),
                  ('BUY', 248, 'NA', '09:20:22'),
                  ('SELL', 247.3, 'MEX-EXIT', '09:25:23')])]
    m.history = [dict(symbol='INDEX CALL', quantity=130, exit_price=247.3,
                      pnl=1153.75, reason='Manual retrace exit', timestamp=day+'T09:25:24+05:30')]
    m._enrich_history(orders)
    h = m.history[0]
    assert h['entry_price'] == 248
    assert h['pnl'] == pytest.approx(-91)
    assert h['original_recorded_pnl'] == 1153.75
    assert h['entry_order_ids'] == ['2']
    assert h['exit_order_id'] == '3'
    assert h['entry_time'] == day+'T09:20:22+05:30'
    m._enrich_history(orders)
    assert h['original_recorded_pnl'] == 1153.75
    m.history.append(dict(symbol='INDEX CALL', reason='Closed or no manual quantity remains',
                          timestamp=day+'T09:25:28+05:30'))
    m._enrich_history(orders)
    assert m.history[-1]['quantity'] == 130
    assert m.history[-1]['pnl'] == pytest.approx(-91)


def test_external_dhan_exit_is_recorded_even_when_refresh_is_late(tmp_path):
    m, rest, _ = manager(tmp_path)
    opened = datetime.fromisoformat(m.records[current(m)[0]]['position']['opened_at'])
    exit_time = opened + timedelta(minutes=3)
    orders = [dict(securityId='123', exchangeSegment='NSE_FNO', productType='INTRADAY',
                   tradingSymbol='INDEX CALL', orderId='external-sell', orderStatus='TRADED',
                   filledQty=195, averageTradedPrice=108, transactionType='SELL',
                   correlationId='NA', exchangeTime=exit_time.strftime('%Y-%m-%d %H:%M:%S'))]
    rest.net_qty = 0
    rest.orders = lambda: orders
    m.refresh(force=True)
    status = m.status()
    assert status['positions'] == []
    assert status['realized_pnl'] == 1560
    trade = status['trades'][0]
    assert trade['status'] == 'CLOSED'
    assert trade['exit_order_id'] == 'external-sell'
    assert trade['entry_price'] == 100
    assert trade['exit_price'] == 108
    assert trade['quantity'] == 195


def test_old_unconfirmed_external_exit_is_repaired_after_delayed_refresh(tmp_path):
    m, rest, _ = manager(tmp_path)
    day = datetime.now(IST).date().isoformat()
    orders = [dict(securityId='123', exchangeSegment='NSE_FNO', productType='INTRADAY',
                   tradingSymbol='INDEX CALL', orderId=str(i), orderStatus='TRADED',
                   filledQty=195, averageTradedPrice=price, transactionType=side,
                   correlationId='NA', exchangeTime=day + ' ' + stamp)
              for i, (side, price, stamp) in enumerate([
                  ('BUY', 100, '09:20:00'), ('SELL', 108, '09:25:00')])]
    m.history = [dict(symbol='INDEX CALL', security_id='123', product_type='INTRADAY',
                      reason='Closed or no manual quantity remains',
                      timestamp=day + 'T09:35:00+05:30')]
    m._enrich_history(orders)
    trade = m.history[0]
    assert trade['entry_price'] == 100
    assert trade['exit_price'] == 108
    assert trade['quantity'] == 195
    assert trade['pnl'] == 1560


def test_external_entry_tag_is_not_mistaken_for_algo_ownership(tmp_path):
    m, rest, _ = manager(tmp_path)
    day = datetime.now(IST).date().isoformat()
    orders = [dict(securityId='123', exchangeSegment='NSE_FNO', productType='INTRADAY',
                   tradingSymbol='INDEX CALL', orderId=str(i), orderStatus='TRADED',
                   filledQty=65, averageTradedPrice=price, transactionType=side,
                   correlationId=tag, exchangeTime=day + ' ' + stamp)
              for i, (side, price, tag, stamp) in enumerate([
                  ('BUY', 100, 'TFD', '09:20:00'), ('SELL', 108, 'NA', '09:25:00')])]
    details = m._entry_details(orders, 'NSE_FNO:123:INTRADAY', '1')
    assert details['entry_price'] == 100
    orders[0]['correlationId'] = 'QS261022CE12345678'
    assert m._entry_details(orders, 'NSE_FNO:123:INTRADAY', '1') == {}


def test_dashboard_exit_cancels_existing_manual_sl_then_exits(tmp_path, monkeypatch):
    m, rest, _ = manager(tmp_path)
    key, trade_id = current(m)
    existing = dict(securityId='123', exchangeSegment='NSE_FNO', productType='INTRADAY',
                    orderId='manual-sl', orderStatus='PENDING', transactionType='SELL',
                    orderType='STOP_LOSS', filledQty=0)
    rest.orders = lambda: [existing]
    cancelled = []
    monkeypatch.setattr(m.broker, '_cancel_order',
                        lambda order_id: cancelled.append(order_id) or 'CANCELLED')
    result = m.sell(key, trade_id)
    assert result['ok']
    assert cancelled == ['manual-sl']
    assert m.history[-1]['cancelled_conflicting_order_ids'] == ['manual-sl']


def test_dashboard_exit_monitors_uncancelled_manual_target(tmp_path, monkeypatch):
    m, rest, _ = manager(tmp_path)
    key, trade_id = current(m)
    rest.orders = lambda: [dict(
        securityId='123', exchangeSegment='NSE_FNO', productType='INTRADAY',
        orderId='manual-target', orderStatus='PENDING', transactionType='SELL',
        orderType='LIMIT', filledQty=0)]
    monkeypatch.setattr(m.broker, '_cancel_order', lambda order_id: 'PENDING')
    result = m.sell(key, trade_id)
    assert result['ok']
    row = m.status()['positions'][0]
    assert 'manual-target is PENDING' in row['notice']
    assert row['armed']
    assert next(iter(m.records.values()))['exit_requested']['reason'] == 'Manual dashboard exit'
    assert rest.posts == []


@pytest.mark.parametrize('remaining', [0, 130])
def test_cancel_race_sells_only_broker_remaining_quantity(tmp_path, monkeypatch, remaining):
    m, rest, _ = manager(tmp_path)
    existing = dict(securityId='123', exchangeSegment='NSE_FNO', productType='INTRADAY',
                    orderId='manual-sl', orderStatus='PENDING', transactionType='SELL')
    rest.orders = lambda: [existing]
    def cancel(order_id):
        rest.net_qty = remaining
        existing['orderStatus'] = 'TRADED' if not remaining else 'CANCELLED'
        return existing['orderStatus']
    monkeypatch.setattr(m.broker, '_cancel_order', cancel)
    assert m.sell(*current(m), lots=3, reason='Manual trailing exit')['ok']
    sells = [order for order in rest.posts if order.get('transactionType') == 'SELL']
    assert len(sells) == (1 if remaining else 0)
    if remaining:
        assert sells[0]['quantity'] == remaining


def test_pending_cancel_retries_on_fresh_tick_without_duplicate_sell(tmp_path, monkeypatch):
    m, rest, _ = manager(tmp_path)
    existing = dict(securityId='123', exchangeSegment='NSE_FNO', productType='INTRADAY',
                    orderId='manual-sl', orderStatus='PENDING', transactionType='SELL')
    rest.orders = lambda: [existing]
    outcomes = iter(['PENDING', 'CANCELLED'])
    monkeypatch.setattr(m.broker, '_cancel_order', lambda order_id: next(outcomes))
    assert m.sell(*current(m), reason='Manual trailing exit')['ok']
    assert not rest.posts
    m.on_tick(Tick('123', datetime.now(IST), 95))
    assert len(rest.posts) == 1
    assert rest.net_qty == 0


def test_failed_exit_cancels_new_conflict_and_retries_once(tmp_path, monkeypatch):
    m, rest, _ = manager(tmp_path)
    original = m.broker.close
    original_lookup = m.broker.order_by_correlation
    attempts, cancelled = [], []
    conflict = dict(securityId='123', exchangeSegment='NSE_FNO', productType='INTRADAY',
                    orderId='racing-target', orderStatus='PENDING', transactionType='SELL')
    rest.orders = lambda: [conflict] if attempts and not cancelled else []
    monkeypatch.setattr(m.broker, 'order_by_correlation', lambda corr: dict(
        orderStatus='REJECTED', filledQty=0, omsErrorDescription='Quantity blocked')
        if attempts and corr == attempts[0] else original_lookup(corr))
    monkeypatch.setattr(m.broker, '_cancel_order',
                        lambda order_id: cancelled.append(order_id) or 'CANCELLED')
    def close(p, reason, price, corr):
        attempts.append(corr)
        if len(attempts) == 1:
            raise ValueError('Quantity blocked by pending order')
        return original(p, reason, price, corr)
    monkeypatch.setattr(m.broker, 'close', close)
    assert m.sell(*current(m))['ok']
    assert len(attempts) == 2 and attempts[0] != attempts[1]
    assert cancelled == ['racing-target']


@pytest.mark.parametrize('outcome', [None, {'orderStatus': 'PENDING', 'filledQty': 0},
                                  {'orderStatus': 'CANCELLED', 'filledQty': 65}])
def test_uncertain_or_filled_exit_never_retries(tmp_path, monkeypatch, outcome):
    m, rest, _ = manager(tmp_path)
    attempts = []
    def close(*args):
        attempts.append(args)
        raise ValueError('Timeout')
    monkeypatch.setattr(m.broker, 'close', close)
    monkeypatch.setattr(m.broker, 'order_by_correlation', lambda corr: outcome)
    with pytest.raises(ValueError):
        m.sell(*current(m))
    assert len(attempts) == 1


@pytest.mark.parametrize('kind,side,quantity', [('OPTSTK', 'CALL', 195), ('FUTIDX', '', 195), ('OPTIDX', 'CALL', -195)])
def test_out_of_scope_positions_are_not_managed(tmp_path, kind, side, quantity):
    m, rest, _ = manager(tmp_path)
    rest.kind, rest.side, rest.net_qty = kind, side, quantity
    m._metadata.clear()
    m.refresh(force=True)
    assert not m.status()['positions']


def test_shared_contract_only_exits_residual_manual_quantity(tmp_path):
    algo = Position('algo', 'CALL', '123', 'INDEX CALL', 25000, 65, 1, 100, 120, 90, .05,
                    datetime.now(IST), strategy_id='NIFTY_MA_CROSSOVER')
    m, rest, _ = manager(tmp_path, [algo])
    assert m.status()['positions'][0]['shared']
    assert m.status()['positions'][0]['lots'] == 2
    m.sell(*current(m))
    assert rest.net_qty == 65
    assert rest.posts[-1]['quantity'] == 130
    assert algo.remaining_quantity == 65


def test_target_and_partial_are_opt_in_and_only_fire_once(tmp_path):
    m, rest, _ = manager(tmp_path)
    m.configure(*current(m), dict(partial_exit_lots=1, partial_exit_price=110, target_price=120))
    for price in (109, 110, 111, 111):
        m.on_tick(Tick('123', datetime.now(IST), price))
    assert rest.net_qty == 130
    assert len(rest.posts) == 1
    m.on_tick(Tick('123', datetime.now(IST), 120))
    assert rest.net_qty == 0
    assert not m.status()['positions']


def test_sl_creates_broker_stop_and_exit_cancels_only_its_stop(tmp_path):
    m, rest, _ = manager(tmp_path)
    m.configure(*current(m), dict(stop_price=95))
    assert rest.posts[0]['orderType'] == 'STOP_LOSS'
    assert rest.posts[0]['triggerPrice'] == 95
    assert rest.posts[0]['quantity'] == 195
    m.sell(*current(m))
    assert rest.by_id['O1']['orderStatus'] == 'CANCELLED'
    assert rest.posts[-1]['transactionType'] == 'SELL'


@pytest.mark.parametrize('values', [dict(partial_exit_lots=3, partial_exit_price=110),
    dict(partial_exit_lots=1, partial_exit_price=0), dict(trailing_mode='UNKNOWN'),
    dict(trailing_mode='VWAP_1M', trailing_lots=4), dict(stop_price=106),
    dict(target_price=float('nan')), dict(retrace_points=-1)])
def test_invalid_plan_never_submits_orders(tmp_path, values):
    m, rest, _ = manager(tmp_path)
    with pytest.raises(ValueError):
        m.configure(*current(m), values)
    assert rest.posts == []


def test_external_pending_order_blocks_configuration_and_sells(tmp_path):
    m, rest, _ = manager(tmp_path)
    rest.by_correlation['external'] = dict(orderId='EXT', securityId='123', productType='INTRADAY', orderStatus='PENDING')
    for action in (lambda: m.configure(*current(m), dict(target_price=110)), lambda: m.sell(*current(m))):
        with pytest.raises(ValueError, match='external Dhan order|Active non-exit order'):
            action()
    assert rest.posts == []


def test_quantity_change_rearms_default_index_exit_and_prevents_stale_target(tmp_path):
    m, rest, _ = manager(tmp_path)
    m.configure(*current(m), dict(target_price=110))
    rest.net_qty = 130
    m.on_tick(Tick('123', datetime.now(IST), 110))
    assert rest.posts == []
    row = m.status()['positions'][0]
    assert row['armed']
    assert row['exit_plan']['trailing_mode'] == 'NIFTY_INDEX_3M'


def test_completed_external_add_preserves_armed_exit_plan_and_identity(tmp_path):
    m, rest, _ = manager(tmp_path)
    old_key, old_id = current(m)
    # The latest Nifty 3m bar is safe while this plan is armed.
    m._warm = lambda record, now: None
    m.candles['13'] = []
    m.configure(old_key, old_id, dict(trailing_mode='NIFTY_INDEX_3M', trailing_lots=3))
    rest.net_qty = 260
    rest.buy_avg = 105
    m.refresh(force=True)
    row = m.status()['positions'][0]
    assert row['trade_id'] == old_id
    assert row['armed'] is True
    assert row['lots'] == 4
    assert row['exit_plan']['trailing_mode'] == 'NIFTY_INDEX_3M'
    assert row['exit_plan']['trailing_lots'] == 4
    assert rest.posts == []


def test_failure_is_not_retried_on_ticks_and_persists(tmp_path, monkeypatch):
    m, rest, _ = manager(tmp_path)
    m.configure(*current(m), dict(target_price=110))
    calls = []
    def fail(*args):
        calls.append(args)
        raise PositionSyncPending('Unknown outcome')
    monkeypatch.setattr(m.broker, 'close', fail)
    for _ in range(3):
        m.on_tick(Tick('123', datetime.now(IST), 110))
    assert len(calls) == 1
    assert m.status()['positions'][0]['pending']
    restored = ManualPositions(rest, m.broker, m.store, lambda: [], lambda i: None, m.indices)
    assert restored.status()['positions'][0]['pending']
    assert not restored.status()['positions'][0]['armed']


def test_discovery_preserves_dhan_product_type(tmp_path):
    m, rest, _ = manager(tmp_path)
    rest.positions = lambda: [dict(ManualRest.positions(rest)[0], productType='MARGIN')]
    m.records.clear()
    m.refresh(force=True)
    row = m.status()['positions'][0]
    assert row['key'] == 'NSE_FNO:123:MARGIN'
    assert row['product_type'] == 'MARGIN'


def test_clear_stale_manual_requires_exact_contract_to_be_flat(tmp_path):
    m, rest, _ = manager(tmp_path)
    key, trade_id = current(m)
    with pytest.raises(ValueError, match='open quantity'):
        m.clear_stale(key, trade_id)
    rest.net_qty = 0
    rest.buy_avg = 0
    rest.by_correlation['pending'] = dict(
        orderId='OPEN-1', securityId='123', exchangeSegment='NSE_FNO',
        productType='INTRADAY', orderStatus='PENDING')
    with pytest.raises(ValueError, match='active order'):
        m.clear_stale(key, trade_id)
    rest.by_correlation['pending']['orderStatus'] = 'CANCELLED'
    result = m.clear_stale(key, trade_id)
    assert result['ok'] is True
    assert m.status()['positions'] == []
    assert m.history[-1]['reason'].endswith('stale record cleared')


def test_clear_stale_manual_does_not_mix_products(tmp_path):
    m, rest, _ = manager(tmp_path)
    key, trade_id = current(m)
    rest.positions = lambda: [dict(ManualRest.positions(rest)[0], productType='MARGIN')]
    rest.net_qty = 0
    rest.buy_avg = 0
    assert m.clear_stale(key, trade_id)['ok'] is True


def test_restored_active_plans_remain_armed_and_stale_quotes_never_exit(tmp_path):
    m, rest, _ = manager(tmp_path)
    m.configure(*current(m), dict(target_price=110))
    m.on_tick(Tick('123', datetime.now(IST)-timedelta(minutes=2), 120))
    assert rest.posts == []
    restored = ManualPositions(rest, m.broker, m.store, lambda: [], lambda i: None, m.indices)
    row = restored.status()['positions'][0]
    assert row['target_price'] == 110 and row['armed']


def test_restored_active_manual_plan_warms_history_on_first_broker_refresh(tmp_path):
    m, rest, _ = manager(tmp_path)
    restored = ManualPositions(rest, m.broker, m.store, lambda: [], lambda i: None, m.indices)
    assert restored.candles == {}
    restored.refresh(force=True)
    assert restored.status()['positions'][0]['armed']
    assert restored.candles['13']
    assert rest.posts == []


def test_broker_error_prevents_exit(tmp_path):
    m, rest, _ = manager(tmp_path)
    rest.fail = True
    with pytest.raises(ValueError, match='Broker unavailable'):
        m.sell(*current(m))
    assert rest.posts == []


@pytest.mark.parametrize('mode', list(TRAILING_MODES))
def test_all_trailing_modes_can_be_saved_without_placing_an_exit(tmp_path, mode, monkeypatch):
    m, rest, _ = manager(tmp_path)
    if mode in {'NIFTY_INDEX_3M', 'BANK_NIFTY_INDEX_3M', 'SENSEX_INDEX_3M'}:
        monkeypatch.setattr('quick_scalp_live.manual_positions.calculate_supertrend',
                            lambda *args: SimpleNamespace(trend='UP', supertrend=100))
    m.configure(*current(m), dict(trailing_mode=mode, trailing_lots=1))
    row = m.status()['positions'][0]
    assert row['exit_plan']['trailing_mode'] == mode
    assert rest.posts == []


@pytest.mark.parametrize('mode,index_id', [('NIFTY_INDEX_3M', '13'), ('SENSEX_INDEX_3M', '51'),
                                        ('NIFTY_INDEX_1M', '13'), ('SENSEX_INDEX_1M', '51')])
@pytest.mark.parametrize('side,against', [('CALL', 'DOWN'), ('PUT', 'UP')])
def test_manual_index_three_minute_trailing_uses_correct_index_and_direction(
        tmp_path, monkeypatch, mode, index_id, side, against):
    m, rest, _ = manager(tmp_path)
    m.configure(*current(m), dict(trailing_mode=mode, trailing_lots=1))
    r = next(iter(m.records.values()))
    r['position']['side'] = side
    now = datetime.now(IST).replace(hour=10, minute=0, second=0, microsecond=0)
    minutes = 3 if mode.endswith('3M') else 1
    start = now-timedelta(minutes=minutes)
    m.candles = {index_id: [Candle(index_id, start+timedelta(minutes=i),
                                 100, 101, 99, 100, 0) for i in range(minutes)]}
    plan = r['position']['exit_plan']
    plan.update(activated_at=(start-timedelta(minutes=1)).isoformat(), last_bar=None)
    seen = []
    def st(bars, period, multiplier):
        seen.append((bars[-1].security_id, period, multiplier, len(bars)))
        return SimpleNamespace(trend=against, supertrend=100)
    monkeypatch.setattr('quick_scalp_live.manual_positions.calculate_supertrend', st)
    assert not m._trail_signal(r, now-timedelta(seconds=1))
    assert not m._trail_signal(r, now+timedelta(minutes=minutes))
    assert m._trail_signal(r, now)
    assert seen[-1] == (index_id, 21, 1, 1)
    assert not m._trail_signal(r, now)  # one decision per completed index bar
    plan['last_bar'] = None
    plan['activated_at'] = now.isoformat()
    assert not m._trail_signal(r, now)  # never act on a pre-activation bar
    plan['activated_at'] = start.isoformat()
    monkeypatch.setattr('quick_scalp_live.manual_positions.calculate_supertrend',
                        lambda *a: SimpleNamespace(trend='UP' if against == 'DOWN' else 'DOWN', supertrend=100))
    assert not m._trail_signal(r, now)


def test_manual_index_trail_warms_matching_index_only(tmp_path):
    m, rest, _ = manager(tmp_path)
    called = []
    original = rest.intraday
    rest.intraday = lambda inst, start, end: called.append(inst.security_id) or original(inst, start, end)
    m.configure(*current(m), dict(trailing_mode='SENSEX_INDEX_3M', trailing_lots=1))
    assert '51' in called
    assert '13' not in called


def test_saving_index_trail_exits_on_the_latest_completed_reversal(tmp_path, monkeypatch):
    m, rest, _ = manager(tmp_path)
    now = datetime.now(IST).replace(second=0, microsecond=0)
    # The just-completed 3m candle is fresh and already opposite to the CALL.
    monkeypatch.setattr(
        m, '_warm',
        lambda record, at: m.candles.update({'13': [Candle('13', now-timedelta(minutes=3),
                                                         100, 101, 99, 100, 1)]}))
    monkeypatch.setattr('quick_scalp_live.manual_positions.aggregate_1m_to_3m', lambda bars: bars)
    monkeypatch.setattr('quick_scalp_live.manual_positions.calculate_supertrend',
                        lambda *args: SimpleNamespace(trend='DOWN', supertrend=100))
    m.configure(*current(m), dict(trailing_mode='NIFTY_INDEX_3M', trailing_lots=1))
    assert rest.net_qty == 130
    assert len(rest.posts) == 1


@pytest.mark.parametrize('segment,mode', [('NSE_FNO','NIFTY_INDEX_3M'), ('BSE_FNO','SENSEX_INDEX_3M')])
def test_new_manual_defaults_to_active_own_index_three_minute_exit(tmp_path, segment, mode):
    m, rest, _ = manager(tmp_path)
    rest.segment = segment
    m.records.clear()
    m.refresh(force=True)
    row = m.status()['positions'][0]
    assert row['exit_plan']['trailing_mode'] == mode
    assert row['exit_plan']['trailing_lots'] == row['lots']
    assert next(iter(row['trailing_modes'])) == mode
    assert row['armed']
    assert rest.posts == []
    m.configure(*current(m), dict(trailing_mode='OFF'))
    m.refresh(force=True)
    assert m.status()['positions'][0]['exit_plan']['trailing_mode'] == 'OFF'


def test_add_manual_lot_updates_quantity_and_weighted_entry(tmp_path):
    m, rest, _ = manager(tmp_path)
    key, trade_id = current(m)
    result = m.add(key, trade_id, 1)
    row = m.status()['positions'][0]
    assert result['ok'] is True
    assert row['lots'] == 4 and row['remaining_quantity'] == 260
    assert row['entry_price'] == pytest.approx((195 * 100 + 65 * 120) / 260)
    assert rest.posts[-1]['transactionType'] == 'BUY'


def test_retrace_tracks_high_and_closes_after_pullback(tmp_path):
    m, rest, _ = manager(tmp_path)
    m.configure(*current(m), dict(retrace_points=5))
    for price in (110, 106):
        m.on_tick(Tick('123', datetime.now(IST), price))
    assert rest.net_qty == 195
    m.on_tick(Tick('123', datetime.now(IST), 105))
    assert rest.net_qty == 0


def test_retrace_display_updates_while_feed_safety_blocks_exit(tmp_path):
    m, rest, _ = manager(tmp_path)
    m.configure(*current(m), dict(retrace_points=5))
    m.on_tick(Tick('123', datetime.now(IST), 110), allow_exits=False)
    m.on_tick(Tick('123', datetime.now(IST), 106), allow_exits=False)
    row = m.status()['positions'][0]
    assert row['highest_price'] == 110
    assert row['last_price'] == 106
    assert row['highest_price'] - row['last_price'] == 4
    assert rest.net_qty == 195
    assert rest.posts == []


def test_completed_vwap_trailing_exits_selected_lots_only(tmp_path):
    m, rest, _ = manager(tmp_path)
    m.configure(*current(m), dict(trailing_mode='VWAP_1M', trailing_lots=1))
    r = next(iter(m.records.values()))
    now = datetime.now(IST).replace(second=0, microsecond=0)
    r['position']['exit_plan']['activated_at'] = (now-timedelta(minutes=3)).isoformat()
    r['position']['exit_plan'].pop('last_bar', None)
    m.candles['123'] = [Candle('123', now-timedelta(minutes=2), 110, 110, 110, 110, 100)]
    m.on_candle(Candle('123', now-timedelta(minutes=1), 90, 90, 90, 90, 100), datetime.now(IST))
    assert rest.net_qty == 130
    assert m.status()['positions'][0]['exit_plan']['trailing_lots'] == 0


def test_target_reserves_selected_trailing_lots(tmp_path):
    m, rest, _ = manager(tmp_path)
    m.configure(*current(m), dict(target_price=110, trailing_mode='VWAP_1M', trailing_lots=1))
    m.on_tick(Tick('123', datetime.now(IST), 110))
    assert rest.net_qty == 65
    m.on_tick(Tick('123', datetime.now(IST), 112))
    assert rest.net_qty == 65


@pytest.mark.parametrize('mode', ['SUPERTREND_1M', 'SUPERTREND_10_2_1M', 'SUPERTREND_3M', 'HELD_OPTION',
                                 'VWMA_3M', 'SMA14_3M', 'MA_CROSSOVER_1M', 'ANY_INDEX', 'TWO_INDICES'])
def test_trailing_trigger_requires_fresh_completed_bar_and_deduplicates(tmp_path, monkeypatch, mode):
    m, rest, _ = manager(tmp_path)
    m.configure(*current(m), dict(trailing_mode=mode, trailing_lots=1))
    r = next(iter(m.records.values()))
    now = datetime.now(IST).replace(second=0, microsecond=0)
    minutes = 3 if mode.endswith('3M') else 1
    stamp = now - timedelta(minutes=minutes)
    bars = [Candle('123', stamp, 90, 90, 90, 90, 100)]
    m.candles['123'] = bars
    for inst in m.indices:
        m.candles[inst.security_id] = [Candle(inst.security_id, stamp, 90, 90, 90, 90, 100)]
    monkeypatch.setattr('quick_scalp_live.manual_positions.aggregate_1m_to_3m', lambda b: b)
    monkeypatch.setattr('quick_scalp_live.manual_positions.calculate_supertrend',
                        lambda *args: SimpleNamespace(trend='DOWN', supertrend=100))
    monkeypatch.setattr('quick_scalp_live.ma_crossover_strategy.values', lambda b: SimpleNamespace(trend='DOWN'))
    monkeypatch.setattr('quick_scalp_live.ma_crossover_strategy.sma_hlc3', lambda *a: 100)
    monkeypatch.setattr('quick_scalp_live.vwma_strategy.calculate_vwma', lambda *a: 100)
    plan = r['position']['exit_plan']
    plan.update(activated_at=(stamp-timedelta(minutes=1)).isoformat(), trend='UP', last_bar=None)
    assert not m._trail_signal(r, now-timedelta(seconds=1))  # forming
    assert not m._trail_signal(r, now+timedelta(seconds=61))  # stale
    assert m._trail_signal(r, now)
    assert not m._trail_signal(r, now)


def test_stop_creation_uncertainty_blocks_sells_until_confirmed(tmp_path, monkeypatch):
    m, rest, _ = manager(tmp_path)
    original = m.broker._place_protective_stop
    def unknown(*args):
        original(*args)
        raise PositionSyncPending('response lost')
    monkeypatch.setattr(m.broker, '_place_protective_stop', unknown)
    with pytest.raises(PositionSyncPending):
        m.configure(*current(m), dict(stop_price=95))
    with pytest.raises(ValueError, match='reconciliation'):
        m.sell(*current(m))
    # The fake broker order book needs the fields returned by Dhan's order detail.
    rest.by_id['O1'].update(triggerPrice=95, quantity=195)
    m.reconcile(*current(m))
    p = m.status()['positions'][0]
    assert p['protective_order_id'] == 'O1'
    assert not p['armed'] and not p['pending']
    assert len(rest.posts) == 1


def test_halt_disarms_manual_software_exits(tmp_path):
    m, rest, _ = manager(tmp_path)
    m.configure(*current(m), dict(target_price=110))
    m.pause('Emergency Halt')
    m.on_tick(Tick('123', datetime.now(IST), 120))
    assert rest.posts == []


def test_manual_control_api_is_authenticated_and_requires_control_header():
    from fastapi.testclient import TestClient
    from quick_scalp_live.dashboard import DashboardServer
    calls = []
    server = DashboardServer('127.0.0.1', 8787, 'operator', 'test-password', lambda: {},
                             lambda action, payload: calls.append((action, payload)) or {'ok': True})
    client = TestClient(server.app)
    url = '/api/manual-positions/control'
    payload = dict(action='exit', key='NSE_FNO:123:INTRADAY', trade_id='MAN-123', lots=1)
    assert client.post(url, json=payload).status_code == 401
    assert client.post(url, json=payload, auth=('operator', 'test-password')).status_code == 403
    response = client.post(url, json=payload, auth=('operator', 'test-password'),
                           headers={'X-Requested-With': 'quick-scalp-dashboard'})
    assert response.status_code == 200
    assert calls == [('manual_position', payload)]


def test_exit_candles_still_loading_after_a_restart_are_retried_and_the_notice_clears(tmp_path):
    """3 Dec 2026: after a restart the index candles were still loading; the card kept
    'Automatic exit candle recovery pending' for minutes with no sign of recovery."""
    from quick_scalp_live.marketdata import DhanApiError
    m, rest, _ = manager(tmp_path)
    original, loading = rest.intraday, [True]
    def intraday(inst, start, end):
        if loading[0]:
            raise DhanApiError('Finalized candles are refreshing in background')
        return original(inst, start, end)
    rest.intraday = intraday
    restored = ManualPositions(rest, m.broker, m.store, lambda: [], lambda i: None, m.indices)
    restored.refresh(force=True)
    record = next(iter(restored.records.values()))
    assert record['warm_pending'] and 'recovery pending' in record['notice']
    assert not restored._trail_signal(record, datetime.now(IST))       # no exit decisions yet
    loading[0] = False
    restored.refresh(force=True)
    assert not record['warm_pending'] and restored.candles['13']
    assert 'recovery pending' not in (record.get('notice') or '')
