"""Persisted per-strategy controls and per-position exit allocation."""
from __future__ import annotations

import math
from datetime import timedelta

from .indicators import calculate_supertrend
from .session_exits import late_session, option_pair_exit, LATE_EXIT_RULE
from . import exit_ladder


def integer(value, label, minimum=0, maximum=100):
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a whole number")
    number = float(value)
    if not math.isfinite(number) or number != int(number) or not minimum <= number <= maximum:
        raise ValueError(f"{label} must be a whole number from {minimum} to {maximum}")
    return int(number)


def positive(value, label):
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a number")
    number = float(value)
    if not math.isfinite(number) or not 0 < number <= 1000000:
        raise ValueError(f"{label} must be finite and positive")
    return number


def nonnegative(value, label):
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a number")
    number = float(value)
    if not math.isfinite(number) or not 0 <= number <= 1000000:
        raise ValueError(f"{label} must be finite and non-negative")
    return number


class TradeControls:
    def late_session_exit(self, now):
        pos = self.position
        if pos is None or not late_session(now):
            return False
        if pos.exit_plan.get('session_exit_rule') != LATE_EXIT_RULE:
            pos.exit_plan['session_exit_rule'] = LATE_EXIT_RULE
            pos.exit_plan['session_exit_switched_at'] = now.isoformat()
            self.save_day()
        if pos.execution_pending or pos.exit_plan.get('pending'):
            return True
        histories, _ = self.signal_histories()
        if self.is_s1:
            opposite = self.contracts.get('PUT' if pos.side == 'CALL' else 'CALL')
        else:
            opposite = self.put if pos.side == 'CALL' else self.call
        reason = option_pair_exit(histories, pos.security_id,
                                  opposite.security_id if opposite else None, now)
        if reason:
            self._plan_close(reason, pos.last_price or pos.entry_price, now)
        return True

    def pause_after_alternating_losses(self):
        if self.trading_date is None:
            return False
        trades = self.store.alternating_loss_trades(self.trading_date, self.mode, self.strategy_id)
        if not trades:
            return False
        key = self.strategy_id + '_ALTERNATING_LOSS_PAUSE'
        previous = self.store.load_runtime_settings(self.mode, key) or {}
        trade_ids = [t['trade_id'] for t in trades]
        if previous.get('trade_ids') == trade_ids:
            return False  # Explicit Resume may acknowledge this already-paused sequence.
        self.manual_paused = True
        strategy = getattr(self, 'strategy', None)
        if strategy is not None and hasattr(strategy, 'manual_paused'):
            strategy.manual_paused = True
        self._target_reentry = False
        if hasattr(self, 'persist_runtime'):
            self.persist_runtime()
        self.save_day()
        sequence = ' -> '.join(t['side'] for t in trades)
        reason = 'Three consecutive alternating losses: ' + sequence + '; explicit Resume required'
        self.set_phase('PAUSED', reason)
        # Persist acknowledgement only after the pause has been saved.
        self.store.save_runtime_settings(self.mode, {'day': str(self.trading_date),
            'trade_ids': trade_ids, 'sequence': sequence}, key)
        self.store.event('WARNING', 'ALTERNATING_LOSS_PAUSED', strategy_id=self.strategy_id,
                         execution_mode=self.mode, trade_ids=trade_ids,
                         sequence=sequence, reason=reason)
        return True

    def _entry_cycle(self):
        day = str(self.trading_date)
        state = self.store.load_runtime_settings(self.mode, self.strategy_id + '_ENTRY_CYCLE') or {}
        if state.get('day') != day:
            return {'day': day, 'side': None, 'fills': 0,
                    'reentry_allowed': False, 'consecutive_reentry_sl': 0}
        # Migrate entry cycles written by releases that capped a cycle at three
        # fills and stored only whether the previous exit hit its target.
        state.setdefault('reentry_allowed', bool(state.get('target_exit', False)))
        state.setdefault('consecutive_reentry_sl', 0)
        return state

    def _save_entry_cycle(self, state):
        self.store.save_runtime_settings(self.mode, state, self.strategy_id + '_ENTRY_CYCLE')

    def cycle_allows_entry(self, side, valid=True):
        state = self._entry_cycle()
        if not valid:
            return False
        if side != state['side']:
            state.update(side=side, fills=0, target_exit=False,
                         reentry_allowed=False, consecutive_reentry_sl=0)
            self._save_entry_cycle(state)
        return bool(side and (state['fills'] == 0 or state['reentry_allowed']))

    def record_cycle_entry(self):
        state = self._entry_cycle()
        if state['fills'] == 0:
            state['base_lots'] = self.position.lots
        state.update(side=self.position.side, fills=state['fills'] + 1,
                     target_exit=False, reentry_allowed=False)
        self._save_entry_cycle(state)

    def cycle_entry_lots(self, configured_lots):
        state = self._entry_cycle()
        base = state.get('base_lots', configured_lots) if state['fills'] else configured_lots
        return max(1, int(base) - min(state['fills'], 2))

    def cycle_entry_distances(self):
        sl = positive(self.trade_controls()['sl_points'], 'SL points')
        stage = min(self._entry_cycle()['fills'], 2)
        # The immediate post-target entry path marks itself before the cycle
        # state is recorded. Treat that as the first re-entry as well.
        if stage == 0 and getattr(self, '_entering_reentry', False):
            stage = 1
        # Each successive re-entry reduces the configured initial target by
        # 0.25R, but never below 1R. The default remains 1.5R, 1.25R, 1R.
        target_multiplier = positive(
            self.trade_controls()['target_multiplier'], 'Target multiplier')
        return sl * max(1.0, target_multiplier - (0.25 * stage)), sl

    def record_cycle_exit(self, reason):
        state = self._entry_cycle()
        position = getattr(self, 'position', None)
        if position is None:
            position = getattr(getattr(self, 'strategy', None), 'position', None)
        was_reentry = bool(position and getattr(position, 'is_reentry', False))
        target_hit = reason == 'Fixed Target Hit'
        normalized = str(reason).lower()
        sl_hit = any(label in normalized for label in (
            'fixed sl hit', 'trailing sl hit', 'trailing stop', 'stop loss'))
        if target_hit:
            state['consecutive_reentry_sl'] = 0
            state['reentry_allowed'] = True
        elif was_reentry and sl_hit:
            state['consecutive_reentry_sl'] = int(
                state.get('consecutive_reentry_sl', 0)) + 1
            state['reentry_allowed'] = state['consecutive_reentry_sl'] < 2
        else:
            state['reentry_allowed'] = False
        state['target_exit'] = target_hit
        self._save_entry_cycle(state)

    def pause_for_funds(self, error):
        message = str(error).lower()
        if self.mode != 'live' or not any(term in message for term in
                ('insufficient fund', 'insufficient balance', 'funds unavailable')):
            return
        self.manual_paused = True
        strategy = getattr(self, 'strategy', None)
        if strategy is not None and hasattr(strategy, 'manual_paused'):
            strategy.manual_paused = True
        if hasattr(self, 'persist_runtime'):
            self.persist_runtime()
        self.store.event('WARNING', 'FUNDS_ENTRY_PAUSED', strategy_id=self.strategy_id,
                         error=str(error), resume='Explicit Resume required after checking funds')

    @property
    def is_s1(self):
        return self.strategy_id == "EXISTING" or self.strategy_id.endswith("_EXISTING")

    @property
    def is_s2(self):
        return self.strategy_id.endswith("_VWMA")

    def signal_histories(self):
        if self.is_s1:
            from .marketdata import aggregate_1m_to_3m
            one = {leg.instrument.security_id: leg.candles for leg in self.strategy.legs.values()}
            return one, {security_id: aggregate_1m_to_3m(bars) for security_id, bars in one.items()}
        if self.is_s2:
            return self.strategy.candles_1m, self.strategy.candles_3m
        from .marketdata import aggregate_1m_to_3m
        cache = getattr(self, "_three_cache", {})
        for sec, bars in self.candles.items():
            key = (len(bars), bars[-1].timestamp if bars else None, id(bars))
            if sec not in cache or cache[sec][0] != key:
                cache[sec] = (key, aggregate_1m_to_3m(bars))
        self._three_cache = cache
        return self.candles, {sec: item[1] for sec, item in cache.items()}

    def reversal_status(self, now=None):
        from datetime import datetime
        from .entry_conditions import reversal
        if self.is_s1 or self.position is None or not self.call or not self.put:
            return {"active": False, "fresh": False, "label": "Supertrend reversal in 1 min"}
        one, _ = self.signal_histories()
        opposite = self.put if self.position.side == "CALL" else self.call
        return reversal(one, self.nifty.security_id, opposite.security_id, self.position.side,
                        now or datetime.now().astimezone())

    def trailing_modes(self):
        return ({"VWAP_1M", "SUPERTREND_1M", "SUPERTREND_3M", "SUPERTREND_10_2_1M", "MA_CROSSOVER_1M"} if self.is_s1 else
                {"OFF", "SUPERTREND", "SUPERTREND_10_2_1M", "MA_CROSSOVER_1M",
                 "VWMA_3M" if self.is_s2 else "SMA14_3M"})

    def trade_controls(self):
        saved = self.store.load_runtime_settings(self.mode, self.strategy_id + "_CONTROLS") or {}
        defaults = {
            "entry_lots": getattr(self, "runtime_lots", getattr(self, "runtime_entry_lots", 1)),
            "target_points": getattr(self, "runtime_target_points", getattr(self, "runtime_points_target", 10)),
            "sl_points": getattr(self, "runtime_trailing_sl_points", getattr(self, "runtime_sl_points", getattr(self, "runtime_points_sl", 10))),
            "reentry_target_points": getattr(self, "runtime_target_points", getattr(self, "runtime_points_target", 10)),
            "reentry_sl_points": getattr(self, "runtime_sl_points", getattr(self, "runtime_points_sl", 10)),
            "trailing_mode": "VWAP_1M" if self.is_s1 else "OFF", "trailing_lots": 0,
            "partial_exit_lots": 0, "partial_target_points": 5.0,
            "retrace_multiplier": 1.5, "retrace_percent": 0,
            "target_percent": 0, "exit_ladder": [],
        }
        if self.is_s1:
            defaults["funds_percent"] = 0
        if not self.is_s1:
            defaults["target_multiplier"] = 1.5
        result = {**defaults, **saved}
        if not self.is_s1:
            sl = positive(result['sl_points'], 'SL points')
            target_multiplier = positive(result['target_multiplier'], 'Target multiplier')
            result.update(target_points=target_multiplier * sl,
                          reentry_target_points=max(1.0, target_multiplier - 0.25) * sl,
                          reentry_sl_points=sl,
                          second_reentry_target_points=max(1.0, target_multiplier - 0.5) * sl)
        # Partial exits and the 1-minute index/opposite-option reversal are no
        # longer supported.  Normal targets, stops and the other trail modes
        # remain available.
        result["partial_exit_lots"] = 0
        if result["trailing_mode"] == "ST_REVERSAL_1M":
            result["trailing_mode"] = "OFF"
            result["trailing_lots"] = 0
        if not self.is_s1 and result["trailing_mode"] == "DEFAULT":
            result["trailing_mode"] = "OFF"
        return result

    def update_trade_controls(self, values):
        with self.lock:
            if self.closing:
                raise ValueError("Settings cannot be saved while an exit is being processed")
            candidate = {**self.trade_controls(), **values}
            if not self.is_s1:
                sl_input = positive(candidate['sl_points'], 'SL points')
                target_multiplier_input = positive(candidate['target_multiplier'], 'Target multiplier')
                candidate.update(target_points=target_multiplier_input * sl_input,
                                 reentry_target_points=max(1.0, target_multiplier_input - 0.25) * sl_input,
                                 reentry_sl_points=sl_input)
            lots = integer(candidate["entry_lots"], "Entry lots", 1)
            partial = integer(candidate["partial_exit_lots"], "Partial-exit lots")
            if partial:
                raise ValueError("Partial exits are disabled")
            trail = integer(candidate["trailing_lots"], "Trailing lots")
            mode = str(candidate["trailing_mode"]).upper()
            if self.is_s1 and mode == "SUPERTREND":
                # Compatibility with older S1 controls before 1M/3M choices existed.
                mode = "SUPERTREND_1M"
            if mode == "DEFAULT":
                mode = "OFF"
            if mode not in self.trailing_modes():
                raise ValueError("Unsupported trailing mode for this strategy")
            if mode == "OFF":
                trail = 0
            if mode not in {"OFF", "VWAP_1M"} and trail == 0:
                raise ValueError("Select at least one trailing lot for an indicator trailing mode")
            if trail > lots:
                raise ValueError("Trailing lots exceed entry lots")
            if partial >= lots or partial > lots - trail:
                raise ValueError("Partial-exit lots must be less than entry lots and exclude trailing lots")
            target = positive(candidate["target_points"], "Target points")
            sl = (nonnegative(candidate["sl_points"], "Fixed SL points") if self.is_s1
                  else positive(candidate["sl_points"], "SL points"))
            reentry_target = positive(candidate["reentry_target_points"], "Re-entry target points")
            reentry_sl = positive(candidate["reentry_sl_points"], "Re-entry SL points")
            partial_target = positive(candidate["partial_target_points"], "Partial target points")
            target_multiplier = (positive(candidate["target_multiplier"], "Target multiplier")
                                 if not self.is_s1 else None)
            retrace_multiplier = positive(candidate["retrace_multiplier"], "Retrace-exit multiplier")
            if nonnegative(candidate.get('retrace_percent', 0), 'Retrace percent') not in (0, 10, 20):
                raise ValueError('Select fixed points, 10%, or 20% retrace')
            controls = dict(entry_lots=lots, target_points=target, sl_points=sl,
                            reentry_target_points=reentry_target, reentry_sl_points=reentry_sl,
                            trailing_mode=mode, trailing_lots=trail,
                            partial_exit_lots=0, partial_target_points=partial_target,
                            retrace_multiplier=retrace_multiplier,
                            retrace_percent=nonnegative(candidate.get("retrace_percent", 0), "Retrace percent"))
            target_percent = nonnegative(candidate.get("target_percent", 0) or 0, "Target percent")
            if target_percent > 1000:
                raise ValueError("Target percent must be 0-1000")
            controls.update(target_percent=target_percent,
                            exit_ladder=exit_ladder.normalize(candidate.get("exit_ladder") or []))
            if self.is_s1:
                # 1-100 sizes each entry from that share of available funds;
                # 0 uses the fixed entry lots.
                controls["funds_percent"] = integer(candidate.get("funds_percent", 0) or 0,
                                                    "Funds percent", 0, 100)
            if target_multiplier is not None:
                controls["target_multiplier"] = target_multiplier
            # The complete validated document is saved in one database operation.
            self.store.save_runtime_settings(self.mode, controls, self.strategy_id + "_CONTROLS")
            self.load_trade_controls()
            message = ("Settings saved for the next entry; the open position keeps its "
                       "own target, SL and exit plan" if self.position is not None
                       else "Settings saved for subsequent entries")
            return {"ok": True, "message": message, "settings": controls}

    def load_trade_controls(self):
        saved = self.store.load_runtime_settings(self.mode, self.strategy_id + "_CONTROLS") or {}
        if not saved:
            return
        if self.is_s1:
            self.runtime_lots = saved["entry_lots"]
            self.runtime_funds_percent = int(saved.get("funds_percent", 0) or 0)
            self.runtime_target_points = saved["target_points"]
            sl = nonnegative(saved["sl_points"], "Fixed SL points")
            self.runtime_trailing_sl_points = sl
            self.strategy.trailing_sl_points = sl
            self.strategy.reentry_vwap_gap = sl
            self.risk.trailing_sl_points = sl
        elif self.is_s2:
            self.runtime_entry_lots = self.runtime_exit_lots = saved["entry_lots"]
            self.runtime_points_target, self.runtime_points_sl = saved["target_points"], saved["sl_points"]
            self.strategy.apply_runtime_settings(entry_lots=saved["entry_lots"], exit_lots=saved["entry_lots"],
                                                 points_target=saved["target_points"], points_sl=saved["sl_points"],
                                                 enable_partial_exit=False)
        else:
            self.runtime_entry_lots = self.runtime_exit_lots = saved["entry_lots"]
            self.runtime_target_points, self.runtime_sl_points = saved["target_points"], saved["sl_points"]

    def start_exit_plan(self, pos):
        controls = self.trade_controls()
        controls['entry_lots'] = pos.lots
        if not self.is_s1:
            controls['target_points'] = pos.target_price - pos.entry_price
            controls['sl_points'] = max(0.0, pos.entry_price - pos.hard_stop_price)
        controls['trailing_lots'] = min(controls['trailing_lots'], pos.lots)
        controls["partial_exit_lots"] = 0
        if controls["trailing_mode"] == "ST_REVERSAL_1M":
            controls.update(trailing_mode="OFF", trailing_lots=0)
        pos.exit_plan = {**controls, "trade_id": pos.trade_id, "trail_remaining": controls["trailing_lots"],
                         "partial_done": False, "last_bar": None, "trend": "NEUTRAL", "pending": None}
        pos.exit_plan['original_stop_price'] = pos.hard_stop_price
        if float(controls.get('target_percent') or 0) > 0:
            pos.target_price = exit_ladder.percent_target(
                pos.entry_price, controls['target_percent'], pos.tick_size)
        pos.exit_plan['ladder'] = exit_ladder.arm(controls.get('exit_ladder') or [],
                                                  pos.entry_price, pos.tick_size)
        pos.exit_plan['retrace_sl_points'] = (
            max(0.0, float(controls['sl_points'])) if self.is_s1 else
            max(0.0, pos.entry_price - pos.hard_stop_price))
        pos.exit_plan['retrace_points'] = (
            float(controls['retrace_multiplier']) * pos.exit_plan['retrace_sl_points'])
        mode = str(controls["trailing_mode"]).upper()
        one, three = self.signal_histories()
        bars = three.get(pos.security_id, []) if mode == "SUPERTREND_3M" else one.get(pos.security_id, [])
        multiplier = 2.0 if mode == "SUPERTREND_3M" else 1.0
        st = calculate_supertrend(bars, 10, multiplier)
        pos.exit_plan.update(trend=st.trend, supertrend=st.supertrend,
                             last_bar=bars[-1].timestamp.isoformat() if bars else None)
        if self.is_s2:
            self.strategy.enable_partial_exit = False
        self.supertrend_trail = {"lots": 0, "target_exited": False, "seen_green": False}

    def _option_bars(self, pos):
        if self.is_s1:
            return self.strategy.legs[pos.side].candles
        if self.is_s2:
            return self.strategy.candles_1m.get(pos.security_id, [])
        return getattr(self, "candles", getattr(self, "candles_1m", {})).get(pos.security_id, [])

    def _lot_size(self, pos):
        inst = self.contracts.get(pos.side) if self.is_s1 else (self.call if pos.side == "CALL" else self.put)
        if inst is None or inst.lot_size <= 0:
            raise ValueError("Option lot size is unavailable")
        return inst.lot_size

    def _trailing_stop_value(self, pos, mode):
        """Return the active option-price exit line for a selected trail."""
        mode = str(mode).upper()
        bars = self._option_bars(pos)
        if mode == "VWAP_1M" and self.is_s1:
            return self.strategy.legs[pos.side].vwap.value
        if mode == "VWMA_3M":
            from .vwma_strategy import calculate_vwma
            return calculate_vwma(self.signal_histories()[1].get(pos.security_id, []),
                                  self.strategy.vwma_length)
        if mode == "SMA14_3M":
            from .ma_crossover_strategy import sma_hlc3
            return sma_hlc3(self.signal_histories()[1].get(pos.security_id, []), 14)
        if mode in {"SUPERTREND", "SUPERTREND_1M", "SUPERTREND_INVALIDATION"}:
            return calculate_supertrend(bars, 10, 1.0).supertrend
        if mode in {"SUPERTREND_3M", "SUPERTREND_10_2_1M"}:
            series = (self.signal_histories()[1].get(pos.security_id, [])
                      if mode == "SUPERTREND_3M" else bars)
            return calculate_supertrend(series, 10, 2.0).supertrend
        if mode == "MA_CROSSOVER_1M":
            from .ma_crossover_strategy import values
            return values(bars).sma20
        return None

    def _apply_selected_trailing_stop(self, pos, mode):
        """Ratchet the protective SL to a safely usable selected exit line."""
        value = self._trailing_stop_value(pos, mode)
        if value is None:
            return None
        value = float(value)
        pos.exit_plan["trailing_exit_price"] = value
        current = float(pos.last_price or pos.entry_price)
        # A sell stop must remain below the current option premium.  Never
        # relax a previously accepted protective stop when trails are changed.
        if value <= pos.hard_stop_price or value >= current:
            return value
        pos.hard_stop_price = value
        if self.mode == "live":
            self.broker.update_protective_stop(pos)
        return value

    def configure_supertrend(self, lots):
        with self.lock:
            pos = self.position
            if pos is None:
                raise ValueError("No open position")
            count = integer(lots, "Trailing lots", 1)
            if count * self._lot_size(pos) > pos.remaining_quantity:
                raise ValueError("Trailing lots exceed the remaining position")
            if pos.exit_plan.get("pending"):
                raise ValueError("Reconcile the pending exit before changing trailing")
            if not pos.exit_plan:
                self.start_exit_plan(pos)
            plan = pos.exit_plan
            st = calculate_supertrend(self._option_bars(pos), 10, 1.0)
            bars = self._option_bars(pos)
            mode = "SUPERTREND_1M" if self.is_s1 else "SUPERTREND"
            plan.update(trailing_mode=mode, trail_remaining=count, trailing_lots=count,
                        trend=st.trend, last_bar=bars[-1].timestamp.isoformat() if bars else None,
                        bypass_fixed_target=False)
            self.trailing_ma_mode = None
            self.save_day()
            return {"ok": True, "message": f"1M Supertrend (10,1) enabled for {count} lot(s); remaining lots retain their target"}

    def use_indicator_trailing(self, bypass_target=False):
        """An explicit position action replaces its prior trailing selection."""
        pos = self.position
        if pos is not None and pos.exit_plan:
            if pos.exit_plan.get("pending"):
                raise ValueError("Reconcile the pending exit before changing trailing")
            pos.exit_plan.update(trailing_mode="DEFAULT", trail_remaining=0, trailing_lots=0,
                                 bypass_fixed_target=bypass_target)

    def _plan_close(self, reason, price, timestamp):
        if self.is_s1:
            self.close(reason, price, timestamp)
        else:
            self.close(reason, price)

    def _plan_sell(self, lots, kind, price, timestamp):
        pos = self.position
        plan = pos.exit_plan
        qty = min(lots * self._lot_size(pos), pos.remaining_quantity)
        if qty <= 0 or plan.get("pending"):
            return
        # Persist intent before submission: unknown outcomes must never be retried blindly.
        plan["pending"] = {"kind": kind, "before": pos.remaining_quantity, "quantity": qty}
        self.save_day()
        reason = {"partial": "Configured Partial Target", "target": "Fixed Target Hit",
                  "trail": plan.get("trail_reason", "Indicator Trailing Exit"),
                  "stop": "Fixed SL Hit",
                  "ladder": plan.get("ladder_reason", "Ladder Target")}[kind]
        if qty == pos.remaining_quantity:
            self._plan_close(reason, price, timestamp)
        else:
            self.partial_close(qty // self._lot_size(pos), reason, price)
        if self.position is pos:
            self._settle_plan(pos)

    def _settle_plan(self, pos):
        plan = pos.exit_plan
        pending = plan.get("pending")
        if pending and pos.remaining_quantity == pending["before"] - pending["quantity"]:
            if pending["kind"] == "partial":
                plan["partial_done"] = True
            elif pending["kind"] == "trail":
                plan["trail_remaining"] = 0
            plan["pending"] = None
            self.save_day()

    def plan_tick(self, tick):
        pos = self.position
        if pos is None or pos.security_id != tick.security_id:
            return False
        pos.record_price(tick.price)
        if pos.exit_plan:
            self._settle_plan(pos)
        if pos.execution_pending or pos.exit_plan.get('pending'):
            return True
        if late_session(tick.timestamp):
            if pos.hard_stop_price > 0 and tick.price <= pos.hard_stop_price:
                self._plan_close('Fixed SL Hit', tick.price, tick.timestamp)
            else:
                self.late_session_exit(tick.timestamp)
            return True
        # Retrace protection is based only on this position's original SL
        # distance. Target distance and later position edits do not widen it.
        sl_key = 'reentry_sl_points' if pos.is_reentry else 'sl_points'
        sl_points = (pos.exit_plan.get('sl_points', 0.0) if self.is_s1 else
                     pos.exit_plan.get('retrace_sl_points',
                         pos.exit_plan.get(sl_key, max(0.0, pos.entry_price - pos.hard_stop_price))))
        retrace_multiplier = float(pos.exit_plan.get('retrace_multiplier', 1.5))
        retrace_limit = float(pos.exit_plan.get(
            'retrace_points', retrace_multiplier * float(sl_points)))
        if pos.exit_plan.get("retrace_percent", 0):
            retrace_limit = pos.highest_price * float(pos.exit_plan["retrace_percent"]) / 100
        if (retrace_limit > 0 and pos.retrace_from_high + 1e-9 >= retrace_limit):
            self._plan_close(
                f'Retrace Safety Exit ({retrace_limit:g} points)',
                tick.price, tick.timestamp)
            return True
        if not pos.exit_plan:
            return False
        plan = pos.exit_plan
        if self.is_s2:
            self.strategy.enable_partial_exit = False
        if plan.get("pending"):
            return True
        if pos.hard_stop_price > 0 and tick.price <= pos.hard_stop_price:
            self._plan_sell(pos.remaining_quantity // self._lot_size(pos), "stop", tick.price, tick.timestamp)
            return True
        level = exit_ladder.due(plan.get("ladder"), tick.price)
        if level is not None:
            # Ladder levels sell from the open lots first; trailing and the final
            # target then manage whatever remains. Consumed before submission.
            open_lots = pos.remaining_quantity // self._lot_size(pos)
            lots = exit_ladder.lots_for(level, open_lots)
            level["done"] = True
            level["result"] = f"Sold {lots} of {open_lots} lot(s)"
            plan["ladder_reason"] = f"Ladder {level.get('name', 'T')} Target"
            self._plan_sell(lots, "ladder", tick.price, tick.timestamp)
            return True
        trail = min(plan["trail_remaining"], pos.remaining_quantity // self._lot_size(pos))
        fixed = pos.remaining_quantity // self._lot_size(pos) - trail
        if fixed and tick.price >= pos.target_price and not plan.get("bypass_fixed_target"):
            self._plan_sell(fixed, "target", tick.price, tick.timestamp)
            return True
        # DEFAULT keeps the original indicator stop logic. Other modes use the configured stop.
        return True

    def configure_trailing(self, mode, lots):
        with self.lock:
            pos = self.position
            if pos is None:
                raise ValueError("No open position")
            mode = str(mode).upper()
            if mode not in self.trailing_modes():
                raise ValueError("Unsupported trailing mode")
            count = integer(lots, "Trailing lots", 0 if mode == "OFF" else 1)
            if count * self._lot_size(pos) > pos.remaining_quantity:
                raise ValueError("Trailing lots exceed remaining lots")
            if not pos.exit_plan:
                self.start_exit_plan(pos)
            if pos.exit_plan.get("pending"):
                raise ValueError("Reconcile the pending exit before changing trailing")
            plan = pos.exit_plan
            if mode in {"SUPERTREND_10_2_1M", "MA_CROSSOVER_1M"}:
                bars = self._option_bars(pos)
                if mode == "MA_CROSSOVER_1M":
                    from .ma_crossover_strategy import values
                    reading = values(bars)
                    ready = reading.ema9 is not None and reading.sma20 is not None
                else:
                    reading = calculate_supertrend(bars, 10, 2.0)
                    ready = reading.supertrend is not None
                if not ready:
                    raise ValueError("Held option indicator history is not ready")
            plan.update(trailing_mode=mode, trailing_lots=count, trail_remaining=count,
                        last_trailing_bar=None, bypass_fixed_target=False)
            if mode in {"SUPERTREND_10_2_1M", "MA_CROSSOVER_1M"}:
                plan.update(trend=reading.trend,
                            last_trailing_bar=bars[-1].timestamp.isoformat(),
                            trailing_activated_at=bars[-1].timestamp.isoformat())
            if self.is_s1 and mode == "VWAP_1M":
                plan.pop("fixed_sl_overrides_vwap", None)
            self.trailing_ma_mode = None
            trailing_stop = self._apply_selected_trailing_stop(pos, mode)
            self.save_day()
            detail = (f"; SL updated to ₹{pos.hard_stop_price:.2f}"
                      if trailing_stop is not None and pos.hard_stop_price == trailing_stop
                      else "")
            return {"ok": True, "message": f"{mode} enabled for {count} lot(s){detail}"}

    def configure_exit_ladder(self, levels, target_percent=None):
        """Replace the open position's pending ladder levels (fired ones are kept)."""
        with self.lock:
            pos = self.position
            if pos is None:
                raise ValueError("No open position")
            if not pos.exit_plan:
                self.start_exit_plan(pos)
            if pos.execution_pending or pos.exit_plan.get("pending"):
                raise ValueError("Reconcile the pending exit before changing the ladder")
            plan = pos.exit_plan
            plan["ladder"] = exit_ladder.replace_pending(
                plan.get("ladder"), exit_ladder.normalize(levels), pos.entry_price, pos.tick_size)
            if target_percent is not None:
                percent = nonnegative(target_percent or 0, "Target percent")
                if percent > 0:
                    pos.target_price = exit_ladder.percent_target(pos.entry_price, percent, pos.tick_size)
                plan["target_percent"] = percent
            self.save_day()
            pending = [level for level in plan["ladder"] if not level["done"]]
            return {"ok": True, "message": (f"Exit ladder saved: {len(pending)} pending level(s)"
                                            if pending else "Exit ladder cleared"),
                    "ladder": exit_ladder.summary(plan["ladder"])}

    def modify_retrace_points(self, value, retrace_percent=0):
        with self.lock:
            pos = self.position
            if pos is None:
                return {"ok": False, "status_code": 409, "error": "No open position"}
            if pos.execution_pending or (pos.exit_plan and pos.exit_plan.get("pending")):
                return {"ok": False, "status_code": 409,
                        "error": "Reconcile the pending execution before editing retrace"}
            percent = nonnegative(retrace_percent, "Retrace percent")
            if percent not in (0, 10, 20):
                raise ValueError("Select fixed points, 10%, or 20% retrace")
            points = nonnegative(value or 0, "Retrace exit points") if percent else positive(value, "Retrace exit points")
            if not pos.exit_plan:
                self.start_exit_plan(pos)
            pos.exit_plan["retrace_points"] = points
            pos.exit_plan["retrace_percent"] = percent
            self.save_day()
            return {"ok": True,
                    "message": f"Retrace exit updated to {points:g} points for this position"}

    def plan_candle(self, candle, now=None):
        from datetime import datetime
        evaluated_at = now or candle.timestamp + timedelta(minutes=1)
        if self.late_session_exit(evaluated_at):
            return True
        pos = self.position
        if pos is None or not pos.exit_plan:
            return False
        plan = pos.exit_plan
        self._settle_plan(pos)
        if plan.get("pending"):
            return True
        one, three = self.signal_histories()
        bars = one.get(pos.security_id, [])
        now = now or candle.timestamp + timedelta(minutes=1)
        mode = plan["trailing_mode"]
        count = plan.get("trail_remaining", 0)
        if self.is_s1 and mode == "VWAP_1M":
            if plan.get("fixed_sl_overrides_vwap"):
                return True
            if candle.security_id == pos.security_id:
                vwap = self.strategy.legs[pos.side].vwap.value
                if vwap is not None and candle.close < vwap:
                    self._plan_close("1M Close Below VWAP", candle.close, candle.timestamp + timedelta(minutes=1))
            return True
        if not count:
            return True
        triggered, reason, stamp = False, "", None
        if mode in {"VWMA_3M", "SMA14_3M"}:
            from .vwma_strategy import calculate_vwma
            from .ma_crossover_strategy import sma_hlc3
            series = three.get(pos.security_id, [])
            bar = series[-1] if series else None
            if bar and 180 <= (now - bar.timestamp).total_seconds() < 360:
                line = (calculate_vwma(series, self.strategy.vwma_length) if mode == "VWMA_3M"
                        else sma_hlc3(series, 14))
                triggered = line is not None and bar.close < line
                stamp = bar.timestamp
            reason = "3M Close Below 3M VWMA" if mode == "VWMA_3M" else "3M Close Below 14 SMA"
        elif mode in {"SUPERTREND_10_2_1M", "MA_CROSSOVER_1M"} and candle.security_id == pos.security_id:
            if candle.timestamp.isoformat() <= plan.get("trailing_activated_at", ""):
                return True
            if not bars or bars[-1].timestamp != candle.timestamp:
                return True
            if mode == "MA_CROSSOVER_1M":
                from .ma_crossover_strategy import values
                reading = values(bars)
                reason = "1M MA Crossover EMA9 Below SMA14"
            else:
                reading = calculate_supertrend(bars, 10, 2.0)
                reason = "1M Supertrend (10,2) Trailing Exit"
            triggered = reading.trend == "DOWN"
            plan.update(trend=reading.trend)
            stamp = candle.timestamp
        elif mode in {"SUPERTREND", "SUPERTREND_1M"} and candle.security_id == pos.security_id:
            st = calculate_supertrend(bars, 10, 1.0)
            triggered = plan.get("trend") == "UP" and st.trend == "DOWN"
            plan.update(trend=st.trend, supertrend=st.supertrend)
            stamp = candle.timestamp
            reason = "1M Supertrend (10,1) Green-to-Red"
        elif mode == "SUPERTREND_3M":
            series = three.get(pos.security_id, [])
            bar = series[-1] if series else None
            if bar and 180 <= (now - bar.timestamp).total_seconds() < 360:
                st = calculate_supertrend(series, 10, 2.0)
                triggered = plan.get("trend") == "UP" and st.trend == "DOWN"
                plan.update(trend=st.trend, supertrend=st.supertrend)
                stamp = bar.timestamp
            reason = "3M Supertrend (10,2) Green-to-Red"
        if triggered and stamp and stamp + timedelta(minutes=3 if mode.endswith("3M") else 1) > pos.opened_at:
            if plan.get("last_trailing_bar") != stamp.isoformat():
                plan.update(last_trailing_bar=stamp.isoformat(), trail_reason=reason)
                self._plan_sell(count, "trail", pos.last_price or (bars[-1].close if bars else pos.entry_price), now)
        return True
