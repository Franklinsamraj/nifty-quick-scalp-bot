"""Read-only broker reconciliation summary, excluding credentials."""
import json
import os
from pathlib import Path
from dotenv import load_dotenv
from quick_scalp_live.config import load_settings
from quick_scalp_live.marketdata import DhanRestClient

os.chdir('/opt/nifty-quick-scalp')
load_dotenv('/etc/nifty-quick-scalp.env')
load_dotenv('/opt/nifty-quick-scalp/.env')
s = load_settings(Path('/opt/nifty-quick-scalp/config.yaml'), mode='paper')
rest = DhanRestClient(s.client_id, s.access_token, s.api_base_url, s.request_timeout)
fields = ('securityId', 'tradingSymbol', 'exchangeSegment', 'productType', 'netQty',
          'buyQty', 'sellQty', 'orderId', 'orderStatus', 'transactionType',
          'quantity', 'filledQty', 'averageTradedPrice', 'correlationId')
positions = rest.positions()
print(json.dumps({'positions': [{k: row.get(k) for k in fields if k in row}
                               for row in positions if float(row.get('netQty') or 0) != 0]}))
orders = rest.orders()
print(json.dumps({'recent_orders': [{k: row.get(k) for k in fields if k in row}
                                   for row in orders[-12:]]}))
