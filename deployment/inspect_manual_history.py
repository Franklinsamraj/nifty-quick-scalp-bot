import json
import sqlite3

db = sqlite3.connect('/opt/nifty-quick-scalp/runtime/quick_scalp_live.sqlite3')
row = db.execute(
    'SELECT values_json FROM strategy_runtime_settings WHERE execution_mode=? AND strategy_id=?',
    ('live', 'MANUAL_POSITIONS'),
).fetchone()
data = json.loads(row[0]) if row else {}
history = data.get('history', [])
print('history', len(history))
for item in history[-8:]:
    print({key: item.get(key) for key in (
        'symbol', 'security_id', 'product_type', 'timestamp', 'entry_price', 'exit_price',
        'quantity', 'pnl', 'reason', 'exit_order_id')})
