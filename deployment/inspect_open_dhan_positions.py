import json
import os
from pathlib import Path

from dotenv import load_dotenv
from quick_scalp_live.config import load_settings
from quick_scalp_live.marketdata import DhanRestClient

os.chdir('/opt/nifty-quick-scalp')
load_dotenv('/etc/nifty-quick-scalp.env')
settings = load_settings(Path('/opt/nifty-quick-scalp/config.yaml'), mode='paper')
rest = DhanRestClient(settings.client_id, settings.access_token,
                      settings.api_base_url, settings.request_timeout)
fields = ('securityId', 'tradingSymbol', 'exchangeSegment', 'productType',
          'netQty', 'buyAvg', 'costPrice', 'realizedProfit', 'unrealizedProfit')
rows = [{key: row.get(key) for key in fields} for row in rest.positions()
        if int(float(row.get('netQty') or 0)) != 0]
print(json.dumps(rows))
