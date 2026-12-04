from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from quick_scalp_live.execution_budget import ExecutionBudget
from quick_scalp_live.models import Instrument

INST = Instrument('123', 'NSE_FNO', 'OPTIDX', 'CALL', lot_size=65)


def snapshot(balance, started, positions=()):
    return dict(funds={'availableBalance': balance}, request_started_at=started,
                captured_at=started, positions=list(positions))


def test_reservations_survive_an_inflight_old_account_request():
    now = [10]
    budget = ExecutionBudget(None, clock=lambda: now[0])
    budget.reserve('BUY-1', 7000, INST, 65, 'MARGIN', snapshot(10000, 9))
    now[0] = 12
    budget.settle('BUY-1')
    assert budget.available(snapshot(10000, 11)) == 3000
    with pytest.raises(ValueError, match='Insufficient'):
        budget.reserve('BUY-2', 7000, INST, 65, 'MARGIN', snapshot(10000, 11))
    positions = [dict(securityId='123', productType='MARGIN', netQty=65)]
    assert budget.available(snapshot(3000, 13, positions)) == 3000
    assert not budget.reservations
    budget.executor.shutdown()


def test_unknown_buy_reservation_is_not_released_on_timer_alone():
    budget = ExecutionBudget(None)
    budget.reserve('UNKNOWN', 7000, INST, 65, 'MARGIN', snapshot(10000, 1))
    assert budget.available(snapshot(10000, 99999999)) == 3000
    budget.reject('UNKNOWN')
    assert budget.available(snapshot(10000, 99999999)) == 10000
    budget.executor.shutdown()


def test_closed_trade_reconciles_from_cumulative_buys_without_timer_release():
    now = [10]
    budget = ExecutionBudget(None, clock=lambda: now[0])
    budget.reserve('FAST-ROUND-TRIP', 7000, INST, 65, 'MARGIN', snapshot(10000, 9))
    now[0] = 12
    budget.settle('FAST-ROUND-TRIP')
    assert budget.available(snapshot(10000, 13)) == 3000
    now[0] = 72
    assert budget.available(snapshot(10000, 72)) == 3000
    closed = [dict(securityId='123', productType='MARGIN', netQty=0, buyQty=65)]
    assert budget.available(snapshot(10000, 73, closed)) == 10000
    assert not budget.reservations
    budget.reserve('SECOND', 7000, INST, 65, 'MARGIN', snapshot(10000, 73, closed))
    now[0] = 74
    budget.settle('SECOND')
    assert budget.available(snapshot(10000, 75, closed)) == 3000
    closed[0]['buyQty'] = 130
    assert budget.available(snapshot(10000, 76, closed)) == 10000
    budget.executor.shutdown()


def test_unrelated_balance_drop_or_exchange_cannot_release_reservation():
    now = [10]
    budget = ExecutionBudget(None, clock=lambda: now[0])
    budget.reserve('BUY', 7000, INST, 65, 'MARGIN', snapshot(10000, 9))
    now[0] = 12
    budget.settle('BUY')
    wrong = [dict(securityId='123', productType='MARGIN', exchangeSegment='BSE_FNO', netQty=65, buyQty=65)]
    assert budget.available(snapshot(2000, 13, wrong)) == 0
    assert budget.status()['reservations'] == 1
    budget.executor.shutdown()


def test_reservation_reconciles_during_holding_without_another_entry_attempt():
    from quick_scalp_live.broker import DhanLiveBroker
    now = [10]
    budget = ExecutionBudget(None, clock=lambda: now[0])
    broker = DhanLiveBroker(SimpleNamespace())
    broker.execution_budget = budget
    budget.reserve('BUY', 7000, INST, 65, 'MARGIN', snapshot(10000, 9))
    now[0] = 12
    budget.settle('BUY')
    broker._publish_entry_snapshot(snapshot(10000, 11))
    assert budget.status()['reservations'] == 1
    held = [dict(securityId='123', productType='MARGIN', netQty=65, buyQty=65)]
    broker._publish_entry_snapshot(snapshot(3000, 13, held))
    assert budget.status()['reserved'] == 0
    held[0]['netQty'] = 0
    broker._publish_entry_snapshot(snapshot(10000, 14, held))
    budget.reserve('NEXT', 7000, INST, 65, 'MARGIN', snapshot(10000, 14, held))
    assert budget.status()['reservations'] == 1
    budget.executor.shutdown()


