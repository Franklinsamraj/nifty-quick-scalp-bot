import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from quick_scalp_live.config import load_settings
from quick_scalp_live.indicators import calculate_supertrend
from quick_scalp_live.marketdata import DhanRestClient, aggregate_1m_to_3m
from quick_scalp_live.models import Instrument


IST = ZoneInfo('Asia/Kolkata')
day = date(2026, 11, 3)
settings = load_settings(Path('/opt/nifty-quick-scalp/config.yaml'), mode='paper')
rest = DhanRestClient(settings.client_id, settings.access_token,
                      settings.api_base_url, settings.request_timeout)
instrument = Instrument(settings.ma_crossover_nifty_security_id,
                        settings.ma_crossover_nifty_exchange_segment,
                        'INDEX', 'NIFTY')
start = datetime.combine(day - timedelta(days=7), time(9, 15), IST)
end = datetime.combine(day, time(10, 13), IST)
one_minute = rest.intraday(instrument, start, end)
three_minute = aggregate_1m_to_3m(one_minute)
today = [bar for bar in three_minute if bar.timestamp.date() == day]
rows = []
for index, bar in enumerate(three_minute):
    if bar.timestamp.date() != day or bar.timestamp.time() < time(9, 45):
        continue
    full = calculate_supertrend(three_minute[:index + 1], 21, 1.0)
    current = calculate_supertrend(
        [candidate for candidate in three_minute[:index + 1]
         if candidate.timestamp.date() == day], 21, 1.0)
    rows.append({
        'candle': bar.timestamp.isoformat(),
        'open': bar.open, 'high': bar.high, 'low': bar.low, 'close': bar.close,
        'full_history_trend': full.trend, 'full_history_st': full.supertrend,
        'today_only_trend': current.trend, 'today_only_st': current.supertrend,
    })
print(json.dumps({
    'one_minute_count': len(one_minute),
    'three_minute_count': len(three_minute),
    'today_three_minute_count': len(today),
    'rows': rows,
}, indent=2))
