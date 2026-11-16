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
print(json.dumps({
    'global': status.get('global_risk'),
    'dhan_account': status.get('dhan_account'),
    'pnl_by_mode': status.get('pnl_by_mode'),
    'top_metrics': {key: status.get(key) for key in
                    ('pnl_after_charges', 'estimated_charges', 'manual_pnl', 'algo_pnl', 'dhan_pnl')},
    'manual': [{key: row.get(key) for key in ('symbol', 'lots', 'armed', 'blocked', 'notice')}
               for row in status.get('manual_positions', {}).get('positions', [])],
    'workers': [{
        'key': key, 'strategy_id': value.get('strategy_id'),
        'manual_paused': value.get('manual_paused'), 'position': value.get('position'),
        'state': value.get('state'), 'exit_plan': value.get('exit_plan'),
    } for key, value in status.items()
       if key.endswith('_strategy') and isinstance(value, dict) and value.get('position')],
}, default=str))
