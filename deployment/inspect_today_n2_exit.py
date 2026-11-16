import json
import sqlite3
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from quick_scalp_live.config import load_settings
from quick_scalp_live.indicators import calculate_supertrend
from quick_scalp_live.marketdata import DhanRestClient, aggregate_1m_to_3m
from quick_scalp_live.models import Instrument

IST = ZoneInfo('Asia/Kolkata')
day = datetime.now(IST).date()
db = sqlite3.connect('/opt/nifty-quick-scalp/runtime/quick_scalp_live.sqlite3')
db.row_factory = sqlite3.Row
trades = [dict(row) for row in db.execute(
    '''SELECT trade_id,side,symbol,lots,entry_time,entry_price,exit_time,exit_price,
              exit_reason,profit_loss,status
       FROM trades WHERE trading_date=? AND strategy_id=?
       ORDER BY entry_time DESC LIMIT 10''',
    (day.isoformat(), 'NIFTY_INDEX_CONSENSUS'))]
events = [dict(row) for row in db.execute(
    '''SELECT timestamp,event,payload_json FROM events
       WHERE timestamp>=? AND (strategy_id=? OR payload_json LIKE ?)
       ORDER BY id DESC LIMIT 40''',
    (day.isoformat(), 'NIFTY_INDEX_CONSENSUS', '%Supertrend%'))]

settings = load_settings(Path('/opt/nifty-quick-scalp/config.yaml'), mode='paper')
rest = DhanRestClient(settings.client_id, settings.access_token,
                      settings.api_base_url, settings.request_timeout)
instrument = Instrument(settings.ma_crossover_nifty_security_id,
                        settings.ma_crossover_nifty_exchange_segment,
                        'INDEX', 'NIFTY')
now = datetime.now(IST)
one = rest.intraday(instrument,
                    datetime.combine(day-timedelta(days=7), time(9, 15), IST), now)
three = aggregate_1m_to_3m(one)
rows = []
for index, bar in enumerate(three):
    if bar.timestamp.date() != day:
        continue
    reading = calculate_supertrend(three[:index+1], 21, 1.0)
    rows.append(dict(start=bar.timestamp.isoformat(), close_at=(bar.timestamp+timedelta(minutes=3)).isoformat(),
                     open=bar.open, high=bar.high, low=bar.low, close=bar.close,
                     trend=reading.trend, supertrend=reading.supertrend,
                     close_minus_st=(bar.close-reading.supertrend if reading.supertrend is not None else None)))
print(json.dumps(dict(now=now.isoformat(), trades=trades, events=events,
                      last_three_minute=rows[-12:]), indent=2))
