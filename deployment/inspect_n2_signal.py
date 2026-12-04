import json
from urllib.request import urlopen


with urlopen('http://127.0.0.1:8700/api/status', timeout=10) as response:
    status = json.load(response)
worker = status.get('index_consensus_strategy', {})
fields = ('state', 'blocking_reason', 'index_signals', 'entry_conditions',
          'signal', 'last_tick', 'feed_health', 'conditions', 'position')
print(json.dumps({key: worker.get(key) for key in fields}, indent=2, default=str))
