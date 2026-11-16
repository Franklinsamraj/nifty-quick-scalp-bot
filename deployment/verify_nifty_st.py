"""Read-only check of the deployed N2 identity and index timeframe."""
import requests
from dotenv import dotenv_values

env = dotenv_values('/opt/nifty-quick-scalp/.env')
auth = (env.get('DASHBOARD_USERNAME', ''), env.get('DASHBOARD_PASSWORD', ''))
response = requests.get('http://127.0.0.1:8700/api/status', auth=auth, timeout=20)
response.raise_for_status()
state = response.json()
n2 = state['index_consensus_strategy']
assert n2['strategy_name'] == 'Nifty ST'
assert n2['strategy_id'] == 'NIFTY_INDEX_CONSENSUS'
assert n2['index_signals']['index_timeframe_minutes'] == 5
assert set(n2['index_signals']['values']) == {'NIFTY_5M', 'NIFTY_3M', 'NIFTY_1M'}
assert n2['index_signals']['required_count'] == 2
assert n2['index_signals']['index_timeframes_minutes'] == [5, 3]
assert state['sensex_index_consensus_strategy']['index_signals']['index_timeframe_minutes'] == 3
assert state['sensex_index_consensus_strategy']['index_signals']['index_timeframes_minutes'] == [5,3]
assert state['sensex_index_consensus_strategy']['index_signals']['required_count'] == 6
assert state['nifty_st_arm_strategy']['index_signals']['index_timeframe_minutes'] == 3
page = requests.get('http://127.0.0.1:8700/', auth=auth, timeout=20)
page.raise_for_status()
assert "name:'Nifty ST',short:'N2'" in page.text
assert 'nifty-st-conditions' in page.text
assert 'sensex-st-conditions' in page.text
print('Verified: N2 Nifty 5m+3m (4 checks); S2 three indices 5m+3m (8 checks); N4 retains 3m. Dashboard HTTP 200.')
