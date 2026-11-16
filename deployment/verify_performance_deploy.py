"""Verify the deployed performance endpoint and dashboard markup."""
import base64
import json
from datetime import datetime
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from dotenv import dotenv_values

config = dotenv_values('/opt/nifty-quick-scalp/.env')
auth = base64.b64encode(
    (config.get('DASHBOARD_USERNAME', '') + ':' +
     config.get('DASHBOARD_PASSWORD', '')).encode()
).decode()
headers = {'Authorization': 'Basic ' + auth}
today = datetime.now(ZoneInfo('Asia/Kolkata')).date().isoformat()
with urlopen(Request(
        f'http://127.0.0.1:8700/api/performance?start={today}&end={today}',
        headers=headers), timeout=30) as response:
    analytics = json.load(response)
with urlopen(Request('http://127.0.0.1:8700/', headers=headers), timeout=30) as response:
    dashboard = response.read().decode()
daily_total = sum(float(row['pnl']) for row in analytics['daily'])
final_total = (float(analytics['daily'][-1]['cumulative'])
               if analytics['daily'] else 0.0)
card_total = float(analytics['metrics']['gross_pnl'])
assert abs(daily_total - final_total) < 0.01
assert abs(card_total - final_total) < 0.01
assert 'id="performance-primary"' in dashboard
assert 'id="performance-chart"' in dashboard
print(json.dumps({
    'ok': True,
    'trade_count': analytics['metrics']['trade_count'],
    'gross_pnl': card_total,
    'daily_total': daily_total,
    'final_cumulative': final_total,
    'costs_status': analytics['costs']['status'],
}, indent=2))
