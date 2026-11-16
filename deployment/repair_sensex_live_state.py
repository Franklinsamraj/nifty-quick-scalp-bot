"""One-off, audited repair of the confirmed stale Sensex MA Live snapshot."""
import json
import sqlite3
import subprocess
from datetime import datetime
from pathlib import Path

from quick_scalp_live.config import load_settings
from quick_scalp_live.marketdata import DhanRestClient

if subprocess.run(['systemctl', 'is-active', 'nifty-quick-scalp'], capture_output=True, text=True).stdout.strip() == 'active':
    raise SystemExit('Stop service before repair')

s = load_settings('/opt/nifty-quick-scalp/config.yaml')
rest = DhanRestClient(s.client_id, s.access_token, s.api_base_url, s.request_timeout)
if any(float(row.get('netQty') or 0) != 0 for row in rest.positions()):
    raise SystemExit('Dhan has open quantity; repair aborted')
terminal = {'TRADED', 'CANCELLED', 'REJECTED', 'EXPIRED'}
if any(str(row.get('orderStatus', '')).upper() not in terminal for row in rest.orders()):
    raise SystemExit('Dhan has nonterminal orders; repair aborted')
db = sqlite3.connect(s.state_database)
db.row_factory = sqlite3.Row
trade_id = 'SMAC-20260929-05-E'
rows = db.execute("SELECT * FROM strategy_daily_state WHERE strategy_id='SENSEX_MA_CROSSOVER' AND execution_mode='live' AND position_json IS NOT NULL").fetchall()
for row in rows:
    pos = json.loads(row['position_json'])
    if pos and pos.get('trade_id') != trade_id:
        raise SystemExit('Unexpected saved Live position; repair aborted')
stamp = datetime.now().astimezone().isoformat()
backup = str(Path(s.state_database)) + '.before-sensex-repair-' + datetime.now().strftime('%Y%m%d-%H%M%S')
with sqlite3.connect(backup) as copy:
    db.backup(copy)
with db:
    for row in rows:
        extra = json.loads(row['extra_json'] or '{}')
        extra.update(manual_paused=True, consumed_side=None, trailing_ma_mode=None,
                     supertrend_trail={'lots': 0, 'target_exited': False, 'seen_green': False})
        db.execute("UPDATE strategy_daily_state SET position_json=NULL, extra_json=?, updated_at=? WHERE strategy_id=? AND execution_mode=? AND trading_date=?",
                   (json.dumps(extra), stamp, row['strategy_id'], row['execution_mode'], row['trading_date']))
    # Preserve booked P/L and unknown exit price/time; do not manufacture a fill.
    db.execute("UPDATE trades SET status='CLOSED', remaining_quantity=0, exit_reason=? WHERE trade_id=? AND status='OPEN'",
               ('Broker confirmed flat; stale snapshot reconciled; exit fill attribution unresolved', trade_id))
    db.execute("INSERT INTO events(timestamp,level,event,payload_json,strategy_id) VALUES (?,?,?,?,?)",
               (stamp, 'WARNING', 'STALE_LIVE_SNAPSHOT_RECONCILED', json.dumps({'trade_id': trade_id, 'backup': backup, 'broker_flat': True, 'exit_fill_attribution': 'unresolved'}), 'SENSEX_MA_CROSSOVER'))
assert not db.execute("SELECT 1 FROM strategy_daily_state WHERE strategy_id='SENSEX_MA_CROSSOVER' AND execution_mode='live' AND position_json IS NOT NULL").fetchall()
print(json.dumps({'repaired_trade': trade_id, 'backup': backup, 'snapshots_cleared': len(rows), 'pnl_preserved': True}))
