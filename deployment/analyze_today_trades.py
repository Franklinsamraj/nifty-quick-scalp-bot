import base64
import json
import sqlite3
from urllib.request import Request, urlopen

from dotenv import dotenv_values


config = dotenv_values('/opt/nifty-quick-scalp/.env')
auth = base64.b64encode((config.get('DASHBOARD_USERNAME', '') + ':' +
                         config.get('DASHBOARD_PASSWORD', '')).encode()).decode()
request = Request('http://127.0.0.1:8700/api/status',
                  headers={'Authorization': 'Basic ' + auth})
with urlopen(request, timeout=30) as response:
    status = json.load(response)

db = sqlite3.connect('/opt/nifty-quick-scalp/runtime/quick_scalp_live.sqlite3')
db.row_factory = sqlite3.Row
trades = [dict(row) for row in db.execute(
    '''SELECT trade_id,strategy_id,execution_mode,side,symbol,lots,quantity,
              remaining_quantity,entry_time,entry_price,highest_price,
              target_price,hard_stop_price,exit_time,exit_price,exit_reason,
              profit_loss,status,entry_stage,product_type
       FROM trades WHERE trading_date='2026-11-03'
       ORDER BY entry_time''').fetchall()]
actions = status.get('recent', {}).get('trade_actions', [])
manual = status.get('manual_positions', {}).get('trades', [])
intents = [dict(row) for row in db.execute(
    '''SELECT correlation_id,created_at,role,strategy_id,execution_mode,status,
              outcome_reason,payload_json
       FROM order_intents WHERE substr(created_at,1,10)='2026-11-03'
       ORDER BY created_at''').fetchall()]
settings = [dict(row) for row in db.execute(
    '''SELECT strategy_id,execution_mode,values_json,updated_at
       FROM strategy_runtime_settings
       WHERE execution_mode='live' AND strategy_id LIKE '%CONTROLS'
       ORDER BY strategy_id''').fetchall()]
print(json.dumps({
    'summary': {
        'pnl_by_mode': status.get('pnl_by_mode'),
        'dhan_account': status.get('dhan_account'),
        'pnl_after_charges': status.get('pnl_after_charges'),
        'estimated_charges': status.get('estimated_charges'),
        'manual_pnl': status.get('manual_pnl'),
        'algo_pnl': status.get('algo_pnl'),
        'global_risk': status.get('global_risk'),
    },
    'algo_trades': trades,
    'trade_actions': actions,
    'manual_trades': manual,
    'order_intents': intents,
    'live_controls': settings,
}, indent=2, default=str))
