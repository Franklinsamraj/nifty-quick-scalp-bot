"""Isolated OHLC replay. No execution broker, live store or order API is used."""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
from math import ceil, floor, isfinite
from threading import Lock, Thread
from zoneinfo import ZoneInfo

from .indicators import calculate_supertrend
from .marketdata import DhanRestClient, aggregate_1m_to_3m, aggregate_1m_to_5m
from .models import Candle, Instrument

IST = ZoneInfo('Asia/Kolkata')
RULES = {'N4', 'N2', 'S2'}
TRAILS = {f'{source}_st_{minutes}m'
          for source in ('index', 'held', 'opposite') for minutes in (1, 3, 5)}


def number(value, minimum, maximum):
    value = float(value)
    if not isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(f'Value must be between {minimum} and {maximum}')
    return value


def validate_bundle(bundle):
    if not isinstance(bundle, dict) or bundle.get('version') != 1:
        raise ValueError('Upload a version 1 simulation JSON data file')
    day = date.fromisoformat(bundle['date'])
    if bundle.get('market') not in {'NIFTY', 'SENSEX'}:
        raise ValueError('Dataset market must be NIFTY or SENSEX')
    if date.fromisoformat(bundle['expiry']) < day:
        raise ValueError('Contract expiry precedes the replay day')
    size = number(bundle['lot_size'], 1, 10000)
    if not size.is_integer():
        raise ValueError('Lot size must be a whole number')
    if day > datetime.now(IST).date():
        raise ValueError('Select a completed trading day')
    series = bundle.get('series', [])
    if not isinstance(series, list) or not 1 <= len(series) <= 100:
        raise ValueError('Expected 1–100 candle series')
    parsed, count = {}, 0
    for item in series:
        key = str(item['key'])
        if key in parsed or len(key) > 80:
            raise ValueError('Duplicate or invalid series key')
        rows = item['candles']
        count += len(rows)
        if len(rows) > 6000 or count > 200000:
            raise ValueError('Candle file exceeds replay limits')
        candles = []
        previous = None
        for row in rows:
            ts = datetime.fromisoformat(row['timestamp'])
            if ts.tzinfo is None:
                raise ValueError('Candle times must include timezone, e.g. +05:30')
            ts = ts.astimezone(IST)
            if ts.second or ts.microsecond or (previous and ts <= previous):
                raise ValueError('Candles must be unique, ordered minute-start timestamps')
            if not day-timedelta(days=14) <= ts.date() <= day:
                raise ValueError('Include only the selected day and up to 14 days of warm-up')
            o, h, l, c = [number(row[k], 0.01, 1000000) for k in ('open', 'high', 'low', 'close')]
            if l > min(o, c) or h < max(o, c) or l > h:
                raise ValueError('Invalid OHLC candle')
            candles.append(Candle(key, ts, o, h, l, c, number(row.get('volume', 0), 0, 1e15)))
            previous = ts
        parsed[key] = candles
    if bundle['market'] not in parsed:
        raise ValueError('Dataset is missing its underlying index')
    return day, parsed


