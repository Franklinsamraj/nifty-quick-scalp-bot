import json
from datetime import date

from quick_scalp_live.store import StateStore


store = StateStore('/opt/nifty-quick-scalp/runtime/quick_scalp_live.sqlite3')
actions = store.status(trading_date=date(2026, 11, 3))['trade_actions']
print(json.dumps({
    'count': len(actions),
    'actions': [{key: action.get(key) for key in (
        'parent_trade_id', 'strategy_id', 'trade_action', 'action_time',
        'symbol', 'lots', 'quantity', 'entry_price', 'exit_price',
        'profit_loss', 'exit_reason')}
        for action in actions],
}, indent=2))
