import base64
import json
from urllib.request import Request, urlopen

from dotenv import dotenv_values

config = dotenv_values('/opt/nifty-quick-scalp/.env')
auth = base64.b64encode(
    f"{config.get('DASHBOARD_USERNAME', '')}:{config.get('DASHBOARD_PASSWORD', '')}".encode()
).decode()
request = Request(
    'http://127.0.0.1:8700/api/status',
    headers={'Authorization': 'Basic ' + auth},
)
with urlopen(request, timeout=30) as response:
    status = json.load(response)
worker = status.get('index_consensus_strategy', {})
print(json.dumps({
    'timestamp': status.get('timestamp'),
    'position': worker.get('position'),
    'index_signals': worker.get('index_signals'),
    'message': worker.get('message'),
    'state': worker.get('state'),
}, default=str))
