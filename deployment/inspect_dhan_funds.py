import json
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from quick_scalp_live.config import load_settings
from quick_scalp_live.marketdata import DhanRestClient

os.chdir('/opt/nifty-quick-scalp')
load_dotenv('/etc/nifty-quick-scalp.env')
settings = load_settings(Path('/opt/nifty-quick-scalp/config.yaml'), mode='paper')
rest = DhanRestClient(settings.client_id, settings.access_token,
                      settings.api_base_url, settings.request_timeout)
funds = rest.fund_limits()
funds.pop('dhanClientId', None)
print(json.dumps(funds, sort_keys=True))
today = datetime.now(ZoneInfo('Asia/Kolkata')).date()
rows = []
for page in range(100):
    batch = rest.request('GET', f'/trades/{today}/{today}/{page}')
    if not batch:
        break
    rows.extend(batch)
fields = ('sebiTax', 'stt', 'brokerageCharges', 'serviceTax',
          'exchangeTransactionCharges', 'stampDuty')
charges = sum(float(row.get(field) or 0) for row in rows for field in fields)
print(json.dumps({'trade_rows': len(rows), 'charges': round(charges, 2),
                  'fields': {field: round(sum(float(row.get(field) or 0)
                                              for row in rows), 2)
                             for field in fields}}, sort_keys=True))
