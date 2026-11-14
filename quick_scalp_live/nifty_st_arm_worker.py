"""Nifty 3m Supertrend arm with fresh 1m option-pair confirmation."""
from datetime import timedelta
from math import ceil, floor

from .broker import DhanLiveBroker, round_to_tick
from .indicators import calculate_supertrend
from .index_consensus_worker import IndexConsensusWorker
from .ma_worker import MaCrossoverWorker
from .ma_worker import IST
from .marketdata import aggregate_1m_to_3m
from .trade_controls import integer, positive, nonnegative
from datetime import datetime


class NiftyStArmWorker(IndexConsensusWorker):
    strategy_id = 'NIFTY_ST_ARM'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.strategy_id = 'NIFTY_ST_ARM'
        self.strategy_name = 'Nifty ST Arm + Option Confirmation'

    def _entry_index_names(self):
        return ('NIFTY',)

    def _selected_strikes(self, spot):
        step = self.settings.strike_step
        atm = floor((spot + step / 2) / step) * step
        return atm, atm

    def trade_controls(self):
        saved = self.store.load_runtime_settings(
            self.mode, self.strategy_id + '_CONTROLS') or {}
        return dict(
            entry_lots=int(saved.get('entry_lots', 2)),
            target_points=float(saved.get('target_points', 10)),
            sl_points=float(saved.get('sl_points', 10)),
            exit_rule='HELD_OR_OPPOSITE_1M',
            trailing_mode='OFF', trailing_lots=0,
            partial_exit_lots=0, partial_exit_price=0,
            retrace_points=float(saved.get('retrace_points', 0)),
            retrace_percent=float(saved.get('retrace_percent', 0)),
        )

    def update_trade_controls(self, values):
        current = self.trade_controls()
        current['entry_lots'] = integer(
            values.get('entry_lots', current['entry_lots']), 'Entry lots', 2)
        current['target_points'] = positive(
            values.get('target_points', current['target_points']),
            'Partial target points')
        current['sl_points'] = positive(
            values.get('sl_points', current['sl_points']), 'Initial SL points')
        current['retrace_points'] = nonnegative(
            values.get('retrace_points', current['retrace_points']), 'Retrace points')
        current['retrace_percent'] = nonnegative(
            values.get('retrace_percent', current['retrace_percent']), 'Retrace percent')
        if current['retrace_percent'] not in (0, 10, 20):
            raise ValueError('Select fixed points, 10%, or 20% retrace')
        self.store.save_runtime_settings(
            self.mode, current, self.strategy_id + '_CONTROLS')
        self.load_trade_controls()
        return {'ok': True, 'message': 'Saved for next entry', 'settings': current}

    update_runtime_settings = update_trade_controls

    def start_exit_plan(self, pos):
        controls = self.trade_controls()
        lots = max(1, int(pos.lots))
        dashboard_entry = bool(getattr(self, '_dashboard_entry', False))
        partial_lots = ceil(lots / 2) if lots > 1 and not dashboard_entry else 0
        pos.target_price = 0
        pos.exit_plan = {
            **controls,
            'target_enabled': False,
            'partial_exit_lots': partial_lots,
            'partial_exit_price': (pos.entry_price + controls['target_points']
                                   if partial_lots else 0),
            'partial_done': False,
            'partial_result': None,
            'cost_stop_armed': False,
            'entry_source': 'DASHBOARD' if dashboard_entry else 'SIGNAL',
        }

    def dashboard_enter(self, side, now=None):
        side = str(side).upper()
        if side not in {'CALL', 'PUT'}:
            raise ValueError('Select CALL or PUT')
        if self.position is not None:
            raise ValueError('Position already open')
        if self.manual_paused:
            raise ValueError('Resume N4 before dashboard entry')
        now = now or datetime.now(IST)
        instrument = self.call if side == 'CALL' else self.put
        if instrument is None or self._rest is None:
            raise ValueError(f'{side} contract or market depth is not ready')
        callback = getattr(self, '_can_enter_callback', None)
        if callback:
            allowed, reason = callback(self.strategy_id, side)
            if not allowed:
                raise ValueError(reason)
        self._dashboard_entry = True
        try:
            bid = round_to_tick(self._rest.best_bid(instrument), instrument.tick_size, 'down')
            self._dashboard_limit_price = bid
            self.enter(side, now, bid)
        finally:
            self._dashboard_entry = False
            self._dashboard_limit_price = None
        if self.position is None:
            raise ValueError(self.message or 'Bid limit entry did not fill')
        return {'ok': True, 'message': f'{side} bid-limit entry filled (limit {bid:.2f})',
                'trade_id': self.position.trade_id}

    def partial_close(self, lots, reason='Manual Partial Exit', reference_price=None):
        position = self.position
        result = super(IndexConsensusWorker, self).partial_close(
            lots, reason, reference_price)
        if (reason != 'Configured Partial Target' or not result.get('ok')
                or self.position is not position or position is None):
            return result
        old_stop = position.hard_stop_price
        position.hard_stop_price = position.entry_price
        try:
            if self.mode == 'live' and isinstance(self.broker, DhanLiveBroker):
                self.broker.update_protective_stop(position)
        except Exception as exc:
            position.hard_stop_price = old_stop
            position.exit_plan['cost_stop_error'] = str(exc)
            result['cost_stop'] = f'Cost SL update failed: {exc}'
        else:
            position.exit_plan['cost_stop_armed'] = True
            position.exit_plan.pop('cost_stop_error', None)
            result['cost_stop'] = f'SL moved to cost {position.entry_price:.2f}'
        self.save_day()
        return result

    def _check_signal_exit(self, now):
        position = self.position
        if position is None:
            return
        nifty_bars = aggregate_1m_to_3m(
            self.candles.get(self.nifty.security_id, []))
        if (nifty_bars
                and 0 <= (now - nifty_bars[-1].timestamp - timedelta(minutes=3)).total_seconds() < 180):
            trend = calculate_supertrend(nifty_bars, 21, 1.0).trend
            against = 'DOWN' if position.side == 'CALL' else 'UP'
            if trend == against:
                self.close('Nifty 3m Supertrend reversed',
                           position.last_price or position.entry_price)
                return
        current = self.call if position.side == 'CALL' else self.put
        opposite = self.put if position.side == 'CALL' else self.call
        histories = [self.candles.get(inst.security_id, []) if inst else []
                     for inst in (current, opposite)]
        if not all(histories):
            return
        stamps = {bars[-1].timestamp for bars in histories}
        if (len(stamps) != 1
                or not all(0 <= (now - bars[-1].timestamp - timedelta(minutes=1)).total_seconds() < 60
                           for bars in histories)):
            return
        current_trend = self._option_trend(current.security_id)
        opposite_trend = self._option_trend(opposite.security_id)
        if current_trend == 'DOWN':
            self.close('Held strike 1m Supertrend reversed',
                       position.last_price or position.entry_price)
        elif opposite_trend == 'UP':
            self.close('Opposite strike 1m Supertrend reversed',
                       position.last_price or position.entry_price)

    def status(self, prices):
        result = super().status(prices)
        result['entry_model'] = 'NIFTY_3M_ARM_OPTION_PAIR_1M'
        result['strategy_name'] = self.strategy_name
        return result
