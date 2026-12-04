import json
import os
from pathlib import Path
from urllib.request import HTTPBasicAuthHandler, HTTPPasswordMgrWithDefaultRealm, build_opener

from dotenv import load_dotenv
from quick_scalp_live.config import load_settings

os.chdir('/opt/nifty-quick-scalp')
load_dotenv('/etc/nifty-quick-scalp.env')
settings = load_settings(Path('/opt/nifty-quick-scalp/config.yaml'), mode='paper')
url = 'http://127.0.0.1:8700/api/status'
passwords = HTTPPasswordMgrWithDefaultRealm()
passwords.add_password(None, url, settings.dashboard_username, settings.dashboard_password)
data = json.load(build_opener(HTTPBasicAuthHandler(passwords)).open(url))
account = data.get('dhan_account', {})
print(json.dumps(account, sort_keys=True))
