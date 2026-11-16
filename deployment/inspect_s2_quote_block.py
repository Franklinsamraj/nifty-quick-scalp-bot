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
s2 = status.get('sensex_index_consensus_strategy') or {}
print(json.dumps({
    'timestamp': status.get('timestamp'),
    'market_feed_connected': status.get('market_feed_connected'),
    'index_ticks': status.get('index_ticks'),
    'state': s2.get('state'),
    'message': s2.get('message'),
    'manual_paused': s2.get('manual_paused'),
    'mode': s2.get('mode'),
    'conditions': s2.get('conditions'),
    'contracts': s2.get('contracts'),
    'index_signals': s2.get('index_signals'),
}, indent=2))
