"""Pause N4/N2/S2 entries and require flat positions before their deployment."""
import requests
from dotenv import dotenv_values

env = dotenv_values('/opt/nifty-quick-scalp/.env')
auth = (env.get('DASHBOARD_USERNAME', ''), env.get('DASHBOARD_PASSWORD', ''))
base = 'http://127.0.0.1:8700'
for path in ('/strategies/nifty-st-arm/stop', '/strategies/index-consensus/stop',
             '/strategies/sensex/s7/pause'):
    r = requests.post(base+path, auth=auth, json={}, timeout=30,
                      headers={'X-Requested-With': 'quick-scalp-dashboard'})
    r.raise_for_status()
    assert r.json().get('ok'), path
r = requests.get(base+'/api/status', auth=auth, timeout=30)
r.raise_for_status()
state = r.json()
workers = [v for k, v in state.items() if k.endswith('_strategy') and isinstance(v, dict)]
assert not any(w.get('position') for w in workers), 'Position open: deployment blocked; exit management remains running'
assert not state.get('manual_positions', {}).get('positions'), 'Manual position open: deployment blocked'
print('Entries paused; all positions flat. Safe to restart. Resume desired strategies after deployment.')
