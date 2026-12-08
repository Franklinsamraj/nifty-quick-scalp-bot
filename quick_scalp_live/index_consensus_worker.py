"""Cross-index, completed 3m Supertrend (21, 1) option entries."""
import time
from datetime import datetime, timedelta
from math import ceil, floor
from types import SimpleNamespace

from .indicators import calculate_supertrend
from . import profit_lock, tick_age
from .ma_worker import IST, MaCrossoverWorker
from .broker import PositionSyncPending, round_to_tick
from .models import Candle, EntrySignal, Fill, Side, Tick
from uuid import uuid4
from .models import Instrument
from .trade_controls import integer, nonnegative, positive
from .marketdata import DhanRestClient, aggregate_1m_to_3m, aggregate_1m_to_5m, aggregate_1m_to_15m
from . import exit_ladder

# The next strike pair, prepared while a trade is open (see _maintain_prewarmed_pair).
PREWARM_RESUBMIT_SECONDS = 10   # at most one new pair fetch per this many seconds in a trade
PREWARM_HISTORY_SECONDS = 20    # how often the prepared pair's candles are re-read
PREWARM_QUIET_SECONDS = 15      # no re-reads in the first seconds after a minute close
PAIR_CACHE_MAX_LAG_MINUTES = 2  # cached candles this recent are used instead of a REST fetch