def test_margin_estimate_is_asynchronous_and_invalid_values_fail_closed():
    budget = ExecutionBudget(SimpleNamespace(client_id='id'))
    budget.executor.shutdown()
    future = Future()
    budget.executor = SimpleNamespace(submit=lambda callback: future)
    with pytest.raises(ValueError, match='refreshing'):
        budget.estimate(INST, 65, 100, 'MARGIN')
    future.set_result((dict(totalMargin=float('nan'), brokerage=20), 100))
    with pytest.raises(ValueError, match='invalid'):
        budget.estimate(INST, 65, 100, 'MARGIN')


class FakeMargin:
    """Counts /margincalculator calls and answers synchronously via the executor."""
    client_id = 'C1'

    def __init__(self):
        self.calls = 0

    def request(self, method, path, payload=None):
        assert (method, path) == ('POST', '/margincalculator')
        self.calls += 1
        return {'data': {'totalMargin': 5000.0, 'brokerage': 20.0}}


def wait_done(budget):
    for future in list(budget.pending.values()):
        future.exception(timeout=5)  # waits without re-raising a failed fetch


def test_prewarm_makes_first_entry_estimate_available_without_raising():
    client, now = FakeMargin(), [100.0]
    budget = ExecutionBudget(client, clock=lambda: now[0])
    budget.prewarm(INST, 65, 100.0, 'INTRADAY')          # cold: starts a fetch, no exception
    wait_done(budget)
    assert budget.estimate(INST, 65, 100.5, 'INTRADAY') > 5000   # entry now gets a value
    assert client.calls == 1
    budget.executor.shutdown()


def test_prewarm_refreshes_early_so_estimate_never_has_a_gap():
    client, now = FakeMargin(), [100.0]
    budget = ExecutionBudget(client, clock=lambda: now[0])
    budget.prewarm(INST, 65, 100.0, 'INTRADAY'); wait_done(budget)
    now[0] = 103.0
    budget.prewarm(INST, 65, 100.0, 'INTRADAY')          # fresh enough: no new request
    assert client.calls == 1
    now[0] = 106.0                                       # past refresh_after (5 s), before expiry (10 s)
    budget.prewarm(INST, 65, 100.0, 'INTRADAY')
    # While the refresh is in flight the previous estimate must still be usable.
    assert budget.estimate(INST, 65, 100.0, 'INTRADAY') > 5000
    wait_done(budget)
    now[0] = 112.0                                       # the original would have expired at 110
    budget.prewarm(INST, 65, 100.0, 'INTRADAY')          # harvests the refreshed estimate
    assert budget.estimate(INST, 65, 100.0, 'INTRADAY') > 5000
    assert client.calls >= 2
    budget.executor.shutdown()


def test_prewarm_swallows_service_errors_and_price_drift_triggers_refetch():
    class Failing(FakeMargin):
        def request(self, *args, **kwargs):
            raise RuntimeError('network down')
    budget = ExecutionBudget(Failing(), clock=lambda: 1.0)
    budget.prewarm(INST, 65, 100.0, 'INTRADAY'); wait_done(budget)
    budget.prewarm(INST, 65, 100.0, 'INTRADAY')          # failed fetch is harvested, still no raise
    budget.executor.shutdown()

    client, now = FakeMargin(), [0.0]
    budget = ExecutionBudget(client, clock=lambda: now[0])
    budget.prewarm(INST, 65, 100.0, 'INTRADAY'); wait_done(budget)
    with pytest.raises(ValueError, match='refreshing'):   # >1% away from the warmed price
        budget.estimate(INST, 65, 105.0, 'INTRADAY')
    wait_done(budget)
    assert client.calls == 2
    budget.executor.shutdown()
