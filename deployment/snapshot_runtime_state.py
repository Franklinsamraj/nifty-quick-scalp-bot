import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


source = Path('/opt/nifty-quick-scalp/runtime/quick_scalp_live.sqlite3')
backup = Path(sys.argv[1]) if len(sys.argv) > 1 else None
db = sqlite3.connect(source)
db.row_factory = sqlite3.Row
if backup:
    with sqlite3.connect(backup) as copy:
        db.backup(copy)

states = []
trading_date = datetime.now(ZoneInfo('Asia/Kolkata')).date().isoformat()
for row in db.execute(
        '''SELECT trading_date,execution_mode,strategy_id,position_json,
                  extra_json,updated_at
           FROM strategy_daily_state
           WHERE trading_date=? ORDER BY execution_mode,strategy_id''',
        (trading_date,)):
    position = json.loads(row['position_json']) if row['position_json'] else None
    extra = json.loads(row['extra_json'] or '{}')
    states.append({
        'execution_mode': row['execution_mode'],
        'strategy_id': row['strategy_id'],
        'position': ({key: position.get(key) for key in (
            'trade_id', 'symbol', 'side', 'lots', 'quantity',
            'remaining_quantity', 'entry_price', 'hard_stop_price',
            'protective_order_id', 'execution_pending')}
            if position else None),
        'manual_paused': extra.get('manual_paused'),
        'last_exit_at': extra.get('last_exit_at'),
    })

settings = [dict(row) for row in db.execute(
    '''SELECT strategy_id,execution_mode,values_json,updated_at
       FROM strategy_runtime_settings ORDER BY execution_mode,strategy_id''')]
open_trades = [dict(row) for row in db.execute(
    '''SELECT trade_id,strategy_id,execution_mode,symbol,side,lots,quantity,
              remaining_quantity,entry_price,hard_stop_price,protective_order_id
       FROM trades WHERE status='OPEN' ORDER BY execution_mode,strategy_id''')]
print(json.dumps({
    'captured_at': datetime.now(ZoneInfo('Asia/Kolkata')).isoformat(),
    'trading_date': trading_date,
    'backup': str(backup) if backup else None,
    'states': states,
    'open_trades': open_trades,
    'runtime_settings': settings,
}, indent=2))
