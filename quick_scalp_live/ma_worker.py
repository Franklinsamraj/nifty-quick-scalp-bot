from __future__ import annotations

from datetime import date, datetime, timedelta
import threading
import math
from dataclasses import asdict, replace
from typing import Any, Callable
from uuid import uuid4
from zoneinfo import ZoneInfo

from .broker import DhanLiveBroker, ExecutionBroker, PositionSyncPending, round_to_tick
from .config import Settings
from . import tick_age
from .ma_crossover_strategy import conditions
from .indicators import calculate_supertrend
from .marketdata import DhanRestClient
from .marketdata import aggregate_1m_to_3m
from .models import Candle, EntrySignal, Instrument, Position, Side, Tick, TradeResult
from .store import StateStore
from .telegram import TelegramBot
from .vwma_strategy import buffered_straddle_strikes, vwma_straddle_strikes

IST = ZoneInfo("Asia/Kolkata")


from .trade_controls import TradeControls


class MaCrossoverWorker(TradeControls):
    """Strategy 3 execution worker.  Every signal is based only on closed 1m bars."""
    strategy_id = "NIFTY_MA_CROSSOVER"

    def __init__(self, settings: Settings, store: StateStore, broker: ExecutionBroker,
                 telegram: TelegramBot, live_broker: ExecutionBroker | None = None,
                 paper_broker: ExecutionBroker | None = None):
        self.settings, self.store, self.telegram = settings, store, telegram
        self.strategy_id = f"{getattr(settings, 'index_name', 'NIFTY')}_MA_CROSSOVER"
        self.strategy_name = f"{getattr(settings, 'index_name', 'NIFTY')} MA Crossover (S3)"
        self._live_broker, self._paper_broker = live_broker, paper_broker or broker
        self.mode = settings.mode
        self.broker = (live_broker if self.mode == "live" and live_broker else self._paper_broker)
        self.product_type = settings.ma_crossover_product_type
        self.runtime_entry_lots = settings.ma_crossover_entry_lots
        self.runtime_exit_lots = settings.ma_crossover_exit_lots
        self.runtime_target_points = settings.ma_crossover_target_points
        self.runtime_sl_points = 10.0
        self.nifty = Instrument(settings.ma_crossover_nifty_security_id, settings.ma_crossover_nifty_exchange_segment, "INDEX", getattr(settings, 'index_name', 'NIFTY'))
        self.call: Instrument | None = None; self.put: Instrument | None = None
        self.candles: dict[str, list[Candle]] = {}; self.position: Position | None = None
        self.nifty_candles_3m: list[Candle] = []
        self.expiry: date | None = None; self.trading_date: date | None = None
        self.realized_pnl = 0.0; self.trades_today = 0; self.entry_attempts_today = 0; self.day_locked = False; self.manual_paused = False
        self.prepared = False; self.closing = False; self.last_reconcile = 0.0
        self._consumed_setup_side: Side | None = None
        self.last_exit_at: datetime | None = None
        self.trailing_ma_mode: str | None = None
        self.supertrend_trail = {"lots": 0, "target_exited": False, "seen_green": False}
        self.entry_gate_reason = "INITIALIZING"
        self._phase = "DISABLED" if not settings.ma_crossover_enabled else "INITIALIZING"; self._message = ""
        self.lock = threading.RLock()

    def save_day(self) -> None:
        if self.trading_date is None:
            return
        contracts = []
        for inst in (self.call, self.put):
            if inst is not None:
                value = asdict(inst)
                value["expiry"] = inst.expiry.isoformat() if inst.expiry else None
                contracts.append(value)
        self.store.save_day(self.trading_date, self.mode, strategy_id=self.strategy_id,
                            used_sides=set(), realized_pnl=self.realized_pnl,
                            day_locked=False, position=self.position,
                            trade_count=self.trades_today,
                            extra={"manual_paused": self.manual_paused,
                                   "consumed_side": self._consumed_setup_side,
                                   "last_exit_at": self.last_exit_at.isoformat() if self.last_exit_at else None,
                                   "trailing_sma20_enabled": self.trailing_sma20_enabled,
                                   "trailing_ma_mode": self.trailing_ma_mode,
                                   "supertrend_trail": self.supertrend_trail,
                                   "contracts": contracts})

    def restore_day(self) -> None:
        saved = self.store.load_day(self.trading_date, self.mode, self.strategy_id)
        self.position = saved["position"]
        self.realized_pnl = saved["realized_pnl"]
        self.trades_today = saved["trade_count"]
        self.day_locked = False
        extra = saved["extra"]
        self.manual_paused = extra.get("manual_paused", False)
        self._consumed_setup_side = extra.get("consumed_side")
        self.last_exit_at = (datetime.fromisoformat(extra["last_exit_at"])
                             if extra.get("last_exit_at") else None)
        self.trailing_ma_mode = extra.get("trailing_ma_mode")
        self.supertrend_trail = dict(extra.get("supertrend_trail") or self.supertrend_trail)
        if not self.trailing_ma_mode and extra.get("trailing_sma20_enabled"):
            self.trailing_ma_mode = "SMA20"
        if self.position is not None:
            for value in extra.get("contracts", []):
                value = dict(value)
                value["expiry"] = date.fromisoformat(value["expiry"]) if value.get("expiry") else None
                inst = Instrument(**value)
                if inst.side == "CALL": self.call = inst
                else: self.put = inst
            if self.call is None or self.put is None:
                raise ValueError("Open MA position has no saved contracts; reconciliation required")

    @property
    def trailing_sma20_enabled(self) -> bool: return self.trailing_ma_mode == "SMA20"
    @trailing_sma20_enabled.setter
    def trailing_sma20_enabled(self, val: bool) -> None:
        self.trailing_ma_mode = "SMA20" if val else (None if self.trailing_ma_mode == "SMA20" else self.trailing_ma_mode)
    @property
    def phase(self): return self._phase
    @property
    def message(self): return self._message
    def set_phase(self, phase: str, message: str = "") -> None: self._phase, self._message = phase, message
    def lock_day(self, reason: str = "") -> None:
        self.day_locked = False
    def _pause_after_live_entry_failure(self, side: Side, error: str, correlation: str | None = None) -> None:
        quiet = self.pause_for_funds(error)
        if self.mode != "live":
            return
        self.day_locked = False
        self.save_day()
        self.store.event("ERROR", "LIVE_ENTRY_FAILED",
                         side=side, error=error, strategy_id=self.strategy_id)
        if quiet:
            return
        self.telegram.notify_alert(
            "Live Entry Failed",
            f"{self.strategy_name} {side}; entry order reference {correlation or 'unknown'}; "
            f"entry was not opened: {error}",
            mode=self.mode)
    def set_mode(self, mode: str) -> None:
        if self.position: raise ValueError("Cannot change mode while position is open")
        mode = mode.lower()
        if mode not in {"paper", "live"}: raise ValueError("mode must be paper or live")
        if mode == "live" and (self._live_broker is None or self.settings.live_confirmation != "I_UNDERSTAND_REAL_ORDERS"):
            raise ValueError("Live mode is locked or unavailable")
        self.save_day()
        self.mode = mode; self.broker = self._live_broker if mode == "live" else self._paper_broker
        if self.trading_date is not None:
            self.restore_day()
    def update_runtime_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        if self.position: raise ValueError("Settings may only change while flat")
        entry = int(values.get("entry_lots", self.runtime_entry_lots)); exit_ = int(values.get("exit_lots", self.runtime_exit_lots))
        if entry < 1 or exit_ != entry: raise ValueError("Entry and exit lots must match; partial exits are disabled")
        target = float(values.get("target_points", self.runtime_target_points))
        sl = float(values.get("sl_points", self.runtime_sl_points))
        if not math.isfinite(sl) or sl <= 0: raise ValueError("SL points must be finite and positive")
        if not math.isfinite(target) or target <= 0: raise ValueError("Target points must be finite and positive")
        if "mode" in values: self.set_mode(str(values["mode"]))
        self.runtime_entry_lots, self.runtime_exit_lots = entry, exit_
        self.runtime_target_points = target
        self.runtime_sl_points = sl
        self.store.save_runtime_settings(self.mode, {"entry_lots": entry, "exit_lots": exit_, "target_points": target, "sl_points": sl}, self.strategy_id)
        return {"ok": True, "message": f"{getattr(self.settings, 'index_name', 'NIFTY')} MA crossover strategy settings updated"}
    def reset_day(self, trading_date: date) -> None:
        self.trading_date, self.expiry, self.call, self.put = trading_date, None, None, None
        self.candles, self.nifty_candles_3m = {}, []
        self.position, self.realized_pnl, self.trades_today, self.day_locked = None, 0.0, 0, False
        self.entry_attempts_today = 0
        self._consumed_setup_side = None
        self.last_exit_at = None
        self.trailing_ma_mode = None
        self.prepared = False; self.set_phase("WAITING_FOR_SESSION" if self.settings.ma_crossover_enabled else "DISABLED")
        self.restore_day()
        saved = self.store.load_runtime_settings(self.mode, self.strategy_id) or {}
        self.runtime_entry_lots = int(saved.get("entry_lots", self.settings.ma_crossover_entry_lots))
        self.runtime_exit_lots = int(saved.get("exit_lots", self.settings.ma_crossover_exit_lots))
        self.runtime_target_points = float(saved.get("target_points", self.settings.ma_crossover_target_points))
        self.runtime_sl_points = float(saved.get("sl_points", 10.0))

    def _contracts(self, rest: DhanRestClient, spot: float, now: datetime,
                   strikes: tuple[float, float] | None = None) -> tuple[Instrument, Instrument]:
        if self.expiry is None:
            dates = [d for d in rest.expiries(self.nifty.security_id, self.nifty.exchange_segment) if d >= now.date()]
            if not dates: raise ValueError(f"No active {getattr(self.settings, 'index_name', 'NIFTY')} expiry")
            self.expiry = dates[0]
        cs, ps = strikes or vwma_straddle_strikes(spot, self.settings.strike_step)
        ci, pi = rest.option_security_ids(self.expiry, cs, ps, self.nifty.security_id, self.nifty.exchange_segment)
        meta = rest.instrument_metadata({ci, pi}, self.settings.option_exchange_segment)
        def inst(sec: str, strike: float, side: Side) -> Instrument:
            m = meta.get(sec, {})
            if not m.get("lot_size") or not m.get("tick_size"):
                raise ValueError(f"Missing contract metadata for {sec}")
            return Instrument(sec, self.settings.option_exchange_segment, self.settings.option_instrument_type,
                m.get("symbol", f"{getattr(self.settings, 'index_name', 'NIFTY')} {strike:g} {'CE' if side == 'CALL' else 'PE'}"), strike, side, self.expiry,
                m.get("lot_size", 65), m.get("tick_size", .05))
        return inst(ci, cs, "CALL"), inst(pi, ps, "PUT")

    def prepare(self, now: datetime, rest: DhanRestClient, started_at: datetime) -> list[Instrument]:
        if not self.settings.ma_crossover_enabled:
            self.prepared = True; self.set_phase("DISABLED", "MA Crossover disabled in config"); return []
        day_start = now.replace(hour=9, minute=15, second=0, microsecond=0)
        # Warm indicators with prior-session candles.  Using only today's bars
        # leaves 3M EMA/SMA/Supertrend neutral until 10M/14M worth of 3M bars
        # have accumulated after every startup, even though the chart already
        # has a valid indicator value.
        history_start = day_start - timedelta(days=7)
        history = [c for c in rest.intraday(self.nifty, history_start, now) if c.timestamp < now.replace(second=0, microsecond=0)]
        if not history: raise ValueError(f"Waiting for valid completed {getattr(self.settings, 'index_name', 'NIFTY')} history")
        spot = history[-1].close
        if self.position is None:
            self.call, self.put = self._contracts(rest, spot, now)
        for inst in (self.nifty, self.call, self.put):
            self.candles[inst.security_id] = [c for c in rest.intraday(inst, history_start, now) if c.timestamp < now.replace(second=0, microsecond=0)]
        self.nifty_candles_3m = aggregate_1m_to_3m(self.candles[self.nifty.security_id])
        self.prepared = True; self.set_phase("MONITORING", f"CALL {self.call.strike:g}; PUT {self.put.strike:g}")
        return [self.nifty, self.call, self.put]

    def check_dynamic_strike_switch(self, spot: float, now: datetime, rest: DhanRestClient, add: Callable[[list[Instrument]], None]) -> bool:
        if not self.prepared or not self.settings.ma_crossover_enabled or self.position or not self.call or not self.put: return False
        future = getattr(self, '_strike_refresh_future', None)
        if future is not None:
            if not future.done():
                return False
            self._strike_refresh_future = None
            try:
                call, put, histories = future.result()
            except Exception as exc:
                self.store.event('WARNING', 'STRIKE_REFRESH_FAILED', strategy_id=self.strategy_id, error=str(exc))
                return False
            self.call, self.put = call, put
            self.candles.update(histories)
            self._consumed_setup_side = None
            add([call, put])
            self.set_phase('MONITORING', 'Strikes refreshed')
            return True
        if str(self._phase).endswith('_ARMED'):
            return False
        bars = self.candles.get(self.nifty.security_id, [])
        if not bars:
            return False
        confirmed = bars[-1]
        age = (now - confirmed.timestamp - timedelta(minutes=1)).total_seconds()
        if not 0 <= age < 120:
            return False
        cs, ps = buffered_straddle_strikes(
            confirmed.close, self.call.strike, self.put.strike,
            self.settings.strike_step)
        if self.call.strike == cs and self.put.strike == ps: return False
        def resolve():
            call, put = self._contracts(rest, confirmed.close, now, (cs, ps))
            histories = {inst.security_id: [c for c in rest.intraday(inst, now.replace(hour=9, minute=15, second=0, microsecond=0) - timedelta(days=7), now)
                                          if c.timestamp < now.replace(second=0, microsecond=0)]
                         for inst in (call, put)}
            return call, put, histories
        executor = getattr(self, 'history_executor', None)
        if executor is not None:
            self._strike_refresh_future = executor.submit(resolve)
            return False
        self.call, self.put, histories = resolve()
        self.candles.update(histories)
        self._consumed_setup_side = None
        add([self.call, self.put]); self.set_phase("MONITORING", "Strikes refreshed")
        return True

    def evaluate_entry(self, now, can_enter, tick=None):
        if self.position or self.manual_paused or not self.call or not self.put:
            return
        if getattr(self, '_strike_refresh_future', None) is not None:
            self.entry_gate_reason = 'WAITING_FOR_CONTRACT_REFRESH'
            return
        ma = self._conditions(now)
        cycle_allowed = self.cycle_allows_entry(ma.entry_side,
            getattr(ma, 'valid', getattr(ma, 'candles_time_aligned', False)))
        self._message = ma.blocking_reason
        self.entry_gate_reason = ma.blocking_reason
        self.set_phase(f"{ma.armed_side}_ARMED" if ma.armed_side else "MONITORING", ma.blocking_reason)
        if ma.entry_side:
            if not cycle_allowed:
                self.entry_gate_reason = 'REENTRY_LOCKED_WAITING_FOR_FRESH_SIGNAL'
                self.set_phase('REENTRY_LOCKED',
                    'Re-entry locked after two consecutive re-entry SL hits; waiting for a fresh signal')
                return
            allowed, why = can_enter(self.strategy_id, ma.entry_side)
            if allowed:
                selected = self.call if ma.entry_side == "CALL" else self.put
                if tick is not None and tick.security_id != selected.security_id:
                    self.entry_gate_reason = 'WAITING_FOR_SELECTED_OPTION_TICK'
                    return
                self.entry_gate_reason = 'ENTRY_SUBMITTING'
                self.enter(ma.entry_side, now, tick.price if tick is not None else None)
            else:
                self.entry_gate_reason = why
                self.set_phase('ENTRY_BLOCKED', why)

    def on_completed_candle(self, candle: Candle, now: datetime, can_enter: Callable[[str, Side], tuple[bool, str]]) -> None:
        if not self.prepared or not self.settings.ma_crossover_enabled or not self.call or not self.put:
            return
        if candle.security_id not in {self.nifty.security_id, self.call.security_id, self.put.security_id}:
            return
        bucket = self.candles.setdefault(candle.security_id, [])
        if not bucket or bucket[-1].timestamp < candle.timestamp:
            bucket.append(candle)
        self._can_enter_callback = can_enter
        if self.position:
            if not self.position.exit_plan:
                self.start_exit_plan(self.position)
            self.plan_candle(candle, now)
            return
        self.evaluate_entry(now, can_enter)

    def enter(self, side: Side, now: datetime, reference_price: float | None = None) -> None:
        self.load_trade_controls()
        inst = self.call if side == "CALL" else self.put
        if not inst: return
        bars = self.candles.get(inst.security_id, []); price = reference_price if reference_price is not None else bars[-1].close
        cycle_stage = int(self._entry_cycle()['fills'])
        if cycle_stage == 0 and getattr(self, "_entering_reentry", False):
            cycle_stage = 1
        is_reentry = cycle_stage > 0
        controls = self.trade_controls()
        entry_lots = self.cycle_entry_lots(self.runtime_entry_lots)
        target_points, stop_points = self.cycle_entry_distances()
        stop = round_to_tick(max(inst.tick_size, price - stop_points), inst.tick_size, "down")
        prefix = ("MAC" if self.mode == "live" else "PMAC") if getattr(self.settings, 'index_name', 'NIFTY') == "NIFTY" else ("SMAC" if self.mode == "live" else "SPMAC")
        self.entry_attempts_today += 1
        corr = f"{prefix}-{now:%Y%m%d}-{uuid4().hex[:8]}-E"[:30]; signal = EntrySignal(side, now, price, price)
        self.store.record_intent(corr, "ENTRY", {"side": side, "security_id": inst.security_id, "lots": entry_lots, "trigger": price}, strategy_id=self.strategy_id, product_type=self.product_type, execution_mode=self.mode)
        try:
            pos = self.broker.enter(inst, signal, lots=entry_lots, target_points=target_points, risk=None, correlation_id=corr, product_type=self.product_type, strategy_id=self.strategy_id, stop_price=stop, with_protective_stop=True)
            pos.is_reentry = is_reentry
            pos.entry_stage = cycle_stage
        except Exception as exc:
            self.store.update_order_intent(corr, "FAILED", reason=str(exc))
            if self.mode == "live" and not isinstance(exc, PositionSyncPending):
                self._pause_after_live_entry_failure(side, str(exc), corr)
            self.save_day()
            self.set_phase("ENTRY_FAILED", str(exc)); return
        self.store.update_order_intent(corr, "FILLED", broker_order_id=pos.broker_order_id)
        self.trailing_ma_mode = None
        self.supertrend_trail = {"lots": 0, "target_exited": False, "seen_green": False}
        self.position = pos
        self.record_cycle_entry()
        self.start_exit_plan(pos)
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

    def on_completed_candle_3m(self, candle: Candle) -> None:
        if candle.security_id != self.nifty.security_id:
            return
        if not self.nifty_candles_3m or self.nifty_candles_3m[-1].timestamp != candle.timestamp:
            self.nifty_candles_3m.append(candle)

    def _conditions(self, now=None):
        one, three = self.signal_histories()
        evaluated_at = now or datetime.now(IST)
        baseline = conditions(
            one.get(self.call.security_id, []) if self.call else [],
            one.get(self.put.security_id, []) if self.put else [],
            one.get(self.nifty.security_id, []), three.get(self.nifty.security_id, []),
            three.get(self.call.security_id, []) if self.call else [],
            three.get(self.put.security_id, []) if self.put else [],
            evaluated_at)
        index_name = getattr(self.settings, 'index_name', 'NIFTY')
        from .entry_conditions import (evaluate_index_option_ma_supertrend,
                                       evaluate_option_ma_supertrend)
        ids = {'CALL': self.call.security_id if self.call else '__CALL__',
               'PUT': self.put.security_id if self.put else '__PUT__'}
        if index_name == 'SENSEX':
            merged = evaluate_option_ma_supertrend(one, three, ids, evaluated_at)
        else:
            merged = evaluate_index_option_ma_supertrend(
                one, three, {'INDEX': self.nifty.security_id, **ids}, evaluated_at)
        required = merged.required_count
        reason = (merged.reason if not merged.valid else
                  'ENTRY_READY' if merged.entry_side else
                  f"CALL {merged.counts['CALL']}/{required}; PUT {merged.counts['PUT']}/{required}")
        return replace(
            baseline, armed_side=merged.armed_side,
            entry_side=merged.entry_side,
            call_confirmations=merged.counts['CALL'],
            put_confirmations=merged.counts['PUT'],
            candles_time_aligned=merged.valid,
            blocking_reason=reason,
            eight_conditions=merged.to_dict())

    def _fresh_post_exit_confirmation(self) -> bool:
        return True

    def enable_ema9_trailing(self) -> dict[str, Any]:
        p = self.position
        if p is None: return {"ok": False, "status_code": 409, "error": "MA crossover has no open position"}
        inst = self.call if p.side == "CALL" else self.put
        if inst is None: return {"ok": False, "status_code": 409, "error": "MA crossover contract is unavailable"}
        ma = self._conditions(); selected = ma.call if p.side == "CALL" else ma.put
        if selected.ema9 is None: return {"ok": False, "status_code": 409, "error": "9-EMA is not available yet"}
        self.use_indicator_trailing(bypass_target=True)
        old = p.hard_stop_price; p.hard_stop_price = max(old, selected.ema9); self.trailing_ma_mode = "EMA9"
        if p.hard_stop_price != old and self.mode == "live": self.broker.update_protective_stop(p)
        self.save_day()
        self.store.event("INFO", "MA_EMA9_TRAILING_ENABLED", trade_id=p.trade_id, old_stop=old, new_stop=p.hard_stop_price, strategy_id=self.strategy_id)
        return {"ok": True, "message": f"9-EMA trailing enabled (fixed target bypassed); SL {old:.2f} -> {p.hard_stop_price:.2f}"}

    def enable_sma9_trailing(self) -> dict[str, Any]:
        p = self.position
        if p is None: return {"ok": False, "status_code": 409, "error": "MA crossover has no open position"}
        inst = self.call if p.side == "CALL" else self.put
        if inst is None: return {"ok": False, "status_code": 409, "error": "MA crossover contract is unavailable"}
        ma = self._conditions(); selected = ma.call if p.side == "CALL" else ma.put
        if selected.sma9 is None: return {"ok": False, "status_code": 409, "error": "9-SMA is not available yet"}
        self.use_indicator_trailing(bypass_target=True)
        old = p.hard_stop_price; p.hard_stop_price = max(old, selected.sma9); self.trailing_ma_mode = "SMA9"
        if p.hard_stop_price != old and self.mode == "live": self.broker.update_protective_stop(p)
        self.save_day()
        self.store.event("INFO", "MA_SMA9_TRAILING_ENABLED", trade_id=p.trade_id, old_stop=old, new_stop=p.hard_stop_price, strategy_id=self.strategy_id)
        return {"ok": True, "message": f"9-SMA trailing enabled (fixed target bypassed); SL {old:.2f} -> {p.hard_stop_price:.2f}"}

    def enable_sma20_trailing(self):
        if self.position is None:
            return {"ok": False, "status_code": 409, "error": "No open position"}
        return self.configure_trailing("SMA14_3M", self.position.remaining_quantity // self._lot_size(self.position))

    def enable_supertrend_trailing(self, lots: int) -> dict[str, Any]:
        return self.configure_supertrend(lots)

    def enable_cost_trailing(self) -> dict[str, Any]:
        p = self.position
        if p is None: return {"ok": False, "status_code": 409, "error": "MA crossover has no open position"}
        old = p.hard_stop_price; p.hard_stop_price = p.entry_price
        if p.hard_stop_price != old and self.mode == "live": self.broker.update_protective_stop(p)
        self.save_day()
        return {"ok": True, "message": f"MA Crossover SL moved to breakeven: ₹{p.entry_price:.2f}"}

    def modify_position(self, target_price: float | None = None, stop_price: float | None = None) -> dict[str, Any]:
        p = self.position
        if p is None: return {"ok": False, "status_code": 409, "error": "MA crossover has no open position"}
        if stop_price is not None: p.hard_stop_price = float(stop_price)
        if target_price is not None: p.target_price = float(target_price)
        if self.mode == "live": self.broker.update_protective_stop(p)
        self.save_day()
        return {"ok": True, "message": f"MA Crossover Position updated: SL ₹{p.hard_stop_price:.2f}, Target ₹{p.target_price:.2f}"}

    def partial_close(self, lots: int, reason: str = "Manual Partial Exit", reference_price: float | None = None) -> dict[str, Any]:
        p = self.position
        if p is None: return {"ok": False, "status_code": 409, "error": "MA crossover has no open position"}
        inst = self.call if p.side == "CALL" else self.put
        if inst is None: return {"ok": False, "status_code": 409, "error": "MA crossover contract is unavailable"}
        qty = lots * inst.lot_size
        curr_qty = p.remaining_quantity or p.quantity
        if qty >= curr_qty:
            return {"ok": False, "status_code": 400, "error": f"Partial exit quantity ({qty}) must be less than remaining quantity ({curr_qty})"}
        ref_price = reference_price or p.last_price or p.entry_price
        corr = f"{'SMAC' if getattr(self.settings, 'index_name', 'NIFTY') == 'SENSEX' else 'MAC'}-{datetime.now():%Y%m%d}-{uuid4().hex[:8]}-P"[:30]
        self.store.record_intent(corr, "PARTIAL_EXIT", {"trade_id": p.trade_id, "reason": reason, "quantity": qty, "reference_price": ref_price}, strategy_id=self.strategy_id, product_type=self.product_type, execution_mode=self.mode)
        try:
            result = self.broker.partial_close(p, quantity=qty, reason=reason, reference_price=ref_price, correlation_id=corr)
            p.lots = max(1, (p.remaining_quantity or 0) // inst.lot_size)
            self.realized_pnl += result.pnl
            self.store.record_partial_exit(p.trade_id, p.remaining_quantity or 0, result.exit_fill, result.pnl)
            self.store.update_order_intent(corr, "FILLED", broker_order_id=result.exit_fill.order_id)
            self.save_day()
            self.store.event("INFO", "PARTIAL_EXIT_FILLED", trade_id=p.trade_id,
                             correlation_id=corr, side=p.side, strike=p.strike,
                             quantity=result.exit_fill.quantity,
                             lots=result.exit_fill.quantity // inst.lot_size,
                             entry_price=p.entry_price,
                             exit_price=result.exit_fill.average_price,
                             reason=reason, profit_loss=result.pnl,
                             strategy_id=self.strategy_id)
            self.telegram.notify_partial_exit_filled(
                side=p.side, strike=p.strike, sold_quantity=result.exit_fill.quantity,
                remaining_quantity=p.remaining_quantity or 0, exit_price=result.exit_fill.average_price,
                reason=reason, trade_pnl=result.pnl, mode=self.mode,
                strategy_name=self.strategy_name, symbol=p.symbol,
                entry_price=p.entry_price, entry_time=p.entry_time,
                exit_time=result.exit_fill.timestamp, trade_id=p.trade_id,
                sold_lots=result.exit_fill.quantity // inst.lot_size,
                remaining_lots=(p.remaining_quantity or 0) // inst.lot_size,
                day_pnl=self.realized_pnl,
                exit_order_id=result.exit_fill.order_id)
            return {"ok": True, "message": f"Exited {lots} lot(s) ({result.exit_fill.quantity} qty) at ₹{result.exit_fill.average_price:.2f}",
                    "exit_price": result.exit_fill.average_price,
                    "quantity": result.exit_fill.quantity, "pnl": result.pnl}
        except Exception as exc:
            self.store.update_order_intent(corr, "RECONCILIATION_REQUIRED" if p.execution_pending else "FAILED", reason=str(exc))
            self.save_day()
            self.store.event("ERROR", "PARTIAL_EXIT_FAILED", trade_id=p.trade_id, error=str(exc), strategy_id=self.strategy_id)
            return {"ok": False, "status_code": 502, "error": f"Partial exit failed: {exc}"}


    def on_tick(self, tick: Tick) -> None:
        if (self.position is None and getattr(self, "_target_reentry", False)
                and tick.security_id == getattr(self, "_last_exit_security", None)):
            self._target_reentry = False
            callback = getattr(self, "_can_enter_callback", None)
            if callback is not None:
                self._entering_reentry = True
                try:
                    self.evaluate_entry(tick.timestamp, callback, tick)
                finally:
                    self._entering_reentry = False
            return
        p = self.position
        if not p or p.security_id != tick.security_id: return
        if self.plan_tick(tick):
            return
        p.last_price = tick.price
        if tick.price >= p.target_price and not tick_age.stale():
            trail = getattr(self, "supertrend_trail", {"lots": 0, "target_exited": False, "seen_green": False})
            inst = self.call if p.side == "CALL" else self.put
            lot_size = inst.lot_size if inst else 1
            remaining_lots = p.remaining_quantity // lot_size
            if trail["lots"] and not trail["target_exited"]:
                fixed_lots = max(0, remaining_lots - int(trail["lots"]))
                trail["target_exited"] = True
                self.save_day()
                if fixed_lots:
                    self.partial_close(fixed_lots, "Fixed Target Hit", tick.price)
                return
            if trail["lots"]:
                return
            if self.trailing_ma_mode is not None:
                return
            self.close(f"Target +{p.target_price - p.entry_price:g} points", tick.price)
            return
        if tick.price <= p.hard_stop_price:
            reason = f"{self.trailing_ma_mode} Trailing Stop" if self.trailing_ma_mode else "Fixed SL Hit"
            self.close(reason, tick.price)

    def close(self, reason: str, price: float) -> None:
        if not self.position or self.closing: return
        self.closing = True; p = self.position
        corr = f"{'SMAC' if getattr(self.settings, 'index_name', 'NIFTY') == 'SENSEX' else 'MAC'}-{datetime.now():%Y%m%d}-{uuid4().hex[:8]}-X"[:30]
        self.store.record_intent(corr, "EXIT", {"trade_id": p.trade_id, "reason": reason, "quantity": p.remaining_quantity or p.quantity}, strategy_id=self.strategy_id, product_type=self.product_type, execution_mode=self.mode)
        try:
            result = self.broker.close(p, reason, price, corr); self.store.update_order_intent(corr, "FILLED", broker_order_id=result.exit_fill.order_id); self.finish_close(result)
        except Exception as exc:
            self.store.update_order_intent(corr, "FAILED", reason=str(exc)); self.set_phase("EXIT_FAILED", str(exc))
            self.save_day()      # the broker may have changed the stop or the pending mark
            self.telegram.notify_alert(
                f"Live Exit Failed - {self.strategy_name}",
                f"Trade {p.trade_id}; exit order reference {corr}; {reason}; {exc}. Position status requires review.",
                mode=self.mode)
        finally: self.closing = False
    def finish_close(self, result: TradeResult) -> None:
        self.record_cycle_exit(result.reason)
        self._target_reentry = result.reason == "Fixed Target Hit"
        self._last_exit_security = result.exit_fill.security_id
        if not self.position: return
        pos = self.position
        self.store.record_exit(self.position.trade_id, result,
                               max(pos.highest_price or pos.entry_price,
                                   result.exit_fill.average_price)); self.realized_pnl += result.pnl; self.position = None; self.trailing_ma_mode = None
        self.last_exit_at = result.exit_fill.timestamp
        self.set_phase("MONITORING", result.reason)
        self.save_day()
        self.pause_after_alternating_losses()
        inst = self.call if pos.side == "CALL" else self.put
        self.telegram.notify_exit_filled(
            side=pos.side, strike=pos.strike, quantity=result.exit_fill.quantity,
            exit_price=result.exit_fill.average_price, reason=result.reason,
            trade_pnl=result.pnl, day_pnl=self.realized_pnl, mode=self.mode,
            strategy_name=self.strategy_name, symbol=pos.symbol,
            entry_price=pos.entry_price, entry_time=pos.entry_time,
            exit_time=result.exit_fill.timestamp, trade_id=pos.trade_id,
            expiry=inst.expiry if inst else None, product_type=pos.product_type,
            lots=pos.lots, entry_order_id=pos.broker_order_id,
            exit_order_id=result.exit_fill.order_id)

    def status(self, prices: dict[str, float]) -> dict[str, Any]:
        ma = self._conditions()
        fresh_reentry = self._fresh_post_exit_confirmation()
        entry_cycle = self._entry_cycle()
        cycle_permitted = bool(ma.entry_side and (
            entry_cycle.get('fills', 0) == 0
            or entry_cycle.get('reentry_allowed', False)
            or ma.entry_side != entry_cycle.get('side')))
        status_now = datetime.now(IST)
        required_feeds = ((self.call, self.put) if
                          getattr(self.settings, 'index_name', 'NIFTY') == 'SENSEX'
                          else (self.call, self.put, self.nifty))
        feeds_fresh = bool(self.call and self.put and all(
            self.candles.get(inst.security_id)
            and 0 <= (status_now - self.candles[inst.security_id][-1].timestamp).total_seconds() <= 120
            for inst in required_feeds))
        entry_permitted = (self.prepared and self.settings.ma_crossover_enabled
                           and self.position is None and not self.manual_paused
                           and feeds_fresh and fresh_reentry and cycle_permitted)
        visible_entry_side = ma.entry_side if entry_permitted else None
        if self.manual_paused:
            visible_reason = "PAUSED"
        elif not feeds_fresh:
            visible_reason = "STALE_OR_MISSING_1M_CANDLES"
        elif not fresh_reentry:
            visible_reason = "WAITING_FOR_FRESH_POST_EXIT_CONFIRMATION"
        elif ma.entry_side and not cycle_permitted:
            visible_reason = "REENTRY_LOCKED_WAITING_FOR_FRESH_SIGNAL"
        else:
            visible_reason = (self.entry_gate_reason if ma.entry_side
                              and self.entry_gate_reason not in {'OK', 'ENTRY_SUBMITTING'}
                              else ma.blocking_reason)
        def view(v, inst: Instrument | None):
            bars = self.candles.get(inst.security_id, []) if inst else []
            last = bars[-1] if bars else None

            def streak(direction: str) -> int:
                count = 0
                for candle in reversed(bars[-2:]):
                    matches = candle.close > candle.open if direction == "green" else candle.close < candle.open
                    if not matches:
                        break
                    count += 1
                return count

            direction = "DOJI"
            if last is not None:
                direction = "GREEN" if last.close > last.open else "RED" if last.close < last.open else "DOJI"
            return {
                "ltp": prices.get(inst.security_id) if inst else None,
                "close": v.close,
                "sma9": v.sma9,
                "ema20": v.ema20,
                "ema9": v.ema9,
                "sma20": v.sma20,
                "trend": v.trend,
                "last_candle": direction,
                "green_count": streak("green"),
                "red_count": streak("red"),
                "last_completed_at": last.timestamp.isoformat() if last else None,
            }

        return {
            "strategy_id": self.strategy_id, "strategy_name": self.strategy_name,
            "enabled": self.settings.ma_crossover_enabled,
            "mode": self.mode, "product_type": self.product_type, "phase": self.phase,
            "message": self.message, "state": self.phase,
            "position": self.position.to_dict() if self.position else None,
            "realized_pnl": self.realized_pnl, "manual_paused": self.manual_paused,
            "day_locked": False, "nifty_spot": prices.get(self.nifty.security_id),
            "entry_cycle": entry_cycle,
            "contracts": {
                "CALL": {"symbol": self.call.symbol if self.call else None,
                         "strike": self.call.strike if self.call else None,
                         "ltp": prices.get(self.call.security_id) if self.call else None},
                "PUT": {"symbol": self.put.symbol if self.put else None,
                        "strike": self.put.strike if self.put else None,
                        "ltp": prices.get(self.put.security_id) if self.put else None},
            },
            "eight_conditions": ma.eight_conditions,
            "supertrend_reversal": self.reversal_status(),
            "conditions": {
                "armed_side": ma.armed_side, "entry_side": visible_entry_side,
                "entry_signal_side": ma.entry_side,
                "blocking_reason": visible_reason,
                "call_confirmations": ma.call_confirmations,
                "put_confirmations": ma.put_confirmations,
                "candles_time_aligned": ma.candles_time_aligned,
                "setup_consumed_side": None,
                "call": view(ma.call, self.call), "put": view(ma.put, self.put),
                "nifty": view(ma.nifty, self.nifty),
                "nifty_3m": {
                    "close": ma.nifty_3m.close,
                    "ema9": ma.nifty_3m.ema9,
                    "sma20": ma.nifty_3m.sma20,
                    "trend": ma.nifty_3m.trend,
                    "last_completed_at": (self.nifty_candles_3m[-1].timestamp.isoformat()
                                          if self.nifty_candles_3m else None),
                },
                "nifty_3m_aligned": ma.nifty_3m_aligned,
                "call_supertrend": ma.call_supertrend,
                "put_supertrend": ma.put_supertrend,
                "call_supertrend_trend": ma.call_supertrend_trend,
                "put_supertrend_trend": ma.put_supertrend_trend,
            },
            "parameters": {
                "target_points": self.runtime_target_points,
                "entry_lots": self.runtime_entry_lots,
                "exit_lots": self.runtime_exit_lots,
                "initial_stop": f"Fixed {self.runtime_sl_points:g} points",
                "sl_points": self.runtime_sl_points,
                "trailing_stop": "Off by default; optional 14 SMA quick action",
                "trailing_sma20_enabled": self.trailing_sma20_enabled,
                "trailing_ma_mode": self.trailing_ma_mode,
                "supertrend_trail": self.supertrend_trail,
                "partial_exits": False,
            },
        }
