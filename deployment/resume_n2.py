import base64
import json
from urllib.request import Request, urlopen

from dotenv import dotenv_values


config = dotenv_values('/opt/nifty-quick-scalp/.env')
auth = base64.b64encode((config.get('DASHBOARD_USERNAME', '') + ':' +
                         config.get('DASHBOARD_PASSWORD', '')).encode()).decode()
headers = {
    'Authorization': 'Basic ' + auth,
    'Content-Type': 'application/json',
    'X-Requested-With': 'quick-scalp-dashboard',
}
request = Request(
    'http://127.0.0.1:8700/strategies/index-consensus/start',
    data=b'{}', headers=headers, method='POST')
with urlopen(request, timeout=30) as response:
    print(json.dumps(json.load(response), indent=2))

status_request = Request('http://127.0.0.1:8700/api/status', headers=headers)
with urlopen(status_request, timeout=30) as response:
    worker = json.load(response).get('index_consensus_strategy', {})
print(json.dumps({key: worker.get(key) for key in (
    'phase', 'message', 'mode', 'manual_paused', 'entry_gate_reason')}, indent=2))
