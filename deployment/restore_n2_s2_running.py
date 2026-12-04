import base64
import json
from urllib.request import Request, urlopen

from dotenv import dotenv_values


config = dotenv_values('/opt/nifty-quick-scalp/.env')
auth = base64.b64encode((config.get('DASHBOARD_USERNAME', '') + ':' +
                         config.get('DASHBOARD_PASSWORD', '')).encode()).decode()
for path, payload in (
        ('/strategies/index-consensus/mode', {'mode': 'live'}),
        ('/strategies/index-consensus/start', {}),
        ('/strategies/sensex/s7/mode', {'mode': 'live'}),
        ('/strategies/sensex/s7/resume', {})):
    request = Request('http://127.0.0.1:8700' + path,
                      data=json.dumps(payload).encode(), method='POST',
                      headers={'Authorization': 'Basic ' + auth,
                               'Content-Type': 'application/json',
                               'X-Requested-With': 'quick-scalp-dashboard'})
    with urlopen(request, timeout=30) as response:
        print(path, json.dumps(json.load(response)))
