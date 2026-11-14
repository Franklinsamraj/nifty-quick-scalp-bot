"""S2: Sensex/Bank 5m+3m direction plus option-pair 1m confirmation."""
from datetime import time
from types import SimpleNamespace
from .index_consensus_worker import IndexConsensusWorker


class SensexStWorker(IndexConsensusWorker):
    entry_window_start = time(9, 31)
    entry_window_end = time(15, 0)
    partial_reentry_minimum_points = 0
    partial_reentry_uses_current_alignment = True
    reentry_reconciles_configured_lots = True
    EXIT_RULES = set(IndexConsensusWorker.SIMPLE_ST_EXIT_RULES)
    LEGACY_RULES = {'NIFTY_TWO_OF_THREE_1M', 'PRIMARY_INDEX_3M', 'PRIMARY_INDEX_5M',
                    'HELD_OPTION', 'TWO_INDICES', 'ANY_INDEX'}

    def _entry_index_names(self):
        # S2 uses Sensex plus Bank Nifty at every staged index gate.
        return ('SENSEX', 'BANKNIFTY')

    def trade_controls(self):
        controls = super().trade_controls()
        saved = self.store.load_runtime_settings(self.mode, self.strategy_id + '_CONTROLS') or {}
        rule = saved.get('exit_rule', 'INDEX_ST_3M')
        controls['exit_rule'] = rule if rule in self.EXIT_RULES else 'INDEX_ST_3M'
        return controls

    def _check_signal_exit(self, now):
        if self.position is None:
            return
        rule = self.position.exit_plan.get('exit_rule', 'INDEX_ST_3M')
        if rule in self.LEGACY_RULES:
            rule = 'INDEX_ST_3M'
            self.position.exit_plan['exit_rule'] = rule
            self.save_day()
        self._check_simple_st_exit(now, rule)

    def _signal(self, now=None, *, include_running=False, timeframe_minutes=None):
        if timeframe_minutes is not None:
            return super()._signal(now, include_running=include_running, timeframe_minutes=timeframe_minutes)
        readings = {minutes: super(SensexStWorker, self)._signal(
            now, include_running=False, timeframe_minutes=minutes)
                    for minutes in (5, 3)}
        names = self._entry_index_names()
        # Sensex/Bank Nifty 1m is intentionally excluded. The shared evaluator
        # separately requires the fresh selected/opposite option 1m pair.
        checks = {side: {f'{name}_{minutes}M': bool(signal.checks[side].get(name))
            for minutes, signal in readings.items() for name in names}
            for side in ('CALL', 'PUT')}
        counts = {side: sum(row.values()) for side, row in checks.items()}
        higher_count = len(names) * 2
        armed = next((candidate for candidate in ('CALL', 'PUT')
                      if sum(checks[candidate][f'{name}_{minutes}M']
                             for name in names for minutes in (5, 3)) == higher_count), None)
        side = armed
        valid = bool(armed)
        reason = ('WAITING_FOR_SENSEX_5M_3M_ALIGNMENT' if not armed
                  else 'ENTRY_READY')
        return SimpleNamespace(
            valid=valid, entry_side=side, armed_side=armed,
            blocking_reason=reason, counts=counts, checks=checks,
            required_count=len(names) * 2, timeframe_minutes=5,
            values={f'{name}_{minutes}M': {
                **signal.values[name],
                'fresh': signal.values[name].get('trend') in {'UP', 'DOWN'},
                'timeframe_minutes': minutes}
                for minutes, signal in readings.items() for name in names})

    _conditions = _signal

    def status(self, prices):
        result = super().status(prices)
        result['index_signals']['index_timeframes_minutes'] = [5, 3]
        result['index_signals']['entry_timeframe'] = 'SENSEX_BANKNIFTY_5M_3M_DIRECTION_THEN_OPTION_1M_ENTRY'
        if result.get('position') and result['position']['exit_plan'].get('exit_rule') in self.LEGACY_RULES:
            result['position']['exit_plan']['exit_rule'] = 'INDEX_ST_3M'
        return result
