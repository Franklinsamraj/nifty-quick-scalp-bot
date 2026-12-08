"""Persisted per-strategy controls and per-position exit allocation."""
from __future__ import annotations

import math
import time as time_module
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

from .indicators import calculate_supertrend

# Quick Scalp Supertrend (21,1) reversal exits, opt-in. INDEX = the strategy's own index
# (Nifty / Sensex) on completed 3m or 5m candles, HELD = the held option on 1m, 3m or 5m.
QS_ST_RULES = ('OFF', 'INDEX_ST_3M', 'INDEX_ST_5M', 'HELD_ST_1M', 'HELD_ST_3M', 'HELD_ST_5M')
# Quick Scalp strike pick by premium range: the in-range strike with the most volume or OI.
QS_STRIKE_RANKS = ('VOLUME', 'OI')


def _qs_st_rule(value, label):
    rule = str(value or 'OFF').upper()
    if rule not in QS_ST_RULES:
        raise ValueError(f"{label} must be one of " + ", ".join(QS_ST_RULES))
    return rule
from .session_exits import late_session, option_pair_exit, LATE_EXIT_RULE
from . import exit_ladder, profit_lock, tick_age
from .broker import is_local_funds_shortfall


def integer(value, label, minimum=0, maximum=100):
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a whole number")
    number = float(value)
    if not math.isfinite(number) or number != int(number) or not minimum <= number <= maximum:
        raise ValueError(f"{label} must be a whole number from {minimum} to {maximum}")
    return int(number)


