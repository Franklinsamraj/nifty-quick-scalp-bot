"""N2: aligned completed Nifty 5m/3m arm, then option 1m confirmation."""
from datetime import datetime, time, timedelta
from types import SimpleNamespace
import math
from .index_consensus_worker import IndexConsensusWorker
from .trade_controls import integer
from .ma_worker import IST


def funds_lots(available, percent, premium, lot_size):
    """Whole lots within the selected budget, reserving fees and price movement."""
    values = (float(available), float(percent), float(premium), float(lot_size))
    available, percent, premium, lot_size = values
    if not all(math.isfinite(value) for value in values) or premium <= 0 or lot_size <= 0:
        raise ValueError('Valid funds, premium and lot size are required')
    budget = max(0, available) * percent / 100
    return max(0, math.floor(max(0, budget - 50) / (premium * lot_size * 1.01)))


class NiftyStWorker(IndexConsensusWorker):
    scheduled_entry_only = True
    retrace_after_1515 = True
    lock_strikes_while_armed = False
    entry_timeframe_minutes = 5
    entry_window_start = time(9, 15)
    entry_window_end = time(15, 0)
    partial_reentry_minimum_points = 0
    partial_reentry_uses_current_alignment = True
    partial_reentry_timeframes = (3,)
    # Re-enter the exact confirmed partial-exit quantity.  Funds sizing applies
    # to a new position, not to restoration of a partial lot after its fresh
    # entry conditions pass.
    reentry_reconciles_configured_lots = False
    EXIT_RULES = set(IndexConsensusWorker.SIMPLE_ST_EXIT_RULES)
    LEGACY_RULES = {'NIFTY_TWO_OF_THREE_1M', 'PRIMARY_INDEX_3M', 'PRIMARY_INDEX_5M',
                    'HELD_OPTION', 'TWO_INDICES', 'ANY_INDEX'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.strategy_name = 'Nifty ST'
        # Keep the existing strategy ID so settings, trades and risk state persist.
        self.indices = {'NIFTY': self.nifty}

    def trade_controls(self):
        controls = super().trade_controls()
        saved = self.store.load_runtime_settings(self.mode, self.strategy_id + '_CONTROLS') or {}
        rule = saved.get('exit_rule', 'INDEX_ST_3M')
        controls['exit_rule'] = rule if rule in self.EXIT_RULES else 'INDEX_ST_3M'
        controls['funds_percent'] = int(saved.get('funds_percent', 0))
        legacy_offset = int(saved.get('strike_offset', 0))
        controls['call_strike_offset'] = int(saved.get('call_strike_offset', legacy_offset))
        controls['put_strike_offset'] = int(saved.get('put_strike_offset', legacy_offset))
        return controls

    def update_trade_controls(self, values):
        previous = self.trade_controls()
        percent = integer(values.get('funds_percent', previous['funds_percent']),
                          'Funds percent (0 for fixed lots, 1–100 for funds sizing)', 0, 100)
        call_offset = integer(values.get('call_strike_offset', previous['call_strike_offset']),
                              'CE strike offset', -1, 1)
        put_offset = integer(values.get('put_strike_offset', previous['put_strike_offset']),
                             'PE strike offset', -1, 1)
        offset_changed = (call_offset != previous['call_strike_offset'] or
                          put_offset != previous['put_strike_offset'])
        self._updating_sizing = percent != previous['funds_percent'] or offset_changed
        try:
            result = super().update_trade_controls(values)
        finally:
            self._updating_sizing = False
        key = self.strategy_id + '_CONTROLS'
        saved = self.store.load_runtime_settings(self.mode, key) or {}
        saved['nifty_st_exit_default_version'] = 2
        saved.pop('strike_offset', None)
        saved.update(funds_percent=percent, call_strike_offset=call_offset,
                     put_strike_offset=put_offset)
        self.store.save_runtime_settings(self.mode, saved, key)
        self.load_trade_controls()
        # Re-evaluate the selected offsets on the next flat refresh.
        if offset_changed and self.position is None:
            self._force_strike_refresh = True
            if self._rest is not None:
                try:
                    self.check_dynamic_strike_switch(
                        None, datetime.now(IST), self._rest, self.subscribe)
                except Exception as exc:
                    result['message'] = 'Offsets saved; monitored strikes waiting for data: ' + str(exc)
        elif offset_changed:
            self._force_strike_refresh = True
        result['settings'] = self.trade_controls()
        result.setdefault('message', 'Saved')
        if offset_changed and self._force_strike_refresh:
            result['message'] = ('Offsets saved; monitored strikes update when flat'
                                 if self.position else
                                 'Offsets saved; waiting for fresh index data to update monitored strikes')
        elif offset_changed:
            result['message'] = 'Offsets saved; monitored CE and PE updated from current ATM'
        return result

    update_runtime_settings = update_trade_controls

    def _selected_strikes(self, spot):
        step = self.settings.strike_step
        atm = math.floor((spot + step / 2) / step) * step
        controls = self.trade_controls()
        return (atm - controls['call_strike_offset'] * step,
                atm + controls['put_strike_offset'] * step)

    def cycle_allows_entry(self, side, valid=True):
        # N2 may start a new position whenever its full entry gate is valid.
        # Keep cycle bookkeeping, but do not require a signal break/restoration.
        super().cycle_allows_entry(side, valid)
        return bool(side and valid)

    def _available_entry_funds(self):
        try:
            broker = self.broker
            if getattr(broker, 'execution_budget', None) is not None:
                return broker.available_entry_funds()
            if getattr(broker, '_entry_snapshot_thread', None) is not None:
                funds = broker.entry_snapshot()['funds']
            else:
                rest = getattr(broker, 'rest', None) or self._rest
                funds = rest.fund_limits()
            available = float(funds.get('availabelBalance', funds.get('availableBalance')))
            if not math.isfinite(available) or available < 0:
                raise ValueError('Invalid available balance')
            return available
        except Exception as exc:
            raise ValueError('Fresh execution-broker funds are unavailable') from exc

    def entry_lots_for_order(self, side, price):
        percent = self.trade_controls()['funds_percent']
        if not percent:
            return super().entry_lots_for_order(side, price)
        instrument = self.call if side == 'CALL' else self.put
        available = self._available_entry_funds()
        lots = funds_lots(available, percent, price, instrument.lot_size)
        if hasattr(self.broker, 'affordable_lots'):
            return self.broker.affordable_lots(instrument, lots, price, self.product_type,
                                                available * percent / 100)
        return lots

    def start_exit_plan(self, pos):
        super().start_exit_plan(pos)
        if self.trade_controls()['funds_percent']:
            pos.exit_plan['funds_initial_lots'] = pos.lots
            pos.exit_plan['partial_exit_lots'] = min(
                int(pos.exit_plan.get('partial_exit_lots') or 0), max(0, pos.lots-1))

    def _reconcile_configured_entry_lots(self, now):
        if getattr(self, '_updating_sizing', False):
            return 'Sizing saved; waiting for next completed entry confirmation'
        return super()._reconcile_configured_entry_lots(now)

    def _migrate_pending_configured_reentry(self, now):
        """Preserve an in-flight partial re-entry created by the old sizing rule."""
        position = self.position
        if not position:
            return
        plan = position.exit_plan
        state = plan.get('configured_size_reentry') or {}
        missing = int(state.get('missing_lots') or 0)
        if (not plan.get('partial_done') or missing <= 0
                or plan.get('pending_partial_reentry') or plan.get('partial_reentry')):
            return
        points = float(plan.get('partial_target_points') or max(
            0, float(plan.get('partial_exit_price') or 0) - position.entry_price))
        plan['pending_partial_reentry'] = {
            'quantity': missing * self._lot_size(position),
            'captured_points': points,
            'after_bar': None,
            'last_checked_bar': None,
            'requested_at': now.isoformat(),
            'cycle_lots': int(plan.get('partial_exit_lots') or missing),
            'cycle_points': points,
        }
        plan.pop('configured_size_reentry', None)
        self.save_day()

    def on_completed_candle(self, candle, now, can_enter):
        self._migrate_pending_configured_reentry(now)
        return super().on_completed_candle(candle, now, can_enter)

    def configured_target_lots(self, position, now):
        percent = self.trade_controls()['funds_percent']
        if not percent:
            return super().configured_target_lots(position, now)
        held = int(position.remaining_quantity or 0) // self._lot_size(position)
        initial = int(position.exit_plan.get('funds_initial_lots',
                      position.exit_plan.get('entry_lots', held)))
        missing = max(0, initial-held)
        if not missing:
            return held
        quote = self._quotes.get(position.security_id)
        if quote is None or not 0 <= (now-quote.timestamp).total_seconds() <= 10:
            raise ValueError('Wait for a fresh held-option quote')
        affordable = funds_lots(self._available_entry_funds(), percent, quote.price,
                               self._lot_size(position))
        return held + min(missing, affordable)

    def _signal(self, now=None, *, include_running=False, timeframe_minutes=None):
        if timeframe_minutes is not None:
            return super()._signal(now, include_running=include_running,
                                   timeframe_minutes=timeframe_minutes)
        readings = {minutes: super(NiftyStWorker, self)._signal(
            now, timeframe_minutes=minutes) for minutes in (5, 3)}
        trends = {minutes: signal.values.get('NIFTY', {}).get('trend')
                  for minutes, signal in readings.items()}
        valid = all(trend in {'UP', 'DOWN'} for trend in trends.values())
        checks = {side: {f'NIFTY_{minutes}M': trend == direction
                         for minutes, trend in trends.items()}
                  for side, direction in (('CALL', 'UP'), ('PUT', 'DOWN'))}
        counts = {side: sum(row.values()) for side, row in checks.items()}
        armed = next((side for side, count in counts.items()
                      if valid and count == 2), None)
        reason = ('WAITING_FOR_COMPLETED_NIFTY_5M_3M' if not valid else
                  'ENTRY_READY' if armed else 'WAITING_FOR_NIFTY_5M_3M_ALIGNMENT')
        return SimpleNamespace(valid=valid, entry_side=armed, armed_side=armed,
                               blocking_reason=reason, checks=checks, counts=counts,
                               required_count=2, timeframe_minutes=5,
                               values={f'NIFTY_{minutes}M': {**signal.values['NIFTY'],
                                       'fresh': signal.valid, 'timeframe_minutes': minutes}
                                       for minutes, signal in readings.items()})

    _conditions = _signal

    def _check_signal_exit(self, now):
        if self.position is None:
            return
        rule = self.position.exit_plan.get('exit_rule', 'INDEX_ST_3M')
        if rule in self.LEGACY_RULES:
            rule = 'INDEX_ST_3M'
            self.position.exit_plan['exit_rule'] = rule
            self.save_day()
        self._check_simple_st_exit(now, rule)

    def status(self, prices):
        result = super().status(prices)
        quote = self._quotes.get(self.nifty.security_id)
        bars = self.candles.get(self.nifty.security_id, [])
        reference = quote.price if quote else bars[-1].close if bars else None
        step = self.settings.strike_step
        result['atm_strike'] = (math.floor((reference + step / 2) / step) * step
                                if reference is not None else None)
        result['strike_refresh_pending'] = bool(getattr(self, '_force_strike_refresh', False)
                                                 or getattr(self, '_strike_refresh_future', None))
        result['strategy_name'] = self.strategy_name
        result['index_signals']['index_timeframes_minutes'] = [5, 3]
        result['index_signals']['entry_timeframe'] = 'INDEX_5M_3M_ARM_OPTION_1M_ENTRY'
        if result.get('position'):
            plan = result['position']['exit_plan']
            if plan.get('exit_rule') in self.LEGACY_RULES:
                plan['exit_rule'] = 'INDEX_ST_3M'
        return result
