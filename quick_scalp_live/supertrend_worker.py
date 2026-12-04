"""S4: six closed-candle Supertrend entry checks and dual-confirmation exit."""
from datetime import datetime, timedelta
from types import SimpleNamespace

from .indicators import calculate_supertrend
from .ma_worker import IST, MaCrossoverWorker
from .marketdata import IntervalCandleBuilder


class SupertrendWorker(MaCrossoverWorker):
    def __init__(self, settings, *args, **kwargs):
        values = dict(vars(settings))
        values['ma_crossover_enabled'] = getattr(settings, 'supertrend_enabled', True)
        super().__init__(SimpleNamespace(**values), *args, **kwargs)
        self.strategy_id = f"{getattr(settings, 'index_name', 'NIFTY')}_SUPERTREND"
        self.strategy_name = f"{getattr(settings, 'index_name', 'NIFTY')} Supertrend (S4)"
        self.manual_paused = True
        self.candles_30s = {}
        self._builder_30s = IntervalCandleBuilder(30)

    def reset_day(self, trading_date):
        self.candles_30s = {}
        self._builder_30s = IntervalCandleBuilder(30)
        super().reset_day(trading_date)

    def trailing_modes(self):
        return {'OFF', 'SUPERTREND_INVALIDATION'}

    def trade_controls(self):
        controls = super().trade_controls()
        lots = max(0, int(controls.get('trailing_lots', 0)))
        controls['trailing_mode'] = 'SUPERTREND_INVALIDATION' if lots else 'OFF'
        controls['trailing_lots'] = lots
        value = str(controls.get('exit_confirmation_timeframe', '1M')).upper()
        controls['exit_confirmation_timeframe'] = value if value in {'1M', '30S'} else '1M'
        return controls

    def update_trade_controls(self, values):
        timeframe = str(values.get('exit_confirmation_timeframe',
                                   self.trade_controls()['exit_confirmation_timeframe'])).upper()
        if timeframe not in {'1M', '30S'}:
            raise ValueError('Supertrend exit candle must be 1M or 30S')
        ordinary = {key: value for key, value in values.items()
                    if key not in {'exit_confirmation_timeframe', 'trailing_mode'}}
        lots = int(ordinary.get('trailing_lots', self.trade_controls()['trailing_lots']))
        ordinary.update(trailing_mode=('SUPERTREND_INVALIDATION' if lots else 'OFF'),
                        trailing_lots=lots)
        result = super().update_trade_controls(ordinary)
        saved = self.store.load_runtime_settings(
            self.mode, self.strategy_id + '_CONTROLS') or {}
        saved['exit_confirmation_timeframe'] = timeframe
        self.store.save_runtime_settings(
            self.mode, saved, self.strategy_id + '_CONTROLS')
        result['settings'] = {**result.get('settings', {}),
                              'exit_confirmation_timeframe': timeframe}
        return result

    def evaluate_entry(self, now, can_enter, tick=None):
        if not self.prepared or not self.settings.ma_crossover_enabled:
            return
        return super().evaluate_entry(now, can_enter, tick)

    def _signal(self, now=None):
        now = now or datetime.now(IST)
        ids = {'INDEX': self.nifty.security_id}
        if self.call and self.put:
            ids.update(CALL=self.call.security_id, PUT=self.put.security_id)
        one, three = self.signal_histories()
        bars = {
            timeframe: {name: history.get(sec, []) for name, sec in ids.items()}
            for timeframe, history in (('1M', one), ('3M', three))
        }
        available = (len(ids) == 3
                     and all(bars[timeframe].get(name)
                             for timeframe in ('1M', '3M')
                             for name in ('INDEX', 'CALL', 'PUT')))
        one_times = {values[-1].timestamp for values in bars['1M'].values() if values}
        three_times = {values[-1].timestamp for values in bars['3M'].values() if values}
        latest = next(iter(one_times)) if len(one_times) == 1 else None
        close = latest + timedelta(minutes=1) if latest is not None else None
        session = (close.replace(hour=9, minute=15, second=0, microsecond=0)
                   if close is not None else None)
        completed_buckets = (int((close - session).total_seconds() // 180)
                             if close is not None else 0)
        expected_three = (session + timedelta(minutes=3 * (completed_buckets - 1))
                          if completed_buckets > 0 else None)
        valid = bool(available and close is not None
                     and len(three_times) == 1
                     and next(iter(three_times)) == expected_three
                     and 0 <= (now - close).total_seconds() <= 60)
        trends, readings = {}, {}
        for timeframe in ('1M', '3M'):
            for name in ('INDEX', 'CALL', 'PUT'):
                st = calculate_supertrend(bars[timeframe].get(name, []), 10, 1.0)
                trends[f'{name}_{timeframe}'] = st.trend
                readings[f'{name}_{timeframe}'] = {
                    'value': st.supertrend, 'trend': st.trend,
                    'period': 10, 'multiplier': 1.0,
                }
        checks = {
            'CALL': {'INDEX_1M': trends['INDEX_1M'] == 'UP',
                     'INDEX_3M': trends['INDEX_3M'] == 'UP',
                     'CALL_1M': trends['CALL_1M'] == 'UP',
                     'CALL_3M': trends['CALL_3M'] == 'UP',
                     'PUT_1M': trends['PUT_1M'] == 'DOWN',
                     'PUT_3M': trends['PUT_3M'] == 'DOWN'},
            'PUT': {'INDEX_1M': trends['INDEX_1M'] == 'DOWN',
                    'INDEX_3M': trends['INDEX_3M'] == 'DOWN',
                    'PUT_1M': trends['PUT_1M'] == 'UP',
                    'PUT_3M': trends['PUT_3M'] == 'UP',
                    'CALL_1M': trends['CALL_1M'] == 'DOWN',
                    'CALL_3M': trends['CALL_3M'] == 'DOWN'},
        }
        counts = {side: sum(values.values()) for side, values in checks.items()}
        entry_side = next((side for side, count in counts.items()
                           if valid and count == 6), None)
        armed_side = next((side for side, count in counts.items()
                           if valid and count >= 5), None)
        reason = ('WAITING_FOR_FRESH_ALIGNED_COMPLETED_1M_AND_3M_CANDLES'
                  if not valid else 'ENTRY_READY' if entry_side else
                  f"CALL {counts['CALL']}/6; PUT {counts['PUT']}/6")
        return SimpleNamespace(
            checks=checks, counts=counts, values=readings, valid=valid,
            reason=reason, blocking_reason=reason, required_count=6,
            entry_side=entry_side, armed_side=armed_side,
            to_dict=lambda: dict(checks=checks, counts=counts, values=readings,
                                 valid=valid, blocking_reason=reason,
                                 required_count=6, entry_side=entry_side,
                                 armed_side=armed_side))

    def _conditions(self, now=None):
        result = self._signal(now)
        return SimpleNamespace(armed_side=result.armed_side,
                               valid=result.valid,
                               entry_side=result.entry_side,
                               blocking_reason=result.reason)

    def _exit_confirmation(self, histories, timeframe, now):
        position = self.position
        if position is None:
            return False
        plan = position.exit_plan or {}
        trail_lots = min(int(plan.get('trail_remaining', 0)),
                         position.remaining_quantity // self._lot_size(position))
        if trail_lots < 1:
            return False
        index = histories.get(self.nifty.security_id, [])
        option = histories.get(position.security_id, [])
        if not index or not option or index[-1].timestamp != option[-1].timestamp:
            return False
        seconds = 30 if timeframe == '30S' else 60
        closed_at = index[-1].timestamp + timedelta(seconds=seconds)
        if not 0 <= (now - closed_at).total_seconds() <= seconds:
            return False
        index_st = calculate_supertrend(index, 10, 1.0)
        option_st = calculate_supertrend(option, 10, 1.0)
        index_invalid = index_st.trend == ('DOWN' if position.side == 'CALL' else 'UP')
        option_invalid = option_st.trend == 'DOWN'
        if not (index_invalid and option_invalid):
            return False
        stamp = index[-1].timestamp.isoformat()
        if plan.get('last_supertrend_invalid_exit_bar') == stamp:
            return False
        plan['last_supertrend_invalid_exit_bar'] = stamp
        plan['trail_reason'] = f'Index + held option Supertrend invalid ({timeframe})'
        position.exit_plan = plan
        self._plan_sell(trail_lots, 'trail',
                        position.last_price or option[-1].close, now)
        return True

    def on_completed_candle(self, candle, now, can_enter):
        super().on_completed_candle(candle, now, can_enter)
        if (self.position is not None
                and self.position.exit_plan.get('exit_confirmation_timeframe', '1M') == '1M'):
            self._exit_confirmation(self.candles, '1M', now)

    def on_tick(self, tick):
        relevant = {self.nifty.security_id}
        relevant.update(inst.security_id for inst in (self.call, self.put) if inst)
        if tick.security_id in relevant:
            for candle in self._builder_30s.ingest(tick):
                bucket = self.candles_30s.setdefault(candle.security_id, [])
                if not bucket or bucket[-1].timestamp < candle.timestamp:
                    bucket.append(candle)
                    if len(bucket) > 500:
                        del bucket[:-500]
                if (self.position is not None
                        and self.position.exit_plan.get('exit_confirmation_timeframe', '1M') == '30S'):
                    self._exit_confirmation(self.candles_30s, '30S', tick.timestamp)
        super().on_tick(tick)

    def status(self, prices):
        signal = self._signal()
        now = datetime.now(IST)
        ready = (self.prepared and self.settings.ma_crossover_enabled
                 and not self.manual_paused and self.position is None)
        matrix = signal.to_dict()
        controls = self.trade_controls()
        return {
            'strategy_id': self.strategy_id, 'enabled': self.settings.ma_crossover_enabled,
            'mode': self.mode, 'product_type': self.product_type, 'phase': self.phase,
            'state': self.phase, 'message': self.message,
            'position': self.position.to_dict() if self.position else None,
            'realized_pnl': self.realized_pnl, 'manual_paused': self.manual_paused,
            'day_locked': False, 'nifty_spot': prices.get(self.nifty.security_id),
            'contracts': {side: {'symbol': inst.symbol if inst else None,
                                 'strike': inst.strike if inst else None,
                                 'ltp': prices.get(inst.security_id) if inst else None}
                          for side, inst in (('CALL', self.call), ('PUT', self.put))},
            'six_conditions': matrix, 'eight_conditions': matrix,
            'conditions': {'armed_side': signal.armed_side,
                           'entry_side': signal.entry_side if ready else None,
                           'entry_signal_side': signal.entry_side,
                           'blocking_reason': 'PAUSED' if self.manual_paused else signal.reason,
                           'call_confirmations': signal.counts['CALL'],
                           'put_confirmations': signal.counts['PUT']},
            'parameters': {'entry_lots': self.runtime_entry_lots,
                           'exit_lots': self.runtime_exit_lots,
                           'target_points': self.runtime_target_points,
                           'sl_points': self.runtime_sl_points,
                           'exit_confirmation_timeframe': controls['exit_confirmation_timeframe'],
                           'initial_stop': f'Fixed {self.runtime_sl_points:g} points',
                           'trailing_stop': ('Index + held option invalid on completed '
                                             + controls['exit_confirmation_timeframe']),
                           'trailing_lots': controls['trailing_lots'],
                           'partial_exits': False},
        }
