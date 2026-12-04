"""Read-only production release and state continuity checks."""
import base64
import json
from pathlib import Path
from urllib.request import Request, urlopen

from dotenv import dotenv_values

config = dotenv_values('/opt/nifty-quick-scalp/.env')
auth = base64.b64encode((config.get('DASHBOARD_USERNAME', '') + ':' +
                         config.get('DASHBOARD_PASSWORD', '')).encode()).decode()
def get(path):
    request = Request('http://127.0.0.1:8700' + path,
                      headers={'Authorization': 'Basic ' + auth})
    with urlopen(request, timeout=30) as response:
        return response.read()

status = json.loads(get('/api/status'))
html = get('/').decode()
worker = status.get('index_consensus_strategy') or {}
controls = worker.get('trade_controls') or {}
before = json.loads(Path('/tmp/nqs-before-n2-sizing-20261103.json').read_text())
after = json.loads(Path('/tmp/nqs-after-n2-sizing-20261103.json').read_text())
def identities(snapshot):
    return sorted((row['trade_id'], row['strategy_id'], row.get('remaining_quantity'))
                  for row in snapshot['open_trades'])
preserved = identities(before) == identities(after)
assert preserved, 'Algo open trade identities/quantities changed across deployment'
def manual_identities(snapshot):
    settings = next((json.loads(row['values_json']) for row in snapshot['runtime_settings']
                     if row['strategy_id'] == 'MANUAL_POSITIONS'
                     and row['execution_mode'] == 'live'), {})
    return sorted((record['position']['trade_id'], record['position']['remaining_quantity'])
                  for record in settings.get('records', {}).values())
manual_preserved = manual_identities(before) == manual_identities(after)
assert manual_preserved, 'Manual open trade identities/quantities changed across deployment'
for text in ('name="funds_percent"', 'name="strike_offset"', 'entry-side-estimates'):
    assert text in html, 'Missing deployed UI: ' + text
assert controls.get('funds_percent') in (0, 25, 50, 100)
assert controls.get('strike_offset') in (-1, 0, 1)
print(json.dumps(dict(
    algo_open_state_preserved=preserved,
    manual_open_state_preserved=manual_preserved,
    n2_settings={key: controls.get(key) for key in ('entry_lots','funds_percent','strike_offset')},
    manual_positions=[dict(symbol=row['symbol'], lots=row['lots'], armed=row['armed'],
        trailing_mode=row['exit_plan'].get('trailing_mode'))
        for row in (status.get('manual_positions') or {}).get('positions', [])],
    feed_connected=status.get('market_feed_connected'),
    ui_verified=True,
), indent=2))
