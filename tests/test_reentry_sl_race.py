"""7 Dec 2026: a re-entry SL filled while the bot was cancelling it (Dhan: "Order Has Traded").

The position kept its "needs reconciliation" mark after the fill was booked, so every later exit
was refused, and deployments were missing from the regular broker check."""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from quick_scalp_live.broker import DhanLiveBroker
from quick_scalp_live.marketdata import DhanApiError
from quick_scalp_live.models import Fill, Tick, TradeResult
from quick_scalp_live.runner import TradingBot
from test_index_consensus import NOW, complete_option_minute, worker_with_signals

TRADED = 'Dhan DELETE /orders/SL1 returned 400: Order Has Traded Please Refresh Order Book'


class RaceRest:
    """PENDING on the first read; the DELETE is refused; then the given status."""

    def __init__(self, after, error=TRADED):
        self.after, self.error, self.deletes = after, error, 0

    def request(self, method, path, **kwargs):
        if method == 'DELETE':
            self.deletes += 1
            raise DhanApiError(self.error)
        status = self.after if self.deletes else 'PENDING'
        return {'orderId': 'SL1', 'orderStatus': status, 'filledQty': 65,
                'averageTradedPrice': 104.5}


@pytest.mark.parametrize('after', ['TRADED', 'CANCELLED'])
def test_refused_cancel_returns_the_order_books_final_status(after):
    rest = RaceRest(after)
    assert DhanLiveBroker(rest)._cancel_order('SL1') == after
    assert rest.deletes == 1


def test_refused_cancel_of_a_still_open_order_raises_the_original_error():
    rest = RaceRest('PENDING', 'network down')
    with pytest.raises(DhanApiError, match='network down'):
        DhanLiveBroker(rest)._cancel_order('SL1')
    assert rest.deletes == 1


def reentered_worker(tmp_path, monkeypatch):
    w = worker_with_signals(tmp_path, monkeypatch)
    w.update_trade_controls({'entry_lots': 2})
    w.enter('CALL', NOW, 100)
    w.configure_partial_exit(1, 10)
    w.on_tick(Tick('1001', NOW + timedelta(seconds=1), 110))
    complete_option_minute(w, NOW, 110)
    monkeypatch.setattr(w, '_partial_reentry_conditions', lambda *args: (True, 'OK'))
    w._check_pending_partial_reentry(NOW + timedelta(minutes=1))
    leg = w.position.exit_plan['partial_reentry']
    leg['protective_order_id'] = 'SL1'
    return w, leg


def live_broker(w, monkeypatch, cancel):
    qty = w.call.lot_size
    closes = []

    def close(position, reason, price, corr):
        assert not position.execution_pending
        closes.append(position.remaining_quantity)
        fill = Fill('X1', corr, position.security_id, position.remaining_quantity, price, NOW)
        return TradeResult(fill, reason, (price - position.entry_price) * fill.quantity)

    broker = SimpleNamespace(
        _cancel_order=cancel, close=close,
        order_by_id=lambda _id: {'orderId': 'SL1', 'filledQty': qty, 'averageTradedPrice': 104.5})
    w.mode = 'live'
    w.broker = broker
    return closes


def test_exit_works_again_once_the_reentry_sl_fill_is_confirmed(tmp_path, monkeypatch):
    w, leg = reentered_worker(tmp_path, monkeypatch)
    outcomes = iter([DhanApiError(TRADED), 'TRADED'])

    def cancel(_id):
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    closes = live_broker(w, monkeypatch, cancel)
    position = w.position
    assert w._cancel_partial_reentry_protection(position, leg, 'x') == 'PENDING'
    assert position.execution_pending.startswith(w.REENTRY_SL_PENDING)

    w.close('Dashboard Emergency Exit', 103)

    assert closes == [w.call.lot_size]      # only the lot the SL did not already sell
    assert w.position is None


def test_a_mark_from_another_step_is_not_cleared(tmp_path, monkeypatch):
    w, leg = reentered_worker(tmp_path, monkeypatch)
    live_broker(w, monkeypatch, lambda _id: 'TRADED')
    w.position.execution_pending = 'SL resize outcome unknown; reconcile before partial exit'
    assert w._cancel_partial_reentry_protection(w.position, leg, 'x') == 'FILLED'
    assert w.position.execution_pending.startswith('SL resize')


def test_broker_check_covers_live_deployments_only(monkeypatch):
    def worker(mode, result):
        seen, closed = [], []
        return SimpleNamespace(
            strategy_id=mode, mode=mode, position=object(), last_reconcile=float('-inf'),
            seen=seen, closed=closed, finish_close=closed.append,
            broker=SimpleNamespace(reconcile=lambda p: seen.append(p) or result))

    idle = SimpleNamespace(position=None, mode='live', last_reconcile=0.0)
    live, paper = worker('live', 'SL FILL'), worker('paper', 'NO')
    bot = object.__new__(TradingBot)
    bot.settings = SimpleNamespace(reconcile_seconds=2)
    bot.ma_worker = bot.existing_worker = bot.index_consensus_worker = bot.nifty_st_arm_worker = idle
    bot.sensex_workers = ()
    monkeypatch.setattr(TradingBot, 'deployments', SimpleNamespace(workers=lambda: (live, paper)))
    bot._reconcile_positions()
    assert live.closed == ['SL FILL'] and paper.seen == []


def test_stuck_position_is_closed_from_its_own_filled_stop(tmp_path, monkeypatch):
    """The state N247 was left in: the mark is set, and the main SL has since filled."""
    w, _ = reentered_worker(tmp_path, monkeypatch)
    position, qty = w.position, w.call.lot_size
    position.exit_plan.pop('partial_reentry')
    position.remaining_quantity, position.protective_order_id = qty, 'MAIN'
    position.execution_pending = w.REENTRY_SL_PENDING + 'cancellation needs reconciliation: ' + TRADED
    broker = DhanLiveBroker(SimpleNamespace())
    monkeypatch.setattr(broker, '_entry_snapshot_thread', object())
    monkeypatch.setattr(broker, 'account_snapshot', lambda: {
        'positions': [{'securityId': position.security_id, 'productType': position.product_type, 'netQty': 0}],
        'orders': [{'orderId': 'MAIN', 'orderStatus': 'TRADED', 'filledQty': qty,
                    'averageTradedPrice': 136.85}]})
    result = broker.reconcile(position)
    assert result.exit_fill.average_price == 136.85 and result.exit_fill.quantity == qty
    w.finish_close(result)
    assert w.position is None


@pytest.mark.parametrize('last_price', [103, 125])
def test_booked_pnl_equals_the_cash_after_a_reentry_sl_fill(tmp_path, monkeypatch, last_price):
    """The held lots keep the blended entry, so the SL-filled lots must be booked against it too."""
    w, leg = reentered_worker(tmp_path, monkeypatch)
    position, qty = w.position, w.call.lot_size
    # Bought at 100 (2 lots), sold one at 110, then bought one back.
    booked = w.store.booked_trade_pnl(position.trade_id)
    first_exit = booked / qty + 100
    assert leg['entry_price'] != position.entry_price
    live_broker(w, monkeypatch, lambda _id: 'TRADED')       # the re-entry SL sold its lot at 104.5

    w.close('Dashboard Emergency Exit', last_price)

    cash = (first_exit + 104.5 + last_price - 2 * 100 - leg['entry_price']) * qty
    assert w.position is None
    assert w.store.booked_trade_pnl(position.trade_id) == pytest.approx(cash)
    assert w.realized_pnl == pytest.approx(cash)
