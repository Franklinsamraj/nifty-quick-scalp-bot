"""Approximate N4 replay from Dhan one-minute historical candles."""
from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import json
from math import ceil, floor
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from quick_scalp_live.config import load_settings
from quick_scalp_live.indicators import calculate_supertrend
from quick_scalp_live.marketdata import DhanRestClient, aggregate_1m_to_3m
from quick_scalp_live.models import Instrument
from quick_scalp_live.ma_worker import IST


@dataclass
class Position:
    side: str
    strike: float
    entry_time: datetime
    entry: float
    lots: int
    remaining: int
    stop: float
    partial_target: float
    partial_done: bool = False
    realized: float = 0.0


def trend(candles):
    return calculate_supertrend(candles, 21, 1.0).trend


def replay(day, nifty, option_data, lot_size, lots, target, stop, trail):
    start = datetime.combine(day, time(9, 15), IST)
    end = datetime.combine(day, time(15, 15), IST)
    session = [c for c in nifty if start <= c.timestamp < end]
    three = aggregate_1m_to_3m(nifty)
    option_by_minute = {
        key: {c.timestamp: c for c in candles}
        for key, candles in option_data.items()
    }
    trades, pos = [], None
    arm_trend, arm_epoch, traded_epoch = None, 0, None

    def exit_position(now, price, reason):
        nonlocal pos
        pnl = pos.realized + (price - pos.entry) * pos.remaining * lot_size
        trades.append(dict(side=pos.side, strike=pos.strike,
                           entry_time=pos.entry_time.isoformat(),
                           exit_time=now.isoformat(), entry=pos.entry,
                           exit=price, lots=pos.lots,
                           partial_done=pos.partial_done, pnl=pnl,
                           points_per_initial_lot=pnl / lot_size / pos.lots,
                           reason=reason))
        pos = None

    for spot in session:
        now = spot.timestamp + timedelta(minutes=1)
        completed_three = [c for c in three if c.timestamp + timedelta(minutes=3) <= now]
        if (not completed_three or
                now - (completed_three[-1].timestamp + timedelta(minutes=3)) >= timedelta(minutes=3)):
            continue
        n3 = trend(completed_three)
        if n3 in {'UP', 'DOWN'} and n3 != arm_trend:
            arm_trend, arm_epoch = n3, arm_epoch + 1

        if pos is not None:
            held_key = (pos.strike, pos.side)
            opposite_side = 'PUT' if pos.side == 'CALL' else 'CALL'
            held = option_by_minute.get(held_key, {}).get(spot.timestamp)
            opposite = option_by_minute.get((pos.strike, opposite_side), {}).get(spot.timestamp)
            if held is None:
                continue
            # Conservative ordering for ambiguous OHLC candles: stop first.
            if held.low <= pos.stop:
                exit_position(now, min(held.open, pos.stop), 'Initial SL' if not pos.partial_done else 'Cost SL')
                continue
            if not pos.partial_done and held.high >= pos.partial_target:
                partial_lots = ceil(pos.lots / 2)
                pos.realized += (pos.partial_target - pos.entry) * partial_lots * lot_size
                pos.remaining -= partial_lots
                pos.partial_done = True
                pos.stop = pos.entry
                if held.low <= pos.stop:
                    exit_position(now, pos.stop, 'Cost SL (same candle; conservative)')
                    continue
            held_hist = [c for c in option_data[held_key] if c.timestamp <= spot.timestamp]
            opposite_hist = ([c for c in option_data[(pos.strike, opposite_side)]
                              if c.timestamp <= spot.timestamp] if opposite else [])
            held_red = trend(held_hist) == 'DOWN'
            opposite_green = bool(opposite_hist and trend(opposite_hist) == 'UP')
            nifty_reversed = n3 == ('DOWN' if pos.side == 'CALL' else 'UP')
            exit_reason = None
            if trail in {'held_or_opposite', 'held_opposite_nifty3'} and opposite_green:
                exit_reason = 'Opposite strike 1m green'
            if held_red:
                exit_reason = exit_reason or 'Held strike 1m red'
            if trail == 'held_opposite_nifty3' and nifty_reversed:
                exit_reason = exit_reason or 'Nifty 3m reversal'
            if exit_reason:
                exit_position(now, held.close, exit_reason)
                continue
            if now.time() >= time(15, 15):
                exit_position(now, held.close, 'Mandatory exit')
            continue

        if now.time() >= time(15, 15) or arm_epoch == traded_epoch:
            continue
        side = 'CALL' if n3 == 'UP' else 'PUT' if n3 == 'DOWN' else None
        if side is None:
            continue
        step = 50
        strike = floor((spot.close + step / 2) / step) * step
        call = option_by_minute.get((strike, 'CALL'), {}).get(spot.timestamp)
        put = option_by_minute.get((strike, 'PUT'), {}).get(spot.timestamp)
        if call is None or put is None:
            continue
        call_hist = [c for c in option_data[(strike, 'CALL')] if c.timestamp <= spot.timestamp]
        put_hist = [c for c in option_data[(strike, 'PUT')] if c.timestamp <= spot.timestamp]
        selected_green = trend(call_hist if side == 'CALL' else put_hist) == 'UP'
        opposite_red = trend(put_hist if side == 'CALL' else call_hist) == 'DOWN'
        if not selected_green or not opposite_red:
            continue
        selected = call if side == 'CALL' else put
        pos = Position(side, strike, now, selected.close, lots, lots,
                       max(0.05, selected.close-stop), selected.close+target)
        traded_epoch = arm_epoch

    if pos is not None:
        held = option_by_minute[(pos.strike, pos.side)]
        final = max((c for c in held.values() if c.timestamp < end), key=lambda c: c.timestamp)
        exit_position(end, final.close, 'Session data end')
    return trades


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', default='config.yaml')
    parser.add_argument('--date', default=datetime.now(IST).date().isoformat())
    parser.add_argument('--output', default='artifacts/n4-backtest')
    args = parser.parse_args()
    day = date.fromisoformat(args.date)
    settings = load_settings(args.config)
    rest = DhanRestClient(settings.client_id, settings.access_token,
                          settings.api_base_url, settings.request_timeout)
    history_start = datetime.combine(day-timedelta(days=7), time(9, 15), IST)
    session_end = datetime.combine(day, time(15, 30), IST)
    nifty_inst = Instrument(settings.ma_crossover_nifty_security_id,
                            settings.ma_crossover_nifty_exchange_segment,
                            'INDEX', 'NIFTY')
    nifty = rest.intraday(nifty_inst, history_start, session_end)
    session = [c for c in nifty if c.timestamp.date() == day]
    if not session:
        raise SystemExit(f'No Nifty candles returned for {day}')
    strikes = sorted({floor((c.close+25)/50)*50 for c in session})
    expiries = [value for value in rest.expiries(
        nifty_inst.security_id, nifty_inst.exchange_segment) if value >= day]
    if not expiries:
        raise SystemExit('No active expiry returned')
    expiry = expiries[0]
    ids, contracts = set(), {}
    for strike in strikes:
        call_id, put_id = rest.option_security_ids(
            expiry, strike, strike, nifty_inst.security_id,
            nifty_inst.exchange_segment)
        contracts[(strike, 'CALL')] = call_id
        contracts[(strike, 'PUT')] = put_id
        ids.update((call_id, put_id))
    metadata = rest.instrument_metadata(ids, settings.option_exchange_segment)
    option_data, lot_sizes = {}, []
    for (strike, side), security_id in contracts.items():
        meta = metadata[security_id]
        inst = Instrument(security_id, settings.option_exchange_segment,
                          settings.option_instrument_type, meta['symbol'], strike,
                          side, expiry, meta['lot_size'], meta['tick_size'])
        option_data[(strike, side)] = rest.intraday(inst, history_start, session_end)
        lot_sizes.append(meta['lot_size'])
    lot_size = int(lot_sizes[0])
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    summaries, all_rows = [], []
    for lots in (2, 3):
        for target in (8, 10, 12):
            for stop in (8, 10, 12):
                for trail in ('held_only', 'held_or_opposite', 'held_opposite_nifty3'):
                    trades = replay(day, nifty, option_data, lot_size, lots,
                                    target, stop, trail)
                    pnl = sum(row['pnl'] for row in trades)
                    summaries.append(dict(lots=lots, target=target, stop=stop,
                                          trail=trail, trades=len(trades), pnl=pnl,
                                          wins=sum(row['pnl'] > 0 for row in trades),
                                          losses=sum(row['pnl'] < 0 for row in trades)))
                    if (lots, target, stop, trail) == (2, 10, 10, 'held_opposite_nifty3'):
                        all_rows = trades
    summaries.sort(key=lambda row: row['pnl'], reverse=True)
    (output / f'{day}-summary.json').write_text(
        json.dumps(summaries, indent=2), encoding='utf-8')
    with (output / f'{day}-default-trades.csv').open('w', newline='', encoding='utf-8') as handle:
        writer = csv.DictWriter(handle, fieldnames=(list(all_rows[0]) if all_rows else
                                ['side', 'strike', 'entry_time', 'exit_time', 'entry',
                                 'exit', 'lots', 'partial_done', 'pnl',
                                 'points_per_initial_lot', 'reason']))
        writer.writeheader(); writer.writerows(all_rows)
    print(json.dumps({'date': str(day), 'expiry': str(expiry),
                      'strikes': strikes, 'lot_size': lot_size,
                      'default': next(row for row in summaries if
                                      (row['lots'], row['target'], row['stop'], row['trail']) ==
                                      (2, 10, 10, 'held_opposite_nifty3')),
                      'best_five': summaries[:5], 'default_trades': all_rows,
                      'output': str(output)}, indent=2))


if __name__ == '__main__':
    main()
