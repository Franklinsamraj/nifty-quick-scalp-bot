import base64
import json
from collections import defaultdict
from urllib.request import Request, urlopen

from dotenv import dotenv_values


config = dotenv_values('/opt/nifty-quick-scalp/.env')
auth = base64.b64encode((config.get('DASHBOARD_USERNAME', '') + ':' +
                         config.get('DASHBOARD_PASSWORD', '')).encode()).decode()
request = Request('http://127.0.0.1:8700/api/status',
                  headers={'Authorization': 'Basic ' + auth})
with urlopen(request, timeout=30) as response:
    status = json.load(response)

manual = status.get('manual_positions', {})
trades = [row for row in manual.get('trades', [])
          if str(row.get('exit_time') or row.get('timestamp') or '').startswith('2026-11-03')]
closed = [row for row in trades if row.get('profit_loss') is not None]
closed.sort(key=lambda row: str(row.get('exit_time') or row.get('timestamp')))
running = 0.0
timeline = []
groups = defaultdict(lambda: {'count': 0, 'pnl': 0.0, 'max_lots': 0})
for row in closed:
    pnl = float(row.get('profit_loss') or 0)
    running += pnl
    groups[row.get('strategy_id')]['count'] += 1
    groups[row.get('strategy_id')]['pnl'] += pnl
    groups[row.get('strategy_id')]['max_lots'] = max(
        groups[row.get('strategy_id')]['max_lots'], int(row.get('lots') or 0))
    timeline.append({
        'time': row.get('exit_time') or row.get('timestamp'),
        'strategy': row.get('strategy_id'), 'symbol': row.get('symbol'),
        'lots': row.get('lots'), 'entry': row.get('entry_price'),
        'exit': row.get('exit_price'), 'pnl': pnl,
        'cumulative_manual_pnl': running,
    })
print(json.dumps({
    'manual_closed_count': len(closed),
    'manual_wins': sum(float(row.get('profit_loss') or 0) > 0 for row in closed),
    'manual_losses': sum(float(row.get('profit_loss') or 0) < 0 for row in closed),
    'manual_closed_pnl': sum(float(row.get('profit_loss') or 0) for row in closed),
    'largest_losses': sorted(timeline, key=lambda row: row['pnl'])[:10],
    'largest_wins': sorted(timeline, key=lambda row: row['pnl'], reverse=True)[:5],
    'peak_manual_pnl': max((row['cumulative_manual_pnl'] for row in timeline), default=0),
    'trough_manual_pnl': min((row['cumulative_manual_pnl'] for row in timeline), default=0),
    'groups': groups,
    'open_manual_position_count': len(manual.get('positions') or []),
    'broker_overall_pnl': status.get('dhan_account', {}).get('overall_pnl'),
    'estimated_charges': status.get('dhan_account', {}).get('estimated_charges'),
}, indent=2, default=dict))
