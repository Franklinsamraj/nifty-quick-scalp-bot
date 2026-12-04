import base64
import json
from urllib.request import Request, urlopen
from dotenv import dotenv_values

env = dotenv_values('/opt/nifty-quick-scalp/.env')
auth = base64.b64encode((env['DASHBOARD_USERNAME'] + ':' + env['DASHBOARD_PASSWORD']).encode()).decode()
def call(path, body=None):
    req = Request('http://127.0.0.1:8700' + path,
                  data=json.dumps(body).encode() if body is not None else None,
                  headers={'Authorization': 'Basic ' + auth, 'Content-Type': 'application/json',
                           'X-Requested-With': 'quick-scalp-dashboard'})
    with urlopen(req, timeout=30) as response:
        return json.load(response)
for mode in ('live', 'paper', 'live'):
    result = call('/strategies/sensex/s3/mode', {'mode': mode})
    assert result.get('ok'), result
    state = call('/api/status')['sensex_ma_crossover_strategy']
    assert state['mode'] == mode and state['manual_paused'] and not state.get('position'), state
    print(json.dumps({'mode': mode, 'paused': True, 'open': False}))