def load_day(settings, day_text, market, expiry_text, progress):
    """Read-only historical requests on a separate REST client."""
    day, expiry = date.fromisoformat(day_text), date.fromisoformat(expiry_text)
    now = datetime.now(IST)
    if day > now.date() or (day == now.date() and now.time() < time(15, 30)):
        raise ValueError('Historical loading is available after the session closes')
    if market not in {'NIFTY', 'SENSEX'} or expiry < day:
        raise ValueError('Select an underlying and an expiry on or after the replay date')
    rest = DhanRestClient(settings.client_id, settings.access_token,
                          settings.api_base_url, settings.request_timeout)
    start = datetime.combine(day-timedelta(days=7), time(9, 15), IST)
    end = datetime.combine(day, time(15, 30), IST)
    series = []

    def append(key, candles):
        series.append({'key': key, 'candles': [
            {**asdict(c), 'timestamp': c.timestamp.isoformat()} for c in candles]})

    indices = {'NIFTY': settings.nifty_security_id, 'BANKNIFTY': '25',
               'SENSEX': settings.sensex_security_id}
    source = []
    for name, sid in indices.items():
        progress('Loading ' + name + ' 1m candles and warm-up history')
        candles = rest.intraday(Instrument(sid, 'IDX_I', 'INDEX', name), start, end)
        append(name, candles)
        if name == market:
            source = [c for c in candles if c.timestamp.date() == day]
    if not source:
        raise ValueError('No candles returned for this session')
    if expiry not in rest.expiries(indices[market], 'IDX_I'):
        raise ValueError('This expiry is no longer available from the active option chain. Upload a saved session file with the original contracts.')
    step = 50 if market == 'NIFTY' else 100
    strikes = sorted({strike for c in source for strike in (
        floor((c.close+step/2)/step)*step,
        (ceil(c.close/step)-1)*step, (floor(c.close/step)+1)*step)})
    if len(strikes) > 40:
        raise ValueError('Session spans too many strikes for this replay; upload a saved dataset')
    segment = 'NSE_FNO' if market == 'NIFTY' else 'BSE_FNO'
    contracts = []
    for strike in strikes:
        progress(f'Resolving {market} {strike} contracts')
        call, put = rest.option_security_ids(expiry, strike, strike, indices[market], 'IDX_I')
        contracts.extend([(strike, 'CALL', call), (strike, 'PUT', put)])
    metadata = rest.instrument_metadata({c[2] for c in contracts}, segment)
    sizes = set()
    for i, (strike, side, sid) in enumerate(contracts):
        progress(f'Loading option candles {i+1}/{len(contracts)}: {strike} {side}')
        meta = metadata[sid]
        sizes.add(int(meta['lot_size']))
        inst = Instrument(sid, segment, 'OPTIDX', meta['symbol'], strike, side,
                          expiry, meta['lot_size'], meta['tick_size'])
        append(f'{market}:{strike}:{side}', rest.intraday(inst, start, end))
    if len(sizes) != 1:
        raise ValueError('Inconsistent contract lot sizes')
    bundle = dict(version=1, date=str(day), market=market, expiry=str(expiry),
                  lot_size=sizes.pop(), series=series)
    validate_bundle(bundle)
    return bundle


class Signals:
    def __init__(self, candles, minutes=1):
        self.candles = candles
        self.ends = [c.timestamp+timedelta(minutes=minutes) for c in candles]
        self.minutes = minutes
        self.cache = {}

    def at(self, now):
        n = bisect_right(self.ends, now)
        if not n or (now-self.ends[n-1]).total_seconds() >= self.minutes*60:
            return 'NEUTRAL'
        if n not in self.cache:
            self.cache[n] = calculate_supertrend(self.candles[:n], 21, 1).trend
        return self.cache[n]