def flag(value, label):
    """A yes/no setting: True/False, 1/0, or "true"/"false"/"yes"/"no"/"on"/"off"."""
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {'1', 'true', 'yes', 'on'}:
        return True
    if text in {'0', 'false', 'no', 'off', ''}:
        return False
    raise ValueError(f'{label} must be on or off')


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

    FUNDS_SKIP_ALERT_SECONDS = 15 * 60

    def pause_for_funds(self, error):
        """Handle a live entry refused for funds. Returns True when the caller should
        not send another Telegram alert (a repeat skip within 15 minutes)."""
        message = str(error).lower()
        if self.mode != 'live' or not any(term in message for term in
                ('insufficient fund', 'insufficient balance', 'funds unavailable')):
            return False
        if is_local_funds_shortfall(error):
            return self._skip_for_funds(error)
        # Dhan refused an order it was sent, or the balance could not be read: pause.
        self.manual_paused = True
        strategy = getattr(self, 'strategy', None)
        if strategy is not None and hasattr(strategy, 'manual_paused'):
            strategy.manual_paused = True
        if hasattr(self, 'persist_runtime'):
            self.persist_runtime()
        self.store.event('WARNING', 'FUNDS_ENTRY_PAUSED', strategy_id=self.strategy_id,
                         error=str(error), resume='Explicit Resume required after checking funds')
        return False

    def _skip_for_funds(self, error):
        """The bot's own premium check found the balance short; no order was sent.
        Skip this signal and allow entries again from the next minute, without a pause."""
        now = datetime.now(IST)
        retry_at = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
        self.funds_retry_at = retry_at
        if self.is_s1 and getattr(self, 'entry_resume_at', None) is not None:
            # Quick Scalp checks every tick; this keeps it quiet until the next minute.
            self.entry_resume_at = max(self.entry_resume_at, retry_at)
        stamp = time_module.monotonic()
        last_alert = self.__dict__.get('_funds_skip_alerted_at')
        quiet = last_alert is not None and stamp - last_alert < self.FUNDS_SKIP_ALERT_SECONDS
        if not quiet:
            self._funds_skip_alerted_at = stamp
        self.store.event('WARNING', 'FUNDS_ENTRY_SKIPPED', strategy_id=self.strategy_id,
                         error=str(error), retry_at=retry_at.isoformat())
        return quiet

    def funds_retry_pending(self, now=None):
        retry_at = self.__dict__.get('funds_retry_at')
        return retry_at is not None and (now or datetime.now(IST)) < retry_at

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
            defaults.update(st_exit_rule="OFF", st_partial_rule="OFF", st_partial_lots=0)
            # 0 / 0 = the ITM+1 strikes from the 09:15 close (the original rule).
            defaults.update(strike_premium_min=0, strike_premium_max=0, strike_rank="VOLUME")
            defaults.update(profit_lock_after=0, profit_lock_points=profit_lock.DEFAULT_LOCK)
            # Strike rule (4 Dec 2026): ITM+1 (original) or ATM +/- offsets, from the 09:15 close.
            defaults.update(strike_rule="ITM+1", call_strike_offset=0, put_strike_offset=0)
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
                            exit_ladder=exit_ladder.normalize(candidate.get("exit_ladder") or [],
                                                              allow_st=self.is_s1))
            if self.is_s1:
                # 1-100 sizes each entry from that share of available funds;
                # 0 uses the fixed entry lots.
                controls["funds_percent"] = integer(candidate.get("funds_percent", 0) or 0,
                                                    "Funds percent", 0, 100)
                controls.update(self._validated_st_rules(
                    candidate.get("st_exit_rule"), candidate.get("st_partial_rule"),
                    candidate.get("st_partial_lots"), lots))
                controls.update(self._validated_strike_range(
                    candidate.get("strike_premium_min"), candidate.get("strike_premium_max"),
                    candidate.get("strike_rank")))
                controls.update(self._validated_strike_rule(
                    candidate.get("strike_rule"), candidate.get("call_strike_offset"),
                    candidate.get("put_strike_offset")))
                lock_after, lock_points = profit_lock.validated(
                    candidate.get("profit_lock_after"), candidate.get("profit_lock_points"), target)
                controls.update(profit_lock_after=lock_after, profit_lock_points=lock_points)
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
        if self.is_s1:
            pos.exit_plan.update(st_partial_done=False, st_seen={})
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
                  "stop": "Fixed SL Hit", "lock": profit_lock.REASON,
                  "ladder": plan.get("ladder_reason", "Ladder Target"),
                  "st_final": plan.get("st_reason", "Supertrend Reversal Exit"),
                  "st_partial": plan.get("st_reason", "Supertrend Reversal Partial Exit")}[kind]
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
            elif pending["kind"] == "st_partial":
                plan["st_partial_done"] = True
            plan["pending"] = None
            self.save_day()

    def _note_stale_target(self, tick) -> None:
        """Log (at most every 5 s) a target the tick reached while it was too old to act on."""
        import logging
        import time
        now = time.monotonic()
        if now - getattr(self, "_stale_target_logged", 0.0) >= 5:
            self._stale_target_logged = now
            logging.getLogger(__name__).warning(
                "[%s] Target reached on a tick %.1fs old (%.2f); waiting for a fresh tick",
                getattr(self, "strategy_id", "?"), tick_age.age(), tick.price)

    def _fixed_target_lots(self, pos):
        """Open lots the fixed target closes: not the trailed lots, nor the lots
        held for pending Supertrend-reversal ladder levels."""
        plan = pos.exit_plan
        open_lots = pos.remaining_quantity // self._lot_size(pos)
        trail = min(plan["trail_remaining"], open_lots)
        return open_lots - trail - exit_ladder.reserved_lots(plan.get("ladder"), open_lots - trail)

    def _profit_lock_tick(self, pos, price):
        """Profit lock (deployment setting, off by default): arm once the trade is up the
        configured points, then True when the price falls back to the locked floor."""
        plan = pos.exit_plan or {}
        if not float(plan.get('profit_lock_after') or 0):
            return False
        before = plan.get('profit_lock')
        hit = profit_lock.check(pos, price)
        armed = plan.get('profit_lock')
        if armed and armed is not before:
            self.store.event('INFO', 'PROFIT_LOCK_ARMED', strategy_id=self.strategy_id,
                             trade_id=pos.trade_id, floor=armed['price'], high=armed['armed_high'],
                             mode=self.mode)
            self.save_day()
        return hit

    EXIT_RETRY_SECONDS = 2.0

    def _retry_failed_exit(self, pos, tick):
        """A failed exit must not switch the stop and target off (found 8 Dec 2026).

        The stop, and an exit that was already decided, go through broker.close(): it looks up what
        the earlier orders sold and sells only the rest, so it can be repeated safely. Any other
        failure where nothing was sold only releases the plan; the next tick checks it normally."""
        now = time_module.monotonic()
        trade_id, due = getattr(self, '_exit_retry', (None, 0.0))
        if trade_id == pos.trade_id and now < due:
            return
        self._exit_retry = (pos.trade_id, now + self.EXIT_RETRY_SECONDS)
        plan = pos.exit_plan
        pending = plan.get('pending') or {}
        unsold = pos.remaining_quantity == pending.get('before')
        stop_hit = pos.hard_stop_price > 0 and tick.price <= pos.hard_stop_price
        decided = (str(pos.execution_pending or '').startswith('Exit ')
                   or (unsold and pending.get('kind') in ('stop', 'lock')
                       and pending.get('quantity') == pos.remaining_quantity))
        if stop_hit or decided:
            kind = pending.get('kind')
            reason = ('Fixed SL Hit' if stop_hit or kind == 'stop' else profit_lock.REASON if kind == 'lock'
                      else 'Fixed Target Hit' if kind == 'target' else 'Exit completed after a failed order')
            self._plan_close(reason, tick.price, tick.timestamp)
        elif unsold and not pos.execution_pending:
            plan['pending'] = None
            self.save_day()

    def plan_tick(self, tick):
        pos = self.position
        if pos is None or pos.security_id != tick.security_id:
            return False
        pos.record_price(tick.price)
        if pos.exit_plan:
            self._settle_plan(pos)
        if pos.execution_pending or pos.exit_plan.get('pending'):
            self._retry_failed_exit(pos, tick)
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
        if self.is_s1 and self._profit_lock_tick(pos, tick.price):
            self._plan_sell(pos.remaining_quantity // self._lot_size(pos), "lock", tick.price, tick.timestamp)
            return True
        if tick_age.stale():
            # Ladder and target exits are market orders priced off this tick: wait for a fresh one.
            fixed = self._fixed_target_lots(pos)
            if (exit_ladder.due(plan.get("ladder"), tick.price) is not None
                    or (fixed and tick.price >= pos.target_price and not plan.get("bypass_fixed_target"))):
                self._note_stale_target(tick)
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
        fixed = self._fixed_target_lots(pos)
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

    # ------------------------------------------------ Quick Scalp ST(21,1) reversal exits
    def _validated_st_rules(self, final_rule, partial_rule, partial_lots, lots):
        final_rule = _qs_st_rule(final_rule, "Supertrend final exit")
        partial_rule = _qs_st_rule(partial_rule, "Supertrend partial exit")
        partial_lots = integer(partial_lots or 0, "Supertrend partial lots", 0, 100)
        if partial_rule == "OFF":
            partial_lots = 0
        elif partial_lots < 1:
            raise ValueError("Select at least one lot for the Supertrend partial exit")
        elif lots and partial_lots >= lots:
            raise ValueError("Supertrend partial lots must be fewer than the lots held")
        return dict(st_exit_rule=final_rule, st_partial_rule=partial_rule, st_partial_lots=partial_lots)

    @staticmethod
    def _validated_strike_rule(rule, call_offset, put_offset):
        """Quick Scalp strike rule from the 09:15 close: ITM+1, or ATM moved by the offsets."""
        from .strategy import QS_STRIKE_RULES
        rule = str(rule or "ITM+1").upper()
        if rule not in QS_STRIKE_RULES:
            raise ValueError("Strike rule must be ITM+1 or ATM")
        call = integer(call_offset or 0, "CE strike offset", -10, 10)
        put = integer(put_offset or 0, "PE strike offset", -10, 10)
        return dict(strike_rule=rule, call_strike_offset=call, put_strike_offset=put)

    @staticmethod
    def _validated_strike_range(low, high, rank):
        """Quick Scalp premium range for the daily strike pick; 0 and 0 = off (ITM+1)."""
        low = nonnegative(low or 0, "Strike premium minimum")
        high = nonnegative(high or 0, "Strike premium maximum")
        if (low or high) and not 0 < low < high <= 100000:
            raise ValueError("Strike premium range: enter a minimum above 0 and a maximum above it "
                             "(0 and 0 = ITM+1 strikes)")
        rank = str(rank or "VOLUME").upper()
        if rank not in QS_STRIKE_RANKS:
            raise ValueError("Strike rank must be VOLUME or OI")
        return dict(strike_premium_min=low, strike_premium_max=high, strike_rank=rank)

    def configure_st_exits(self, final_rule=None, partial_rule=None, partial_lots=None):
        """Set the open Quick Scalp position's ST(21,1) reversal exits."""
        if not self.is_s1:
            raise ValueError("Supertrend reversal exits are configured on the exit rule for this strategy")
        with self.lock:
            pos = self.position
            if pos is None:
                raise ValueError("No open position")
            if not pos.exit_plan:
                self.start_exit_plan(pos)
            plan = pos.exit_plan
            if pos.execution_pending or plan.get("pending"):
                raise ValueError("Reconcile the pending exit before changing exits")
            open_lots = pos.remaining_quantity // self._lot_size(pos)
            values = self._validated_st_rules(
                plan.get("st_exit_rule") if final_rule is None else final_rule,
                plan.get("st_partial_rule") if partial_rule is None else partial_rule,
                plan.get("st_partial_lots") if partial_lots is None else partial_lots,
                open_lots)
            if values["st_partial_rule"] != plan.get("st_partial_rule"):
                plan["st_partial_done"] = False
            plan.update(values)
            plan.setdefault("st_seen", {})
            self.save_day()
            bits = []
            if values["st_exit_rule"] != "OFF":
                bits.append(f"all lots on {values['st_exit_rule'].replace('_', ' ').lower()} reversal")
            if values["st_partial_rule"] != "OFF":
                bits.append(f"{values['st_partial_lots']} lot(s) on "
                            f"{values['st_partial_rule'].replace('_', ' ').lower()} reversal")
            return {"ok": True, "message": "Supertrend exits: " + ("; ".join(bits) if bits else "off")}

    def st_rule_hit(self, pos, rule, now, reader):
        """Reason text when ``rule`` has reversed against the position, else None.

        A reversal needs the Supertrend to have been in the position's favour on
        a completed candle since entry (Quick Scalp entries do not require it to
        agree), then a later completed candle against it.
        """
        source, _, timeframe = rule.partition("_ST_")
        minutes = int(timeframe[:-1])
        sid = self.spot.security_id if source == "INDEX" else pos.security_id
        reading = reader(sid, minutes, now)
        watch = self.__dict__.setdefault("_st_watch", {})
        if not reading or reading.get("value") is None or reading.get("trend") not in {"UP", "DOWN"}:
            return None
        call = pos.side == "CALL"
        favour = (reading["trend"] == ("UP" if call else "DOWN")) if source == "INDEX" else reading["trend"] == "UP"
        seen = pos.exit_plan.setdefault("st_seen", {})
        closed_at = reading["bucket_start"] + timedelta(minutes=minutes)
        watch[rule] = dict(reading, bucket_start=reading["bucket_start"].isoformat(),
                           favour=favour, armed=bool(seen.get(rule)), minutes=minutes, source=source)
        if favour:
            if not seen.get(rule):
                seen[rule] = closed_at.isoformat()
                watch[rule]["armed"] = True
                self.save_day()
            return None
        if not seen.get(rule) or closed_at <= pos.entry_time:
            return None
        name = (getattr(self.settings, "index_name", "NIFTY").title() if source == "INDEX" else "Held strike")
        direction = "below" if (source == "HELD" or call) else "above"
        return (f"{name} {minutes}m close {reading['close']:.2f} {direction} "
                f"Supertrend {reading['value']:.2f} (21,1)")

    def check_st_exits(self, now, reader):
        """Run the open position's ST(21,1) reversal exits (final first, then partial)."""
        if not self.is_s1:
            return False
        with self.lock:
            pos = self.position
            if pos is None or not pos.exit_plan or self.closing:
                return False
            plan = pos.exit_plan
            if pos.execution_pending or plan.get("pending"):
                return False
            final_rule = str(plan.get("st_exit_rule") or "OFF").upper()
            partial_rule = str(plan.get("st_partial_rule") or "OFF").upper()
            ladder_levels = exit_ladder.pending_st(plan.get("ladder"))
            if final_rule == "OFF" and partial_rule == "OFF" and not ladder_levels:
                return False
            open_lots = pos.remaining_quantity // self._lot_size(pos)
            retry_after = plan.get("st_retry_after")
            if retry_after and now.isoformat() < retry_after:
                return False
            if final_rule in QS_ST_RULES[1:]:
                reason = self.st_rule_hit(pos, final_rule, now, reader)
                if reason:
                    plan["st_reason"] = reason
                    self._plan_sell(open_lots, "st_final", pos.last_price or pos.entry_price, now)
                    self._st_after_sell(pos, now, retry=True)
                    return True
            lots = int(plan.get("st_partial_lots") or 0)
            if (partial_rule in QS_ST_RULES[1:] and lots > 0 and not plan.get("st_partial_done")
                    and self.position is pos):
                reason = self.st_rule_hit(pos, partial_rule, now, reader)
                if reason:
                    plan["st_reason"] = reason + " (partial)"
                    self._plan_sell(min(lots, open_lots), "st_partial",
                                    pos.last_price or pos.entry_price, now)
                    self._st_after_sell(pos, now, retry=False)
                    return True
            for level in ladder_levels:
                if self.position is not pos:
                    break
                rule = str(level.get("rule") or "").upper()
                if rule not in exit_ladder.ST_RULES:
                    continue
                reason = self.st_rule_hit(pos, rule, now, reader)
                if not reason:
                    continue
                lots = exit_ladder.lots_for(level, open_lots)
                # Consumed before submission, like a price level: it fires once.
                level["done"] = True
                level["result"] = f"Sold {lots} of {open_lots} lot(s)"
                plan["ladder_reason"] = f"Ladder {level.get('name', 'T')}: {reason}"
                self._plan_sell(lots, "ladder", pos.last_price or pos.entry_price, now)
                self._st_after_sell(pos, now, retry=False, level=level)
                return True
            return False

    def _st_after_sell(self, pos, now, *, retry, level=None):
        """A definite (not in-flight) failed ST exit must not freeze the plan.

        ``pending`` otherwise stays set and every exit check, the stop included,
        waits for a manual reconcile. The final exit retries after 10 s; the
        partial and ladder levels are not retried.
        """
        if self.position is not pos or pos.execution_pending:
            return
        plan = pos.exit_plan
        pending = plan.get("pending")
        if not pending or pos.remaining_quantity != pending.get("before"):
            return
        plan["pending"] = None
        if retry:
            plan["st_retry_after"] = (now + timedelta(seconds=10)).isoformat()
        elif level is not None:
            level["result"] = "Not filled"
        else:
            plan["st_partial_done"] = True
        self.store.event("ERROR", "ST_EXIT_NOT_FILLED", strategy_id=self.strategy_id,
                         trade_id=pos.trade_id, kind=pending.get("kind"),
                         reason=plan.get("ladder_reason" if level is not None else "st_reason"))
        self.save_day()

    def st_watch_status(self):
        """Latest ST(21,1) readings behind the open position's Supertrend exits."""
        pos = self.position
        if not self.is_s1 or pos is None or not pos.exit_plan:
            return {}
        rules = {str(pos.exit_plan.get(k) or "OFF").upper() for k in ("st_exit_rule", "st_partial_rule")}
        rules |= {str(level.get("rule")).upper() for level in exit_ladder.pending_st(pos.exit_plan.get("ladder"))}
        return {rule: value for rule, value in self.__dict__.get("_st_watch", {}).items() if rule in rules}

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
                plan.get("ladder"), exit_ladder.normalize(levels, allow_st=self.is_s1),
                pos.entry_price, pos.tick_size)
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
