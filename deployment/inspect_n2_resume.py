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
worker = status.get("index_consensus_strategy", {})
print(json.dumps({
    key: worker.get(key) for key in (
        "strategy_id", "strategy_name", "phase", "message", "mode",
        "manual_paused", "enabled", "entry_gate_reason", "position",
        "trade_controls", "quote_health")
}, indent=2, default=str))
print("data_health", json.dumps(status.get("data_health"), indent=2, default=str))