def replay(bundle, configs, progress=lambda message: None):
    day, data = validate_bundle(bundle)
    if not isinstance(configs, list) or not 1 <= len(configs) <= 4:
        raise ValueError('Configure one to four comparison cards')
    lot_size = int(number(bundle['lot_size'], 1, 10000))
    market = bundle['market']
    if market not in {'NIFTY', 'SENSEX'} or market not in data:
        raise ValueError('Dataset must contain its underlying index')
    bars = {k: {c.timestamp: c for c in v} for k, v in data.items()}
    one = {k: Signals(v) for k, v in data.items()}
    # Derive completed 3m and 5m bars for indices and option strikes. Keeping
    # only 1m in saved bundles avoids duplicate data and makes old files usable.
    three = {k: Signals(aggregate_1m_to_3m(v), 3) for k, v in data.items()}
    five = {k: Signals(aggregate_1m_to_5m(v), 5) for k, v in data.items()}
    nifty_five = five.get('NIFTY', Signals([], 5))
    session = [c for c in data[market] if c.timestamp.date() == day and time(9, 15) <= c.timestamp.time() < time(15, 15)]
    if not session:
        raise ValueError('Dataset contains no session candles')
    warnings, results = set(), []
    for card_no, config in enumerate(configs):
        progress(f'Replaying card {card_no+1}/{len(configs)}')
        rule = config['strategy']
        if rule not in RULES or (rule == 'S2') != (market == 'SENSEX'):
            raise ValueError('Select a strategy matching the loaded underlying')
        if rule == 'S2' and any(k not in three for k in ('NIFTY', 'BANKNIFTY', 'SENSEX')):
            raise ValueError('Three-index replay needs Nifty, Bank Nifty and Sensex candles')
        lots_value = number(config.get('lots', 2), 1, 100)
        if not lots_value.is_integer():
            raise ValueError('Entry lots must be a whole number')
        lots = int(lots_value)
        stop = number(config.get('stop', 10), 0.05, 10000)
        target = number(config.get('target', 10), 0, 10000)
        partial_value = number(config.get('partial_lots', ceil(lots/2) if lots > 1 else 0), 0, lots)
        if not partial_value.is_integer():
            raise ValueError('Partial lots must be a whole number')
        partial = int(partial_value)
        if partial >= lots:
            raise ValueError('Partial lots must be smaller than entry lots; use 0 for a full target')
        retrace = number(config.get('retrace', 0), 0, 10000)
        slip = number(config.get('slippage', 0), 0, 100)
        charge = number(config.get('charge', 0), 0, 10000)
        trail = config.get('trail', 'index_st_3m')
        if trail not in TRAILS:
            raise ValueError('Unknown trailing rule')
        events, frames = [], []
        pos, armed, consumed = None, None, False
        realized, costs, exits, wins = 0.0, 0.0, 0, 0

        def event(now, kind, price, qty, reason, pnl=0):
            events.append(dict(time=now.isoformat(), type=kind, side=pos['side'],
                               strike=pos['strike'], price=round(price, 2), lots=qty,
                               pnl=round(pnl, 2), reason=reason))

        def close(now, price, qty, reason, kind='EXIT'):
            nonlocal realized, costs, exits, wins
            fill = max(0.05, price-slip)
            pnl = (fill-pos['entry'])*qty*lot_size
            realized += pnl
            costs += charge
            pos['profit'] += pnl-charge
            event(now, kind, fill, qty, reason, pnl-charge)
            pos['remaining'] -= qty
            if not pos['remaining']:
                exits += 1
                wins += pos['profit'] > 0

        for spot in session:
            now = spot.timestamp+timedelta(minutes=1)
            ns = ([nifty_five.at(now), three['NIFTY'].at(now), one['NIFTY'].at(now)] if rule == 'N2' else
                  [three['NIFTY'].at(now)] if rule == 'N4' else
                  [signals[k].at(now) for signals in (five, three) for k in ('NIFTY', 'BANKNIFTY', 'SENSEX')])
            direction = 'CALL' if all(t == 'UP' for t in ns) else 'PUT' if all(t == 'DOWN' for t in ns) else None
            if direction != armed and 'NEUTRAL' not in ns:
                armed, consumed = direction, False
            exited = False
            if pos:
                held = bars[pos['held']].get(spot.timestamp)
                if held:
                    pos['last'], pos['last_time'] = held.close, now
                    # Use the prior known high for intrabar retrace. Today's bar's
                    # high is accepted only after evaluating its unknown price path.
                    protective = max(pos['stop'], pos['high']-retrace if retrace else 0)
                    if held.low <= protective:
                        close(now, min(held.open, protective), pos['remaining'],
                              'Retrace' if protective > pos['stop'] else 'Cost SL' if pos['partial'] else 'Initial SL')
                    elif target and not pos['partial'] and held.high >= pos['entry']+target:
                        qty = partial or pos['remaining']
                        close(now, pos['entry']+target, qty, 'Partial target' if partial else 'Fixed target', 'PARTIAL' if partial else 'EXIT')
                        if pos['remaining']:
                            pos['partial'] = True
                            if config.get('cost_after_partial', True):
                                pos['stop'] = pos['entry']
                                if held.low <= pos['stop']:
                                    close(now, pos['stop'], pos['remaining'], 'Cost SL (same candle; conservative)')
                    if pos['remaining']:
                        source, _, frame = trail.partition('_st_')
                        signal_map = {'1m': one, '3m': three, '5m': five}[frame]
                        signal_key = (market if source == 'index' else
                                      pos['held'] if source == 'held' else pos['opposite'])
                        adverse = (('DOWN' if pos['side'] == 'CALL' else 'UP')
                                   if source == 'index' else 'DOWN' if source == 'held' else 'UP')
                        reverse = signal_map[signal_key].at(now) == adverse
                        if reverse or now.time() >= time(15, 15):
                            close(now, held.close, pos['remaining'], 'Supertrend reversal' if reverse else 'Session close')
                    pos['high'] = max(pos['high'], held.high)
                    if not pos['remaining']:
                        pos, exited = None, True
                else:
                    warnings.add('Missing held-option candles: stops cannot be reconstructed during gaps; last known prices are used for display.')
            if not pos and not exited and direction and not consumed and now.time() < time(15, 15):
                step = 50 if market == 'NIFTY' else 100
                if rule == 'N4':
                    cs = ps = floor((spot.close+step/2)/step)*step
                else:
                    cs, ps = (ceil(spot.close/step)-1)*step, (floor(spot.close/step)+1)*step
                ck, pk = f'{market}:{cs}:CALL', f'{market}:{ps}:PUT'
                hk, ok = (ck, pk) if direction == 'CALL' else (pk, ck)
                if hk not in bars or ok not in bars or spot.timestamp not in bars[hk] or spot.timestamp not in bars[ok]:
                    warnings.add('Some selected option pairs are missing: affected entry opportunities are skipped.')
                elif one[hk].at(now) == 'UP' and one[ok].at(now) == 'DOWN':
                    entry = bars[hk][spot.timestamp].close+slip
                    pos = dict(side=direction, strike=cs if direction == 'CALL' else ps,
                               held=hk, opposite=ok, entry=entry, remaining=lots,
                               stop=max(.05, entry-stop), high=entry, last=entry,
                               last_time=now, partial=False, profit=-charge)
                    costs += charge
                    consumed = True
                    entry_reason = ('5m direction + 3m arm + index/option 1m confirmation'
                                    if rule == 'N2' else
                                    '5m + 3m arm + 1m option confirmation' if rule == 'S2' else
                                    '3m arm + 1m option confirmation')
                    event(now, 'ENTRY', entry, lots, entry_reason, -charge)
            if pos and spot == session[-1]:
                close(pos['last_time'], pos['last'], pos['remaining'], 'End of available data (last known close)')
                pos = None
            floating = (pos['last']-pos['entry'])*pos['remaining']*lot_size if pos else 0
            frames.append(dict(time=now.isoformat(), arm=direction or 'WAIT',
                               realized=round(realized, 2), charges=round(costs, 2),
                               pnl=round(realized-costs+floating, 2),
                               position=({k: pos[k] for k in ('side', 'strike', 'entry', 'remaining', 'stop', 'high', 'last')} if pos else None),
                               event_count=len(events)))
        results.append(dict(name=str(config.get('name', f'Card {card_no+1}'))[:60],
                            config=config, events=events, frames=frames,
                            summary=dict(pnl=round(realized-costs, 2), charges=round(costs, 2), trades=exits, wins=wins)))
    warnings.add('Research approximation: completed-candle fills, one entry per arm cycle; live re-entry, broker latency, liquidity and account risk gates are not simulated.')
    warnings.add('3m bars are derived from complete 1m groups. Missing warm-up produces no signal. Same-candle SL/target ambiguity uses SL first; retrace uses the previous known high.')
    return dict(date=str(day), market=market, results=results, warnings=sorted(warnings))


