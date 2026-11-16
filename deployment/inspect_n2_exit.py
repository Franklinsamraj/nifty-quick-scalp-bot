import json
import sqlite3


db = sqlite3.connect('/opt/nifty-quick-scalp/runtime/quick_scalp_live.sqlite3')
db.row_factory = sqlite3.Row


def rows(query, parameters=()):
    return [dict(row) for row in db.execute(query, parameters).fetchall()]


print(json.dumps({
    'trades': rows(
        '''SELECT trade_id,strategy_id,side,symbol,lots,quantity,
                  remaining_quantity,entry_time,entry_price,exit_time,exit_price,
                  exit_reason,profit_loss,status,protective_order_id
           FROM trades
           WHERE trading_date=? AND strategy_id=?
           ORDER BY entry_time DESC LIMIT 10''',
        ('2026-11-03', 'NIFTY_INDEX_CONSENSUS')),
    'events': rows(
        '''SELECT id,timestamp,level,event,payload_json,strategy_id
           FROM events
           WHERE timestamp >= ?
             AND (strategy_id=? OR payload_json LIKE ? OR payload_json LIKE ?)
           ORDER BY id DESC LIMIT 50''',
        ('2026-11-03T09:30', 'NIFTY_INDEX_CONSENSUS',
         '%NIFTY_INDEX_CONSENSUS%', '%INDEX_ST_3M%')),
    'state': rows(
        '''SELECT execution_mode,strategy_id,updated_at,position_json,extra_json
           FROM strategy_daily_state
           WHERE trading_date=? AND strategy_id=?''',
        ('2026-11-03', 'NIFTY_INDEX_CONSENSUS')),
}, indent=2))
