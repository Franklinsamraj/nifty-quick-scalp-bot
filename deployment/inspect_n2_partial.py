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
worker = status.get('index_consensus_strategy') or {}
trades = [row for row in status.get('recent', {}).get('trades', [])
          if row.get('strategy_id') == 'NIFTY_INDEX_CONSENSUS']
print(json.dumps({
    'worker': {key: worker.get(key) for key in (
        'state', 'mode', 'manual_paused', 'trade_controls', 'exit_plan',
        'position', 'realized_pnl', 'message')},
    'trades': trades[-20:],
}, default=str))
