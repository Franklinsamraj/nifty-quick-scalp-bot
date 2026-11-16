import json
import sqlite3


db = sqlite3.connect('/opt/nifty-quick-scalp/runtime/quick_scalp_live.sqlite3')
db.row_factory = sqlite3.Row
result = []
for strategy_id in ('NIFTY_INDEX_CONSENSUS', 'SENSEX_INDEX_CONSENSUS'):
    state = db.execute(
        '''SELECT position_json,extra_json FROM strategy_daily_state
           WHERE trading_date=? AND execution_mode='live' AND strategy_id=?''',
        ('2026-11-03', strategy_id)).fetchone()
    trade = db.execute(
        '''SELECT trade_id,symbol,side,lots,quantity,remaining_quantity,
                  entry_price,status,protective_order_id
           FROM trades WHERE strategy_id=? AND status='OPEN'
           ORDER BY entry_time DESC LIMIT 1''', (strategy_id,)).fetchone()
    position = json.loads(state['position_json']) if state and state['position_json'] else None
    extra = json.loads(state['extra_json'] or '{}') if state else {}
    result.append({
        'strategy_id': strategy_id,
        'trade': dict(trade) if trade else None,
        'position': ({key: position.get(key) for key in (
            'trade_id', 'symbol', 'side', 'lots', 'quantity',
            'remaining_quantity', 'entry_price', 'protective_order_id',
            'execution_pending')}
            if position else None),
        'manual_paused': extra.get('manual_paused'),
    })
print(json.dumps(result, indent=2))
