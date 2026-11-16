"""Explicit operator recovery using the dashboard's broker-flat safeguard."""
import base64
import argparse
import json
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from dotenv import dotenv_values


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--resume-only', action='store_true')
    args = parser.parse_args()
    config = dotenv_values('/opt/nifty-quick-scalp/.env')
    auth = base64.b64encode((config.get('DASHBOARD_USERNAME', '') + ':' +
                             config.get('DASHBOARD_PASSWORD', '')).encode()).decode()

    def request(path, body=None):
        req = Request('http://127.0.0.1:8700' + path,
                      data=None if body is None else json.dumps(body).encode(),
                      headers={'Authorization': 'Basic ' + auth,
                               'Content-Type': 'application/json',
                               'X-Requested-With': 'quick-scalp-dashboard'})
        try:
            with urlopen(req, timeout=90) as response:
                result = json.load(response)
        except HTTPError as error:
            raise RuntimeError(error.read().decode()) from None
        if result.get('ok') is False:
            raise RuntimeError(result.get('error', 'Recovery rejected'))
        return result

    def workers(state):
        return {v['strategy_id']: v for k, v in state.items()
                if k.endswith('_strategy') and isinstance(v, dict) and v.get('strategy_id')}

    before = request('/api/status')
    initial = workers(before)
    if args.resume_only:
        print(json.dumps(request('/api/operations/resume-monitoring', {})))
        state = request('/api/status')
        assert not state.get('global_risk', {}).get('operational_halted')
        assert all(w.get('manual_paused') for w in workers(state).values())
        print('Verified: monitoring resumed; all strategy entries paused.')
        return
    # Recovery currently verifies Dhan only; refuse any open alternative-broker trade.
    if any(w.get('position') and w.get('execution_broker', 'dhan') != 'dhan'
           for w in initial.values()):
        raise RuntimeError('Alternative-broker position requires broker verification first')
    print(json.dumps({'before_open': [key for key, w in initial.items() if w.get('position')]}))
    request('/api/operations/emergency-halt', {})
    result = request('/api/operations/clear-bot-state', {'confirmation': 'CLEAR BOT STATE'})
    print(json.dumps(result))
    if args.resume or not before.get('global_risk', {}).get('operational_halted'):
        print(json.dumps(request('/api/operations/resume-monitoring', {})))
    final = workers(request('/api/status'))
    assert all(not w.get('position') for w in final.values()), 'Open positions remain'
    assert all(w.get('manual_paused') for w in final.values()), 'Unexpected resumed strategy'
    for key, w in initial.items():
        assert final[key].get('realized_pnl') == w.get('realized_pnl'), 'Realized P/L changed'
    print('Verified: no open bot positions; realized P/L preserved; all strategies paused.')


if __name__ == '__main__':
    main()
