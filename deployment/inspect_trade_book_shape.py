import json
import os

from dotenv import load_dotenv

load_dotenv('/opt/nifty-quick-scalp/.env')

from quick_scalp_live.config import load_settings
from quick_scalp_live.marketdata import DhanRestClient

settings = load_settings('/opt/nifty-quick-scalp/config.yaml')
rest = DhanRestClient(settings.client_id, settings.access_token, settings.api_base_url)
rows = rest.trade_book()
safe = []
for row in rows:
    safe.append({key: row.get(key) for key in (
        'orderId', 'transactionType', 'exchangeSegment', 'productType',
        'securityId', 'tradingSymbol', 'customSymbol', 'drvOptionType',
        'instrument', 'tradedQuantity', 'tradedPrice', 'exchangeTime')})
print(json.dumps({'count': len(rows), 'rows': safe}, default=str))
