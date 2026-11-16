import json
import sqlite3
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from quick_scalp_live.config import load_settings
from quick_scalp_live.indicators import calculate_supertrend
from quick_scalp_live.marketdata import DhanRestClient, aggregate_1m_to_3m, aggregate_1m_to_5m
from quick_scalp_live.models import Instrument


IST = ZoneInfo('Asia/Kolkata')
DAY = date(2026, 11, 3)
settings = load_settings(Path('/opt/nifty-quick-scalp/config.yaml'), mode='paper')
rest = DhanRestClient(settings.client_id, settings.access_token,
                      settings.api_base_url, settings.request_timeout)
nifty = Instrument(settings.ma_crossover_nifty_security_id,
                   settings.ma_crossover_nifty_exchange_segment,
                   'INDEX', 'NIFTY')
start = datetime.combine(DAY - timedelta(days=7), time(9, 15), IST)
end = datetime.combine(DAY, time(14, 31), IST)
nifty_1m = rest.intraday(nifty, start, end)
expiry = min(value for value in rest.expiries(
    nifty.security_id, nifty.exchange_segment) if value >= DAY)
strikes = (23650, 23700, 23750)
ids = {}
for strike in strikes:
    call_id, put_id = rest.option_security_ids(
        expiry, strike, strike, nifty.security_id, nifty.exchange_segment)
    ids[(strike, 'CALL')] = call_id
    ids[(strike, 'PUT')] = put_id
meta = rest.instrument_metadata(set(ids.values()), settings.option_exchange_segment)
options = {}
for key, security_id in ids.items():
    strike, side = key
    data = meta[security_id]
    inst = Instrument(security_id, settings.option_exchange_segment,
                      settings.option_instrument_type, data['symbol'], strike,
                      side, expiry, data['lot_size'], data['tick_size'])
    options[key] = rest.intraday(inst, start, end)


def completed(history, at):
    return [bar for bar in history if bar.timestamp + timedelta(minutes=1) <= at]


rows = []
for minute in range(18, 31):
    at = datetime.combine(DAY, time(14, minute), IST)
    spot_bars = completed(nifty_1m, at)
    spot = spot_bars[-1].close
    step = 50
    call_strike = (int((spot + step - 1) // step) - 1) * step
    put_strike = (int(spot // step) + 1) * step
    five = calculate_supertrend(aggregate_1m_to_5m(spot_bars), 21, 1.0)
    three = calculate_supertrend(aggregate_1m_to_3m(spot_bars), 21, 1.0)
    call_bars = completed(options[(call_strike, 'CALL')], at)
    put_bars = completed(options[(put_strike, 'PUT')], at)
    call = calculate_supertrend(call_bars, 21, 1.0)
    put = calculate_supertrend(put_bars, 21, 1.0)
    side = ('PUT' if five.trend == three.trend == 'DOWN'
            else 'CALL' if five.trend == three.trend == 'UP' else None)
    selected = put if side == 'PUT' else call
    opposite = call if side == 'PUT' else put
    option_ready = bool(side and selected.trend == 'UP' and opposite.trend == 'DOWN')
    rows.append({
        'at': at.isoformat(), 'spot': spot,
        'call_strike': call_strike, 'put_strike': put_strike,
        'nifty_5m': five.trend, 'nifty_3m': three.trend,
        'call_1m': call.trend, 'put_1m': put.trend,
        'side': side, 'option_ready': option_ready,
        'entry_conditions': bool(side and option_ready),
        'call_latest': call_bars[-1].timestamp.isoformat() if call_bars else None,
        'put_latest': put_bars[-1].timestamp.isoformat() if put_bars else None,
    })

db = sqlite3.connect('/opt/nifty-quick-scalp/runtime/quick_scalp_live.sqlite3')
db.row_factory = sqlite3.Row
intents = [dict(row) for row in db.execute(
    '''SELECT correlation_id,created_at,role,status,outcome_reason,payload_json
       FROM order_intents WHERE strategy_id='NIFTY_INDEX_CONSENSUS'
         AND created_at BETWEEN ? AND ? ORDER BY created_at''',
    ('2026-11-03T14:15', '2026-11-03T14:32')).fetchall()]
print(json.dumps({'rows': rows, 'intents': intents}, indent=2))
