"""Capture/restore reviewed strategy selections around a flat, after-hours release.

Never places a manual order. Restore can enable normal strategy entries, so it
is restricted to after market hours and refuses any tracked open position.
"""
import argparse
import base64
import json
import time as time_module
from datetime import datetime, time
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from dotenv import dotenv_values

ROUTES = {
    'existing_strategy': ('/strategies/existing', 'start', 'stop'),
    'index_consensus_strategy': ('/strategies/index-consensus', 'start', 'stop'),
    'nifty_st_arm_strategy': ('/strategies/nifty-st-arm', 'start', 'stop'),
    'ma_crossover_strategy': ('/strategies/ma-crossover', 'start', 'stop'),
    'sensex_existing_strategy': ('/strategies/sensex/s1', 'resume', 'pause'),
    'sensex_index_consensus_strategy': ('/strategies/sensex/s7', 'resume', 'pause'),
    'sensex_ma_crossover_strategy': ('/strategies/sensex/s3', 'resume', 'pause'),
}


def request(path, payload=None):
    config = dotenv_values('/opt/nifty-quick-scalp/.env')
    auth = base64.b64encode((config.get('DASHBOARD_USERNAME', '') + ':' +
                            config.get('DASHBOARD_PASSWORD', '')).encode()).decode()
    headers = {'Authorization': 'Basic ' + auth,
               'Content-Type': 'application/json',
               'X-Requested-With': 'quick-scalp-dashboard'}
    req = Request('http://127.0.0.1:8700' + path, headers=headers,
                  data=json.dumps(payload).encode() if payload is not None else None)
    with urlopen(req, timeout=30) as response:
        result = json.load(response)
    if result.get('ok') is False:
        raise RuntimeError(result.get('error', 'Control rejected'))
    return result


def selections(status):
    return {key: {field: status[key].get(field) for field in
                  ('strategy_id', 'mode', 'manual_paused', 'trade_controls', 'parameters', 'execution_broker')}
            for key in ROUTES if status.get(key, {}).get('strategy_id')}


def require_flat(status):
    if not status.get('pnl_by_mode') or status.get('dhan_account', {}).get('error'):
        raise RuntimeError('Complete authenticated status required')
    if status.get('dhan_account', {}).get('has_open_positions'):
        raise RuntimeError('Broker account reports an open position')
    if any(status.get(key, {}).get('position') for key in ROUTES):
        raise RuntimeError('A strategy position is open')
    if any(value.get('open_count', 0) for value in status['pnl_by_mode'].values()):
        raise RuntimeError('Stored positions remain open')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['capture', 'restore', 'verify'])
    parser.add_argument('snapshot', type=Path)
    args = parser.parse_args()
    status = request('/api/status')
    if args.action == 'capture':
        require_flat(status)
        if args.snapshot.exists():
            raise RuntimeError('Refusing to overwrite release snapshot')
        data = {'captured_at': status['timestamp'], 'strategies': selections(status)}
        args.snapshot.write_text(json.dumps(data, indent=2), encoding='utf-8')
        print(json.dumps(data))
        return
    expected = json.loads(args.snapshot.read_text(encoding='utf-8'))['strategies']
    if args.action == 'restore':
        now = datetime.now(ZoneInfo('Asia/Kolkata'))
        if time(9, 0) <= now.time() <= time(15, 35):
            raise RuntimeError('Restoration restricted to after market hours')
        require_flat(status)
        for key, before in expected.items():
            route, resume, pause = ROUTES[key]
            request(route + '/mode', {'mode': before['mode']})
            # Verify mode-specific controls before enabling any entries.
            for _ in range(10):
                time_module.sleep(0.5)
                current = request('/api/status').get(key, {})
                if current.get('mode') == before['mode']:
                    break
            for field in ('mode', 'trade_controls', 'parameters', 'execution_broker'):
                if current.get(field) != before.get(field):
                    raise RuntimeError(f'{key}: {field} changed; refusing to resume')
            request(route + '/' + (pause if before['manual_paused'] else resume), {})
        print('Restored captured strategy modes and pause selections; run verify after status publication.')
        return
    actual = selections(status)
    differences = {key: {'expected': value, 'actual': actual.get(key)}
                   for key, value in expected.items() if actual.get(key) != value}
    print(json.dumps({'differences': differences, 'token_expires_at': status.get('credentials', {}).get('token_expires_at'),
                      'budget': status.get('execution_budget'), 'recovery': status.get('recovery'),
                      'strategies': {key: {'mode': value['mode'], 'paused': value['manual_paused']}
                                     for key, value in actual.items()}}, default=str))
    if differences:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
