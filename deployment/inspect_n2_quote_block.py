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
    status = json.load(response)
n2 = status.get('index_consensus_strategy') or {}
print(json.dumps({
    'timestamp': status.get('timestamp'),
    'market_feed_connected': status.get('market_feed_connected'),
    'index_ticks': status.get('index_ticks'),
    'state': n2.get('state'),
    'manual_paused': n2.get('manual_paused'),
    'mode': n2.get('mode'),
    'conditions': n2.get('conditions'),
    'contracts': n2.get('contracts'),
    'index_signals': n2.get('index_signals'),
}, indent=2))
