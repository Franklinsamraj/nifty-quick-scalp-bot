"""Read-only broker and intent checks before an after-hours release."""
import json
import os
from pathlib import Path
import sqlite3
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

sys.path.insert(0, '/opt/nifty-quick-scalp')
from quick_scalp_live.config import load_settings
from quick_scalp_live.marketdata import DhanRestClient

os.chdir('/opt/nifty-quick-scalp')
load_dotenv('/etc/nifty-quick-scalp.env')
settings = load_settings(Path('config.yaml'), mode='paper')
rest = DhanRestClient(settings.client_id, settings.access_token,
                      settings.api_base_url, settings.request_timeout)
positions = rest.positions()
orders = rest.orders()
open_positions = [row for row in positions if int(float(row.get('netQty') or 0))]
open_orders = [row for row in orders if str(row.get('orderStatus', '')).upper()
               not in {'TRADED', 'REJECTED', 'CANCELLED', 'EXPIRED'}]
db = sqlite3.connect('file:' + str(settings.state_database) + '?mode=ro', uri=True)
unknown_rows = db.execute("""SELECT correlation_id,status,role,created_at,outcome_reason FROM order_intents
    WHERE execution_mode='live' AND (status IN ('UNKNOWN','RECONCILIATION_REQUIRED')
    OR (role IN ('ENTRY','POSITION_ADD','PARTIAL_REENTRY') AND status='SUBMITTED'))""").fetchall()
today = datetime.now(ZoneInfo('Asia/Kolkata')).date().isoformat()
# Historical HTTP 400 'Nothing To Modify' acknowledgments are failed amendments,
# not unconfirmed entry submissions. Retain their audit records unchanged.
historical_noops = [row for row in unknown_rows if row[2] == 'PUT' and row[3][:10] < today
                   and 'returned 400: Nothing To Modify' in (row[4] or '')]
unknown = [row for row in unknown_rows if row not in historical_noops]
print(json.dumps({'open_positions': len(open_positions), 'active_orders': len(open_orders),
                  'unresolved_intents': unknown, 'historical_noop_amendments': len(historical_noops),
                  'cumulative_buy_quantities_available':
                  all('buyQty' in row for row in positions), 'position_rows': len(positions)}))
if open_positions or open_orders or unknown:
    raise SystemExit('Release blocked: account is not flat and reconciled')
