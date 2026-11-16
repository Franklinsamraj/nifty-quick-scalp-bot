import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo


path = '/opt/nifty-quick-scalp/runtime/quick_scalp_live.sqlite3'
while True:
    with sqlite3.connect(path, timeout=10) as db:
        rows = db.execute(
            '''SELECT strategy_id,trade_id,symbol,remaining_quantity
               FROM trades WHERE status='OPEN'
               ORDER BY strategy_id''').fetchall()
    stamp = datetime.now(ZoneInfo('Asia/Kolkata')).strftime('%Y-%m-%d %H:%M:%S IST')
    summary = ', '.join(f'{row[0]}:{row[2]} qty={row[3]}' for row in rows)
    print(f'{stamp} open_algo_positions={len(rows)} {summary}', flush=True)
    if not rows:
        break
    time.sleep(20)
