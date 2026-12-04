import base64
import json
from urllib.request import Request, urlopen

from dotenv import dotenv_values


config = dotenv_values('/opt/nifty-quick-scalp/.env')
auth = base64.b64encode((config.get('DASHBOARD_USERNAME', '') + ':' +
                         config.get('DASHBOARD_PASSWORD', '')).encode()).decode()
request = Request('http://127.0.0.1:8700/api/status',
                  headers={'Authorization': 'Basic ' + auth})
with urlopen(request, timeout=30) as response:
    status = json.load(response)['sensex_index_consensus_strategy']
matrix = status.get('index_signals') or {}
print(json.dumps({
    'manual_paused': status.get('manual_paused'),
    'mode': status.get('mode'),
    'position': status.get('position'),
    'required_count': matrix.get('required_count'),
    'entry_required_count': matrix.get('entry_required_count'),
    'entry_timeframe': matrix.get('entry_timeframe'),
    'index_timeframes_minutes': matrix.get('index_timeframes_minutes'),
    'value_keys': sorted((matrix.get('values') or {}).keys()),
}, indent=2))
