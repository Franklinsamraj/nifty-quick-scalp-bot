"""Persisted per-strategy controls and per-position exit allocation."""
from __future__ import annotations

import math
from datetime import timedelta

from .indicators import calculate_supertrend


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


class TradeControls:
    @property
    def is_s1(self):
        return self.strategy_id == "EXISTING" or self.strategy_id.endswith("_EXISTING")

    @property
    def is_s2(self):
        return self.strategy_id.endswith("_VWMA")

    def signal_histories(self):
        if self.is_s1:
            return ({leg.instrument.security_id: leg.candles for leg in self.strategy.legs.values()}, {})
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
        return ({"VWAP_1M"} if self.is_s1 else
                {"OFF", "SUPERTREND", "ST_REVERSAL_1M",
                 "VWMA_3M" if self.is_s2 else "SMA14_3M"})

    def trade_controls(self):
        saved = self.store.load_runtime_settings(self.mode, self.strategy_id + "_CONTROLS") or {}
        defaults = {
            "entry_lots": getattr(self, "runtime_lots", getattr(self, "runtime_entry_lots", 1)),
            "target_points": getattr(self, "runtime_target_points", getattr(self, "runtime_points_target", 10)),
            "sl_points": getattr(self, "runtime_trailing_sl_points", getattr(self, "runtime_sl_points", getattr(self, "runtime_points_sl", 10))),
            "trailing_mode": "VWAP_1M" if self.is_s1 else "OFF", "trailing_lots": 0,
            "partial_exit_lots": 0, "partial_target_points": 5.0,
        }
        result = {**defaults, **saved}
        if self.is_s1:
            result.update(sl_points=0, trailing_mode="VWAP_1M")
        elif result["trailing_mode"] == "DEFAULT":
            result["trailing_mode"] = "OFF"
        return result

    def update_trade_controls(self, values):
        with self.lock:
            if self.position is not None or self.closing:
                raise ValueError("Save settings while flat; use position controls for an open trade")
            candidate = {**self.trade_controls(), **values}
            lots = integer(candidate["entry_lots"], "Entry lots", 1)
            partial = integer(candidate["partial_exit_lots"], "Partial-exit lots")
            trail = integer(candidate["trailing_lots"], "Trailing lots")
            mode = str(candidate["trailing_mode"]).upper()
            if self.is_s1:
                mode = "VWAP_1M"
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
            sl = 0.0 if self.is_s1 else positive(candidate["sl_points"], "SL points")
            partial_target = positive(candidate["partial_target_points"], "Partial target points")
            if partial and partial_target >= target:
                raise ValueError("Partial target must be below the fixed target")
            controls = dict(entry_lots=lots, target_points=target, sl_points=sl,
                            trailing_mode=mode, trailing_lots=trail,
                            partial_exit_lots=partial, partial_target_points=partial_target)
            # The complete validated document is saved in one database operation.
            self.store.save_runtime_settings(self.mode, controls, self.strategy_id + "_CONTROLS")
            self.load_trade_controls()
            return {"ok": True, "message": "Settings saved for subsequent entries", "settings": controls}

    def load_trade_controls(self):
        saved = self.store.load_runtime_settings(self.mode, self.strategy_id + "_CONTROLS") or {}
        if not saved:
            return
        if self.is_s1:
            self.runtime_lots = saved["entry_lots"]
            self.runtime_target_points = saved["target_points"]
            self.runtime_trailing_sl_points = saved["sl_points"]
            self.strategy.trailing_sl_points = saved["sl_points"]
            self.risk.trailing_sl_points = saved["sl_points"]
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
        pos.exit_plan = {**controls, "trade_id": pos.trade_id, "trail_remaining": controls["trailing_lots"],
                         "partial_done": False, "last_bar": None, "trend": "NEUTRAL", "pending": None}
        bars = self._option_bars(pos)
        st = calculate_supertrend(bars, 10, 2.0)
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
            if not plan["partial_done"] and plan["partial_exit_lots"] + count > pos.remaining_quantity // self._lot_size(pos):
                raise ValueError("Partial and trailing lots exceed remaining lots")
            st = calculate_supertrend(self._option_bars(pos), 10, 2.0)
            bars = self._option_bars(pos)
            plan.update(trailing_mode="SUPERTREND", trail_remaining=count, trailing_lots=count,
                        trend=st.trend, last_bar=bars[-1].timestamp.isoformat() if bars else None,
                        bypass_fixed_target=False)
            self.trailing_ma_mode = None
            self.save_day()
            return {"ok": True, "message": f"Supertrend (10,2) enabled for {count} lot(s); remaining lots retain their target"}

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
                  "stop": "Configured Stop Loss"}[kind]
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
        if pos is None or pos.security_id != tick.security_id or not pos.exit_plan:
            return False
        plan = pos.exit_plan
        self._settle_plan(pos)
        if self.is_s2:
            self.strategy.enable_partial_exit = False
        pos.last_price = tick.price
        if plan.get("pending"):
            return True
        if not self.is_s1 and tick.price <= pos.hard_stop_price:
            self._plan_sell(pos.remaining_quantity // self._lot_size(pos), "stop", tick.price, tick.timestamp)
            return True
        trail = min(plan["trail_remaining"], pos.remaining_quantity // self._lot_size(pos))
        fixed = pos.remaining_quantity // self._lot_size(pos) - trail
        if fixed and tick.price >= pos.target_price and not plan.get("bypass_fixed_target"):
            self._plan_sell(fixed, "target", tick.price, tick.timestamp)
            return True
        if not plan["partial_done"] and plan["partial_exit_lots"] and tick.price >= pos.entry_price + plan["partial_target_points"]:
            self._plan_sell(min(fixed, plan["partial_exit_lots"]), "partial", tick.price, tick.timestamp)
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
            if not plan["partial_done"] and plan["partial_exit_lots"] + count > pos.remaining_quantity // self._lot_size(pos):
                raise ValueError("Partial and trailing lots exceed remaining lots")
            plan.update(trailing_mode=mode, trailing_lots=count, trail_remaining=count,
                        last_trailing_bar=None, bypass_fixed_target=False)
            self.trailing_ma_mode = None
            self.save_day()
            return {"ok": True, "message": f"{mode} enabled for {count} lot(s)"}

    def plan_candle(self, candle, now=None):
        from datetime import datetime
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
        if self.is_s1:
            if candle.security_id == pos.security_id:
                vwap = self.strategy.legs[pos.side].vwap.value
                if vwap is not None and candle.close < vwap:
                    self._plan_close("1M Close Below VWAP", candle.close, candle.timestamp + timedelta(minutes=1))
            return True
        mode = plan["trailing_mode"]
        count = plan.get("trail_remaining", 0)
        if not count:
            return True
        triggered, reason, stamp = False, "", None
        if mode == "ST_REVERSAL_1M":
            signal = self.reversal_status(now)
            plan["reversal"] = signal
            triggered = signal["active"]
            index_bars = one.get(self.nifty.security_id, [])
            stamp = index_bars[-1].timestamp if index_bars else None
            reason = "Supertrend reversal in 1 min"
        elif mode in {"VWMA_3M", "SMA14_3M"}:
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
        elif mode == "SUPERTREND" and candle.security_id == pos.security_id:
            st = calculate_supertrend(bars, 10, 2.0)
            triggered = plan.get("trend") == "UP" and st.trend == "DOWN"
            plan.update(trend=st.trend, supertrend=st.supertrend)
            stamp = candle.timestamp
            reason = "Supertrend (10,2) Green-to-Red"
        if triggered and stamp and stamp + timedelta(minutes=3 if mode.endswith("3M") else 1) > pos.opened_at:
            if plan.get("last_trailing_bar") != stamp.isoformat():
                plan.update(last_trailing_bar=stamp.isoformat(), trail_reason=reason)
                self._plan_sell(count, "trail", pos.last_price or (bars[-1].close if bars else pos.entry_price), now)
        return True
