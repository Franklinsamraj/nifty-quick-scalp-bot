"""Close the explicitly requested Nifty 19 Oct 23150 PUT and resume monitoring."""
import base64
import json
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from dotenv import dotenv_values


def main():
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
            raise RuntimeError(result.get('error', 'Command rejected'))
        return result

    state = request('/api/status')
    worker = state.get('index_consensus_strategy', {})
    position = worker.get('position')
    if position:
        if (worker.get('mode') != 'live' or position.get('symbol') != 'NIFTY 19 OCT 23150 PUT'
                or position.get('side') != 'PUT' or int(position.get('lots', 0)) != 2):
            raise RuntimeError('Current position differs from the requested screenshot; no order sent')
        print(json.dumps({'requested_trade': position.get('trade_id'),
                          'symbol': position['symbol'], 'lots': position['lots']}), flush=True)
        print(json.dumps(request('/positions/exit', {
            'strategy_id': worker['strategy_id'], 'trade_id': position['trade_id']})), flush=True)
    state = request('/api/status')
    if any(value.get('position') for key, value in state.items()
           if key.endswith('_strategy') and isinstance(value, dict)):
        raise RuntimeError('An open position remains; recovery stopped')
    # Recheck broker-flat status and clean persisted stale records with a backup.
    print(json.dumps(request('/api/operations/emergency-halt', {})), flush=True)
    print(json.dumps(request('/api/operations/clear-bot-state',
                             {'confirmation': 'CLEAR BOT STATE'})), flush=True)
    print(json.dumps(request('/api/operations/resume-monitoring', {})), flush=True)
    state = request('/api/status')
    assert not state.get('global_risk', {}).get('operational_halted'), 'Engine remains halted'
    workers = [v for k, v in state.items() if k.endswith('_strategy') and isinstance(v, dict)]
    assert all(not w.get('position') for w in workers), 'Position remains open'
    assert all(w.get('manual_paused') for w in workers if w.get('strategy_id')), 'Unexpected entry resume'
    print('Verified: engine resumed, no open bot positions, strategy entries paused.', flush=True)


if __name__ == '__main__':
    main()
