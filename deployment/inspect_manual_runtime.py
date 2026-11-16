import json
import sqlite3

db = sqlite3.connect('/opt/nifty-quick-scalp/runtime/quick_scalp_live.sqlite3')
row = db.execute(
    'SELECT values_json FROM strategy_runtime_settings WHERE execution_mode=? AND strategy_id=?',
    ('live', 'MANUAL_POSITIONS'),
).fetchone()
data = json.loads(row[0]) if row else {}
print(json.dumps({'row_found': bool(row), 'keys': list(data),
                  'record_count': len(data.get('records', {})),
                  'history_count': len(data.get('history', [])),
                  'latest_history': ({key: data['history'][-1].get(key) for key in
                                      ('symbol', 'quantity', 'exit_price', 'reason', 'pnl', 'timestamp')}
                                     if data.get('history') else None)}))
for key, record in data.get('records', {}).items():
    position = record.get('position', {})
    plan = position.get('exit_plan', {})
    print(json.dumps({
        'key': key, 'symbol': position.get('symbol'), 'side': position.get('side'),
        'entry': position.get('entry_price'), 'last': position.get('last_price'),
        'high': position.get('highest_price'), 'quantity': position.get('remaining_quantity'),
        'armed': record.get('armed'), 'blocked': record.get('blocked'),
        'pending': record.get('pending'), 'notice': record.get('notice'),
        'trailing_mode': plan.get('trailing_mode'), 'trailing_lots': plan.get('trailing_lots'),
        'activated_at': plan.get('activated_at'), 'last_bar': plan.get('last_bar'),
    }, default=str))
