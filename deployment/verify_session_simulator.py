"""Read-only smoke test for historical loading or the deployed simulator routes."""
import argparse
import json
from pathlib import Path
import sys

import requests

parser = argparse.ArgumentParser()
parser.add_argument('--source', default='/opt/nifty-quick-scalp')
parser.add_argument('--config', default='/opt/nifty-quick-scalp/config.yaml')
parser.add_argument('--date')
parser.add_argument('--expiry')
parser.add_argument('--port', type=int)
parser.add_argument('--output', default='/tmp/session-simulation-check')
args = parser.parse_args()
sys.path.insert(0, args.source)
from quick_scalp_live.config import load_settings
from quick_scalp_live.simulation import load_day, replay

settings = load_settings(args.config)
if args.date:
    bundle = load_day(settings, args.date, 'NIFTY', args.expiry,
                      lambda text: print(text, flush=True))
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    (output / 'session-candles.json').write_text(json.dumps(bundle), encoding='utf-8')
    result = replay(bundle, [dict(name='N4 default', strategy='N4', lots=2, stop=10,
                                 target=10, partial_lots=1, trail='held_opposite'),
                            dict(name='N2 comparison', strategy='N2', lots=2, stop=10,
                                 target=10, partial_lots=1, trail='two_of_three_1m')],
                    lambda text: print(text, flush=True))
    (output / 'session-results.json').write_text(json.dumps(result), encoding='utf-8')
    print(json.dumps({r['name']: r['summary'] for r in result['results']}))
else:
    auth = (settings.dashboard_username, settings.dashboard_password)
    base = f'http://127.0.0.1:{args.port or settings.dashboard_port}'
    for path in ('/', '/simulation', '/api/simulation/status'):
        response = requests.get(base+path, auth=auth, timeout=20)
        response.raise_for_status()
        if path == '/':
            assert 'Session simulator' in response.text
        elif path == '/simulation':
            assert 'Pause after entry' in response.text
        else:
            assert response.json()['status'] in {'idle', 'ready'}
        print(path, response.status_code)
