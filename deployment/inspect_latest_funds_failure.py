"""Read-only snapshot of the latest N2 order failure and Dhan account state."""
import json
import os
import sqlite3
from pathlib import Path

from dotenv import load_dotenv
from quick_scalp_live.config import load_settings
from quick_scalp_live.marketdata import DhanRestClient

os.chdir('/opt/nifty-quick-scalp')
load_dotenv('/etc/nifty-quick-scalp.env')
settings = load_settings(Path('/opt/nifty-quick-scalp/config.yaml'), mode='paper')
rest = DhanRestClient(settings.client_id, settings.access_token,
                      settings.api_base_url, settings.request_timeout)
db = sqlite3.connect('/opt/nifty-quick-scalp/runtime/quick_scalp_live.sqlite3')
db.row_factory = sqlite3.Row
intents = [dict(row) for row in db.execute(
    "SELECT correlation_id,created_at,updated_at,role,status,broker_order_id,"
    "outcome_reason,payload_json FROM order_intents "
    "WHERE strategy_id='NIFTY_INDEX_CONSENSUS' ORDER BY created_at DESC LIMIT 12"
)]
for row in intents:
    try:
        row['payload'] = json.loads(row.pop('payload_json') or '{}')
    except Exception:
        pass
funds = rest.fund_limits()
funds.pop('dhanClientId', None)
positions = [{k: row.get(k) for k in (
    'securityId', 'tradingSymbol', 'productType', 'netQty', 'buyAvg',
    'sellAvg', 'realizedProfit', 'unrealizedProfit', 'availableQty')}
             for row in rest.positions() if int(float(row.get('netQty') or 0))]
print(json.dumps({'funds': funds, 'positions': positions, 'intents': intents},
                 indent=2, default=str))
