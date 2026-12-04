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
fields = ('securityId', 'tradingSymbol', 'exchangeSegment', 'productType', 'orderId',
          'orderStatus', 'transactionType', 'quantity', 'filledQty',
          'averageTradedPrice', 'correlationId', 'exchangeTime', 'createTime')
rows = [{key: order.get(key) for key in fields}
        for order in rest.orders() if order.get('tradingSymbol') == 'SENSEX-Oct2026-73700-PE']
print(json.dumps(rows))