class IndexConsensusWorker(MaCrossoverWorker):
    SIMPLE_ST_EXIT_RULES = {
        *(f'{source}_ST_{minutes}M' for source in ('INDEX', 'HELD', 'OPPOSITE')
          for minutes in (1, 3, 5))}
    EXIT_RULES = {'NIFTY_TWO_OF_THREE_1M', 'PRIMARY_INDEX_3M',
                  'TWO_INDICES', 'ANY_INDEX', 'HELD_OPTION'}
    PARTIAL_ST_RULES = {'OFF', *(f'{source}_ST_{minutes}M'
                                  for source in ('INDEX', 'HELD')
                                  for minutes in (1, 3, 5))}
    def __init__(self, settings, *args, strategy_id=None, **kwargs):
        values = dict(vars(settings))
        values.setdefault('index_name', 'NIFTY')
        values['ma_crossover_enabled'] = True
        super().__init__(SimpleNamespace(**values), *args, **kwargs)
        # Deployed instances pass a unique id ending in _INDEX_CONSENSUS.
        self.strategy_id = strategy_id or f'{getattr(settings, "index_name", "NIFTY")}_INDEX_CONSENSUS'
        self.strategy_name = f'{getattr(settings, "index_name", "NIFTY")} Three-Index Supertrend'
        self.manual_paused = True
        self.indices = {
            'NIFTY': Instrument('13', 'IDX_I', 'INDEX', 'NIFTY'),
            'SENSEX': Instrument(getattr(settings, 'sensex_security_id', '51'), 'IDX_I', 'INDEX', 'SENSEX'),
            'BANKNIFTY': Instrument('25', 'IDX_I', 'INDEX', 'BANK NIFTY'),
        }
        self.indices[getattr(settings, "index_name", "NIFTY")] = self.nifty
        self._quotes = {}
        self._running_index_candles = {}
        self._rest = None
        self.subscribe = lambda instruments: None

    def trade_controls(self):
        saved = self.store.load_runtime_settings(self.mode, self.strategy_id + '_CONTROLS') or {}
        default_rule = ('NIFTY_TWO_OF_THREE_1M'
                        if self.settings.index_name == 'NIFTY'
                        else 'PRIMARY_INDEX_3M')
        exit_rule = saved.get('exit_rule', default_rule)
        if not saved.get('exit_rule_version') and exit_rule == 'TWO_INDICES':
            exit_rule = default_rule
        if int(saved.get('exit_rule_version') or 0) < 3 and exit_rule == 'PRIMARY_INDEX_3M':
            exit_rule = default_rule
        return dict(entry_lots=saved.get('entry_lots', 1),
                    target_points=saved.get('target_points', 0),
                    sl_points=saved.get('sl_points', 0),
                    exit_rule=exit_rule,
                    trailing_mode='OFF', trailing_lots=0,
                    partial_exit_lots=saved.get('partial_exit_lots', 0),
                    partial_exit_price=saved.get('partial_exit_price', 0),
                    partial_exit_rule=saved.get('partial_exit_rule', 'OFF'),
                    retrace_points=saved.get('retrace_points', 0), retrace_percent=saved.get('retrace_percent', 0),
                    target_percent=saved.get('target_percent', 0),
                    exit_ladder=list(saved.get('exit_ladder') or []))

    def update_trade_controls(self, values):
        current = self.trade_controls()
        for sizing_key in ('funds_percent', 'strike_offset',
                           'call_strike_offset', 'put_strike_offset'):
            if sizing_key in current and sizing_key in values:
                current[sizing_key] = values[sizing_key]
        rule = str(values.get('exit_rule', current['exit_rule'])).upper()
        if rule not in self.EXIT_RULES:
            raise ValueError('Invalid Supertrend exit rule')
        current['exit_rule'] = rule
        current['exit_rule_version'] = 3
        current['entry_lots'] = integer(values.get('entry_lots', current['entry_lots']), 'Entry lots', 1)
        if nonnegative(values.get('retrace_percent', current['retrace_percent']), 'Retrace percent') not in (0, 10, 20):
            raise ValueError('Select fixed points, 10%, or 20% retrace')
        for key in ('target_points', 'sl_points', 'retrace_points', 'retrace_percent', 'partial_exit_price'):
            current[key] = nonnegative(values.get(key, current[key]) or 0, key)
        current['partial_exit_lots'] = integer(
            values.get('partial_exit_lots', current['partial_exit_lots']), 'Partial exit lots')
        partial_rule = str(values.get('partial_exit_rule', current.get('partial_exit_rule', 'OFF'))).upper()
        if partial_rule not in self.PARTIAL_ST_RULES:
            raise ValueError('Invalid partial Supertrend rule')
        current['partial_exit_rule'] = partial_rule
        current['target_percent'] = nonnegative(
            values.get('target_percent', current.get('target_percent', 0)) or 0, 'Target percent')
        if current['target_percent'] > 1000:
            raise ValueError('Target percent must be 0-1000')
        current['exit_ladder'] = exit_ladder.normalize(
            values.get('exit_ladder', current.get('exit_ladder', [])))
        if current['exit_ladder'] and current['partial_exit_lots']:
            raise ValueError('Use either the exit ladder or the single partial exit, not both')
        if current['partial_exit_lots']:
            if not current.get('funds_percent') and current['partial_exit_lots'] >= current['entry_lots']:
                raise ValueError('Partial exit lots must leave at least one lot open')
            if current['partial_exit_price'] <= 0 and partial_rule == 'OFF':
                raise ValueError('Set partial target points or a partial Supertrend reversal')
        self.store.save_runtime_settings(self.mode, current, self.strategy_id + '_CONTROLS')
        self.load_trade_controls()
        if self.position and getattr(self, 'reentry_reconciles_configured_lots', False):
            quote = self._quotes.get(self.position.security_id)
            self._reconcile_configured_entry_lots(
                quote.timestamp if quote else datetime.now(IST))
        return {'ok': True, 'message': 'Saved for next entry', 'settings': current}

    update_runtime_settings = update_trade_controls

    def load_trade_controls(self):
        controls = self.trade_controls()
        self.runtime_entry_lots = self.runtime_exit_lots = controls['entry_lots']
        self.runtime_target_points = controls['target_points']
        self.runtime_sl_points = controls['sl_points']

    def reset_day(self, trading_date):
        super().reset_day(trading_date)
        self._quotes = {}
        self._running_index_candles = {}
        self._drop_prewarm()
        self.load_trade_controls()
        self._normalize_open_partial_target()

    def _normalize_open_partial_target(self):
        """Migrate open-position partial inputs that were saved as prices as points."""
        position = self.position
        if position is None:
            return False
        plan = position.exit_plan
        points = float(plan.get('partial_target_points') or 0)
        target = float(plan.get('partial_exit_price') or 0)
        # The open-position UI historically posted a field named `price`, while
        # this method treated it as points.  A value above entry is unambiguously
        # an absolute option price for this UI (for example entry 175.60, price
        # 197), and the old calculation stored 372.60.
        if (int(plan.get('partial_exit_lots') or 0) > 0
                and points > position.entry_price
                and abs(target - (position.entry_price + points)) <= position.tick_size + 1e-9):
            absolute = round_to_tick(points, position.tick_size, 'up')
            plan['partial_target_points'] = max(0, absolute - position.entry_price)
            plan['partial_exit_price'] = absolute
            plan['partial_result'] = None
            self.save_day()
            return True
        return False

    def _selected_strikes(self, spot):
        step = self.settings.strike_step
        # Strictly below/above spot, including when spot is an exact strike.
        return (ceil(spot / step) - 1) * step, (floor(spot / step) + 1) * step

    def _contracts(self, rest, spot, now, strikes=None):
        return super()._contracts(rest, spot, now, self._selected_strikes(spot))

    def prepare(self, now, rest, started_at):
        self._rest = rest
        instruments = super().prepare(now, rest, started_at)
        self.prepared = False
        self.backfill_indices(now, rest)
        self.prepared = True
        return instruments + list(self.indices.values())

    def backfill_indices(self, now, rest):
        start = now.replace(hour=9, minute=15, second=0, microsecond=0) - timedelta(days=7)
        for inst in self.indices.values():
            self.candles[inst.security_id] = [c for c in self._finalized_history(inst, start, now, require_current=True)
                                             if c.timestamp < now.replace(second=0, microsecond=0)]

    def check_dynamic_strike_switch(self, spot, now, rest, add):
        if not self.prepared or not self.call or not self.put:
            return False
        if self.position:
            # Strikes stay frozen while a trade is open, but the pair the market has
            # moved to is fetched now, so the re-entry after this exit need not wait.
            try:
                self._maintain_prewarmed_pair(now, rest, add)
            except Exception as exc:     # never disturb the open trade's tick handling
                self._prewarm_error(str(exc))
            return False
        pending = getattr(self, '_strike_refresh_future', None)
        if pending is not None:
            if not pending.done():
                return False
            self._strike_refresh_future = None
            try:
                call, put, histories = pending.result()
            except Exception as exc:
                self.store.event('WARNING', 'STRIKE_REFRESH_FAILED',
                                 strategy_id=self.strategy_id, error=str(exc))
                return False
            controls = self.trade_controls()
            offsets = (controls.get('call_strike_offset'), controls.get('put_strike_offset'))
            if offsets != getattr(self, '_strike_refresh_offsets', offsets):
                self._force_strike_refresh = True
                return False
            self.candles.update(histories)
            self.call, self.put = call, put
            self._force_strike_refresh = False
            add([call, put])
            return True
        target = self._strike_target(now)
        if target is None:
            return False
        (call_strike, put_strike), reference = target
        if self.call.strike == call_strike and self.put.strike == put_strike:
            self._force_strike_refresh = False
            self._drop_prewarm()
            return False
        if self._swap_to_prewarmed(call_strike, put_strike, now, add):
            return True
        controls = self.trade_controls()
        offsets = (controls.get('call_strike_offset'), controls.get('put_strike_offset'))
        executor = getattr(self, 'history_executor', None)
        prewarm = getattr(self, '_prewarm_future', None)
        if (executor is not None and prewarm is not None
                and getattr(self, '_prewarm_future_key', None) == self._prewarm_key(call_strike, put_strike)):
            # The trade closed while this pair was still being fetched: wait for that
            # fetch instead of starting the same one again.
            self._prewarm_future = None
            self._strike_refresh_offsets = offsets
            self._strike_refresh_future = prewarm
            return False
        self._drop_prewarm()
        resolve = lambda: self._resolve_pair(rest, reference, now, call_strike, put_strike)
        if executor is not None:
            self._strike_refresh_offsets = offsets
            self._strike_refresh_future = executor.submit(resolve)
            return False
        call, put, histories = resolve()
        self.candles.update(histories)
        self.call, self.put = call, put
        self._force_strike_refresh = False
        add([self.call, self.put])
        return True

    def _strike_target(self, now):
        """((call_strike, put_strike), reference) the monitored pair should be on now,
        or None to keep the current pair."""
        # Once index alignment arms an entry, retain the option pair so its
        # completed 1m confirmation cannot be reset by a boundary wobble.
        force = bool(getattr(self, '_force_strike_refresh', False))
        if (getattr(self, 'lock_strikes_while_armed', True)
                and not force and self._signal(now).entry_side):
            return None
        quote = self._quotes.get(self.nifty.security_id) if force else None
        if quote and 0 <= (now - quote.timestamp).total_seconds() <= 10:
            reference = quote.price
        else:
            bars = self.candles.get(self.nifty.security_id, [])
            if not bars:
                return None
            confirmed = bars[-1]
            age = (now - confirmed.timestamp - timedelta(minutes=1)).total_seconds()
            if not 0 <= age < 120:
                return None
            reference = confirmed.close
        # A new pair is accepted only when both sides of a +/-10 point band
        # select that same pair. This works for ITM offsets and ATM selectors.
        lower = self._selected_strikes(reference - 10)
        upper = self._selected_strikes(reference + 10)
        if not force and lower != upper:
            return None
        return self._selected_strikes(reference), reference

    def _resolve_pair(self, rest, reference, now, call_strike, put_strike):
        """Contracts and 1m history for a strike pair (runs on the history executor)."""
        call, put = super(IndexConsensusWorker, self)._contracts(
            rest, reference, now, (call_strike, put_strike))
        start = now.replace(hour=9, minute=15, second=0, microsecond=0) - timedelta(days=7)
        minute = now.replace(second=0, microsecond=0)
        histories = {inst.security_id: [c for c in self._pair_history(rest, inst, start, now)
                                        if c.timestamp < minute]
                     for inst in (call, put)}
        return call, put, histories

    @staticmethod
    def _pair_history(rest, instrument, start, now):
        """A contract's 1m history: the shared candle cache when it already holds it
        (a strike this or another deployment watched recently), else a REST fetch."""
        cached = getattr(rest, 'cached_intraday', None)
        if cached is not None and getattr(rest, '_history_service', None) is not None:
            try:
                bars = list(cached(instrument, start, now))
            except Exception:
                bars = []
            recent = now.replace(second=0, microsecond=0) - timedelta(minutes=PAIR_CACHE_MAX_LAG_MINUTES)
            if bars and bars[-1].timestamp >= recent:
                return bars
        return rest.intraday(instrument, start, now)

    # ------------------------------------------------- next pair, ready before the exit
    def _prewarm_key(self, call_strike, put_strike):
        return (call_strike, put_strike, self.expiry)

    def _drop_prewarm(self):
        self._prewarm = None
        self._prewarm_future = None
        self._prewarm_future_key = None

    def _prewarm_error(self, error):
        if getattr(self, '_prewarm_last_error', None) != error:
            self._prewarm_last_error = error
            self.store.event('WARNING', 'STRIKE_PREWARM_FAILED',
                             strategy_id=self.strategy_id, error=error)

    def prewarmed_instruments(self):
        prewarm = getattr(self, '_prewarm', None)
        return [prewarm['call'], prewarm['put']] if prewarm else []

    def extra_market_instruments(self):
        """The prepared next pair stays subscribed so it has fresh quotes at the swap."""
        return self.prewarmed_instruments()

    def _maintain_prewarmed_pair(self, now, rest, add):
        if getattr(self, '_strike_refresh_future', None) is not None:
            return
        future = getattr(self, '_prewarm_future', None)
        if future is not None:
            if not future.done():
                return
            key = self._prewarm_future_key
            self._prewarm_future = self._prewarm_future_key = None
            try:
                call, put, histories = future.result()
            except Exception as exc:
                self._prewarm_error(str(exc))
                return
            self._prewarm = dict(key=key, call=call, put=put, histories=histories,
                                 checked=time.monotonic())
            add([call, put])
            return
        target = self._strike_target(now)
        if target is None:
            return
        (call_strike, put_strike), reference = target
        if self.call.strike == call_strike and self.put.strike == put_strike:
            return
        key = self._prewarm_key(call_strike, put_strike)
        prewarm = getattr(self, '_prewarm', None)
        if prewarm and prewarm['key'] == key:
            self._refresh_prewarm_histories(now, prewarm)
            return
        executor = getattr(self, 'history_executor', None)
        if executor is None:
            return        # no background pool: never fetch on the tick thread during a trade
        if now.second < PREWARM_QUIET_SECONDS:
            return        # the open trade's exit checks fetch candles just after the close
        mono = time.monotonic()
        if mono - getattr(self, '_prewarm_submitted', float('-inf')) < PREWARM_RESUBMIT_SECONDS:
            return        # spot is crossing strikes quickly: do not chase every pair
        self._prewarm_submitted = mono
        self._prewarm_future_key = key
        self._prewarm_future = executor.submit(
            self._resolve_pair, rest, reference, now, call_strike, put_strike)

    def _refresh_prewarm_histories(self, now, prewarm):
        """Keep the prepared pair's candles current through the shared candle cache.
        Reads never wait for HTTP; they are kept out of the seconds after a minute
        close, when the index and held-option candles are being fetched."""
        if now.second < PREWARM_QUIET_SECONDS:
            return
        mono = time.monotonic()
        if mono - prewarm['checked'] < PREWARM_HISTORY_SECONDS:
            return
        prewarm['checked'] = mono
        self._read_prewarm_histories(now, prewarm)

    def _read_prewarm_histories(self, now, prewarm):
        if getattr(self._rest, '_history_service', None) is None:
            return
        start = now.replace(hour=9, minute=15, second=0, microsecond=0) - timedelta(days=7)
        minute = now.replace(second=0, microsecond=0)
        for inst in (prewarm['call'], prewarm['put']):
            try:
                bars = [bar for bar in self._finalized_history(inst, start, now)
                        if bar.timestamp < minute]
            except Exception:
                continue
            if bars:
                prewarm['histories'][inst.security_id] = bars

    def _swap_to_prewarmed(self, call_strike, put_strike, now, add):
        """Switch to the pair prepared during the last trade, without a fetch."""
        prewarm = getattr(self, '_prewarm', None)
        if not prewarm or prewarm['key'] != self._prewarm_key(call_strike, put_strike):
            return False
        self._prewarm = None
        self._read_prewarm_histories(now, prewarm)
        self.candles.update(prewarm['histories'])
        self.call, self.put = prewarm['call'], prewarm['put']
        self._force_strike_refresh = False
        self._last_finalized_option_refresh = None
        add([self.call, self.put])
        self.store.event('INFO', 'STRIKE_SWITCH_PREWARMED', strategy_id=self.strategy_id,
                         call_strike=call_strike, put_strike=put_strike)
        return True

    def _finalized_history(self, instrument, start, now, *, require_current=False):
        cached = getattr(self._rest, 'cached_intraday', None)
        if cached is not None:
            return cached(instrument, start, now, require_current=require_current)
        return self._rest.intraday(instrument, start, now)

    def _entry_index_names(self):
        # All three completed 3m index signals must align before either option
        # pair can provide the fresh 1m entry confirmation.
        return tuple(self.indices)

    def _signal(self, now=None, *, include_running=False, timeframe_minutes=None, names=None):
        now = now or datetime.now(IST)
        self._refresh_finalized_index_histories(now)
        timeframe_minutes = timeframe_minutes or getattr(self, 'entry_timeframe_minutes', 3)
        if names is None:
            names = self._entry_index_names() if timeframe_minutes in (3, 5) else tuple(self.indices)
        names = tuple(names)
        bars = {name: self.candles.get(self.indices[name].security_id, []) for name in names}
        if getattr(self, 'entry_current_day_only', False):
            entry_day = now.astimezone(IST).date()
            bars = {name: [bar for bar in history
                           if bar.timestamp.astimezone(IST).date() == entry_day]
                    for name, history in bars.items()}
        if include_running and timeframe_minutes == 1:
            running = {name: self._running_index_candles.get(inst.security_id)
                       for name, inst in self.indices.items()}
            current_minute = now.replace(second=0, microsecond=0)
            fresh = all(candle and candle.timestamp == current_minute
                        and (quote := self._quotes.get(self.indices[name].security_id))
                        and 0 <= (now - quote.timestamp).total_seconds() <= 10
                        for name, candle in running.items())
            if fresh:
                bars = {name: [*bars[name], running[name]] for name in bars}
        if timeframe_minutes in (3, 5):
            source_key = tuple((name, id(history), len(history),
                                id(history[-1]) if history else None)
                               for name, history in bars.items())
            cache = getattr(self, '_aggregated_index_cache', {})
            cached = cache.get(timeframe_minutes)
            if cached is None or cached[0] != source_key:
                aggregate = aggregate_1m_to_3m if timeframe_minutes == 3 else aggregate_1m_to_5m
                cached = (source_key, {name: aggregate(history) for name, history in bars.items()})
                cache[timeframe_minutes] = cached
                self._aggregated_index_cache = cache
            bars = cached[1]
        times = {history[-1].timestamp for history in bars.values() if history}
        valid = bool(all(bars.values()) and len(times) == 1)
        if valid:
            if include_running and timeframe_minutes == 1:
                valid = fresh and next(iter(times)) == now.replace(second=0, microsecond=0)
            else:
                closed = next(iter(times)) + timedelta(minutes=timeframe_minutes)
                valid = 0 <= (now - closed).total_seconds() < 60 * timeframe_minutes
        fingerprint = tuple((name, id(history), len(history), id(history[-1]) if history else None)
                            for name, history in bars.items())
        if include_running and timeframe_minutes == 1:
            readings = {name: calculate_supertrend(history, 21, 1.0)
                        for name, history in bars.items()}
        else:
            # One slot per timeframe: NiftyST/SensexST ask for 5m then 3m, which
            # used to evict each other so the Supertrends were recomputed every call.
            cache = self.__dict__.setdefault('_readings_cache', {})
            entry = cache.get(timeframe_minutes)
            if entry is None or entry[0] != fingerprint:
                # Keep `bars` referenced so the ids in the fingerprint stay unique.
                entry = (fingerprint,
                         {name: calculate_supertrend(history, 21, 1.0)
                          for name, history in bars.items()}, bars)
                cache[timeframe_minutes] = entry
            readings = entry[1]
        valid = valid and all(value.trend in {'UP', 'DOWN'} for value in readings.values())
        checks = {side: {name: value.trend == direction for name, value in readings.items()}
                  for side, direction in (('CALL', 'UP'), ('PUT', 'DOWN'))}
        counts = {side: sum(row.values()) for side, row in checks.items()}
        required = len(names)
        side = next((side for side, count in counts.items() if valid and count == required), None)
        waiting = f'WAITING_FOR_FRESH_ALIGNED_COMPLETED_{timeframe_minutes}M_CANDLES'
        reason = (waiting if not valid else
                  'ENTRY_READY' if side else 'WAITING_FOR_REQUIRED_INDICES')
        return SimpleNamespace(valid=valid, entry_side=side, armed_side=side,
                               blocking_reason=reason, counts=counts, checks=checks,
                               required_count=required, timeframe_minutes=timeframe_minutes,
                               values={name: dict(trend=value.trend, value=value.supertrend,
                                                  period=21, multiplier=1,
                                                  candle_start=(bars[name][-1].timestamp.isoformat() if bars[name] else None),
                                                  candle_close=(bars[name][-1].close if bars[name] else None),
                                                  closed_at=((bars[name][-1].timestamp + timedelta(minutes=timeframe_minutes)).isoformat() if bars[name] else None))
                                       for name, value in readings.items()})

    def _refresh_finalized_index_histories(self, now):
        """Reconcile live-built index minutes with Dhan's finalized candles.

        Websocket ticks can miss or straddle the minute boundary.  Entries and
        dashboard arms must therefore use the same finalized source as exits.
        """
        if self.mode != 'live' or not isinstance(self._rest, DhanRestClient):
            return
        last = getattr(self, '_last_finalized_index_refresh', None)
        if last and 0 <= (now-last).total_seconds() < 5:
            return
        self._last_finalized_index_refresh = now
        start = now.replace(hour=9, minute=15, second=0, microsecond=0) - timedelta(days=7)
        current_minute = now.replace(second=0, microsecond=0)
        changed = False
        for instrument in self.indices.values():
            try:
                history = [bar for bar in self._finalized_history(instrument, start, now)
                           if bar.timestamp < current_minute]
            except Exception as exc:
                self.store.event('WARNING', 'INDEX_FINAL_CANDLE_REFRESH_FAILED',
                                 strategy_id=self.strategy_id,
                                 security_id=instrument.security_id, error=str(exc))
                continue
            # Keep the existing list object when nothing changed so the
            # id()-keyed aggregate/Supertrend caches survive the 5 s refresh.
            if history and self.candles.get(instrument.security_id) != history:
                self.candles[instrument.security_id] = history
                changed = True
        if changed:
            self._readings_cache = {}

    _conditions = _signal

    def evaluate_entry(self, now, can_enter, tick=None, *, reversal_side=None):
        try:
            return self._evaluate_entry(now, can_enter, tick, reversal_side=reversal_side)
        finally:
            if getattr(self, 'decision_trace_enabled', False):
                marker = (now.replace(second=0, microsecond=0), self.entry_gate_reason,
                          self.call.security_id if self.call else None,
                          self.put.security_id if self.put else None)
                if marker != getattr(self, '_last_decision_trace', None):
                    self._last_decision_trace = marker
                    self.store.event('INFO', 'ENTRY_DECISION', strategy_id=self.strategy_id,
                                     evaluated_at=now.isoformat(), reason=self.entry_gate_reason,
                                     call_security_id=marker[2], put_security_id=marker[3],
                                     checks=getattr(self, '_entry_decision_checks', {}))

    def _evaluate_entry(self, now, can_enter, tick=None, *, reversal_side=None):
        if not self.prepared or self.position or self.manual_paused:
            return
        if getattr(self, '_strike_refresh_future', None) is not None:
            self.entry_gate_reason = 'WAITING_FOR_CONTRACT_REFRESH'
            return
        if not self._entry_time_allowed(now):
            start = getattr(self, 'entry_window_start', self.settings.entry_start)
            end = getattr(self, 'entry_window_end',
                          self.settings.ma_crossover_mandatory_exit_time)
            self.entry_gate_reason = (
                f'WAITING_FOR_ENTRY_WINDOW_{start:%H_%M}'
                if now.time() < start else f'ENTRY_WINDOW_CLOSED_{end:%H_%M}')
            return
        signal = self._signal(now, include_running=bool(getattr(self, '_entering_reentry', False)))
        self.entry_gate_reason = signal.blocking_reason
        cycle_allowed = self.cycle_allows_entry(signal.entry_side, signal.valid)
        if not signal.entry_side:
            return
        if reversal_side is not None and signal.entry_side != reversal_side:
            return
        # Refresh against a current index quote before selecting an option tick.
        spot = self._quotes.get(self.nifty.security_id)
        if not spot or not 0 <= (now - spot.timestamp).total_seconds() <= 10:
            spot = self._refresh_stale_index_quote(now, spot)
        if not spot or not 0 <= (now - spot.timestamp).total_seconds() <= 10:
            self.entry_gate_reason = 'WAITING_FOR_INDEX_QUOTE'
            return
        if self._rest:
            self.check_dynamic_strike_switch(spot.price, now, self._rest, self.subscribe)
            self._refresh_finalized_option_histories(now)
        selected = self.call if signal.entry_side == 'CALL' else self.put
        quote = self._quotes.get(selected.security_id) if selected else None
        if not quote or not 0 <= (now - quote.timestamp).total_seconds() <= 10:
            self.entry_gate_reason = 'WAITING_FOR_ATM_OPTION_QUOTE'
            return
        # Completed 3m index alignment arms a side. Entry then requires the
        # selected option's completed 1m Supertrend to be green and the
        # opposite option's completed 1m Supertrend to be red.
        opposite = self.put if signal.entry_side == 'CALL' else self.call
        selected_bars = self.candles.get(selected.security_id, [])
        opposite_bars = self.candles.get(opposite.security_id, []) if opposite else []
        option_bars = (selected_bars, opposite_bars)
        if (not all(option_bars)
                or selected_bars[-1].timestamp != opposite_bars[-1].timestamp
                or not all(self._option_entry_bar_usable(now, bars)
                           for bars in option_bars)):
            self.entry_gate_reason = 'WAITING_FOR_FRESH_OPTION_SUPERTREND'
            return
        selected_trend = self._option_entry_trend(selected.security_id)
        opposite_trend = self._option_entry_trend(opposite.security_id)
        self._entry_decision_checks = dict(index_checks=getattr(signal, 'checks', {}),
                                          selected_option=selected_trend,
                                          opposite_option=opposite_trend,
                                          quote_timestamp=quote.timestamp.isoformat(),
                                          selected_candle=selected_bars[-1].timestamp.isoformat(),
                                          opposite_candle=opposite_bars[-1].timestamp.isoformat())
        pair_ready = selected_trend == 'UP' and opposite_trend == 'DOWN'
        # The 3m gate only arms direction. A valid completed 1m break and
        # subsequent restoration of the same option pair is a fresh signal.
        # Observe this before enforcing the filled-cycle lock; otherwise a
        # locked cycle can never see its option confirmation reset.
        if selected_trend in {'UP', 'DOWN'} and opposite_trend in {'UP', 'DOWN'}:
            state = self._entry_cycle()
            pair = [signal.entry_side, selected.security_id, opposite.security_id]
            stamp = selected_bars[-1].timestamp.isoformat()
            if not pair_ready:
                if state.get('option_reset_pair') != pair or state.get('option_reset_bar') != stamp:
                    state.update(option_reset_pair=pair, option_reset_bar=stamp)
                    self._save_entry_cycle(state)
            elif (not cycle_allowed and state.get('option_reset_pair') == pair
                  and state.get('option_reset_bar')
                  and selected_bars[-1].timestamp > datetime.fromisoformat(state['option_reset_bar'])):
                state.update(reentry_allowed=True, option_reset_pair=None, option_reset_bar=None)
                self._save_entry_cycle(state)
                cycle_allowed = True
        if selected_trend != 'UP':
            self.entry_gate_reason = 'WAITING_FOR_SELECTED_OPTION_GREEN'
            return
        if opposite_trend != 'DOWN':
            self.entry_gate_reason = 'WAITING_FOR_OPPOSITE_OPTION_RED'
            return
        need_selected_3m, need_opposite_3m = self._option_3m_required()
        if need_selected_3m or need_opposite_3m:
            # Optional (4 Dec 2026), each on its own: the strike to buy green and/or the
            # opposite strike red on completed 3m candles.
            reason = self._option_3m_block(selected, opposite, now)
            if reason:
                self.entry_gate_reason = reason
                return
        if not cycle_allowed:
            self.entry_gate_reason = 'REENTRY_LOCKED_WAITING_FOR_FRESH_SIGNAL'
            return
        # An index Supertrend exit arms the opposite side for the rest of its exit
        # minute, so the reversal is not held back to the next candle. Every other
        # entry check above and the shared gate below still apply.
        armed_reversal = getattr(self, '_index_st_reversal', None)
        index_reversal = bool(armed_reversal and armed_reversal[0] == signal.entry_side
                              and armed_reversal[1] == now.replace(second=0, microsecond=0))
        if (reversal_side is None and not index_reversal
                and not getattr(self, '_entering_reentry', False)
                and self.last_exit_at
                and now.replace(second=0, microsecond=0)
                <= self.last_exit_at.replace(second=0, microsecond=0)):
            self.entry_gate_reason = 'WAITING_FOR_NEXT_COMPLETED_CANDLE'
            return
        blocked = self._trend_limit_block(signal.entry_side)
        if blocked:
            self.entry_gate_reason = blocked
            return
        allowed, reason = can_enter(self.strategy_id, signal.entry_side)
        self.entry_gate_reason = reason
        if allowed:
            self.enter(signal.entry_side, now, quote.price)

    def _trend_limit_block(self, side):
        """The reason a per-trend entry limit refuses this entry, or None (NiftyStWorker)."""
        return None

    def _refresh_stale_index_quote(self, now, existing=None):
        """Use a recent finalized REST minute when the live index stream stalls."""
        if self._rest is None:
            return existing
        # _signal() has already reconciled this history from Dhan. Reuse it
        # first instead of making a second rate-limited REST request.
        cached = self.candles.get(self.nifty.security_id, [])
        reconciled_at = getattr(self, '_last_finalized_index_refresh', None)
        if (cached and reconciled_at
                and 0 <= (now-reconciled_at).total_seconds() < 15):
            candle = cached[-1]
            closed_at = candle.timestamp + timedelta(minutes=1)
            if 0 <= (now - closed_at).total_seconds() <= 120:
                refreshed = Tick(self.nifty.security_id, now, candle.close)
                self._quotes[self.nifty.security_id] = refreshed
                return refreshed
        last_attempt = getattr(self, '_last_index_quote_rest_attempt', None)
        if last_attempt and 0 <= (now - last_attempt).total_seconds() < 15:
            return existing
        self._last_index_quote_rest_attempt = now
        day_start = now.replace(hour=9, minute=15, second=0, microsecond=0)
        try:
            history = self._finalized_history(self.nifty, day_start, now, require_current=True)
        except Exception:
            return existing
        completed = [bar for bar in history
                     if bar.timestamp.date() == now.date()
                     and bar.timestamp + timedelta(minutes=1) <= now]
        if not completed:
            return existing
        candle = completed[-1]
        closed_at = candle.timestamp + timedelta(minutes=1)
        if not 0 <= (now - closed_at).total_seconds() <= 120:
            return existing
        refreshed = Tick(self.nifty.security_id, now, candle.close)
        self._quotes[self.nifty.security_id] = refreshed
        if self._rest:
            self.check_dynamic_strike_switch(
                refreshed.price, now, self._rest, self.subscribe)
        return refreshed

    def _refresh_finalized_option_histories(self, now):
        """Reconcile the selected option pair before its 1m entry check."""
        if self._rest is None or not self.call or not self.put:
            return
        pair = (self.call.security_id, self.put.security_id)
        last = getattr(self, '_last_finalized_option_refresh', None)
        if (last and last[0] == pair
                and 0 <= (now-last[1]).total_seconds() < 5):
            return
        self._last_finalized_option_refresh = (pair, now)
        current_minute = now.replace(second=0, microsecond=0)
        start = now.replace(hour=9, minute=15, second=0, microsecond=0) - timedelta(days=7)
        changed = False
        for instrument in (self.call, self.put):
            try:
                history = [bar for bar in self._finalized_history(instrument, start, now)
                           if bar.timestamp < current_minute]
            except Exception as exc:
                self.store.event('WARNING', 'OPTION_FINAL_CANDLE_REFRESH_FAILED',
                                 strategy_id=self.strategy_id,
                                 security_id=instrument.security_id, error=str(exc))
                continue
            if history and self.candles.get(instrument.security_id) != history:
                self.candles[instrument.security_id] = history
                changed = True
        if changed:
            self._option_entry_cache = {}

    def scheduled_finalized_evaluation(self, now, can_enter):
        """Evaluate once at +3s and retry once at +6s after each minute."""
        if (not self.prepared or self.position or self.manual_paused
                or not self._entry_time_allowed(now)):
            return False
        minute = now.replace(second=0, microsecond=0)
        marker = getattr(self, '_scheduled_finalized_marker', None)
        attempts = 0 if not marker or marker[0] != minute else marker[1]
        retry_seconds = getattr(self, 'finalized_retry_seconds', 3)
        limit = getattr(self, 'finalized_retry_limit', 2)
        due = now.second >= 3 + attempts * retry_seconds
        if not due or attempts >= limit:
            return False
        self._scheduled_finalized_marker = (minute, attempts + 1)
        self._last_finalized_index_refresh = None
        self._last_finalized_option_refresh = None
        self._refresh_finalized_index_histories(now)
        self._refresh_finalized_option_histories(now)
        self.evaluate_entry(now, can_enter)
        return True

    def _entry_time_allowed(self, now):
        return True

    def _option_entry_trend_3m(self, security_id, now):
        """Supertrend (21,1) of the option's latest completed 3m candle, or NEUTRAL when that
        candle is not the one that closed most recently (a missing minute drops a 3m candle)."""
        raw = self.candles.get(security_id, [])
        if not raw:
            return 'NEUTRAL'
        current_day_only = bool(getattr(self, 'entry_current_day_only', False))
        fingerprint = (id(raw), len(raw), id(raw[-1]), current_day_only)
        cache = self.__dict__.setdefault('_option_entry_3m_cache', {})
        entry = cache.get(security_id)
        if entry is None or entry[0] != fingerprint:
            source = raw
            if current_day_only:
                entry_day = source[-1].timestamp.astimezone(IST).date()
                source = [bar for bar in source if bar.timestamp.astimezone(IST).date() == entry_day]
            bars = aggregate_1m_to_3m(source)
            if len(cache) > 16:
                cache.clear()
            entry = (fingerprint, calculate_supertrend(bars, 21, 1.0).trend if bars else 'NEUTRAL',
                     bars[-1].timestamp if bars else None)
            cache[security_id] = entry
        last = entry[2]
        if last is None or not 0 <= (now - last - timedelta(minutes=3)).total_seconds() < 180:
            return 'NEUTRAL'
        return entry[1]

    def _option_3m_required(self):
        """(strike to buy 3m green, opposite strike 3m red): the N2-family entry settings
        option_3m_selected / option_3m_opposite, each independent."""
        return tuple(getattr(self, '_option_3m', (False, False)))

    def _option_3m_block(self, selected, opposite, now):
        """The reason the required strike 3m checks block an entry, or None."""
        need_selected, need_opposite = self._option_3m_required()
        checks = getattr(self, '_entry_decision_checks', None)
        if need_selected:
            trend = self._option_entry_trend_3m(selected.security_id, now)
            if isinstance(checks, dict):
                checks['selected_option_3m'] = trend
            if trend == 'NEUTRAL':
                return 'WAITING_FOR_FRESH_SELECTED_OPTION_3M_SUPERTREND'
            if trend != 'UP':
                return 'WAITING_FOR_SELECTED_OPTION_3M_GREEN'
        if need_opposite:
            trend = self._option_entry_trend_3m(opposite.security_id, now)
            if isinstance(checks, dict):
                checks['opposite_option_3m'] = trend
            if trend == 'NEUTRAL':
                return 'WAITING_FOR_FRESH_OPPOSITE_OPTION_3M_SUPERTREND'
            if trend != 'DOWN':
                return 'WAITING_FOR_OPPOSITE_OPTION_3M_RED'
        return None

    def _option_entry_bar_usable(self, now, bars):
        """Whether an option's latest completed 1m bar may confirm entry."""
        return bool(bars and 0 <= (
            now - bars[-1].timestamp - timedelta(minutes=1)
        ).total_seconds() < 60)

    def on_completed_candle(self, candle, now, can_enter):
        relevant = {i.security_id for i in self.indices.values()}
        relevant.update(i.security_id for i in (self.call, self.put) if i)
        if not self.prepared or candle.security_id not in relevant:
            return
        bars = self.candles.setdefault(candle.security_id, [])
        if not bars or bars[-1].timestamp < candle.timestamp:
            bars.append(candle)
        self._can_enter_callback = can_enter
        if self.late_session_exit(now):
            return
        self._check_signal_exit(now)
        if self.position:
            self._check_partial_st_exit(now)
        if self.position:
            # A partial fill creates a durable request.  Consume it only after
            # both option strikes have produced a *new* completed 1m candle.
            # Signal exits run first so a reversal can never be masked by an add.
            if getattr(self, 'reentry_reconciles_configured_lots', False):
                self._reconcile_configured_entry_lots(now)
            else:
                self._check_pending_partial_reentry(now)
        elif not getattr(self, 'scheduled_entry_only', False):
            self.evaluate_entry(now, can_enter)

    def _check_signal_exit(self, now):
        position = self.position
        if position is None:
            return
        default_rule = ('NIFTY_TWO_OF_THREE_1M'
                        if self.settings.index_name == 'NIFTY'
                        else 'PRIMARY_INDEX_3M')
        rule = position.exit_plan.get('exit_rule', default_rule)
        if rule == 'HELD_OPTION':
            bars = self.candles.get(position.security_id, [])
            if not bars:
                return
            closed = bars[-1].timestamp + timedelta(minutes=1)
            if not 0 <= (now - closed).total_seconds() < 60 or closed <= position.entry_time:
                return
            trend = self._option_trend(position.security_id)
            if trend == 'UP' and not position.exit_plan.get('option_seen_green'):
                position.exit_plan['option_seen_green'] = True
                self.save_day()
            if trend == 'DOWN' and position.exit_plan.get('option_seen_green'):
                self.close('Held option Supertrend (21,1) reversed to red',
                           position.last_price or position.entry_price)
            return
        if rule == 'NIFTY_TWO_OF_THREE_1M':
            current = self.call if position.side == 'CALL' else self.put
            opposite_option = self.put if position.side == 'CALL' else self.call
            instruments = (self.indices['NIFTY'], current, opposite_option)
            histories = [self.candles.get(inst.security_id, []) if inst else []
                         for inst in instruments]
            if not all(histories):
                return
            stamps = {bars[-1].timestamp for bars in histories}
            if (len(stamps) != 1
                    or not all(0 <= (now - bars[-1].timestamp - timedelta(minutes=1)).total_seconds() < 60
                               for bars in histories)):
                return
            nifty_trend = calculate_supertrend(histories[0], 21, 1.0).trend
            current_trend = self._option_trend(current.security_id)
            opposite_trend = self._option_trend(opposite_option.security_id)
            against = [
                nifty_trend == ('DOWN' if position.side == 'CALL' else 'UP'),
                current_trend == 'DOWN',
                opposite_trend == 'UP',
            ]
            if sum(against) >= 2:
                self.close('Two of Nifty, held strike and opposite strike 1m Supertrends reversed',
                           position.last_price or position.entry_price)
            return
        timeframe = 3 if rule == 'PRIMARY_INDEX_3M' else 1
        signal = self._signal(now, timeframe_minutes=timeframe)
        if self.position and signal.valid:
            opposite = 'PUT' if self.position.side == 'CALL' else 'CALL'
            if rule == 'PRIMARY_INDEX_3M':
                index_name = ('NIFTY' if self.settings.index_name == 'NIFTY'
                              else 'BANKNIFTY')
                exit_hit = signal.checks[opposite].get(index_name, False)
                label = 'Nifty' if index_name == 'NIFTY' else 'Bank Nifty'
                reason = f'{label} 3m Supertrend reversed'
            elif rule == 'ANY_INDEX':
                exit_hit = signal.counts[opposite] >= 1
                reason = 'Any one index Supertrend reversed'
            elif self.settings.index_name == 'NIFTY':
                exit_hit = all(signal.checks[opposite].get(name, False)
                               for name in ('NIFTY', 'BANKNIFTY'))
                reason = 'NIFTY and BANK NIFTY Supertrends reversed'
            else:
                exit_hit = signal.counts[opposite] >= 2
                reason = 'Two of three index Supertrends reversed'
            if exit_hit:
                self.close(reason,
                           self.position.last_price or self.position.entry_price)
                # Reverse only after a confirmed full exit and unanimous
                # opposite alignment. Two opposing indices still only exit.
                callback = getattr(self, '_can_enter_callback', None)
                if self.position is None and signal.entry_side == opposite and callback:
                    self.evaluate_entry(now, callback, reversal_side=opposite)

    def _check_simple_st_exit(self, now, rule):
        """Run one index/held/opposite completed-candle ST (21,1) exit."""
        position = self.position
        if position is None or rule not in self.SIMPLE_ST_EXIT_RULES:
            return False
        source, _, timeframe = rule.partition('_ST_')
        minutes = int(timeframe[:-1])
        if source == 'INDEX':
            name = self.settings.index_name
            instrument = self.indices[name]
        elif source == 'HELD':
            name = 'held strike'
            instrument = self.call if position.side == 'CALL' else self.put
        else:
            name = 'opposite strike'
            instrument = self.put if position.side == 'CALL' else self.call
        if instrument is None:
            return True
        raw = self.candles.get(instrument.security_id, [])
        # This runs on every relevant tick while a position is open; the
        # aggregation (~5 ms) and Supertrend (~2 ms) only change when the
        # underlying 1m list does, so memoise them per (security, timeframe).
        cache_key = (instrument.security_id, minutes)
        fingerprint = (id(raw), len(raw), id(raw[-1]) if raw else None)
        cache = self.__dict__.setdefault('_simple_st_cache', {})
        entry = cache.get(cache_key)
        if entry is None or entry['fingerprint'] != fingerprint:
            if minutes == 3:
                bars = aggregate_1m_to_3m(raw)
            elif minutes == 5:
                bars = aggregate_1m_to_5m(raw)
            else:
                bars = raw
            entry = {'fingerprint': fingerprint, 'bars': bars, 'reading': None, 'raw': raw}
            cache[cache_key] = entry
        bars = entry['bars']
        if not bars:
            return True
        closed = bars[-1].timestamp + timedelta(minutes=minutes)
        if (not 0 <= (now - closed).total_seconds() < 60 * minutes
                or closed <= position.entry_time):
            return True
        reading = entry['reading']
        if reading is None:
            reading = entry['reading'] = calculate_supertrend(bars, 21, 1.0)
        trend, line = reading.trend, reading.supertrend
        if trend not in {'UP', 'DOWN'} or line is None:
            return True
        close = bars[-1].close
        against = (trend == ('DOWN' if position.side == 'CALL' else 'UP')
                   if source == 'INDEX' else trend == 'DOWN'
                   if source == 'HELD' else trend == 'UP')
        if against:
            # Production live workers have a REST client. Keep pure/unit
            # workers without one on their deterministic in-memory path.
            if source == 'INDEX' and self.mode == 'live' and self._rest is not None:
                verified = self._verify_final_index_st_exit(
                    instrument, bars[-1].timestamp, minutes, position.side, now)
                if verified is None:
                    return True
                close, line = verified
            direction = ('below' if source == 'HELD' else 'above' if source == 'OPPOSITE'
                         else 'below' if position.side == 'CALL' else 'above')
            self.close(f'{name.title()} {minutes}m close {close:.2f} {direction} '
                       f'Supertrend {line:.2f} (21,1)',
                       position.last_price or position.entry_price)
            if source == 'INDEX':
                self._arm_index_st_reversal(now, position.side)
        return True

    def _arm_index_st_reversal(self, now, exited_side):
        """After an index ST exit, let the opposite side enter in the same minute.

        Like the legacy PRIMARY_INDEX_3M reversal: the entry is evaluated at once
        when the exit is already flat, and any later evaluation in the exit minute
        (ticks, or N2's +3 s / +6 s finalized checks) may still take it. Held- and
        opposite-strike ST exits do not arm a reversal.
        """
        opposite = 'PUT' if exited_side == 'CALL' else 'CALL'
        self._index_st_reversal = (opposite, now.replace(second=0, microsecond=0))
        callback = getattr(self, '_can_enter_callback', None)
        if self.position is None and callback is not None:
            self.evaluate_entry(now, callback, reversal_side=opposite)

    def _index_st_reading(self, minutes):
        """Latest completed ST (21,1) of this strategy's own index on ``minutes`` bars.

        Returns (last completed bar or None, reading or None); memoised per 1m list.
        """
        instrument = self.indices[self.settings.index_name]
        raw = self.candles.get(instrument.security_id, [])
        fingerprint = (id(raw), len(raw), id(raw[-1]) if raw else None)
        cache = self.__dict__.setdefault('_index_st_cache', {})
        entry = cache.get(minutes)
        if entry is None or entry[0] != fingerprint:
            aggregate = {3: aggregate_1m_to_3m, 5: aggregate_1m_to_5m, 15: aggregate_1m_to_15m}.get(minutes)
            bars = aggregate(raw) if aggregate else raw
            reading = calculate_supertrend(bars, 21, 1.0) if bars else None
            entry = (fingerprint, bars[-1] if bars else None, reading, raw)
            cache[minutes] = entry
        return entry[1], entry[2]

    def _verify_final_index_st_exit(self, instrument, candle_start, minutes, side, now):
        """Confirm a live-built reversal against Dhan's finalized REST candles."""
        if self._rest is None:
            return None
        marker = (instrument.security_id, candle_start, minutes)
        last = getattr(self, '_last_exit_rest_verification', None)
        if last and last[0] == marker and 0 <= (now-last[1]).total_seconds() < 2:
            return None
        self._last_exit_rest_verification = (marker, now)
        start = now.replace(hour=9, minute=15, second=0, microsecond=0) - timedelta(days=7)
        try:
            one = self._finalized_history(instrument, start, now, require_current=True)
        except Exception as exc:
            self.store.event('WARNING', 'INDEX_EXIT_REST_VERIFY_FAILED',
                             strategy_id=self.strategy_id, error=str(exc),
                             candle_start=candle_start.isoformat())
            return None
        finalized = (aggregate_1m_to_3m(one) if minutes == 3 else
                     aggregate_1m_to_5m(one) if minutes == 5 else one)
        matches = [bar for bar in finalized if bar.timestamp == candle_start]
        if not matches:
            return None
        bar = matches[-1]
        history = [candidate for candidate in finalized if candidate.timestamp <= candle_start]
        reading = calculate_supertrend(history, 21, 1.0)
        line = reading.supertrend
        crossed = (reading.trend == 'DOWN' and line is not None and bar.close < line
                   if side == 'CALL' else
                   reading.trend == 'UP' and line is not None and bar.close > line)
        if not crossed:
            self.store.event('WARNING', 'INDEX_EXIT_LIVE_CANDLE_REJECTED',
                             strategy_id=self.strategy_id,
                             candle_start=candle_start.isoformat(),
                             final_close=bar.close, final_supertrend=line,
                             final_trend=reading.trend)
            return None
        return bar.close, line

    def _check_partial_st_exit(self, now):
        """Partially exit on a completed index/held-strike ST reversal."""
        position = self.position
        if position is None or position.execution_pending:
            return False
        plan = position.exit_plan
        rule = str(plan.get('partial_exit_rule') or 'OFF').upper()
        lots = int(plan.get('partial_exit_lots') or 0)
        if (rule not in self.PARTIAL_ST_RULES or rule == 'OFF' or lots <= 0
                or plan.get('partial_done')):
            return False
        source, _, timeframe = rule.partition('_ST_')
        minutes = int(timeframe[:-1])
        instrument = (self.indices[self.settings.index_name]
                      if source == 'INDEX' else
                      self.call if position.side == 'CALL' else self.put)
        if instrument is None:
            return False
        bars = self.candles.get(instrument.security_id, [])
        if minutes == 3:
            bars = aggregate_1m_to_3m(bars)
        elif minutes == 5:
            bars = aggregate_1m_to_5m(bars)
        if not bars:
            return False
        closed = bars[-1].timestamp + timedelta(minutes=minutes)
        if (not 0 <= (now - closed).total_seconds() < 60 * minutes
                or closed <= position.entry_time):
            return False
        trend = calculate_supertrend(bars, 21, 1.0).trend
        against = (trend == ('DOWN' if position.side == 'CALL' else 'UP')
                   if source == 'INDEX' else trend == 'DOWN')
        if not against:
            return False
        cycle_points = float(plan.get('partial_target_points') or 0)
        plan['partial_done'] = True
        self.save_day()
        label = self.settings.index_name.title() if source == 'INDEX' else 'Held strike'
        self._partial_cycle = (lots, cycle_points)
        try:
            result = self.partial_close(
                lots, f'{label} {minutes}m Supertrend Partial Exit',
                position.last_price or position.entry_price)
        finally:
            self._partial_cycle = None
        plan['partial_result'] = result.get('message') or result.get('error')
        if result.get('ok'):
            # A partial alone keeps the high since the latest entry/reentry.
            position.highest_price = max(position.highest_price or position.entry_price,
                                         float(result.get('exit_price') or position.last_price or position.entry_price))
            pending = plan.get('pending_partial_reentry')
            if pending:
                pending.update(cycle_lots=lots, cycle_points=cycle_points)
        self.save_day()
        return bool(result.get('ok'))

    def _option_trend(self, security_id):
        bars = self.candles.get(security_id, [])
        fingerprint = (id(bars), len(bars), id(bars[-1]) if bars else None)
        # Per-security slots: callers always ask for the held and the opposite
        # option back to back, which defeated the old single-slot cache.
        cache = self.__dict__.setdefault('_option_trend_cache', {})
        entry = cache.get(security_id)
        if entry is None or entry[0] != fingerprint:
            if len(cache) > 16:
                cache.clear()
            entry = (fingerprint, calculate_supertrend(bars, 21, 1.0).trend, bars)
            cache[security_id] = entry
        return entry[1]

    def _option_entry_trend(self, security_id):
        raw = self.candles.get(security_id, [])
        if not raw:
            return 'NEUTRAL'
        current_day_only = bool(getattr(self, 'entry_current_day_only', False))
        # Fingerprint the raw list so the per-bar astimezone() day filter only
        # runs when the history actually changed.
        fingerprint = (id(raw), len(raw), id(raw[-1]), current_day_only)
        cache = self.__dict__.setdefault('_option_entry_cache', {})
        entry = cache.get(security_id)
        if entry is None or entry[0] != fingerprint:
            source = raw
            if current_day_only:
                entry_day = source[-1].timestamp.astimezone(IST).date()
                source = [bar for bar in source
                          if bar.timestamp.astimezone(IST).date() == entry_day]
            if len(cache) > 16:
                cache.clear()
            entry = (fingerprint, calculate_supertrend(source, 21, 1.0).trend, raw)
            cache[security_id] = entry
        return entry[1]

    def on_tick(self, tick):
        relevant = {i.security_id for i in self.indices.values()}
        relevant.update(i.security_id for i in (self.call, self.put) if i)
        relevant.update(self._extra_tick_ids())
        if tick.security_id not in relevant:
            return
        self._quotes[tick.security_id] = tick
        if tick.security_id in {inst.security_id for inst in self.indices.values()}:
            minute = tick.timestamp.replace(second=0, microsecond=0)
            candle = self._running_index_candles.get(tick.security_id)
            if candle is None or candle.timestamp != minute:
                candle = Candle(tick.security_id, minute, tick.price, tick.price,
                                tick.price, tick.price, 0)
            else:
                candle = Candle(tick.security_id, minute, candle.open,
                                max(candle.high, tick.price), min(candle.low, tick.price),
                                tick.price, 0)
            self._running_index_candles[tick.security_id] = candle
        if tick.security_id == self.nifty.security_id and self._rest:
            self.check_dynamic_strike_switch(tick.price, tick.timestamp, self._rest, self.subscribe)
        signal_checked = None
        if self.position and tick.security_id in {
                instrument.security_id for instrument in self.indices.values()}:
            self._check_signal_exit(tick.timestamp)
            signal_checked = self.position
        p = self.position
        if p and tick.security_id == p.security_id:
            p.last_price = tick.price
            p.highest_price = max(p.highest_price or p.entry_price, tick.price)
            from .session_exits import late_session
            if late_session(tick.timestamp):
                if not p.execution_pending and not p.exit_plan.get('pending'):
                    if p.hard_stop_price > 0 and tick.price <= p.hard_stop_price:
                        self.close('Fixed SL Hit', tick.price)
                    elif getattr(self, 'retrace_after_1515', False) and self._retrace_hit(p, tick.price):
                        self.close('Retrace Exit', tick.price)
                    else:
                        self.late_session_exit(tick.timestamp)
                return
            self._rearm_failed_partial(p, tick.price)
            if p.hard_stop_price > 0 and tick.price <= p.hard_stop_price:
                self.close('Fixed SL Hit', tick.price)
            elif p.exit_plan.get('target_enabled') and tick.price >= p.target_price:
                if tick_age.stale():                     # a market order off an old tick: wait for a fresh one
                    self._note_stale_target(tick)
                else:
                    self.close('Fixed Target Hit', tick.price)
            elif self._profit_lock_tick(p, tick.price):
                self.close(profit_lock.REASON, tick.price)
            elif self._retrace_hit(p, tick.price):
                self.close('Retrace Exit', tick.price)
            elif tick_age.stale():
                pass                                     # ladder and partial targets wait for a fresh tick
            elif self._ladder_tick(p, tick):
                pass
            elif self._partial_reentry_exit_hit(p, tick):
                pass
            elif (p.exit_plan.get('partial_exit_lots', 0) > 0
                  and not p.exit_plan.get('partial_done')
                  and not p.execution_pending
                  and p.exit_plan.get('partial_exit_price', 0) > 0
                  and tick.price >= p.exit_plan.get('partial_exit_price', float('inf'))):
                cycle_lots = int(p.exit_plan['partial_exit_lots'])
                cycle_points = float(p.exit_plan.get('partial_target_points')
                                     or max(0, float(p.exit_plan['partial_exit_price']) - p.entry_price))
                leg = dict(p.exit_plan.get('partial_reentry') or {})
                held_before = p.remaining_quantity
                if self._release_partial_reentry_protection(p):
                    # Persist consumption before submitting: a rejected or uncertain
                    # order must never be submitted again on every market tick.
                    p.exit_plan['partial_done'] = True
                    self.save_day()
                    self._partial_cycle = (cycle_lots, cycle_points)
                    try:
                        result = self.partial_close(cycle_lots, 'Configured Partial Target', tick.price)
                    finally:
                        self._partial_cycle = None
                    p.exit_plan['partial_result'] = result.get('message') or result.get('error')
                    if not result.get('ok') and self.position is p and p.remaining_quantity == held_before:
                        self._partial_target_failed(p, leg)
                    held_lots = (p.remaining_quantity or 0) // self._lot_size(p)
                    if result.get('ok'):
                        # A partial does not start a new position: preserve its peak.
                        p.highest_price = max(p.highest_price or p.entry_price,
                                              float(result.get('exit_price') or tick.price))
                    if result.get('ok'):
                        # Keep the cycle configuration with the pending request.
                        # It is re-armed from the new weighted average only after
                        # the confirmed 1m re-entry fill.
                        pending = p.exit_plan.get('pending_partial_reentry')
                        if pending:
                            pending.update(cycle_lots=cycle_lots,
                                           cycle_points=cycle_points)
                    self.save_day()
        if self.position:
            # Index ticks already ran the identical check above for this position.
            if self.position is not signal_checked:
                self._check_signal_exit(tick.timestamp)
        else:
            callback = getattr(self, '_can_enter_callback', None)
            immediate = self._target_reentry_armed(tick.timestamp)
            if callback and (not getattr(self, 'scheduled_entry_only', False) or immediate):
                if immediate:
                    self._entering_reentry = True
                try:
                    self.evaluate_entry(tick.timestamp, callback, tick)
                finally:
                    self._entering_reentry = False
                if self.position is not None:
                    self._target_reentry = False

    @staticmethod
    def _is_target_exit(reason):
        """A profit-taking exit: the fixed target, or a ladder level that closed the position."""
        reason = str(reason or '')
        # The profit lock (4 Dec 2026) closes a trade that was clearly working at a small
        # profit; it is followed by the same immediate re-entry check as a target.
        return (reason in ('Fixed Target Hit', profit_lock.REASON)
                or (reason.startswith('Ladder ') and reason.endswith(' Target')))

    def finish_close(self, result):
        super().finish_close(result)
        # After a target exit the entry conditions usually still hold: re-enter as soon as the
        # exit fill is confirmed, not at the next candle close. Every tick for the rest of the
        # exit minute checks the entry (all gates still apply); then the candle-close check
        # takes over as usual.
        if self.position is None and self._is_target_exit(result.reason):
            stamp = self._ist(result.exit_fill.timestamp)
            self._target_reentry = stamp.replace(second=0, microsecond=0) + timedelta(minutes=1)
        else:
            self._target_reentry = False

    @staticmethod
    def _ist(stamp):
        return stamp.replace(tzinfo=IST) if stamp.tzinfo is None else stamp.astimezone(IST)

    def _target_reentry_armed(self, now):
        """Whether a target exit's immediate re-entry window is open at ``now``.

        ``_target_reentry`` is False, True (one check), or the end of the window. When the
        window closes without an entry, the last blocking reason is logged once.
        """
        armed = getattr(self, '_target_reentry', False)
        if not armed:
            return False
        if armed is True:
            self._target_reentry = False
            return True
        if self._ist(now) < armed:
            return True
        self._target_reentry = False
        if self.position is None:
            self.store.event('INFO', 'TARGET_REENTRY_WINDOW_ENDED', strategy_id=self.strategy_id,
                             reason=self.entry_gate_reason, window_end=armed.isoformat())
        return False

    def _ladder_tick(self, p, tick):
        """Fire at most one due ladder level. Returns True when a level fired."""
        if p.execution_pending or p.exit_plan.get('pending'):
            return False
        level = exit_ladder.due(p.exit_plan.get('ladder'), tick.price)
        if level is None:
            return False
        open_lots = int(p.remaining_quantity or 0) // self._lot_size(p)
        lots = exit_ladder.lots_for(level, open_lots)
        # Persist consumption before submitting: an uncertain order must never
        # be re-submitted on every following tick.
        level['done'] = True
        self.save_day()
        reason = f"Ladder {level.get('name', 'T')} Target"
        if lots >= open_lots:
            level['result'] = f'Closed all {open_lots} lot(s)'
            self.close(reason, tick.price)
            return True
        # MaCrossoverWorker.partial_close on purpose: a ladder exit is final
        # profit booking and must not schedule N2's partial re-entry.
        result = MaCrossoverWorker.partial_close(self, lots, reason, tick.price)
        level['result'] = result.get('message') or result.get('error')
        if result.get('ok'):
            p.highest_price = max(p.highest_price or p.entry_price,
                                  float(result.get('exit_price') or tick.price))
        self.save_day()
        return True

    def configure_exit_ladder(self, levels, target_percent=None):
        """Edit the open position's pending ladder levels (fired levels are kept)."""
        with self.lock:
            p = self._editable_position()
            clean = exit_ladder.normalize(levels)
            if clean and int(p.exit_plan.get('partial_exit_lots') or 0) and not p.exit_plan.get('partial_done'):
                raise ValueError('Disable the single partial exit before using the ladder')
            p.exit_plan['ladder'] = exit_ladder.replace_pending(
                p.exit_plan.get('ladder'), clean, p.entry_price, p.tick_size)
            if target_percent is not None:
                percent = nonnegative(target_percent or 0, 'Target percent')
                if percent > 0:
                    p.target_price = exit_ladder.percent_target(p.entry_price, percent, p.tick_size)
                    p.exit_plan['target_enabled'] = True
                p.exit_plan['target_percent'] = percent
            self.save_day()
            pending = [level for level in p.exit_plan['ladder'] if not level['done']]
            return {'ok': True, 'message': (f'Exit ladder saved: {len(pending)} pending level(s)'
                                            if pending else 'Exit ladder cleared'),
                    'ladder': exit_ladder.summary(p.exit_plan['ladder'])}

    def _extra_tick_ids(self):
        """Securities beyond the monitored CE/PE pair whose ticks this worker needs."""
        ids = {inst.security_id for inst in self.prewarmed_instruments()}
        if self.position:
            ids.add(self.position.security_id)
        return ids

    @staticmethod
    def _retrace_hit(position, price):
        plan = position.exit_plan
        distance = (position.highest_price * float(plan.get('retrace_percent', 0)) / 100
                    if plan.get('retrace_percent', 0) else float(plan.get('retrace_points', 0)))
        return distance > 0 and position.highest_price - price + 1e-9 >= distance

    def cycle_entry_lots(self, configured_lots):
        return configured_lots

    def cycle_entry_distances(self):
        return self.runtime_target_points, self.runtime_sl_points

    def start_exit_plan(self, pos):
        controls = self.trade_controls()
        partial_points = float(controls.get('partial_exit_price') or 0)
        pos.exit_plan = {
            **controls,
            'partial_target_points': partial_points,
            'partial_exit_price': (round_to_tick(pos.entry_price + partial_points,
                                                 pos.tick_size, 'up')
                                   if controls.get('partial_exit_lots') and partial_points else 0),
            'target_enabled': self.runtime_target_points > 0,
        }
        percent = float(controls.get('target_percent') or 0)
        if percent > 0:
            pos.target_price = exit_ladder.percent_target(pos.entry_price, percent, pos.tick_size)
            pos.exit_plan['target_enabled'] = True
        pos.exit_plan['ladder'] = exit_ladder.arm(controls.get('exit_ladder') or [],
                                                  pos.entry_price, pos.tick_size)
        if pos.exit_plan['exit_rule'] == 'HELD_OPTION':
            pos.exit_plan['option_seen_green'] = self._option_trend(pos.security_id) == 'UP'

    def _editable_position(self):
        p = self.position
        if p is None:
            raise ValueError('No open position')
        if p.execution_pending or p.exit_plan.get('pending'):
            raise ValueError('Reconcile pending execution before editing this position')
        return p

    def configure_trailing(self, mode, lots=1):
        with self.lock:
            p = self._editable_position()
            rule = str(mode).upper()
            if rule not in self.EXIT_RULES:
                raise ValueError('Select a valid Supertrend exit rule')
            p.exit_plan['exit_rule'] = rule
            p.exit_plan['option_seen_green'] = self._option_trend(p.security_id) == 'UP' if rule == 'HELD_OPTION' else False
            self.save_day()
            return {'ok': True, 'message': 'Open position Supertrend exit rule updated (all remaining lots)'}

    def modify_position(self, target_price=None, stop_price=None):
        with self.lock:
            p = self._editable_position()
            target = nonnegative(target_price, 'Target price') if target_price is not None else None
            stop = positive(stop_price, 'SL price') if stop_price is not None else None
            if stop is not None:
                old_stop = p.hard_stop_price
                p.hard_stop_price = stop
                try:
                    if self.mode == 'live':
                        self.broker.update_protective_stop(p)
                except Exception:
                    p.hard_stop_price = old_stop
                    raise
            if target is not None:
                p.target_price = target
                p.exit_plan['target_enabled'] = target > 0
            self.save_day()
            return {'ok': True, 'message': 'Open position target/SL updated'}

    def modify_retrace_points(self, value, retrace_percent=0):
        with self.lock:
            p = self._editable_position()
            percent = nonnegative(retrace_percent, 'Retrace percent')
            if percent not in (0, 10, 20):
                raise ValueError('Select fixed points, 10%, or 20% retrace')
            p.exit_plan['retrace_points'] = nonnegative(value or 0, 'Retrace points')
            p.exit_plan['retrace_percent'] = percent
            self.save_day()
            return {'ok': True, 'message': 'Open position retrace updated (0 disables it)'}

    def configure_partial_exit(self, lots, price=None, rule=None):
        with self.lock:
            p = self._editable_position()
            count = integer(lots, 'Partial exit lots')
            remaining = (p.remaining_quantity if p.remaining_quantity is not None else p.quantity) // self._lot_size(p)
            if count and count >= remaining:
                raise ValueError('Partial exit lots must leave at least one lot open')
            selected_rule = str(rule if rule is not None
                                else p.exit_plan.get('partial_exit_rule', 'OFF')).upper()
            if selected_rule not in self.PARTIAL_ST_RULES:
                raise ValueError('Select Off, index 1m/3m, or held strike 1m/3m partial reversal')
            entered = nonnegative(price or 0, 'Partial target') if count else 0
            # Accept both forms for compatibility: values above the option entry
            # are absolute prices; smaller values remain points above entry.
            absolute_input = bool(count and entered > p.entry_price)
            points = max(0, entered - p.entry_price) if absolute_input else entered
            if count and points <= 0 and selected_rule == 'OFF':
                raise ValueError('Set partial target points or a partial Supertrend reversal')
            target = (round_to_tick(entered if absolute_input else p.entry_price + points,
                                    p.tick_size, 'up')
                      if count and points > 0 else 0)
            pending = p.exit_plan.get('pending_partial_reentry')
            p.exit_plan.update(partial_exit_lots=count, partial_target_points=points,
                               partial_exit_price=target,
                               partial_exit_rule=selected_rule if count else 'OFF',
                               # Do not submit another partial sell while the
                               # previous partial add is waiting for confirmation.
                               partial_done=bool(pending), partial_result=None)
            if pending:
                pending.update(cycle_lots=count, cycle_points=points)
            self.save_day()
            return {'ok': True,
                    'message': (f'Open position partial exit saved at ₹{target:.2f}'
                                if count else 'Partial exit disabled'),
                    'partial_exit_lots': count,
                    'partial_exit_price': target,
                    'partial_target_points': points}

    def partial_close(self, lots, reason='Manual Partial Exit', reference_price=None):
        position = self.position
        original_entry = position.entry_price if position else 0
        result = super().partial_close(lots, reason, reference_price)
        if not result.get('ok') or self.position is not position:
            return result
        if getattr(self, 'reentry_reconciles_configured_lots', False):
            quote = self._quotes.get(position.security_id)
            message = self._reconcile_configured_entry_lots(
                quote.timestamp if quote else datetime.now(IST))
            result['reentry'] = message
            return result
        captured = float(result.get('exit_price') or 0) - original_entry
        minimum = getattr(
            self, 'partial_reentry_minimum_points',
            20 if self.settings.index_name == 'SENSEX' else 8)
        if captured <= 0 or captured < minimum:
            result['reentry'] = (f'No partial reentry: captured {captured:.2f} points; '
                                 f'minimum is {minimum}' if minimum else
                                 'No partial reentry: partial exit did not capture a profit')
        else:
            selected = self.call if position.side == 'CALL' else self.put
            opposite = self.put if position.side == 'CALL' else self.call
            selected_bars = self.candles.get(selected.security_id, []) if selected else []
            opposite_bars = self.candles.get(opposite.security_id, []) if opposite else []
            completed_at = None
            if (selected_bars and opposite_bars
                    and selected_bars[-1].timestamp == opposite_bars[-1].timestamp):
                completed_at = selected_bars[-1].timestamp.isoformat()
            position.exit_plan['pending_partial_reentry'] = {
                'quantity': int(result.get('quantity') or 0),
                'captured_points': captured,
                'after_bar': completed_at,
                'last_checked_bar': None,
                'requested_at': datetime.now(IST).isoformat(),
            }
            # The recurring cycle (lots, points) must be on the request before an immediate
            # re-entry completes it below; set afterwards it was lost (found 4 Dec 2026).
            cycle = getattr(self, '_partial_cycle', None)
            if cycle:
                position.exit_plan['pending_partial_reentry'].update(
                    cycle_lots=cycle[0], cycle_points=cycle[1])
            self.save_day()
            if getattr(self, 'partial_reentry_uses_current_alignment', False):
                result['reentry'] = ('Pending reentry while 5m/3m direction and '
                                     'selected-strike Supertrend remain valid')
            else:
                result['reentry'] = 'Pending reentry after a new completed 1-minute entry confirmation'
            if getattr(self, 'partial_reentry_uses_current_alignment', False):
                quote = self._quotes.get(position.security_id)
                message = self._check_pending_partial_reentry(
                    quote.timestamp if quote else datetime.now(IST))
                if message:
                    result['reentry'] = message
        return result

    def _reconcile_configured_entry_lots(self, now):
        """Top an N2/S2 position back up to the latest configured entry lots."""
        position = self.position
        if not position or position.execution_pending:
            return 'Configured-size reentry pending position reconciliation'
        lot_size = self._lot_size(position)
        held_quantity = int(position.remaining_quantity or 0)
        held_lots = held_quantity // lot_size
        try:
            target_lots = self.configured_target_lots(position, now)
        except ValueError as exc:
            return 'Funds-size reentry waiting: ' + str(exc)
        missing_lots = max(0, target_lots - held_lots)
        position.exit_plan.pop('pending_partial_reentry', None)
        state = position.exit_plan.setdefault('configured_size_reentry', {})
        state.update(target_lots=target_lots, held_lots=held_lots,
                     missing_lots=missing_lots, checked_at=now.isoformat())
        if missing_lots <= 0:
            state['last_result'] = 'Position is at or above configured entry lots'
            self.save_day()
            return state['last_result']
        allowed, reason = self._partial_reentry_conditions(position, now)
        if not allowed:
            state['last_result'] = f'Waiting to reenter {missing_lots} lot(s): {reason}'
            self.save_day()
            return state['last_result']
        try:
            result = self.add_position_lots(missing_lots)
        except Exception as exc:
            state['last_result'] = f'Configured-size reentry failed: {exc}'
            self.save_day()
            return state['last_result']
        refreshed = self.position
        if refreshed:
            refreshed_lots = int(refreshed.remaining_quantity or 0) // lot_size
            state = refreshed.exit_plan.setdefault('configured_size_reentry', {})
            state.update(target_lots=target_lots, held_lots=refreshed_lots,
                         missing_lots=max(0, target_lots - refreshed_lots),
                         checked_at=now.isoformat(), last_result=result['message'])
            self.save_day()
        return result['message']

    def _check_pending_partial_reentry(self, now):
        """Retry a partial re-entry once per newly completed option 1m bar."""
        position = self.position
        pending = (position.exit_plan.get('pending_partial_reentry')
                   if position else None)
        if not position or not pending or position.execution_pending:
            return
        if pending.get('blocked'):
            return
        selected = self.call if position.side == 'CALL' else self.put
        opposite = self.put if position.side == 'CALL' else self.call
        if (selected is None or opposite is None
                or selected.security_id != position.security_id):
            pending['blocked'] = 'Armed strike changed; reconcile before reentry'
            self.save_day()
            return
        selected_bars = self.candles.get(selected.security_id, [])
        if getattr(self, 'partial_reentry_uses_current_alignment', False):
            if not selected_bars:
                return
            marker = '|'.join([
                selected_bars[-1].timestamp.isoformat(),
                *(self.candles.get(instrument.security_id, [])[-1].timestamp.isoformat()
                  if self.candles.get(instrument.security_id) else ''
                  for instrument in self.indices.values()),
            ])
            if pending.get('last_checked_bar') == marker:
                return
            pending['last_checked_bar'] = marker
            allowed, reason = self._partial_reentry_conditions(position, now)
            if not allowed:
                pending['last_result'] = reason
                self.save_day()
                return
            return self._complete_pending_partial_reentry(position, pending)
        opposite_bars = self.candles.get(opposite.security_id, [])
        if (not selected_bars or not opposite_bars
                or selected_bars[-1].timestamp != opposite_bars[-1].timestamp):
            return
        stamp = selected_bars[-1].timestamp
        stamp_text = stamp.isoformat()
        after = pending.get('after_bar')
        if after and stamp <= datetime.fromisoformat(after):
            return
        if pending.get('last_checked_bar') == stamp_text:
            return
        # Mark before submission to make duplicate callbacks for the same bar safe.
        pending['last_checked_bar'] = stamp_text
        allowed, reason = self._partial_reentry_conditions(position, now)
        if not allowed:
            pending['last_result'] = reason
            self.save_day()
            return
        return self._complete_pending_partial_reentry(position, pending)

    def _complete_pending_partial_reentry(self, position, pending):
        message = self._try_partial_reentry(
            position, {'quantity': int(pending.get('quantity') or 0)},
            float(pending.get('captured_points') or 0), conditions_checked=True)
        if not position.exit_plan.get('partial_reentry'):
            # A broker submission failure is ambiguous; never auto-submit again.
            pending['blocked'] = message
            pending['last_result'] = message
            self.save_day()
            return message
        cycle_lots = int(pending.get('cycle_lots') or 0)
        cycle_points = float(pending.get('cycle_points') or 0)
        position.exit_plan.pop('pending_partial_reentry', None)
        held_lots = (position.remaining_quantity or 0) // self._lot_size(position)
        if cycle_lots > 0 and cycle_points > 0 and held_lots > cycle_lots:
            # Runner positions (N2 family, deployment checkbox): the next partial target is
            # measured from the re-entered lots' own fill, so they aim for the full target
            # points. Otherwise from the position's weighted average entry.
            leg = position.exit_plan.get('partial_reentry') or {}
            base = (float(leg.get('entry_price') or position.entry_price)
                    if position.exit_plan.get('runner') else position.entry_price)
            position.exit_plan.update(
                partial_exit_lots=cycle_lots,
                partial_target_points=cycle_points,
                partial_target_base=base,
                partial_exit_price=round_to_tick(
                    base + cycle_points, position.tick_size, 'up'),
                partial_done=False,
                partial_result=message)
        else:
            # Keep the configured lots/points visible and editable even when
            # too few lots remain to start another recurring cycle.
            position.exit_plan.update(partial_done=True,
                                      partial_result=message)
        self.save_day()
        return message

    def _partial_reentry_conditions(self, position, now):
        if not self._entry_time_allowed(now):
            start = getattr(self, 'entry_window_start', self.settings.entry_start)
            end = getattr(self, 'entry_window_end',
                          self.settings.ma_crossover_mandatory_exit_time)
            return False, (f'outside the {start:%H:%M} to {end:%H:%M} '
                           'entry window')
        if getattr(self, 'partial_reentry_uses_current_alignment', False):
            if self.manual_paused:
                return False, 'strategy is paused'
            direction = self._higher_timeframe_direction(now)
            if direction != position.side:
                timeframes = '/'.join(str(value) + 'm' for value in getattr(self, 'partial_reentry_timeframes', (5, 3)))
                return False, timeframes + ' index direction is not aligned with the position'
            selected = self.call if position.side == 'CALL' else self.put
            selected_bars = self.candles.get(selected.security_id, []) if selected else []
            if (not selected_bars
                    or selected_bars[-1].timestamp.date() != now.date()
                    or not self._option_entry_bar_usable(now, selected_bars)):
                return False, 'selected strike has no completed same-day 1-minute candle'
            if self._option_entry_trend(selected.security_id) != 'UP':
                return False, 'selected strike Supertrend is not valid for entry'
            if (self._option_3m_required()[0]
                    and self._option_entry_trend_3m(selected.security_id, now) != 'UP'):
                return False, 'selected strike 3m Supertrend is not green'
            quote = self._quotes.get(position.security_id)
            if quote is None or abs((now - quote.timestamp).total_seconds()) > 10:
                return False, 'selected option quote is stale'
            callback = getattr(self, '_can_enter_callback', None)
            if callback:
                allowed, reason = callback(self.strategy_id, position.side)
                if not allowed:
                    return False, reason
            return True, 'OK'
        # Partial re-entry must use the same completed-candle confirmation as a
        # normal entry. Never re-enter from a still-forming one-minute candle.
        signal = self._signal(now)
        if self.manual_paused or not signal.valid or signal.entry_side != position.side:
            return False, 'strategy entry signal is not currently valid'
        selected = self.call if position.side == 'CALL' else self.put
        opposite = self.put if position.side == 'CALL' else self.call
        selected_bars = self.candles.get(selected.security_id, []) if selected else []
        opposite_bars = self.candles.get(opposite.security_id, []) if opposite else []
        if (not selected_bars or not opposite_bars
                or selected_bars[-1].timestamp != opposite_bars[-1].timestamp
                or not all(0 <= (now - bars[-1].timestamp - timedelta(minutes=1)).total_seconds() < 60
                           for bars in (selected_bars, opposite_bars))):
            return False, 'completed 1-minute option confirmation is not fresh'
        if (self._option_entry_trend(selected.security_id) != 'UP'
                or self._option_entry_trend(opposite.security_id) != 'DOWN'):
            return False, 'completed 1-minute selected/opposite option confirmation is not valid'
        quote = self._quotes.get(position.security_id)
        if quote is None or abs((now - quote.timestamp).total_seconds()) > 10:
            return False, 'selected option quote is stale'
        callback = getattr(self, '_can_enter_callback', None)
        if callback:
            allowed, reason = callback(self.strategy_id, position.side)
            if not allowed:
                return False, reason
        return True, 'OK'

    def _higher_timeframe_direction(self, now):
        names = self._entry_index_names()
        timeframes = getattr(self, 'partial_reentry_timeframes', (5, 3))
        readings = {minutes: self._signal(now, timeframe_minutes=minutes)
                    for minutes in timeframes}
        for side, trend in (('CALL', 'UP'), ('PUT', 'DOWN')):
            if (all(readings[minutes].valid for minutes in timeframes)
                    and all(readings[minutes].values.get(name, {}).get('trend') == trend
                            for minutes in timeframes for name in names)):
                return side
        return None

    def _try_partial_reentry(self, position, result, captured, conditions_checked=False):
        qty = int(result.get('quantity') or 0)
        quote = self._quotes.get(position.security_id)
        now = quote.timestamp if quote else datetime.now(IST)
        if captured <= 0 or qty <= 0:
            return 'No partial reentry: partial exit did not capture a profit'
        if not conditions_checked:
            allowed, reason = self._partial_reentry_conditions(position, now)
            if not allowed:
                return f'No partial reentry: {reason}'
        inst = self.call if position.side == 'CALL' else self.put
        lots = qty // inst.lot_size
        if lots <= 0 or lots * inst.lot_size != qty:
            return f'No partial reentry: confirmed exit quantity {qty} is not a whole lot'
        # Runner positions (N2 family, deployment checkbox): the re-entered lots are protected
        # by the deployment's own SL points below their price, with no extra retrace.
        # Otherwise the leg's stop and retrace are half the points the partial captured.
        own_sl = (float(self.trade_controls().get('sl_points') or 0)
                  if position.exit_plan.get('runner') else 0)
        distance = own_sl if own_sl > 0 else captured / 2
        retrace = 0 if own_sl > 0 else distance
        stop = round_to_tick(max(inst.tick_size, quote.price - distance), inst.tick_size, 'down')
        corr = f"{'NIC' if self.settings.index_name == 'NIFTY' else 'SIC'}{'L' if self.mode == 'live' else 'P'}-{now:%Y%m%d}-{uuid4().hex[:6]}-PR"[:30]
        signal = EntrySignal(position.side, now, quote.price, quote.price)
        self.store.record_intent(corr, 'PARTIAL_REENTRY', {'trade_id': position.trade_id, 'lots': lots, 'captured_points': captured, 'stop_price': stop}, strategy_id=self.strategy_id, product_type=self.product_type, execution_mode=self.mode)
        try:
            leg = self.broker.enter(inst, signal, lots=lots, target_points=0, risk=None,
                                    correlation_id=corr, product_type=self.product_type,
                                    strategy_id=self.strategy_id, stop_price=stop,
                                    with_protective_stop=True)
        except Exception as exc:
            self.store.update_order_intent(corr, 'FAILED', reason=str(exc))
            self.save_day()
            return f'Partial reentry failed: {exc}'
        self.store.update_order_intent(corr, 'FILLED', broker_order_id=leg.broker_order_id)
        filled = int(leg.remaining_quantity or leg.quantity)
        if filled != qty:
            position.execution_pending = (
                f'Partial reentry filled {filled} versus expected {qty}; reconcile before another exit')
            self.save_day()
            return position.execution_pending
        if leg.execution_pending:
            # Its stop failed and the sell that undoes it is unconfirmed: the next exit settles it.
            position.execution_pending = leg.execution_pending
        old_qty = position.remaining_quantity or 0
        total = old_qty + filled
        position.entry_price = ((position.entry_price * old_qty)
                                + (leg.entry_price * filled)) / total
        position.remaining_quantity = total
        position.lots = total // inst.lot_size
        position.highest_price = leg.entry_price
        position.exit_plan['partial_reentry'] = {
            'trade_id': leg.trade_id, 'quantity': filled, 'entry_price': leg.entry_price,
            'highest_price': leg.entry_price, 'stop_price': stop,
            'retrace_points': retrace, 'protective_order_id': leg.protective_order_id,
            'captured_points': captured}
        self.store.record_position_add(
            position.trade_id, lots=position.lots, quantity=position.quantity,
            remaining_quantity=position.remaining_quantity,
            entry_price=position.entry_price)
        self.save_day()
        if not retrace:
            return f'Reentered {lots} lot(s); SL {distance:.2f} points below at {stop:.2f}'
        return f'Reentered {lots} lot(s); SL and retrace are {distance:.2f} points'

    PARTIAL_RETRY_SECONDS = (2.0, 60.0)      # first wait after a failed target sell, longest wait

    def _partial_target_failed(self, p, leg):
        """The target sell failed: keep every lot protected and let the target try again."""
        p.exit_plan['partial_failed'] = p.remaining_quantity
        trade_id, _, wait = getattr(self, '_partial_retry', (None, 0.0, 0.0))
        first, longest = self.PARTIAL_RETRY_SECONDS
        wait = min(longest, wait * 2) if trade_id == p.trade_id and wait else first
        self._partial_retry = (p.trade_id, time.monotonic() + wait, wait)
        if leg:
            # Its broker stop was cancelled for this sell. The bot keeps watching its stop price.
            p.exit_plan['partial_reentry'] = {**leg, 'protective_order_id': None}
        if self.mode == 'live' and p.protective_order_id:
            try:
                if self.broker.settle_unsold(p):
                    self.broker.update_protective_stop(p)          # cover every held lot again
            except Exception as exc:
                self.store.event('WARNING', 'PARTIAL_TARGET_STOP_NOT_RESTORED', strategy_id=self.strategy_id,
                                 trade_id=p.trade_id, error=str(exc))
        self.save_day()

    def _rearm_failed_partial(self, p, price):
        """Arm a failed partial target again, once Dhan confirms that nothing was sold."""
        plan = p.exit_plan
        if (not plan.get('partial_failed') or tick_age.stale()
                or price < float(plan.get('partial_exit_price') or float('inf'))):
            return
        if plan['partial_failed'] != p.remaining_quantity:
            plan.pop('partial_failed')                             # the quantity changed since: not ours to retry
            return
        trade_id, due, wait = getattr(self, '_partial_retry', (None, 0.0, 0.0))
        if trade_id == p.trade_id and time.monotonic() < due:
            return
        if p.execution_pending:
            self._partial_retry = (p.trade_id, time.monotonic() + self.PARTIAL_RETRY_SECONDS[0], wait)
            try:
                if not self.broker.settle_unsold(p):
                    return
            except Exception:
                return                                             # still uncertain: ask again later
        plan.pop('partial_failed')
        plan['partial_done'] = False
        self.save_day()

    def _release_partial_reentry_protection(self, position):
        """Cancel the prior re-entry SL before another recurring partial sell."""
        leg = position.exit_plan.get('partial_reentry')
        if not leg:
            return True
        outcome = self._cancel_partial_reentry_protection(
            position, leg, 'Recurring Partial Target')
        if outcome == 'CANCELLED':
            position.exit_plan.pop('partial_reentry', None)
            self.save_day()
            return True
        # FILLED already reduced the position; PENDING requires reconciliation.
        return False

    def add_position_lots(self, lots):
        """Add to the held contract only after a fresh completed entry confirmation."""
        with self.lock:
            position = self._editable_position()
            count = integer(lots, 'Lots to add', 1)
            quote = self._quotes.get(position.security_id)
            now = quote.timestamp if quote else datetime.now(IST)
            allowed, reason = self._partial_reentry_conditions(position, now)
            if not allowed:
                raise ValueError('Add blocked: ' + reason)
            selected = self.call if position.side == 'CALL' else self.put
            if selected is None or selected.security_id != position.security_id:
                raise ValueError('Add blocked: the armed strike changed; use the current strategy strike')
            if self.mode == 'live' and position.hard_stop_price > 0 and not position.protective_order_id:
                raise ValueError('Add blocked: existing broker SL is unavailable; reconcile first')
            corr = f"{'NIC' if self.settings.index_name == 'NIFTY' else 'SIC'}{'L' if self.mode == 'live' else 'P'}-{now:%Y%m%d}-{uuid4().hex[:6]}-ADD"[:30]
            signal = EntrySignal(position.side, now, quote.price, quote.price)
            self.store.record_intent(
                corr, 'POSITION_ADD',
                {'trade_id': position.trade_id, 'lots': count, 'security_id': position.security_id},
                strategy_id=self.strategy_id, product_type=self.product_type,
                execution_mode=self.mode)
            try:
                leg = self.broker.enter(
                    selected, signal, lots=count, target_points=0, risk=None,
                    correlation_id=corr, product_type=self.product_type,
                    strategy_id=self.strategy_id, with_protective_stop=False)
            except Exception as exc:
                self.store.update_order_intent(corr, 'FAILED', reason=str(exc))
                raise
            filled = int(leg.remaining_quantity or leg.quantity)
            old_remaining = int(position.remaining_quantity or 0)
            total_remaining = old_remaining + filled
            old_quantity = int(position.quantity or old_remaining)
            position.entry_price = (
                (position.entry_price * old_remaining) + (leg.entry_price * filled)
            ) / total_remaining
            position.remaining_quantity = total_remaining
            position.quantity = old_quantity + filled
            position.lots = total_remaining // selected.lot_size
            # A confirmed add/reentry starts a fresh retrace observation window.
            position.highest_price = leg.entry_price
            if position.protective_order_id:
                try:
                    self.broker.update_protective_stop(position, quantity=total_remaining)
                except Exception as exc:
                    position.execution_pending = 'Added lots filled; broker SL resize needs reconciliation: ' + str(exc)
                    self.save_day()
                    raise PositionSyncPending(position.execution_pending) from exc
            self.store.update_order_intent(corr, 'FILLED', broker_order_id=leg.broker_order_id)
            self.store.record_position_add(
                position.trade_id, lots=position.lots, quantity=position.quantity,
                remaining_quantity=position.remaining_quantity,
                entry_price=position.entry_price)
            self.store.event(
                'INFO', 'POSITION_ADD_FILLED', strategy_id=self.strategy_id,
                trade_id=position.trade_id, correlation_id=corr,
                side=position.side, quantity=filled, lots=count,
                entry_price=leg.entry_price, reason='Configured-size re-entry')
            self.save_day()
            return {'ok': True, 'message': f'Added {count} lot(s) after completed entry confirmation',
                    'lots': position.lots, 'entry_price': position.entry_price}

    def _partial_reentry_exit_hit(self, position, tick):
        leg = position.exit_plan.get('partial_reentry')
        if not leg:
            return False
        leg['highest_price'] = max(float(leg.get('highest_price') or leg['entry_price']), tick.price)
        stop_hit = tick.price <= float(leg['stop_price'])
        retrace_points = float(leg.get('retrace_points') or 0)
        retrace_hit = retrace_points > 0 and leg['highest_price'] - tick.price >= retrace_points
        if not (stop_hit or retrace_hit):
            # Throttle the high-water-mark persistence (one fsync per tick otherwise).
            now_mono = time.monotonic()
            if now_mono - getattr(self, '_last_partial_leg_save', 0.0) >= 1.0:
                self._last_partial_leg_save = now_mono
                self.save_day()
            return False
        reason = 'Partial Reentry SL Hit' if stop_hit else 'Partial Reentry Retrace Exit'
        protection = self._cancel_partial_reentry_protection(position, leg, reason)
        if protection == 'FILLED':
            self._finish_partial_reentry_exit(position, reason, tick.price)
            return True
        if protection != 'CANCELLED':
            return True
        result = super().partial_close(int(leg['quantity']) // self._lot_size(position), reason, tick.price)
        if result.get('ok'):
            position.exit_plan.pop('partial_reentry', None)
            self._finish_partial_reentry_exit(
                position, reason, float(result.get('exit_price') or tick.price))
        return True

    def _finish_partial_reentry_exit(self, position, reason, price):
        """Disarm an impossible recurring partial after its re-entry leg exits."""
        plan = position.exit_plan
        remaining_lots = (position.remaining_quantity or 0) // self._lot_size(position)
        configured_lots = int(plan.get('partial_exit_lots') or 0)
        if configured_lots and remaining_lots <= configured_lots:
            plan['partial_done'] = True
        plan['partial_result'] = (
            f'Reentry completed, then {reason.lower()} at {float(price):.2f}; '
            f'{remaining_lots} lot(s) remain')
        self.save_day()

    # Only _cancel_partial_reentry_protection sets a pending mark with this prefix.
    REENTRY_SL_PENDING = 'Partial reentry SL '

    def _clear_reentry_sl_pending(self, position):
        """Drop this leg's own pending mark once its SL order has a confirmed outcome.

        Marks set by any other step (an unknown exit, an SL resize) stay."""
        if str(position.execution_pending or '').startswith(self.REENTRY_SL_PENDING):
            position.execution_pending = None

    def _book_reentry_stop(self, position, leg, order):
        """Book the bought-back lots that their own broker stop sold; returns the fill price."""
        order_id = leg['protective_order_id']
        qty = int(order.get('filledQty') or order.get('tradedQty') or leg['quantity'])
        price = float(order.get('averageTradedPrice') or order.get('averagePrice') or leg['stop_price'])
        fill = Fill(str(order_id), str(order.get('correlationId') or ''),
                    position.security_id, qty, price, datetime.now(IST),
                    strategy_id=self.strategy_id, product_type=self.product_type)
        position.remaining_quantity = max(0, (position.remaining_quantity or 0) - qty)
        position.lots = max(0, position.remaining_quantity // self._lot_size(position))
        # Against the blended entry, like every other sell: the lots still held keep it, so
        # using the leg's own price would count the difference between the two twice.
        pnl = (price - position.entry_price) * qty
        self.realized_pnl += pnl
        self.store.record_partial_exit(position.trade_id, position.remaining_quantity, fill, pnl)
        position.exit_plan.pop('partial_reentry', None)
        self._clear_reentry_sl_pending(position)
        self.save_day()
        return price

    def settle_filled_reentry_stop(self):
        """Book a buy-back stop that filled at Dhan while the bot's own ticks never reached it.

        The stop fills on the exchange's touch, the bot's check needs a tick at that price. On
        8 Dec 2026 the bot showed 3 lots for 11 minutes after Dhan had sold two. Runs with the
        regular broker check; it only reads orders."""
        position = self.position
        leg = position.exit_plan.get('partial_reentry') if position else None
        find = getattr(self.broker, 'filled_stop_order', None)
        if self.mode != 'live' or not leg or not leg.get('protective_order_id') or find is None:
            return False
        mark = str(position.execution_pending or '')
        if mark and not mark.startswith(self.REENTRY_SL_PENDING):
            return False                       # another order is unsettled: the next exit sorts it out
        order = find(leg['protective_order_id'])
        if order is None:
            return False
        price = self._book_reentry_stop(position, leg, order)
        self._finish_partial_reentry_exit(position, 'Partial Reentry SL Hit', price)
        self.store.event('INFO', 'REENTRY_STOP_BOOKED', strategy_id=self.strategy_id,
                         trade_id=position.trade_id, price=price,
                         remaining_quantity=position.remaining_quantity)
        return True

    def _cancel_partial_reentry_protection(self, position, leg, reason):
        order_id = leg.get('protective_order_id')
        if self.mode != 'live' or not order_id:
            return 'CANCELLED'
        try:
            status = self.broker._cancel_order(order_id)
            if status != 'TRADED':
                if status in {'CANCELLED', 'REJECTED', 'EXPIRED'}:
                    leg['protective_order_id'] = None
                    self._clear_reentry_sl_pending(position)
                    return 'CANCELLED'
                position.execution_pending = f'{self.REENTRY_SL_PENDING}status is {status}; reconcile before another exit'
                self.save_day()
                return 'PENDING'
            self._book_reentry_stop(position, leg, self.broker.order_by_id(order_id))
            return 'FILLED'
        except Exception as exc:
            position.execution_pending = f'{self.REENTRY_SL_PENDING}cancellation needs reconciliation: {exc}'
            self.save_day()
            return 'PENDING'

    def close(self, reason, price):
        position = self.position
        if position:
            # A full risk/strategy exit always cancels an unfilled add request.
            position.exit_plan.pop('pending_partial_reentry', None)
        leg = position.exit_plan.get('partial_reentry') if position else None
        if leg:
            outcome = self._cancel_partial_reentry_protection(position, leg, reason)
            if outcome == 'PENDING':
                return
            if outcome == 'CANCELLED':
                position.exit_plan.pop('partial_reentry', None)
        return super().close(reason, price)

    def status(self, prices):
        signal = self._signal()
        now = datetime.now(IST)
        blocking_reason = self.entry_gate_reason
        if self.manual_paused:
            blocking_reason = 'PAUSED'
        elif self.position is None and not self._entry_time_allowed(now):
            start = getattr(self, 'entry_window_start', self.settings.entry_start)
            end = getattr(self, 'entry_window_end',
                          self.settings.ma_crossover_mandatory_exit_time)
            blocking_reason = (f'WAITING_FOR_ENTRY_WINDOW_{start:%H_%M}'
                               if now.time() < start else
                               f'ENTRY_WINDOW_CLOSED_{end:%H_%M}')
        option_signals = {}
        for side, instrument in (('CALL', self.call), ('PUT', self.put)):
            bars = self.candles.get(instrument.security_id, []) if instrument else []
            fresh = self._option_entry_bar_usable(now, bars)
            trend = self._option_entry_trend(instrument.security_id) if instrument and bars else 'NEUTRAL'
            option_signals[side] = {
                'symbol': instrument.symbol if instrument else None,
                'trend': trend,
                'fresh': fresh,
                'green': fresh and trend == 'UP',
            }
        option_signals_3m = {}
        need_3m = self._option_3m_required()
        if any(need_3m):
            for side, instrument in (('CALL', self.call), ('PUT', self.put)):
                trend = (self._option_entry_trend_3m(instrument.security_id, now)
                         if instrument else 'NEUTRAL')
                option_signals_3m[side] = {'symbol': instrument.symbol if instrument else None,
                                           'trend': trend, 'fresh': trend != 'NEUTRAL'}
            option_signals_3m['required'] = {'selected': need_3m[0], 'opposite': need_3m[1]}
        matrix = dict(valid=signal.valid, counts=signal.counts, checks=signal.checks,
                      values=signal.values, required_count=signal.required_count,
                      option_signals=option_signals, option_signals_3m=option_signals_3m,
                      entry_required_count=signal.required_count + 2 + sum(need_3m),
                      index_timeframe_minutes=getattr(self, 'entry_timeframe_minutes', 3),
                      entry_timeframe=f'INDEX_{getattr(self, "entry_timeframe_minutes", 3)}M_OPTION_1M')
        if not self.position and not self.manual_paused and self._entry_time_allowed(now):
            blocking_reason = signal.blocking_reason
            if signal.entry_side:
                side = signal.entry_side
                opposite = 'PUT' if side == 'CALL' else 'CALL'
                instrument = self.call if side == 'CALL' else self.put
                quote = self._quotes.get(instrument.security_id) if instrument else None
                if not quote or not 0 <= (now - quote.timestamp).total_seconds() <= 10:
                    blocking_reason = 'WAITING_FOR_FRESH_SELECTED_OPTION_QUOTE'
                elif not all(value['fresh'] for value in option_signals.values()):
                    blocking_reason = 'WAITING_FOR_FRESH_OPTION_SUPERTREND'
                elif not option_signals[side]['green']:
                    blocking_reason = 'WAITING_FOR_SELECTED_OPTION_GREEN'
                elif option_signals[opposite]['trend'] != 'DOWN':
                    blocking_reason = 'WAITING_FOR_OPPOSITE_OPTION_RED'
                elif need_3m[0] and option_signals_3m[side]['trend'] == 'NEUTRAL':
                    blocking_reason = 'WAITING_FOR_FRESH_SELECTED_OPTION_3M_SUPERTREND'
                elif need_3m[0] and option_signals_3m[side]['trend'] != 'UP':
                    blocking_reason = 'WAITING_FOR_SELECTED_OPTION_3M_GREEN'
                elif need_3m[1] and option_signals_3m[opposite]['trend'] == 'NEUTRAL':
                    blocking_reason = 'WAITING_FOR_FRESH_OPPOSITE_OPTION_3M_SUPERTREND'
                elif need_3m[1] and option_signals_3m[opposite]['trend'] != 'DOWN':
                    blocking_reason = 'WAITING_FOR_OPPOSITE_OPTION_3M_RED'
                else:
                    blocking_reason = self.entry_gate_reason or 'ENTRY_READY'
        quote_health = {}
        for name, instrument in (('INDEX', self.nifty), ('CALL', self.call), ('PUT', self.put)):
            quote = self._quotes.get(instrument.security_id) if instrument else None
            quote_health[name] = {
                'timestamp': quote.timestamp.isoformat() if quote else None,
                'age_seconds': ((now-quote.timestamp).total_seconds() if quote else None),
            }
        return dict(strategy_id=self.strategy_id, enabled=True, mode=self.mode,
                    phase=self.phase, state=self.phase, message=self.message,
                    manual_paused=self.manual_paused, realized_pnl=self.realized_pnl,
                    position=self.position.to_dict() if self.position else None,
                    trade_controls=self.trade_controls(), index_signals=matrix,
                    quote_health=quote_health,
                    conditions={'blocking_reason': blocking_reason},
                    contracts={side: dict(symbol=inst.symbol if inst else None,
                                          security_id=inst.security_id if inst else None,
                                          strike=inst.strike if inst else None,
                                          lot_size=inst.lot_size if inst else None,
                                          ltp=prices.get(inst.security_id) if inst else None)
                               for side, inst in (('CALL', self.call), ('PUT', self.put))})

    def configured_target_lots(self, position, now):
        return int(self.trade_controls()['entry_lots'])

    def entry_lots_for_order(self, side, price):
        return self.cycle_entry_lots(self.runtime_entry_lots)

    def enter(self, side: Side, now: datetime, reference_price: float | None = None) -> None:
        self.load_trade_controls()
        inst = self.call if side == "CALL" else self.put
        if not inst: return
        bars = self.candles.get(inst.security_id, []); price = reference_price if reference_price is not None else bars[-1].close
        cycle = self._entry_cycle()
        cycle_stage = int(cycle['fills']) if cycle.get('side') == side else 0
        is_reentry = cycle_stage > 0
        try:
            entry_lots = self.entry_lots_for_order(side, price)
        except ValueError as exc:
            self.entry_gate_reason = 'FUNDS_SIZING_UNAVAILABLE'
            self.set_phase('ENTRY_BLOCKED', str(exc))
            return
        if entry_lots < 1:
            self.entry_gate_reason = 'FUNDS_BELOW_ONE_LOT'
            self.set_phase('ENTRY_BLOCKED', 'Selected funds budget cannot cover one complete lot')
            return
        target_points, stop_points = self.cycle_entry_distances()
        stop = round_to_tick(max(inst.tick_size, price - stop_points), inst.tick_size, "down")
        prefix = ('NIC' if self.settings.index_name == 'NIFTY' else 'SIC') + ('L' if self.mode == 'live' else 'P')
        self.entry_attempts_today += 1
        corr = f"{prefix}-{now:%Y%m%d}-{uuid4().hex[:8]}-E"[:30]; signal = EntrySignal(side, now, price, price, limit_price=getattr(self, '_dashboard_limit_price', None))
        self.store.record_intent(corr, "ENTRY", {"side": side, "security_id": inst.security_id, "lots": entry_lots, "trigger": price}, strategy_id=self.strategy_id, product_type=self.product_type, execution_mode=self.mode)
        try:
            pos = self.broker.enter(inst, signal, lots=entry_lots, target_points=target_points, risk=None, correlation_id=corr, product_type=self.product_type, strategy_id=self.strategy_id, stop_price=stop, with_protective_stop=stop_points > 0)
            pos.is_reentry = is_reentry
            pos.entry_stage = cycle_stage
        except Exception as exc:
            self.store.update_order_intent(corr, "FAILED", reason=str(exc))
            if self.mode == "live" and not isinstance(exc, PositionSyncPending):
                self._pause_after_live_entry_failure(side, str(exc), corr)
            self.save_day()
            self.set_phase("ENTRY_FAILED", str(exc)); return
        self._after_entry_fill(pos, side, corr, inst, signal, cycle)

    def adopt_combined_entry(self, side, now, pos, signal):
        """Book this worker's share of a combined order placed by a peer deployment.

        The order is already filled; only this worker's own bookkeeping runs.
        """
        self.load_trade_controls()
        cycle = self._entry_cycle()
        cycle_stage = int(cycle['fills']) if cycle.get('side') == side else 0
        pos.is_reentry = cycle_stage > 0
        pos.entry_stage = cycle_stage
        self.entry_attempts_today += 1
        inst = self.call if side == "CALL" else self.put
        self.store.record_intent(pos.trade_id, "ENTRY", {
            "side": side, "security_id": pos.security_id, "lots": pos.lots,
            "trigger": signal.trigger_price, "combined_order_id": pos.broker_order_id,
            "combined_leader": pos.exit_plan.get('combined_leader')},
            strategy_id=self.strategy_id, product_type=self.product_type, execution_mode=self.mode)
        self._after_entry_fill(pos, side, pos.trade_id, inst, signal, cycle)

    def _after_entry_fill(self, pos, side, corr, inst, signal, cycle):
        combined = dict(pos.exit_plan) if pos.exit_plan else {}
        self.store.update_order_intent(corr, "FILLED", broker_order_id=pos.broker_order_id)
        self.trailing_ma_mode = None
        self.supertrend_trail = {"lots": 0, "target_exited": False, "seen_green": False}
        self.position = pos
        if cycle.get('side') != side:
            self._save_entry_cycle({**cycle, 'side': side, 'fills': 0})
        self.record_cycle_entry()
        state = self._entry_cycle()
        state.update(option_reset_pair=None, option_reset_bar=None)
        self._save_entry_cycle(state)
        self.start_exit_plan(pos)
        if combined.get('combined_order_id'):
            pos.exit_plan.update({k: v for k, v in combined.items() if k.startswith('combined_')})
        self.trades_today += 1
        self.store.record_entry(pos, self.mode)
        self.set_phase("POSITION_OPEN", pos.symbol)
        self.save_day()
        self.telegram.notify_entry_filled(
            side=pos.side, strike=pos.strike, lots=pos.lots, quantity=pos.quantity,
            entry_price=pos.entry_price, target_price=pos.target_price,
            hard_stop_price=pos.hard_stop_price, mode=self.mode,
            strategy_name=self.strategy_name, symbol=pos.symbol,
            entry_time=pos.entry_time, trade_id=pos.trade_id, expiry=inst.expiry,
            product_type=pos.product_type, entry_order_id=pos.broker_order_id,
            protective_order_id=pos.protective_order_id,
            signal_reference=signal.trigger_price)