class SimulationService:
    """One bounded background job; never holds the live strategy lock."""
    def __init__(self, settings_provider=None):
        self.settings_provider = settings_provider
        self.lock = Lock()
        self.state = {'status': 'idle'}
        self.bundle = None
        self.result = None

    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def start(self, action, payload):
        with self.lock:
            if self.state['status'] == 'running':
                raise ValueError('A simulation job is already running')
            self.state = {'status': 'running', 'message': 'Starting '+action}
        def progress(message):
            with self.lock:
                self.state['message'] = message
        def work():
            try:
                if action == 'load':
                    if not self.settings_provider:
                        raise ValueError('Historical loading is unavailable on this server')
                    bundle = load_day(self.settings_provider(), payload['date'], payload['market'], payload['expiry'], progress)
                    self.bundle, self.result = bundle, None
                elif action == 'upload':
                    validate_bundle(payload)
                    self.bundle, self.result = payload, None
                elif action == 'run':
                    if self.bundle is None:
                        raise ValueError('Load or upload a session first')
                    self.result = replay(self.bundle, payload['cards'], progress)
                else:
                    raise ValueError('Unknown simulation action')
                with self.lock:
                    self.state = dict(status='ready', message='Ready', date=self.bundle['date'],
                                      market=self.bundle['market'], has_result=self.result is not None)
            except Exception as exc:
                # Do not reflect credentials or upstream response bodies to the browser.
                message = str(exc) if isinstance(exc, (ValueError, KeyError)) else 'Historical data request failed; check broker access and session availability.'
                with self.lock:
                    self.state = dict(status='error', message=message[:300])
        Thread(target=work, daemon=True, name='candle-simulation').start()
        return {'ok': True}
