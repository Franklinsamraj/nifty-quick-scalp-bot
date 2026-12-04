from datetime import datetime, timedelta
import time

import pytest
from fastapi.testclient import TestClient

from quick_scalp_live.dashboard import DashboardServer
from quick_scalp_live import simulation as sim


def bundle(prices=None):
    prices = prices or [(100, 101, 99, 100), (100, 112, 101, 110), (110, 111, 99, 100)]
    start = datetime(2026, 10, 26, 9, 17, tzinfo=sim.IST)
    def rows(key, values):
        return {'key': key, 'candles': [dict(timestamp=(start+timedelta(minutes=i)).isoformat(),
                open=o, high=h, low=l, close=c, volume=10) for i, (o,h,l,c) in enumerate(values)]}
    return dict(version=1, date='2026-10-26', market='NIFTY', expiry='2026-10-27', lot_size=65,
                series=[rows('NIFTY', [(22500,22501,22499,22500)]*len(prices)),
                        rows('NIFTY:22500:CALL', prices),
                        rows('NIFTY:22500:PUT', [(100,101,99,100)]*len(prices))])


@pytest.fixture
def aligned(monkeypatch):
    # Only the signal gate is stubbed: fills, quantity, costs and exits are real.
    def at(self, now):
        if not self.candles:
            return 'UP'
        return 'DOWN' if self.candles[0].security_id.endswith('PUT') else 'UP'
    monkeypatch.setattr(sim.Signals, 'at', at)


def config(**kwargs):
    values = dict(strategy='N4', lots=3, partial_lots=2, target=10, stop=10,
                  trail='held_st_1m', charge=20)
    values.update(kwargs)
    return values


@pytest.mark.parametrize('trail', sorted(sim.TRAILS))
def test_all_updated_supertrend_exit_choices_are_supported(aligned, trail):
    result = sim.replay(bundle([(100, 101, 99, 100)]), [config(trail=trail)])
    assert result['results'][0]['config']['trail'] == trail


def test_rounded_partial_cost_stop_and_fees(aligned):
    b = bundle([(100,101,99,100), (102,112,101,110), (110,111,99,100)])
    r = sim.replay(b, [config()])['results'][0]
    assert [e['type'] for e in r['events']] == ['ENTRY','PARTIAL','EXIT']
    assert [e['lots'] for e in r['events']] == [3,2,1]
    assert r['events'][-1]['reason'] == 'Cost SL'
    assert r['summary']['pnl'] == 1240  # 2 * 10 * 65, less three fills at Rs20.
    assert r['frames'][0]['event_count'] == 1
    assert r['frames'][1]['position']['remaining'] == 1
    assert r['frames'][1]['position']['stop'] == 100


def test_sl_has_priority_and_gap_fills_at_open(aligned):
    b = bundle([(100,101,99,100),(85,120,80,110)])
    r = sim.replay(b, [config()])['results'][0]
    assert len(r['events']) == 2
    assert r['events'][-1]['price'] == 85
    assert r['events'][-1]['reason'] == 'Initial SL'


def test_independent_cards_and_no_entry_bar_high_reuse(aligned):
    b = bundle([(100,150,99,100),(100,101,99,100)])
    r = sim.replay(b, [config(retrace=5), config(retrace=10)])
    assert r['results'][0]['frames'][0]['position']['high'] == 100
    assert r['results'][0]['events'][-1]['reason'].startswith('End of')
    assert r['results'][0]['summary'] == r['results'][1]['summary']


def test_validation_rejects_duplicates_bad_ohlc_and_naive_times():
    for mutate in (lambda b: b['series'].append(b['series'][0]),
                   lambda b: b['series'][0]['candles'][0].update(low=99999),
                   lambda b: b['series'][0]['candles'][0].update(timestamp='2026-10-26T09:17:00')):
        b = bundle([(100,101,99,100)])
        mutate(b)
        with pytest.raises(ValueError):
            sim.validate_bundle(b)


def test_signals_only_use_completed_fresh_candles(monkeypatch):
    _, data = sim.validate_bundle(bundle([(100,101,99,100)]))
    candles = data['NIFTY']
    calls = []
    def calculate(cs, *args):
        calls.append(cs)
        return type('Result', (), {'trend':'UP'})()
    monkeypatch.setattr(sim, 'calculate_supertrend', calculate)
    s = sim.Signals(candles, 3)
    ts = candles[0].timestamp
    assert s.at(ts+timedelta(minutes=2)) == 'NEUTRAL'
    assert not calls
    assert s.at(ts+timedelta(minutes=3)) == 'UP'
    assert s.at(ts+timedelta(minutes=6)) == 'NEUTRAL'


def test_authenticated_routes_never_call_live_control(aligned):
    calls=[]
    server=DashboardServer('localhost',8787,'user','secret',lambda:{},lambda *args:calls.append(args))
    client=TestClient(server.app)
    assert client.get('/simulation').status_code == 401
    client.auth=('user','secret')
    assert client.get('/simulation').status_code == 200
    assert client.post('/api/simulation/upload',json=bundle()).status_code == 403
    headers={'X-Requested-With':'quick-scalp-dashboard'}
    b=bundle([(100,101,99,100),(102,112,101,110),(110,111,99,100)])
    assert client.post('/api/simulation/upload',json=b,headers=headers).status_code == 200
    def wait():
        for _ in range(100):
            s=client.get('/api/simulation/status').json()
            if s['status']!='running':
                assert s['status']=='ready', s
                return
            time.sleep(.01)
        pytest.fail('Simulation job timed out')
    wait()
    assert client.post('/api/simulation/run',json={'cards':[config()]},headers=headers).status_code==200
    wait()
    assert client.get('/api/simulation/result').json()['results'][0]['summary']['trades']==1
    assert calls==[]
