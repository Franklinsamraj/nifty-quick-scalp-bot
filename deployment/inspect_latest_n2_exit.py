"""Read-only audit of the latest N2 trade, its persisted plan and order timeline."""
import json
import sqlite3
from datetime import datetime, timedelta

DB = '/opt/nifty-quick-scalp/runtime/quick_scalp_live.sqlite3'
db = sqlite3.connect(DB)
db.row_factory = sqlite3.Row
trade = db.execute(
    """SELECT * FROM trades WHERE strategy_id='NIFTY_INDEX_CONSENSUS'
       ORDER BY entry_time DESC LIMIT 1""").fetchone()
if trade is None:
    raise SystemExit('No N2 trade found')
trade = dict(trade)
trade_id = trade['trade_id']
start = trade['entry_time']
end = trade.get('exit_time') or '9999'
intent_end = ((datetime.fromisoformat(end) + timedelta(minutes=1)).isoformat()
              if end != '9999' else end)
intents = [dict(row) for row in db.execute(
    """SELECT correlation_id,created_at,updated_at,role,status,broker_order_id,
              outcome_reason,payload_json FROM order_intents
       WHERE strategy_id='NIFTY_INDEX_CONSENSUS' AND created_at>=? AND created_at<=?
       ORDER BY created_at""", (start, intent_end)).fetchall()]
events = [dict(row) for row in db.execute(
    """SELECT timestamp,level,event,payload_json FROM events
       WHERE strategy_id='NIFTY_INDEX_CONSENSUS' AND timestamp>=? AND timestamp<=?
       ORDER BY timestamp""", (start, end)).fetchall()]
day = start[:10]
state = db.execute(
    """SELECT position_json,extra_json,updated_at FROM strategy_daily_state
       WHERE trading_date=? AND execution_mode='live'
         AND strategy_id='NIFTY_INDEX_CONSENSUS'""", (day,)).fetchone()
settings = db.execute(
    """SELECT values_json,updated_at FROM strategy_runtime_settings
       WHERE execution_mode='live' AND strategy_id='NIFTY_INDEX_CONSENSUS_CONTROLS'""").fetchone()
print(json.dumps({'trade': trade, 'intents': intents, 'events': events,
                  'daily_state': dict(state) if state else None,
                  'current_settings': dict(settings) if settings else None},
                 indent=2, default=str))
