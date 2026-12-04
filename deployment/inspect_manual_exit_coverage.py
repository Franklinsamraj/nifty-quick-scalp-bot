import base64
import json
from collections import Counter
from urllib.request import Request, urlopen

from dotenv import dotenv_values

config = dotenv_values('/opt/nifty-quick-scalp/.env')
auth = base64.b64encode((config.get('DASHBOARD_USERNAME', '') + ':' +
                         config.get('DASHBOARD_PASSWORD', '')).encode()).decode()
request = Request('http://127.0.0.1:8700/api/status',
                  headers={'Authorization': 'Basic ' + auth})
with urlopen(request, timeout=30) as response:
    status = json.load(response)

manual = status.get('manual_positions') or {}
trades = [trade for trade in manual.get('trades', [])
          if str(trade.get('exit_time') or trade.get('timestamp') or '').startswith('2026-11-03')
          and str(trade.get('status')).upper() != 'OPEN']
print(json.dumps({
    'exit_reasons': Counter(str(trade.get('exit_reason') or trade.get('reason') or 'UNKNOWN')
                            for trade in trades),
    'trailing_modes': Counter(str((trade.get('exit_plan') or {}).get('trailing_mode') or 'UNKNOWN')
                              for trade in trades),
    'automatic_trailing_exits': sum(
        str(trade.get('exit_reason') or trade.get('reason')) == 'Manual trailing exit'
        for trade in trades),
    'open_positions': [{
        'symbol': row.get('symbol'),
        'armed': row.get('armed'),
        'notice': row.get('notice'),
        'blocked': row.get('blocked'),
        'trailing_mode': (row.get('exit_plan') or {}).get('trailing_mode'),
        'trailing_lots': (row.get('exit_plan') or {}).get('trailing_lots'),
        'lots': row.get('lots'),
    } for row in manual.get('positions', [])],
}, indent=2, default=dict))
