from __future__ import annotations

from datetime import date, datetime, time, timedelta
import logging
import math
import threading
import time as time_module
from typing import Any, Callable
from uuid import uuid4
from zoneinfo import ZoneInfo

from .broker import (BrokerError, DhanLiveBroker, ExecutionBroker,
                     PositionSyncPending, round_to_tick)
from .config import Settings
from . import tick_age
from .marketdata import (DhanApiError, DhanRestClient, MinuteCandleBuilder,
                         ThreeMinuteCandleAggregator, aggregate_1m_to_3m)
from .models import Candle, EntrySignal, Instrument, Position, Side, Tick, TradeResult
from .store import StateStore
from .strategy import (QuickScalpStrategy, RiskManager, VwapAccumulator,
                       itm_plus_one_strikes, quick_scalp_strikes)
from .vwma_strategy import (VwmaStrategy, VwmaConditionsSnapshot, calculate_vwma,
                            buffered_straddle_strikes, vwma_straddle_strikes)
from .indicators import calculate_supertrend
from . import premium_strikes
from .telegram import TelegramBot

IST = ZoneInfo("Asia/Kolkata")
LOG = logging.getLogger(__name__)
MARKET_OPEN = time(9, 15)
# Quick Scalp premium-range pick: one option-chain read is shared by every
# Quick Scalp worker on the same index that prepares within this many seconds.
RANGE_CHAIN_SHARE_SECONDS = 30.0
PREPARE_AT = time(9, 16)
MARKET_CLOSED = time(15, 31)


def next_minute(value: datetime) -> datetime:
    return value.replace(second=0, microsecond=0) + timedelta(minutes=1)


from .trade_controls import TradeControls


class ExistingStrategyWorker(TradeControls):
    """Worker for Strategy 1: Existing 09:15 High / VWAP scalp strategy."""

    def __init__(self, settings: Settings, store: StateStore, broker: ExecutionBroker,
                 telegram: TelegramBot, live_broker: ExecutionBroker | None = None,
                 paper_broker: ExecutionBroker | None = None, *,
                 strategy_id: str | None = None):
        self.settings = settings
        self.store = store
        self._live_broker = live_broker or (broker if isinstance(broker, DhanLiveBroker) else None)
        self._paper_broker = paper_broker or (broker if not isinstance(broker, DhanLiveBroker) else None)
        self.telegram = telegram
        # Deployed instances pass their own id; the two built-in workers keep theirs.
        self.strategy_id = strategy_id or (
            "EXISTING" if getattr(settings, 'index_name', 'NIFTY') == "NIFTY"
            else f"{getattr(settings, 'index_name', 'NIFTY')}_EXISTING")
        self.strategy_name = ("09:15 Quick Scalp (S1)" if self.strategy_id == "EXISTING"
                              else "SENSEX 09:15 Quick Scalp (S1)")
        self.product_type = settings.existing_strategy_product_type
        self.lock = threading.RLock()

        saved_defaults = self.store.load_default_settings(self.strategy_id.lower()) or {}
        saved_runtime = self.store.load_runtime_settings(settings.mode, self.strategy_id) or {}
        self.runtime_lots = self._valid_lots(
            saved_runtime.get("lots", saved_defaults.get("lots", settings.lots)))
        self.runtime_funds_percent = 0     # >0: size entries from available funds
        self.funds_provider = None         # read-only funds source for paper variations
        # Strategy 1 uses its configurable protective stop as the sole
        # per-trade risk limit. Older persisted rupee and trade-count limits
        # are intentionally ignored.
        self.runtime_max_loss_per_trade = 0.0
        self.runtime_target_points = self._valid_positive(
            saved_runtime.get("target_points", saved_defaults.get("target_points", settings.target_points)),
            "target_points")
        saved_sl = saved_runtime.get("sl_points", saved_defaults.get("sl_points", 0.0))
        self.runtime_trailing_sl_points = self._valid_nonnegative(saved_sl, "sl_points")
        self.runtime_max_trades_per_strike = 1
        self.runtime_partial_exit_lots = int(saved_runtime.get("partial_exit_lots", saved_defaults.get("partial_exit_lots", 0)))
        self.runtime_trailing_mode = str(saved_runtime.get("trailing_mode", saved_defaults.get("trailing_mode", "OFF"))).upper()
        self.runtime_trailing_lots = int(saved_runtime.get("trailing_lots", saved_defaults.get("trailing_lots", 1)))
        self.manual_paused = bool(saved_runtime.get("manual_paused", False))
        self.mode = str(saved_runtime.get("mode", settings.mode)).lower()
        if self.mode == "live" and self._live_broker is not None:
            self.broker = self._live_broker
        elif self.mode == "paper" and self._paper_broker is not None:
            self.broker = self._paper_broker
        else:
            self.broker = broker

        self.strategy = QuickScalpStrategy(
            settings.entry_start, settings.entry_end, settings.square_off,
            trailing_sl_points=self.runtime_trailing_sl_points,
            max_trades_per_strike=1,
            trailing_activation_minutes=getattr(settings, "trailing_activation_minutes", 0),
            reentry_vwap_gap=self.runtime_trailing_sl_points,
            reentry_vwap_gap_max=(60.0 if getattr(settings, "index_name", "NIFTY") == "SENSEX" else 20.0))
        self.risk = RiskManager(self.runtime_max_loss_per_trade, trailing_sl_points=self.runtime_trailing_sl_points)

        self.trading_date: date | None = None
        # False between reset_day and prepare: today's saved day is not loaded yet (see save_day).
        self._day_loaded = True
        self.expiry: date | None = None
        self.spot: Instrument = Instrument(
            settings.nifty_security_id, settings.nifty_exchange_segment,
            settings.nifty_instrument_type, getattr(settings, 'index_name', 'NIFTY'))
        self.nifty_vwap = VwapAccumulator()
        self.latest_spot_price: float | None = None
        self.contracts: dict[Side, Instrument] = {}
        self.security_to_side: dict[str, Side] = {}
        self.prepared = False
        self.closing = False
        self.feed_complete_from: dict[str, datetime] = {}
        self.last_completed: dict[str, datetime] = {}
        self.running_candles: dict[str, Candle | None] = {}
        self.feed_safe_for_entry = False
        self.needs_backfill = True
        self.entry_resume_at: datetime | None = None
        self.last_reconcile = 0.0
        self.supertrend_trail = {"lots": 0, "target_exited": False, "seen_green": False}
        self.entry_attempts: dict[Side, int] = {"CALL": 0, "PUT": 0}
        # Today's premium-range strike pick (None = ITM+1 from the 09:15 close).
        self.range_strikes: dict[str, Any] | None = None

        self._phase = "INITIALIZING"
        self._message = ""
        self._reload_saved_controls()

    def _reload_saved_controls(self) -> None:
        """Make the entry fields (lots/target/SL) match the saved controls for the current mode.

        The dashboard saves them in the "<id>_CONTROLS" document, which is also what it
        displays. Without this reload a restart silently reverted lots/target/SL to the
        defaults while the dashboard kept showing the saved values, and the next
        persist_runtime() wrote those defaults back to disk.
        """
        before = (self.runtime_lots, self.runtime_target_points, self.runtime_trailing_sl_points,
                  self.strategy.trailing_sl_points, self.strategy.reentry_vwap_gap,
                  self.risk.trailing_sl_points, self.runtime_funds_percent)
        try:
            self.load_trade_controls()
            self._valid_lots(self.runtime_lots)
            self._valid_positive(self.runtime_target_points, "target_points")
        except (KeyError, ValueError, TypeError) as exc:
            # All-or-nothing: a corrupt document must never leave a half-applied state.
            (self.runtime_lots, self.runtime_target_points, self.runtime_trailing_sl_points,
             self.strategy.trailing_sl_points, self.strategy.reentry_vwap_gap,
             self.risk.trailing_sl_points, self.runtime_funds_percent) = before
            LOG.warning("[%s] Saved trade controls ignored: %s", self.strategy_id, exc)

    @staticmethod
    def _valid_lots(value: object) -> int:
        if isinstance(value, bool):
            raise ValueError("lots must be a whole number between 1 and 100")
        try:
            result = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("lots must be a whole number between 1 and 100") from exc
        if result < 1 or result > 100 or float(value) != result:
            raise ValueError("lots must be a whole number between 1 and 100")
        return result

    @staticmethod
    def _valid_positive(value: object, name: str) -> float:
        try:
            result = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name} must be a positive number") from exc
        if not math.isfinite(result) or result <= 0 or result > 1_000_000:
            raise ValueError(f"{name} must be a positive number")
        return result

    @staticmethod
    def _valid_nonnegative(value: object, name: str) -> float:
        try:
            result = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name} must be a non-negative number") from exc
        if not math.isfinite(result) or result < 0 or result > 1_000_000:
            raise ValueError(f"{name} must be a non-negative number")
        return result

    @staticmethod
    def _valid_max_trades(value: object) -> int:
        if isinstance(value, bool):
            raise ValueError("max_trades_per_strike must be a whole number between 1 and 100")
        try:
            result = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("max_trades_per_strike must be a whole number between 1 and 100") from exc
        if result < 1 or result > 100 or float(value) != result:
            raise ValueError("max_trades_per_strike must be a whole number between 1 and 100")
        return result

    @staticmethod
    def _is_legacy_unlimited_max_trades(value: object) -> bool:
        if isinstance(value, bool):
            return False
        try:
            return float(value) == 0
        except (TypeError, ValueError):
            return False

    def set_mode(self, mode: str) -> None:
        with self.lock:
            m = mode.lower()
            if m not in ("paper", "live"):
                raise ValueError("mode must be 'paper' or 'live'")
            if self.strategy.position is not None:
                raise ValueError("Cannot change mode while position is open")
            if m == "live" and self._live_broker is None and not isinstance(self.broker, DhanLiveBroker):
                raise ValueError("Live broker is not configured or unavailable")
            if m == "live" and getattr(self.settings, "live_confirmation", "") != "I_UNDERSTAND_REAL_ORDERS":
                raise ValueError("Live mode is locked; set LIVE_TRADING_CONFIRM before starting the service")
            self.mode = m
            if m == "live" and self._live_broker is not None:
                self.broker = self._live_broker
            elif m == "paper" and self._paper_broker is not None:
                self.broker = self._paper_broker
            self._reload_saved_controls()   # controls are stored per mode; load before persisting
            if not self._day_loaded:
                self._load_day_pnl()        # so is the day's P/L
            self.persist_runtime()

    def persist_runtime(self) -> None:
        self.store.save_runtime_settings(self.mode, {
            "lots": self.runtime_lots,
            "target_points": self.runtime_target_points,
            "sl_points": self.runtime_trailing_sl_points,
            "partial_exit_lots": self.runtime_partial_exit_lots,
            "trailing_mode": self.runtime_trailing_mode,
            "trailing_lots": self.runtime_trailing_lots,
            "manual_paused": self.manual_paused,
            "mode": self.mode,
        }, strategy_id=self.strategy_id)

    def get_defaults(self) -> dict[str, Any]:
        saved = self.store.load_default_settings(self.strategy_id.lower()) or {}
        return {
            "lots": int(saved.get("lots", self.settings.lots)),
            "target_points": float(saved.get("target_points", self.settings.target_points)),
            "sl_points": float(saved.get("sl_points", 10.0)),
            "partial_exit_lots": int(saved.get("partial_exit_lots", 0)),
            "trailing_mode": str(saved.get("trailing_mode", "OFF")).upper(),
            "trailing_lots": int(saved.get("trailing_lots", 1)),
        }

    def save_defaults(self, values: dict[str, Any]) -> dict[str, Any]:
        defaults = self.get_defaults()
        if "lots" in values:
            defaults["lots"] = self._valid_lots(values["lots"])
        if "target_points" in values:
            defaults["target_points"] = self._valid_positive(values["target_points"], "target_points")

        if "sl_points" in values:
            defaults["sl_points"] = self._valid_nonnegative(values["sl_points"], "sl_points")
        if "partial_exit_lots" in values:
            defaults["partial_exit_lots"] = max(0, int(values["partial_exit_lots"]))
        if "trailing_mode" in values:
            defaults["trailing_mode"] = str(values["trailing_mode"]).upper()
        if "trailing_lots" in values:
            defaults["trailing_lots"] = self._valid_lots(values["trailing_lots"])
        self.store.save_default_settings(self.strategy_id.lower(), defaults)
        self.store.event("INFO", "DEFAULT_SETTINGS_SAVED", strategy_id=self.strategy_id, defaults=defaults)
        return {"ok": True, "message": "Strategy 1 default settings saved permanently", "defaults": defaults}

    def update_runtime_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            if self.strategy.position is not None or self.closing:
                return {"ok": False, "status_code": 409, "error": "settings can be changed only while flat"}
            lots = self._valid_lots(values.get("lots", self.runtime_lots))
            target = self._valid_positive(values.get("target_points", self.runtime_target_points), "target_points")
            sl = self._valid_nonnegative(values.get("sl_points", self.runtime_trailing_sl_points), "sl_points")
            partial_lots = max(0, int(values.get("partial_exit_lots", self.runtime_partial_exit_lots)))
            trailing_mode = str(values.get("trailing_mode", self.runtime_trailing_mode)).upper()
            if trailing_mode == "SUPERTREND":
                trailing_mode = "SUPERTREND_1M"
            trailing_lots = self._valid_lots(values.get("trailing_lots", self.runtime_trailing_lots))
            if partial_lots >= lots and partial_lots != 0:
                return {"ok": False, "status_code": 422, "error": "Partial-exit lots must be less than entry lots"}
            if trailing_mode not in {"OFF", "VWAP_1M", "SUPERTREND_1M", "SUPERTREND_3M"} or trailing_lots > lots:
                return {"ok": False, "status_code": 422, "error": "Invalid trailing mode or trailing lots"}
            if "mode" in values and values["mode"]:
                self.set_mode(values["mode"])
            self.runtime_lots, self.runtime_target_points = lots, target
            self.runtime_trailing_sl_points = sl
            self.runtime_partial_exit_lots, self.runtime_trailing_mode, self.runtime_trailing_lots = partial_lots, trailing_mode, trailing_lots
            self.strategy.trailing_sl_points = sl
            self.strategy.reentry_vwap_gap = sl
            self.risk = RiskManager(self.runtime_max_loss_per_trade, trailing_sl_points=sl)
            self.persist_runtime()
            return {"ok": True, "message": "Strategy 1 settings updated"}

    def reset_runtime_settings(self) -> dict[str, Any]:
        with self.lock:
            if self.strategy.position is not None or self.closing:
                return {"ok": False, "status_code": 409, "error": "settings can be reset only while flat"}
            defaults = self.get_defaults()
            self.runtime_lots = defaults["lots"]
            self.runtime_target_points = defaults["target_points"]
            self.runtime_trailing_sl_points = defaults["sl_points"]
            self.runtime_partial_exit_lots = defaults["partial_exit_lots"]
            self.runtime_trailing_mode = defaults["trailing_mode"]
            self.runtime_trailing_lots = defaults["trailing_lots"]
            self.strategy.trailing_sl_points = self.runtime_trailing_sl_points
            self.strategy.reentry_vwap_gap = self.runtime_trailing_sl_points
            self.risk = RiskManager(self.runtime_max_loss_per_trade, trailing_sl_points=self.runtime_trailing_sl_points)
            self.store.clear_runtime_settings(self.mode, strategy_id=self.strategy_id)
            return {"ok": True, "message": "Strategy 1 settings reset to defaults"}

    def set_phase(self, phase: str, message: str = "") -> None:
        with self.lock:
            changed = (phase, message) != (self._phase, self._message)
            self._phase = phase
            self._message = message
        if changed:  # timers call set_phase repeatedly (e.g. weekends, 4x/s)
            LOG.info("[EXISTING] %s%s", phase, f": {message}" if message else "")

    @property
    def phase(self) -> str:
        with self.lock:
            return self._phase

    @property
    def message(self) -> str:
        with self.lock:
            return self._message

    @property
    def position(self) -> Position | None:
        return self.strategy.position

    @property
    def realized_pnl(self) -> float:
        return self.risk.realized_pnl

    @property
    def day_locked(self) -> bool:
        return False

    def lock_day(self, reason: str = "") -> None:
        with self.lock:
            self.strategy.day_locked = False

    def _pause_after_live_entry_failure(self, side: Side, error: str, correlation: str | None = None) -> None:
        quiet = self.pause_for_funds(error)
        if self.mode != "live":
            return
        self.strategy.day_locked = False
        for leg in self.strategy.legs.values():
            leg.pending = False
        self.save_day()
        self.store.event(
            "ERROR", "LIVE_ENTRY_FAILED",
            side=side, error=error, strategy_id=self.strategy_id)
        if quiet:
            return
        self.telegram.notify_alert(
            "Live Entry Failed",
            f"09:15 Quick Scalp {side}; entry order reference {correlation or 'unknown'}; "
            f"entry was not opened: {error}",
            mode=self.mode)

    def unlock(self) -> None:
        with self.lock:
            self.strategy.day_locked = False
            self.manual_paused = False
            for leg in self.strategy.legs.values():
                leg.used = False
                leg.pending = False
            if self._phase == "DAY_LOCKED":
                self.set_phase("READY", "Unlocked manually via dashboard")
            self.save_day()
            self.persist_runtime()
            self.store.event("INFO", "STRATEGY_UNLOCKED", strategy_id=self.strategy_id)

    def reset_day(self, trading_date: date) -> None:
        with self.lock:
            self.trading_date = trading_date
            self.expiry = None
            self.nifty_vwap = VwapAccumulator()
            self.latest_spot_price = None
            self.contracts.clear()
            self.security_to_side.clear()
            self.strategy = QuickScalpStrategy(
                self.settings.entry_start, self.settings.entry_end, self.settings.square_off,
                trailing_sl_points=self.runtime_trailing_sl_points,
                max_trades_per_strike=1,
                trailing_activation_minutes=getattr(self.settings, "trailing_activation_minutes", 1),
                reentry_vwap_gap=self.runtime_trailing_sl_points,
                reentry_vwap_gap_max=(60.0 if getattr(self.settings, "index_name", "NIFTY") == "SENSEX" else 20.0))
            self.risk = RiskManager(self.runtime_max_loss_per_trade, trailing_sl_points=self.runtime_trailing_sl_points)
            self.prepared = False
            self.feed_complete_from.clear()
            self.last_completed.clear()
            self.running_candles.clear()
            self.feed_safe_for_entry = False
            self.needs_backfill = True
            self.entry_resume_at = None
            self.entry_attempts = {"CALL": 0, "PUT": 0}
            self.range_strikes = None
            self._day_loaded = False
            self._load_day_pnl()
            self.set_phase("WAITING_FOR_SESSION")

    def _load_day_pnl(self) -> None:
        """Today's booked P/L, before prepare() loads the rest of the saved day. A deployment left
        paused after a restart is never prepared, but its loss still counts in the daily gate."""
        assert self.trading_date is not None
        saved = self.store.load_day(self.trading_date, self.mode, strategy_id=self.strategy_id)
        self.risk.realized_pnl = saved["realized_pnl"]

    def prepare(self, now: datetime, rest: DhanRestClient, started_at: datetime,
                live_opening_candles: dict[str, Candle] | None = None) -> list[Instrument]:
        with self.lock:
            if not self.settings.existing_strategy_enabled:
                self.prepared = True
                self.set_phase("DISABLED", "Existing strategy is disabled in settings")
                return []
            day_start = datetime.combine(now.date(), MARKET_OPEN, IST)
            current_minute = now.replace(second=0, microsecond=0)
            spot_history = [c for c in rest.intraday(self.spot, day_start, now)
                            if c.timestamp < current_minute]
            self.nifty_vwap.load(spot_history)
            if spot_history:
                self.latest_spot_price = spot_history[-1].close
            opening = next((c for c in spot_history if c.timestamp.time() == MARKET_OPEN), None)
            if opening is None:
                raise DhanApiError(f"Dhan has not returned the completed 09:15 {getattr(self.settings, 'index_name', 'NIFTY')} candle yet")

            expiries = [value for value in rest.expiries(
                self.settings.nifty_security_id, self.settings.nifty_exchange_segment)
                if value >= now.date()]
            if not expiries:
                raise DhanApiError(f"Dhan returned no active {getattr(self.settings, 'index_name', 'NIFTY')} expiry")
            self.expiry = expiries[0]
            call_strike, put_strike = self._rule_strikes(opening.close)
            saved = self.store.load_day(now.date(), self.mode, strategy_id=self.strategy_id)
            call_strike, put_strike = self._range_strikes(now, rest, saved, call_strike, put_strike)
            call_id, put_id = rest.option_security_ids(
                self.expiry, call_strike, put_strike,
                self.settings.nifty_security_id, self.settings.nifty_exchange_segment)
            metadata = rest.instrument_metadata(
                {call_id, put_id}, self.settings.option_exchange_segment)
            contracts: dict[Side, Instrument] = {
                "CALL": Instrument(
                    call_id, self.settings.option_exchange_segment,
                    self.settings.option_instrument_type, metadata[call_id]["symbol"],
                    call_strike, "CALL", self.expiry, metadata[call_id]["lot_size"],
                    metadata[call_id]["tick_size"]),
                "PUT": Instrument(
                    put_id, self.settings.option_exchange_segment,
                    self.settings.option_instrument_type, metadata[put_id]["symbol"],
                    put_strike, "PUT", self.expiry, metadata[put_id]["lot_size"],
                    metadata[put_id]["tick_size"]),
            }
            self.contracts = contracts
            self.security_to_side = {value.security_id: side
                                     for side, value in contracts.items()}

            subscribed_at = datetime.now(IST)
            complete_from = next_minute(subscribed_at)
            for instrument in contracts.values():
                self.feed_complete_from[instrument.security_id] = complete_from

            for side, instrument in contracts.items():
                history = [c for c in rest.intraday(instrument, day_start, now)
                           if c.timestamp < current_minute]
                live_opening = (live_opening_candles or {}).get(instrument.security_id)
                if (live_opening is not None
                        and live_opening.timestamp.time() == MARKET_OPEN):
                    history = [c for c in history if c.timestamp.time() != MARKET_OPEN]
                    history.append(live_opening)
                    history.sort(key=lambda candle: candle.timestamp)
                opening_option = next((c for c in history if c.timestamp.time() == MARKET_OPEN), None)
                if opening_option is None:
                    raise DhanApiError(f"Dhan returned no completed 09:15 {side} candle")
                self.strategy.configure_leg(side, instrument, opening_option.high, history)
                if history:
                    self.last_completed[instrument.security_id] = history[-1].timestamp

            trade_counts = saved.get("extra", {}).get("trade_counts", {})
            today_trades = self.store.status(strategy_id=self.strategy_id,
                                             trading_date=now.date()).get('trades', [])
            self.supertrend_trail = dict(saved.get("extra", {}).get("supertrend_trail") or self.supertrend_trail)
            for side, leg in self.strategy.legs.items():
                leg.trade_count = max(int(trade_counts.get(side, 0)),
                    sum(t.get('side') == side for t in today_trades))
                last_exit = saved.get('extra', {}).get('last_exit_times', {}).get(side)
                leg.last_exit_time = datetime.fromisoformat(last_exit) if last_exit else None
            self.risk.realized_pnl = saved["realized_pnl"]
            # Each leg may fill only once per trading day.
            self.strategy.day_locked = False
            if saved["position"] is not None:
                pos: Position = saved["position"]
                expected = contracts.get(pos.side)
                if expected and pos.security_id != expected.security_id:
                    raise BrokerError("saved open position does not match today's selected contract")
                self.strategy.position = pos
                self._day_loaded = True      # from here its exits must be saved, even if the check below fails
                if self.mode == "live" and isinstance(self.broker, DhanLiveBroker):
                    if pos.protective_order_id:
                        self.broker.ensure_protected(pos)
            elif self.mode == "live" and isinstance(self.broker, DhanLiveBroker):
                recovered: list[Position] = []
                recovered_closed = False
                for side, instrument in contracts.items():
                    if self.strategy.legs[side].used:
                        continue
                    traded, pos = self.broker.recover_position(
                        instrument, self._entry_correlation(side),
                        target_points=self.runtime_target_points, risk=None,
                        strategy_id=self.strategy_id, product_type=self.product_type,
                        with_protective_stop=False)
                    if traded:
                        self.strategy.legs[side].used = True
                    if pos is not None:
                        recovered.append(pos)
                    elif traded:
                        recovered_closed = True
                    if len(recovered) > 1:
                        raise BrokerError("more than one strategy position was recovered; manual action required")
                if recovered:
                    self.strategy.position = recovered[0]
                    self.store.record_entry(recovered[0], self.mode)
                    self.store.event("WARNING", "OPEN_POSITION_RECOVERED",
                                     trade_id=recovered[0].trade_id,
                                     protective_order_id=recovered[0].protective_order_id,
                                     strategy_id=self.strategy_id)
                if recovered_closed:
                    self.strategy.day_locked = False
                    self.store.event("WARNING", "CLOSED_TRADE_RECOVERED",
                                     strategy_id=self.strategy_id)

            self.prepared = True
            self._day_loaded = True
            self.entry_resume_at = now
            self.save_day()
            picked = self.range_strikes
            self.set_phase("READY", f"expiry {self.expiry}, CALL {call_strike:g}, PUT {put_strike:g}"
                           + (f" (premium {picked['low']:g}-{picked['high']:g} by {picked['rank'].lower()})"
                              if picked else ""))
            self.store.event(
                "INFO", "SESSION_PREPARED", expiry=self.expiry,
                strike_selection=picked or self._strike_rule_label(),
                nifty_0915_close=opening.close, call_strike=call_strike,
                put_strike=put_strike, call_trigger=self.strategy.legs["CALL"].opening_high,
                put_trigger=self.strategy.legs["PUT"].opening_high,
                call_lot_size=contracts["CALL"].lot_size,
                put_lot_size=contracts["PUT"].lot_size,
                strategy_id=self.strategy_id)
            self.telegram.notify_session_prepared(
                expiry=self.expiry, spot_close=opening.close,
                call_strike=call_strike,
                call_trigger=self.strategy.legs["CALL"].opening_high,
                put_strike=put_strike,
                put_trigger=self.strategy.legs["PUT"].opening_high,
                lots=self.runtime_lots,
                mode=self.mode)

            return list(contracts.values())

    def _range_enabled(self) -> tuple[float, float, str] | None:
        controls = self.trade_controls()
        low = float(controls.get("strike_premium_min") or 0)
        high = float(controls.get("strike_premium_max") or 0)
        if not 0 < low < high:
            return None
        return low, high, str(controls.get("strike_rank") or "VOLUME").upper()

    def prepare_reads_option_chain(self, now: datetime) -> bool:
        """True when prepare will read the live option chain: a premium range is set and
        today's strike pick has not been made yet (a pick saved with the day also skips the
        read; that case is rare and only costs a short, non-blocking wait)."""
        if not self.settings.existing_strategy_enabled or self._range_enabled() is None:
            return False
        cached = getattr(self, "_range_pick", None)
        return not (cached is not None and cached[0] == now.date())

    def _range_chain(self, rest: DhanRestClient) -> dict[str, Any]:
        """Live option chain for today's expiry, shared briefly by sibling Quick Scalp workers."""
        key = (self.settings.nifty_security_id, self.settings.nifty_exchange_segment, self.expiry)
        cache = rest.__dict__.setdefault("_quick_scalp_range_chain", {})
        hit = cache.get(key)
        mono = time_module.monotonic()
        if hit is not None and mono - hit[0] <= RANGE_CHAIN_SHARE_SECONDS:
            return hit[1]
        chain = rest.fresh_option_chain(
            self.expiry, self.settings.nifty_security_id, self.settings.nifty_exchange_segment)
        cache[key] = (mono, chain)
        return chain

    def _strike_rule(self) -> tuple[str, int, int]:
        controls = self.trade_controls()
        return (str(controls.get("strike_rule") or "ITM+1").upper(),
                int(controls.get("call_strike_offset") or 0), int(controls.get("put_strike_offset") or 0))

    def _strike_rule_label(self) -> str:
        rule, call, put = self._strike_rule()
        if rule != "ATM":
            return "ITM+1"
        return "ATM" if not (call or put) else f"ATM CE {call:+d} / PE {put:+d}"

    def _rule_strikes(self, reference: float) -> tuple[float, float]:
        """The CALL/PUT pair for this deployment's strike rule from ``reference`` (the 09:15 close)."""
        rule, call, put = self._strike_rule()
        return quick_scalp_strikes(reference, self.settings.strike_step, rule, call, put)

    def _range_strikes(self, now: datetime, rest: DhanRestClient, saved: dict[str, Any],
                       call_strike: float, put_strike: float) -> tuple[float, float]:
        """Today's CALL/PUT strikes when a premium range is set; else the ITM+1 pair.

        The strike in range with the most volume (or OI) is picked once a day from
        the live option chain at prepare (09:16) and saved with the day, so a restart
        keeps the same contracts. A side with no strike in range, or a failed chain
        read, falls back to its ITM+1 strike. An open saved position keeps its strike.
        """
        picks: dict[str, float] = {"CALL": call_strike, "PUT": put_strike}
        kept = (saved.get("extra") or {}).get("range_strikes")
        cached = getattr(self, "_range_pick", None)
        if isinstance(kept, dict) and kept.get("CALL") and kept.get("PUT"):
            self.range_strikes = dict(kept)
        elif cached is not None and cached[0] == now.date():
            self.range_strikes = dict(cached[1])        # a retried prepare keeps its pick
        else:
            enabled = self._range_enabled()
            if enabled is None:
                self.range_strikes = None
            else:
                low, high, rank = enabled
                info: dict[str, Any] = dict(low=low, high=high, rank=rank,
                                            picked_at=now.isoformat(timespec="seconds"))
                try:
                    chain = self._range_chain(rest)
                    error = None
                except Exception as exc:          # fall back to ITM+1 rather than not trading
                    chain, error = None, f"{type(exc).__name__}: {exc}"
                for side in ("CALL", "PUT"):
                    found = premium_strikes.pick_in_range(chain, side, low, high, rank) if chain else None
                    if found is not None:
                        info[side] = found["strike"]
                        info[f"{side.lower()}_pick"] = found
                        continue
                    info[side] = picks[side]
                    info[f"{side.lower()}_fallback"] = error or f"no tradable strike priced {low:g}-{high:g}"
                    self.store.event("WARNING", "STRIKE_RANGE_FALLBACK", strategy_id=self.strategy_id,
                                     side=side, strike=picks[side], low=low, high=high, rank=rank,
                                     reason=info[f"{side.lower()}_fallback"])
                self._range_pick = (now.date(), dict(info))
                self.range_strikes = info
        if self.range_strikes:
            picks = {side: float(self.range_strikes[side]) for side in picks}
        position = saved.get("position")
        if position is not None and position.side in picks:
            picks[position.side] = float(position.strike)
        return picks["CALL"], picks["PUT"]

    def prewarm_session(self, now: datetime, rest: DhanRestClient,
                        spot_price: float) -> list[Instrument]:
        """Cache reference data and return likely strikes for live 09:15 capture."""
        if not math.isfinite(float(spot_price)) or float(spot_price) <= 0:
            raise ValueError('A valid live index price is required to prewarm Quick Scalp')
        expiries = [value for value in rest.expiries(
            self.settings.nifty_security_id, self.settings.nifty_exchange_segment)
            if value >= now.date()]
        if not expiries:
            raise DhanApiError('Dhan returned no active expiry while prewarming Quick Scalp')
        candidates: dict[str, tuple[float, Side]] = {}
        # A premium-range pick can land further from the money than ITM+1.
        reach = 15 if self._range_enabled() else 6
        for offset in range(-reach, reach + 1):
            reference = float(spot_price) + offset * self.settings.strike_step
            call_strike, put_strike = self._rule_strikes(reference)
            call_id, put_id = rest.option_security_ids(
                expiries[0], call_strike, put_strike,
                self.settings.nifty_security_id, self.settings.nifty_exchange_segment)
            candidates[call_id] = (call_strike, 'CALL')
            candidates[put_id] = (put_strike, 'PUT')
        # instrument_metadata caches the complete exchange instrument master, so
        # the exact strikes selected from the completed 09:15 close are local.
        metadata = rest.instrument_metadata(
            set(candidates), self.settings.option_exchange_segment)
        return [Instrument(
            security_id, self.settings.option_exchange_segment,
            self.settings.option_instrument_type, metadata[security_id]['symbol'],
            strike, side, expiries[0], metadata[security_id]['lot_size'],
            metadata[security_id]['tick_size'])
            for security_id, (strike, side) in candidates.items()]

    def on_completed_candle(self, candle: Candle, *, from_rest: bool = False) -> None:
        with self.lock:
            if candle.security_id == self.spot.security_id:
                self.nifty_vwap.add(candle)
                self.latest_spot_price = candle.close
                if self.strategy.position is None and self._phase == "ENTRY_FAILED":
                    self.set_phase("READY", "Recovered from entry failure; waiting for setup")
                return

            side = self.security_to_side.get(candle.security_id)
            if side is None or side not in self.strategy.legs:
                return
            minimum = self.feed_complete_from.get(candle.security_id)
            last = self.last_completed.get(candle.security_id)
            if not from_rest and minimum is not None and candle.timestamp < minimum and (
                    last is None or candle.timestamp > last):
                return
            if last is not None and candle.timestamp <= last:
                return
            self.last_completed[candle.security_id] = candle.timestamp
            self.strategy.add_completed_candle(side, candle)
            if self.position is not None:
                if not self.position.exit_plan:
                    self.start_exit_plan(self.position)
                self.plan_candle(candle)
            elif self._phase == "ENTRY_FAILED":
                self.set_phase("READY", "Recovered from entry failure; waiting for setup")

    def on_tick(self, tick: Tick, *, running_candle: Candle | None,
                feed_safe: bool, needs_backfill: bool,
                check_can_enter: Callable[[str, Side], tuple[bool, str]],
                received_ns: int | None = None) -> None:
        with self.lock:
            self.feed_safe_for_entry = feed_safe
            self.needs_backfill = needs_backfill
            if not self.prepared:
                return
            if not self.settings.existing_strategy_enabled:
                return

            if tick.security_id == self.spot.security_id:
                self.latest_spot_price = tick.price
                return

            side = self.security_to_side.get(tick.security_id)
            if side is None:
                return
            self.running_candles[tick.security_id] = running_candle

            pos = self.strategy.position
            if pos is not None and pos.security_id == tick.security_id:
                if not pos.exit_plan:
                    self.start_exit_plan(pos)
                if self.plan_tick(tick):
                    return
                return

            if (not feed_safe or needs_backfill or self.manual_paused
                    or self.entry_resume_at is None or tick.timestamp < self.entry_resume_at):
                return

            nifty_spot = self.latest_spot_price
            nifty_vwap = self.nifty_vwap.value
            signal = self.strategy.try_entry(side, tick.timestamp, tick.price, running_candle,
                                             nifty_spot=nifty_spot, nifty_vwap=nifty_vwap)
            if signal is not None:
                signal_ns = time_module.perf_counter_ns()
                can_enter, block_reason = check_can_enter(self.strategy_id, signal.side)
                if not can_enter:
                    LOG.info("[EXISTING] Entry blocked: %s", block_reason)
                    self.store.event("INFO", "ENTRY_BLOCKED_POLICY",
                                     side=signal.side, reason=block_reason,
                                     strategy_id=self.strategy_id)
                    self.strategy.entry_failed(signal.side)
                    return
                risk_done_ns = time_module.perf_counter_ns()
                self.enter(signal, latency={
                    "tick_to_signal_ms": ((signal_ns - received_ns) / 1_000_000
                                           if received_ns is not None else None),
                    "risk_check_ms": (risk_done_ns - signal_ns) / 1_000_000,
                })

    def _available_entry_funds(self) -> float:
        """Available funds from the broker's in-memory snapshot (no request on the tick path)."""
        sources = [self.broker if self.mode == "live" else None, self._live_broker,
                   self.funds_provider]
        for source in sources:
            if source is None:
                continue
            reader = source if callable(source) else getattr(source, "available_entry_funds", None)
            if reader is None:
                continue
            try:
                available = float(reader())
            except Exception as exc:
                raise ValueError("Fresh funds are unavailable") from exc
            if not math.isfinite(available) or available < 0:
                raise ValueError("Available funds are invalid")
            return available
        raise ValueError("No funds source is available for funds-based sizing")

    def _funds_entry_lots(self, instrument: Instrument, price: float) -> int:
        """Whole lots within the funds % at this premium. Quick Scalp deliberately
        does not consult the broker margin calculator (see DhanLiveBroker.enter)."""
        from .nifty_st_worker import funds_lots
        return int(funds_lots(self._available_entry_funds(), self.runtime_funds_percent,
                              price, instrument.lot_size))

    def _entry_correlation(self, side: Side, count: int = 1, attempt: int = 1) -> str:
        assert self.trading_date is not None
        prefix = ("QS" if self.mode == "live" else "PQS") if getattr(self.settings, 'index_name', 'NIFTY') == "NIFTY" else ("SQS" if self.mode == "live" else "SPQS")
        suffix = f"E{count}" if count > 1 else "E"
        if attempt > 1:
            suffix += f"A{attempt}"
        return f"{prefix}{self.trading_date:%y%m%d}{side[0]}{suffix}{uuid4().hex[:8]}"[:30]

    def _exit_correlation(self, side: Side, count: int = 1) -> str:
        assert self.trading_date is not None
        prefix = ("QS" if self.mode == "live" else "PQS") if getattr(self.settings, 'index_name', 'NIFTY') == "NIFTY" else ("SQS" if self.mode == "live" else "SPQS")
        suffix = f"X{count}" if count > 1 else "X"
        return f"{prefix}{self.trading_date:%y%m%d}{side[0]}{suffix}{uuid4().hex[:8]}"[:30]

    def enter(self, signal: EntrySignal, latency: dict[str, float | None] | None = None) -> None:
        with self.lock:
            # Dashboard control updates already mutate these runtime fields. A
            # database read here delayed the first order after a qualifying tick.
            instrument = self.contracts[signal.side]
            leg = self.strategy.legs[signal.side]
            if leg.trade_count >= 1 or leg.used:
                leg.pending = False
                return
            self.entry_attempts[signal.side] = self.entry_attempts.get(signal.side, 0) + 1
            attempt = self.entry_attempts[signal.side]
            count = leg.trade_count + 1
            lots = self.runtime_lots
            if self.runtime_funds_percent:
                try:
                    lots = self._funds_entry_lots(instrument, float(signal.trigger_price))
                except ValueError as exc:
                    lots, reason = 0, str(exc)
                else:
                    reason = "Selected funds budget cannot cover one complete lot"
                if lots < 1:
                    # Skip this signal without pausing; log at most once a minute.
                    self.entry_attempts[signal.side] -= 1
                    self.strategy.entry_failed(signal.side)
                    stamp = time_module.monotonic()
                    if stamp - self.__dict__.get("_funds_block_logged", 0.0) > 60:
                        self._funds_block_logged = stamp
                        self.store.event("WARNING", "ENTRY_BLOCKED_FUNDS", side=signal.side,
                                         reason=reason, funds_percent=self.runtime_funds_percent,
                                         strategy_id=self.strategy_id)
                    self.set_phase("ENTRY_BLOCKED", f"Funds sizing: {reason}")
                    return
            correlation = self._entry_correlation(signal.side, count=count, attempt=attempt)
            self.store.record_intent(
                correlation, "ENTRY", {
                    "side": signal.side, "security_id": instrument.security_id,
                    "lots": lots, "funds_percent": self.runtime_funds_percent,
                    "trigger": signal.trigger_price,
                    "running_vwap": signal.running_vwap},
                strategy_id=self.strategy_id, product_type=self.product_type,
                execution_mode=self.mode)
            self.set_phase("PLACING_ENTRY", f"{signal.side} {instrument.strike:g}")
            try:
                has_fixed_stop = self.runtime_trailing_sl_points > 0
                pos = self.broker.enter(
                    instrument, signal, lots=lots,
                    target_points=self.runtime_target_points,
                    risk=self.risk if has_fixed_stop else None,
                    correlation_id=correlation, product_type=self.product_type,
                    strategy_id=self.strategy_id,
                    stop_price=None if has_fixed_stop else 0.0,
                    with_protective_stop=has_fixed_stop)
                if latency is not None:
                    measured = dict(latency)
                    broker_latency = getattr(self.broker, "last_entry_latency", None)
                    if isinstance(broker_latency, dict):
                        measured.update(broker_latency)
                    self.store.event("INFO", "ENTRY_EXECUTION_LATENCY",
                                     strategy_id=self.strategy_id, **measured)
                pos.entry_stage = max(0, int(leg.trade_count))
                pos.is_reentry = pos.entry_stage > 0
            except Exception as exc:
                self.strategy.entry_failed(signal.side)
                self.store.update_order_intent(correlation, "FAILED", reason=str(exc))
                self.store.event("ERROR", "ENTRY_FAILED", side=signal.side, error=str(exc),
                                 strategy_id=self.strategy_id)
                if not isinstance(exc, PositionSyncPending):
                    self._pause_after_live_entry_failure(signal.side, str(exc), correlation)
                self.set_phase("ENTRY_FAILED", str(exc))
                return
            self.strategy.entry_filled(pos)
            self.start_exit_plan(pos)
            self.store.update_order_intent(correlation, "FILLED", broker_order_id=pos.broker_order_id)
            initial_stop_price = pos.hard_stop_price
            self.store.record_entry(pos, self.mode)
            self.save_day()
            self.set_phase("POSITION_OPEN", f"{pos.symbol} @ {pos.entry_price:.2f}")
            self.store.event(
                "INFO", "ENTRY_FILLED", trade_id=pos.trade_id,
                side=pos.side, strike=pos.strike, lots=pos.lots,
                quantity=pos.quantity, entry_price=pos.entry_price,
                target=pos.target_price, hard_stop=pos.hard_stop_price,
                protective_order_id=pos.protective_order_id,
                strategy_id=self.strategy_id, product_type=self.product_type,
                execution_mode=self.mode)
            self.telegram.notify_entry_filled(
                side=pos.side, strike=pos.strike, lots=pos.lots,
                quantity=pos.quantity, entry_price=pos.entry_price,
                target_price=pos.target_price,
                hard_stop_price=initial_stop_price,
                mode=self.mode,
                strategy_name=self.strategy_name,
                symbol=pos.symbol,
                entry_time=pos.entry_time,
                trade_id=pos.trade_id, expiry=instrument.expiry,
                product_type=pos.product_type, entry_order_id=pos.broker_order_id,
                protective_order_id=pos.protective_order_id,
                signal_reference=signal.trigger_price)

    def close(self, reason: str, reference_price: float, timestamp: datetime) -> None:
        del timestamp
        with self.lock:
            if self.closing or self.strategy.position is None:
                return
            self.closing = True
            pos = self.strategy.position
            leg = self.strategy.legs.get(pos.side)
            count = leg.trade_count if leg else 1
            correlation = self._exit_correlation(pos.side, count=count)
            self.store.record_intent(
                correlation, "EXIT", {
                    "trade_id": pos.trade_id, "reason": reason,
                    "reference_price": reference_price, "quantity": pos.quantity},
                strategy_id=self.strategy_id, product_type=self.product_type,
                execution_mode=self.mode)
            self.set_phase("CLOSING_POSITION", reason)
            try:
                result = self.broker.close(pos, reason, reference_price, correlation)
                self.store.update_order_intent(correlation, "FILLED",
                                               broker_order_id=result.exit_fill.order_id)
                self.finish_close(result)
            except Exception as exc:
                self.store.update_order_intent(correlation, "FAILED", reason=str(exc))
                self.save_day()
                self.store.event("CRITICAL", "EXIT_FAILED", trade_id=pos.trade_id,
                                 reason=reason, error=str(exc),
                                 protective_order_id=pos.protective_order_id,
                                 strategy_id=self.strategy_id)
                self.telegram.notify_alert(
                    "Exit Execution Failed",
                    f"Trade {pos.trade_id}; exit order reference {correlation}; {reason}; {exc}. Protective stop status requires review.",
                    mode=self.mode)
                self.set_phase("EXIT_FAILED_PROTECTIVE_STOP_ACTIVE", str(exc))
            finally:
                self.closing = False

    def finish_close(self, result: TradeResult) -> None:
        with self.lock:
            pos = self.strategy.position
            if pos is None:
                return
            self.store.record_exit(pos.trade_id, result,
                                   max(pos.highest_price or pos.entry_price,
                                       result.exit_fill.average_price))
            self.risk.book(result.pnl)
            now = datetime.now(IST)
            exit_time = result.exit_fill.timestamp if result.exit_fill else now
            self.strategy.position_closed(exit_time=exit_time, exit_price=result.exit_fill.average_price if result.exit_fill else None)
            self.save_day()
            self.set_phase("MONITORING",
                           f"{result.reason}; P/L {result.pnl:+.2f}")
            self.pause_after_alternating_losses()
            self.store.event(
                "INFO", "EXIT_FILLED", trade_id=pos.trade_id,
                side=pos.side, strike=pos.strike,
                quantity=result.exit_fill.quantity,
                exit_price=result.exit_fill.average_price,
                reason=result.reason, profit_loss=result.pnl,
                day_profit_loss=self.risk.realized_pnl,
                strategy_id=self.strategy_id)
            now_ist = datetime.now(IST)
            exit_time = result.exit_fill.timestamp if result.exit_fill else now_ist
            self.telegram.notify_exit_filled(
                side=pos.side, strike=pos.strike,
                quantity=result.exit_fill.quantity,
                exit_price=result.exit_fill.average_price,
                reason=result.reason, trade_pnl=result.pnl,
                day_pnl=self.risk.realized_pnl,
                mode=self.mode,
                strategy_name=self.strategy_name,
                symbol=pos.symbol,
                entry_price=pos.entry_price,
                entry_time=pos.entry_time,
                exit_time=exit_time,
                trade_id=pos.trade_id,
                expiry=self.contracts[pos.side].expiry if pos.side in self.contracts else None,
                product_type=pos.product_type, lots=pos.lots,
                entry_order_id=pos.broker_order_id,
                exit_order_id=result.exit_fill.order_id)

    def partial_close(self, lots: int, reason: str = "Manual Partial Exit", reference_price: float | None = None) -> dict[str, Any]:
        with self.lock:
            pos = self.strategy.position
            if pos is None:
                return {"ok": False, "status_code": 400, "error": "Strategy 1 has no open position"}
            instrument = self.contracts.get(pos.side)
            if instrument is None:
                return {"ok": False, "status_code": 400, "error": "Strategy 1 contract is unavailable"}
            qty = lots * instrument.lot_size
            curr_qty = pos.remaining_quantity or pos.quantity
            if qty >= curr_qty:
                return {"ok": False, "status_code": 400, "error": f"Partial exit quantity ({qty}) must be less than remaining quantity ({curr_qty})"}
            ref_price = reference_price or pos.last_price or pos.entry_price
            leg = self.strategy.legs.get(pos.side)
            count = leg.trade_count if leg else 1
            corr = self._exit_correlation(pos.side, count=count) + "-P"
            self.store.record_intent(
                corr, "PARTIAL_EXIT", {
                    "trade_id": pos.trade_id, "reason": reason,
                    "reference_price": ref_price, "quantity": qty},
                strategy_id=self.strategy_id, product_type=self.product_type,
                execution_mode=self.mode)
            try:
                result = self.broker.partial_close(
                    pos, quantity=qty, reason=reason,
                    reference_price=ref_price, correlation_id=corr)
                pos.lots = max(1, (pos.remaining_quantity or 0) // instrument.lot_size)
                self.risk.book(result.pnl)
                self.store.record_partial_exit(
                    pos.trade_id, pos.remaining_quantity or 0, result.exit_fill, result.pnl)
                self.store.update_order_intent(corr, "FILLED", broker_order_id=result.exit_fill.order_id)
                self.save_day()
                self.store.event(
                    "INFO", "PARTIAL_EXIT_FILLED", trade_id=pos.trade_id,
                    side=pos.side, strike=pos.strike, quantity=result.exit_fill.quantity,
                    exit_price=result.exit_fill.average_price, reason=reason,
                    profit_loss=result.pnl, strategy_id=self.strategy_id)
                self.telegram.notify_partial_exit_filled(
                    side=pos.side, strike=pos.strike,
                    sold_quantity=result.exit_fill.quantity,
                    remaining_quantity=pos.remaining_quantity or 0,
                    exit_price=result.exit_fill.average_price,
                    reason=reason, trade_pnl=result.pnl,
                    mode=self.mode, strategy_name=self.strategy_name,
                    symbol=pos.symbol, entry_price=pos.entry_price,
                    entry_time=pos.entry_time, exit_time=result.exit_fill.timestamp,
                    trade_id=pos.trade_id,
                    sold_lots=result.exit_fill.quantity // instrument.lot_size,
                    remaining_lots=(pos.remaining_quantity or 0) // instrument.lot_size,
                    day_pnl=self.risk.realized_pnl,
                    exit_order_id=result.exit_fill.order_id)
                return {"ok": True, "message": f"Exited {lots} lot(s) ({result.exit_fill.quantity} qty) at ₹{result.exit_fill.average_price:.2f}"}
            except Exception as exc:
                LOG.exception("[S1] Partial exit failed")
                self.store.update_order_intent(corr, "RECONCILIATION_REQUIRED" if pos.execution_pending else "FAILED", reason=str(exc))
                self.save_day()
                self.store.event("ERROR", "PARTIAL_EXIT_FAILED", trade_id=pos.trade_id,
                                 error=str(exc), strategy_id=self.strategy_id)
                return {"ok": False, "status_code": 502, "error": f"Partial exit failed: {exc}"}

    def modify_position(self, target_price=None, stop_price=None):
        if self.position is None:
            return {"ok": False, "status_code": 409, "error": "No open position"}
        if self.position.execution_pending or self.position.exit_plan.get("pending"):
            return {"ok": False, "status_code": 409, "error": "Reconcile the pending execution before editing the position"}
        # Validate before changing the broker stop or either local price.
        if target_price is not None:
            target_price = self._valid_positive(target_price, "target_price")
        if stop_price is not None:
            old_stop = self.position.hard_stop_price
            try:
                self.position.hard_stop_price = self._valid_positive(stop_price, "stop_price")
                if self.mode == "live" and isinstance(self.broker, DhanLiveBroker):
                    self.broker.update_protective_stop(self.position)
            except Exception as exc:
                self.position.hard_stop_price = old_stop
                return {"ok": False, "status_code": 502,
                        "error": f"S1 fixed stop could not be updated: {exc}"}
            if not self.position.exit_plan:
                self.start_exit_plan(self.position)
            self.position.exit_plan["fixed_sl_overrides_vwap"] = True
        if target_price is not None:
            self.position.target_price = self._valid_positive(target_price, "target_price")
        self.save_day()
        return {"ok": True, "message": (f"S1 position updated: SL ₹{self.position.hard_stop_price:.2f}, "
                                            f"Target ₹{self.position.target_price:.2f}")}

    def enable_vwap_trailing(self):
        if self.position is None:
            return {"ok": False, "status_code": 409, "error": "No open position"}
        return self.configure_trailing("VWAP_1M", self.position.remaining_quantity // self._lot_size(self.position))

    def enable_supertrend_trailing(self, lots):
        return {"ok": False, "status_code": 422, "error": "S1 supports VWAP trailing only"}

    def enable_cost_trailing(self):
        return {"ok": False, "status_code": 422, "error": "S1 supports VWAP trailing only"}

    def save_day(self) -> None:
        if self.trading_date is None or not self._day_loaded:
            # After a restart the worker is blank until prepare() loads the saved day. Saving it
            # then (the restart pause does) erased today's P/L, trade counts and open position.
            return
        used = {side for side, leg in self.strategy.legs.items() if leg.used}
        self.store.save_day(
            self.trading_date, self.mode, strategy_id=self.strategy_id,
            used_sides=used, realized_pnl=self.risk.realized_pnl,
            day_locked=False, position=self.strategy.position,
            extra={"trade_counts": {side: leg.trade_count
                                    for side, leg in self.strategy.legs.items()},
                   "last_exit_times": {side: leg.last_exit_time.isoformat() if leg.last_exit_time else None
                                       for side, leg in self.strategy.legs.items()},
                   "supertrend_trail": self.supertrend_trail,
                   "range_strikes": self.range_strikes})

    def status(self, latest_prices: dict[str, float]) -> dict[str, Any]:
        with self.lock:
            phase, message = self._phase, self._message
            pos = self.strategy.position
            spot_price = latest_prices.get(self.spot.security_id, self.latest_spot_price)
            spot_vwap = self.nifty_vwap.value
            status_now = datetime.now(IST)
            legs: dict[str, Any] = {}
            for side, leg in self.strategy.legs.items():
                last_price = latest_prices.get(leg.instrument.security_id)
                running_candle = self.running_candles.get(leg.instrument.security_id)
                projected_vwap = leg.vwap.projected(running_candle)
                debounce_ready = (leg.last_exit_time is None
                    or status_now.replace(second=0, microsecond=0)
                    > leg.last_exit_time.replace(second=0, microsecond=0))
                nifty_bias = (spot_price is not None and spot_vwap is not None
                    and (spot_price > spot_vwap if side == "CALL" else spot_price < spot_vwap))
                checks = {
                    "option_above_opening_high": bool(last_price is not None and last_price >= leg.opening_high),
                    "option_above_projected_vwap": bool(last_price is not None and projected_vwap is not None
                                                        and last_price >= projected_vwap),
                    "nifty_vwap_bias": bool(nifty_bias),
                    "daily_entry_available": leg.trade_count == 0,
                    "reentry_debounce": debounce_ready,
                    "reentry_vwap_gap": (sum(item.trade_count for item in self.strategy.legs.values()) == 0
                        or (last_price is not None and projected_vwap is not None
                            and last_price - projected_vwap > self.strategy.reentry_vwap_gap + 1e-9)),
                    "within_entry_window": status_now.time() >= time(9, 16),
                    "feed_safe": self.feed_safe_for_entry and not self.needs_backfill,
                    "entry_feed_ready": self.entry_resume_at is not None and status_now >= self.entry_resume_at,
                }
                eligible = (self.prepared and self.settings.existing_strategy_enabled
                            and not self.manual_paused and self.strategy.position is None
                            and not leg.used and not leg.pending and leg.previous_close is not None
                            and projected_vwap is not None and all(checks.values()))
                legs[side] = {
                    "symbol": leg.instrument.symbol,
                    "strike": leg.instrument.strike,
                    "security_id": leg.instrument.security_id,
                    "lot_size": leg.instrument.lot_size,
                    "opening_high": leg.opening_high,
                    "vwap": leg.vwap.value,
                    "projected_vwap": projected_vwap,
                    "previous_close": leg.previous_close,
                    "last_price": last_price,
                    "used": leg.used,
                    "trade_count": leg.trade_count,
                    "max_trades": leg.max_trades,
                    "last_exit_time": leg.last_exit_time.isoformat() if leg.last_exit_time else None,
                    "entry_checks": checks,
                    "entry_eligible": eligible,
                }
            return {
                "strategy_id": self.strategy_id,
                "st_watch": self.st_watch_status(),
                "product_type": self.product_type,
                "mode": self.mode,
                "enabled": self.settings.existing_strategy_enabled,
                "phase": phase,
                "message": message,
                "prepared": self.prepared,
                "trading_date": self.trading_date.isoformat() if self.trading_date else None,
                "expiry": self.expiry.isoformat() if self.expiry else None,
                # Today's premium-range strike pick; None = ITM+1 from the 09:15 close.
                "strike_selection": self.range_strikes,
                "strike_rule": self._strike_rule_label(),
                "nifty_spot": spot_price,
                "nifty_vwap": spot_vwap,
                "parameters": {
                    "lots": self.runtime_lots,
                    "target_points": self.runtime_target_points,
                    "supertrend_trail": self.supertrend_trail,
                    "initial_stop_points": None,
                    "sl_points": None,
                    "partial_exit_lots": self.runtime_partial_exit_lots,
                    "trailing_mode": self.runtime_trailing_mode,
                    "trailing_lots": self.runtime_trailing_lots,
                    "trailing_activation_minutes": getattr(self.settings, "trailing_activation_minutes", 1),
                },
                "realized_pnl": self.risk.realized_pnl,
                "manual_paused": self.manual_paused,
                "day_locked": False,
                "legs": legs,
                "position": pos.to_dict() if pos else None,
            }


class VwmaStrategyWorker(TradeControls):
    """Worker for Strategy 2: NIFTY VWMA 3/3 strategy."""

    def __init__(self, settings: Settings, store: StateStore, broker: ExecutionBroker,
                 telegram: TelegramBot, live_broker: ExecutionBroker | None = None,
                 paper_broker: ExecutionBroker | None = None):
        self.settings = settings
        self.store = store
        self._live_broker = live_broker or (broker if isinstance(broker, DhanLiveBroker) else None)
        self._paper_broker = paper_broker or (broker if not isinstance(broker, DhanLiveBroker) else None)
        self.telegram = telegram
        self.strategy_id = f"{getattr(settings, 'index_name', 'NIFTY')}_VWMA"
        self.product_type = settings.vwma_product_type
        self.lock = threading.RLock()

        self.trading_date: date | None = None
        self.expiry: date | None = None
        self._contracts_cache: dict[tuple[float, float], tuple[Instrument, Instrument]] = {}
        self.last_spot_price: float | None = None
        self.nifty: Instrument = Instrument(
            settings.vwma_nifty_security_id, settings.vwma_nifty_exchange_segment,
            "INDEX", getattr(settings, 'index_name', 'NIFTY'))
        self.call: Instrument | None = None
        self.put: Instrument | None = None
        self.security_to_side: dict[str, Side] = {}
        self.prepared = False
        self.closing = False
        self.last_reconcile = 0.0
        self.supertrend_trail = {"lots": 0, "target_exited": False, "seen_green": False}

        # Create base VwmaStrategy instance
        dummy_inst = Instrument("0", "NSE", "OPT", "DUMMY")
        self.strategy = VwmaStrategy(
            nifty_instrument=self.nifty,
            call_instrument=dummy_inst,
            put_instrument=dummy_inst,
            entry_start=settings.vwma_entry_start,
            entry_end=settings.vwma_entry_end,
            mandatory_exit=settings.vwma_mandatory_exit_time,
            orb_minutes=settings.vwma_orb_minutes,
            enable_orb=settings.vwma_enable_orb_filter,
            vwma_length=settings.vwma_length,
            nifty_ema_length=getattr(settings, "vwma_nifty_ema_length", 20),
            points_sl=getattr(settings, "vwma_points_sl", 10.0),
            points_target=getattr(settings, "vwma_points_target", 10.0),
            enable_trailing_sl=getattr(settings, "vwma_enable_trailing_sl", True),
            enable_target=settings.vwma_enable_fixed_target,
            entry_lots=settings.vwma_entry_lots,
            partial_exit_lots=settings.vwma_partial_exit_lots,
            product_type=settings.vwma_product_type,
            max_trades_per_day=settings.vwma_max_trades_per_day,
            max_consecutive_losses=settings.vwma_max_consecutive_losses,
            max_daily_loss_rupees=settings.vwma_max_daily_loss_rupees,
        )

        defaults_key = "vwma" if getattr(settings, 'index_name', 'NIFTY') == "NIFTY" else f"{getattr(settings, 'index_name', 'NIFTY').lower()}_vwma"
        saved_defaults = self.store.load_default_settings(defaults_key) or {}
        saved_runtime = self.store.load_runtime_settings(settings.mode, self.strategy_id) or {}
        self.manual_paused = bool(saved_runtime.get("manual_paused", False))
        self.strategy.manual_paused = self.manual_paused
        self.mode = str(saved_runtime.get("mode", settings.mode)).lower()
        if self.mode == "live" and self._live_broker is not None:
            self.broker = self._live_broker
        elif self.mode == "paper" and self._paper_broker is not None:
            self.broker = self._paper_broker
        else:
            self.broker = broker

        self.runtime_enable_orb_filter = bool(saved_runtime.get(
            "enable_orb_filter", saved_defaults.get("enable_orb_filter", getattr(settings, "vwma_enable_orb_filter", False))))
        self.runtime_points_sl = float(saved_runtime.get(
            "points_sl", saved_defaults.get("points_sl", getattr(settings, "vwma_points_sl", 10.0))))
        self.runtime_points_target = float(saved_runtime.get(
            "points_target", saved_defaults.get("points_target", getattr(settings, "vwma_points_target", 10.0))))
        self.runtime_entry_lots = int(saved_runtime.get(
            "entry_lots", saved_defaults.get("entry_lots", getattr(settings, "vwma_entry_lots", 1))))
        self.runtime_exit_lots = getattr(settings, "vwma_exit_lots", self.runtime_entry_lots)
        self.runtime_enable_partial_exit = False
        self.runtime_partial_exit_lots = int(saved_runtime.get(
            "partial_exit_lots", saved_defaults.get("partial_exit_lots", getattr(settings, "vwma_partial_exit_lots", 1))))
        self.runtime_partial_target_points = float(saved_runtime.get(
            "partial_target_points", saved_defaults.get("partial_target_points", 10.0)))
        self.runtime_after_partial_sl_action = str(saved_runtime.get(
            "after_partial_sl_action", saved_defaults.get("after_partial_sl_action", getattr(settings, "vwma_after_partial_sl_action", "COST")))).upper()
        self.runtime_remaining_exit_condition = str(saved_runtime.get(
            "remaining_exit_condition", saved_defaults.get("remaining_exit_condition", "TRAILING_3M_VWMA"))).upper()
        self.runtime_trailing_sl_condition = str(saved_runtime.get(
            "trailing_sl_condition", saved_defaults.get("trailing_sl_condition", "1M_VWMA_PROFIT"))).upper()

        self.strategy.apply_runtime_settings(
            enable_orb=self.runtime_enable_orb_filter,
            points_sl=self.runtime_points_sl,
            points_target=self.runtime_points_target,
            entry_lots=self.runtime_entry_lots,
            exit_lots=self.runtime_exit_lots,
            enable_partial_exit=self.runtime_enable_partial_exit,
            partial_exit_lots=self.runtime_partial_exit_lots,
            partial_target_points=self.runtime_partial_target_points,
            after_partial_sl_action=self.runtime_after_partial_sl_action,
            remaining_exit_condition=self.runtime_remaining_exit_condition,
            trailing_sl_condition=self.runtime_trailing_sl_condition,
        )

        self._phase = "INITIALIZING" if settings.vwma_enabled else "DISABLED"
        self._message = ""

    def set_mode(self, mode: str) -> None:
        with self.lock:
            m = mode.lower()
            if m not in ("paper", "live"):
                raise ValueError("mode must be 'paper' or 'live'")
            if self.strategy.position is not None:
                raise ValueError("Cannot change mode while position is open")
            if m == "live" and self._live_broker is None and not isinstance(self.broker, DhanLiveBroker):
                raise ValueError("Live broker is not configured or unavailable")
            if m == "live" and getattr(self.settings, "live_confirmation", "") != "I_UNDERSTAND_REAL_ORDERS":
                raise ValueError("Live mode is locked; set LIVE_TRADING_CONFIRM before starting the service")
            self.mode = m
            if m == "live" and self._live_broker is not None:
                self.broker = self._live_broker
            elif m == "paper" and self._paper_broker is not None:
                self.broker = self._paper_broker
            self.persist_runtime()

    def persist_runtime(self) -> None:
        self.store.save_runtime_settings(self.mode, {
            "mode": self.mode,
            "manual_paused": self.manual_paused,
            "enable_orb_filter": self.runtime_enable_orb_filter,
            "points_sl": self.runtime_points_sl,
            "points_target": self.runtime_points_target,
            "entry_lots": self.runtime_entry_lots,
            "exit_lots": self.runtime_exit_lots,
            "enable_partial_exit": self.runtime_enable_partial_exit,
            "partial_exit_lots": self.runtime_partial_exit_lots,
            "partial_target_points": self.runtime_partial_target_points,
            "after_partial_sl_action": self.runtime_after_partial_sl_action,
            "remaining_exit_condition": self.runtime_remaining_exit_condition,
            "trailing_sl_condition": self.runtime_trailing_sl_condition,
        }, strategy_id=self.strategy_id)

    def update_runtime_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            if "mode" in values:
                self.set_mode(values["mode"])
            if "enable_orb_filter" in values:
                self.runtime_enable_orb_filter = bool(values["enable_orb_filter"])
            if "points_sl" in values:
                self.runtime_points_sl = float(values["points_sl"])
            if "points_target" in values:
                self.runtime_points_target = float(values["points_target"])
            if "entry_lots" in values:
                self.runtime_entry_lots = max(1, int(values["entry_lots"]))
            if "exit_lots" in values and int(values["exit_lots"]) != self.runtime_entry_lots:
                raise ValueError("VWMA exit lots must equal entry lots; partial exits are disabled")
            if "partial_exit_lots" in values:
                self.runtime_partial_exit_lots = max(0, int(values["partial_exit_lots"]))
            if "partial_target_points" in values:
                self.runtime_partial_target_points = float(values["partial_target_points"])
            if "after_partial_sl_action" in values:
                self.runtime_after_partial_sl_action = str(values["after_partial_sl_action"]).upper()
            if "remaining_exit_condition" in values:
                self.runtime_remaining_exit_condition = str(values["remaining_exit_condition"]).upper()
            if "trailing_sl_condition" in values:
                self.runtime_trailing_sl_condition = str(values["trailing_sl_condition"]).upper()

            self.strategy.apply_runtime_settings(
                enable_orb=self.runtime_enable_orb_filter,
                points_sl=self.runtime_points_sl,
                points_target=self.runtime_points_target,
                entry_lots=self.runtime_entry_lots,
                exit_lots=self.runtime_exit_lots,
                enable_partial_exit=self.runtime_enable_partial_exit,
                partial_exit_lots=self.runtime_partial_exit_lots,
                partial_target_points=self.runtime_partial_target_points,
                after_partial_sl_action=self.runtime_after_partial_sl_action,
                remaining_exit_condition=self.runtime_remaining_exit_condition,
                trailing_sl_condition=self.runtime_trailing_sl_condition,
            )
            self.persist_runtime()
            return {"ok": True, "message": "Strategy 2 settings updated"}

    def get_defaults(self) -> dict[str, Any]:
        defaults_key = "vwma" if getattr(self.settings, 'index_name', 'NIFTY') == "NIFTY" else "sensex_vwma"
        saved = self.store.load_default_settings(defaults_key) or {}
        return {
            "enable_orb_filter": bool(saved.get("enable_orb_filter", getattr(self.settings, "vwma_enable_orb_filter", False))),
            "points_sl": float(saved.get("points_sl", getattr(self.settings, "vwma_points_sl", 10.0))),
            "points_target": float(saved.get("points_target", getattr(self.settings, "vwma_points_target", 10.0))),
            "entry_lots": int(saved.get("entry_lots", getattr(self.settings, "vwma_entry_lots", 1))),
            "exit_lots": int(saved.get("exit_lots", getattr(self.settings, "vwma_entry_lots", 1))),
            "enable_partial_exit": False,
            "partial_exit_lots": 0,
            "partial_target_points": float(saved.get("partial_target_points", 10.0)),
            "after_partial_sl_action": str(saved.get("after_partial_sl_action", getattr(self.settings, "vwma_after_partial_sl_action", "COST"))).upper(),
            "remaining_exit_condition": str(saved.get("remaining_exit_condition", "TRAILING_3M_VWMA")).upper(),
            "trailing_sl_condition": str(saved.get("trailing_sl_condition", "1M_VWMA_PROFIT")).upper(),
        }

    def save_defaults(self, values: dict[str, Any]) -> dict[str, Any]:
        defaults = self.get_defaults()
        if "enable_orb_filter" in values:
            defaults["enable_orb_filter"] = bool(values["enable_orb_filter"])
        if "points_sl" in values:
            defaults["points_sl"] = float(values["points_sl"])
        if "points_target" in values:
            defaults["points_target"] = float(values["points_target"])
        if "entry_lots" in values:
            defaults["entry_lots"] = max(1, int(values["entry_lots"]))
        if "exit_lots" in values:
            defaults["exit_lots"] = max(1, int(values["exit_lots"]))
        defaults["enable_partial_exit"] = False
        defaults["partial_exit_lots"] = 0
        if "partial_target_points" in values:
            defaults["partial_target_points"] = float(values["partial_target_points"])
        if "after_partial_sl_action" in values:
            defaults["after_partial_sl_action"] = str(values["after_partial_sl_action"]).upper()
        if "remaining_exit_condition" in values:
            defaults["remaining_exit_condition"] = str(values["remaining_exit_condition"]).upper()
        if "trailing_sl_condition" in values:
            defaults["trailing_sl_condition"] = str(values["trailing_sl_condition"]).upper()

        defaults_key = "vwma" if getattr(self.settings, 'index_name', 'NIFTY') == "NIFTY" else "sensex_vwma"
        self.store.save_default_settings(defaults_key, defaults)
        self.store.event("INFO", "DEFAULT_SETTINGS_SAVED", strategy_id=self.strategy_id, defaults=defaults)
        return {"ok": True, "message": "Strategy 2 default settings saved permanently", "defaults": defaults}

    def reset_runtime_settings(self) -> dict[str, Any]:
        with self.lock:
            defaults = self.get_defaults()
            self.runtime_enable_orb_filter = defaults["enable_orb_filter"]
            self.runtime_points_sl = defaults["points_sl"]
            self.runtime_points_target = defaults["points_target"]
            self.runtime_entry_lots = defaults["entry_lots"]
            self.runtime_exit_lots = defaults["exit_lots"]
            self.runtime_enable_partial_exit = defaults["enable_partial_exit"]
            self.runtime_partial_exit_lots = defaults["partial_exit_lots"]
            self.runtime_partial_target_points = defaults["partial_target_points"]
            self.runtime_after_partial_sl_action = defaults["after_partial_sl_action"]
            self.runtime_remaining_exit_condition = defaults["remaining_exit_condition"]
            self.runtime_trailing_sl_condition = defaults["trailing_sl_condition"]
            self.strategy.apply_runtime_settings(
                enable_orb=self.runtime_enable_orb_filter,
                points_sl=self.runtime_points_sl,
                points_target=self.runtime_points_target,
                entry_lots=self.runtime_entry_lots,
                exit_lots=self.runtime_exit_lots,
                enable_partial_exit=self.runtime_enable_partial_exit,
                partial_exit_lots=self.runtime_partial_exit_lots,
                partial_target_points=self.runtime_partial_target_points,
                after_partial_sl_action=self.runtime_after_partial_sl_action,
                remaining_exit_condition=self.runtime_remaining_exit_condition,
                trailing_sl_condition=self.runtime_trailing_sl_condition,
            )
            self.store.clear_runtime_settings(self.mode, strategy_id=self.strategy_id)
            return {"ok": True, "message": "Strategy 2 settings reset to defaults"}

    def set_phase(self, phase: str, message: str = "") -> None:
        with self.lock:
            self._phase = phase
            self._message = message
        LOG.info("[VWMA] %s%s", phase, f": {message}" if message else "")

    @property
    def phase(self) -> str:
        with self.lock:
            return self._phase

    @property
    def message(self) -> str:
        with self.lock:
            return self._message

    @property
    def position(self) -> Position | None:
        return self.strategy.position

    @property
    def realized_pnl(self) -> float:
        return self.strategy.realized_pnl

    @property
    def day_locked(self) -> bool:
        return False

    def lock_day(self, reason: str = "") -> None:
        with self.lock:
            self.strategy.day_locked = False

    def _pause_after_live_entry_failure(self, side: Side, error: str, correlation: str | None = None) -> None:
        self.pause_for_funds(error)
        if self.mode != "live":
            return
        self.strategy.day_locked = False
        self.save_day()
        self.store.event(
            "ERROR", "LIVE_ENTRY_FAILED",
            side=side, error=error, strategy_id=self.strategy_id)
        self.telegram.notify_alert(
            "Live Entry Failed",
            f"{getattr(self.settings, 'index_name', 'NIFTY')} VWMA {side}; entry order reference {correlation or 'unknown'}; "
            f"entry was not opened: {error}",
            mode=self.mode)

    def unlock_day(self) -> None:
        with self.lock:
            self.strategy.day_locked = False
            self.manual_paused = False
            self.strategy.manual_paused = False
            self.strategy.consecutive_losses = 0
            self.strategy.trades_today = 0
            self.strategy.state = "MONITORING"
            self.set_phase("MONITORING", "Manually unlocked")
            self.save_day()
            self.persist_runtime()

    def reset_day(self, trading_date: date) -> None:
        with self.lock:
            self.trading_date = trading_date
            self.expiry = None
            self._contracts_cache.clear()
            self.last_spot_price = None
            self.call = None
            self.put = None
            self.security_to_side.clear()
            self.strategy.reset_day()
            self.strategy.manual_paused = self.manual_paused
            self.prepared = False
            self.set_phase("WAITING_FOR_SESSION" if self.settings.vwma_enabled else "DISABLED")

    def _resolve_option_contracts(
        self, rest: DhanRestClient, call_strike: float, put_strike: float, now: datetime
    ) -> tuple[Instrument, Instrument]:
        cache_key = (call_strike, put_strike)
        if cache_key in self._contracts_cache:
            return self._contracts_cache[cache_key]

        if self.expiry is None:
            expiries = [value for value in rest.expiries(
                self.settings.nifty_security_id, self.settings.nifty_exchange_segment)
                if value >= now.date()]
            if not expiries:
                raise DhanApiError(f"Dhan returned no active {getattr(self.settings, 'index_name', 'NIFTY')} expiry")
            self.expiry = expiries[0]

        call_id, put_id = rest.option_security_ids(
            self.expiry, call_strike, put_strike,
            self.settings.nifty_security_id, self.settings.nifty_exchange_segment)
        try:
            meta = rest.instrument_metadata(
                {call_id, put_id}, self.settings.option_exchange_segment)
        except Exception as exc:
            LOG.warning("[VWMA] Could not fetch instrument metadata: %s. Using fallbacks.", exc)
            meta = {}

        call_meta = meta.get(call_id, {})
        put_meta = meta.get(put_id, {})
        if (getattr(self.settings, 'index_name', 'NIFTY') == "SENSEX"
                and (not call_meta or not put_meta)):
            raise DhanApiError("Dhan did not provide Sensex option lot and tick metadata")

        call_inst = Instrument(
            call_id, self.settings.option_exchange_segment,
            self.settings.option_instrument_type,
            call_meta.get("symbol", f"{getattr(self.settings, 'index_name', 'NIFTY')} {call_strike:g} CE"),
            call_strike, "CALL", self.expiry,
            call_meta.get("lot_size", self.settings.vwma_option_lot_size),
            call_meta.get("tick_size", 0.05))

        put_inst = Instrument(
            put_id, self.settings.option_exchange_segment,
            self.settings.option_instrument_type,
            put_meta.get("symbol", f"{getattr(self.settings, 'index_name', 'NIFTY')} {put_strike:g} PE"),
            put_strike, "PUT", self.expiry,
            put_meta.get("lot_size", self.settings.vwma_option_lot_size),
            put_meta.get("tick_size", 0.05))

        self._contracts_cache[cache_key] = (call_inst, put_inst)
        return call_inst, put_inst

    def _ensure_candles_backfilled(self, inst: Instrument, now: datetime, rest: DhanRestClient) -> None:
        if inst.security_id not in self.strategy.candles_1m:
            self.strategy.candles_1m[inst.security_id] = []
        if inst.security_id not in self.strategy.candles_3m:
            self.strategy.candles_3m[inst.security_id] = []

        if len(self.strategy.candles_1m[inst.security_id]) < 20:
            day_start = datetime.combine(now.date(), MARKET_OPEN, IST)
            history_start = day_start - timedelta(days=7)
            current_minute = now.replace(second=0, microsecond=0)
            try:
                history = [c for c in rest.intraday(inst, history_start, now)
                           if c.timestamp < current_minute]
                for c in history:
                    self.strategy.on_candle_1m_completed(c)
                three_m_history = aggregate_1m_to_3m(history)
                for c3m in three_m_history:
                    self.strategy.on_candle_3m_completed(c3m)
            except Exception as exc:
                LOG.warning("[VWMA] Failed backfilling intraday candles for %s: %s", inst.symbol, exc)

    def prepare(self, now: datetime, rest: DhanRestClient, started_at: datetime) -> list[Instrument]:
        with self.lock:
            if not self.settings.vwma_enabled:
                self.prepared = True
                self.set_phase("DISABLED", "VWMA strategy is not enabled in settings")
                return []

            day_start = datetime.combine(now.date(), MARKET_OPEN, IST)
            current_minute = now.replace(second=0, microsecond=0)

            if self.settings.vwma_auto_strike:
                # Dynamically select nearest 50-point strikes such that spot is between CALL and PUT
                try:
                    spot_history = [c for c in rest.intraday(self.nifty, day_start, now)
                                    if c.timestamp < current_minute]
                    opening = next((c for c in spot_history if c.timestamp.time() == MARKET_OPEN), None)
                    spot_price = opening.close if opening is not None else (spot_history[-1].close if spot_history else 24000.0)
                except Exception as exc:
                    LOG.warning("[VWMA] Could not get spot history from Dhan: %s. Using fallback 24000.", exc)
                    spot_price = 24000.0

                self.last_spot_price = spot_price
                call_strike, put_strike = vwma_straddle_strikes(spot_price, self.settings.strike_step)
                try:
                    call_inst, put_inst = self._resolve_option_contracts(rest, call_strike, put_strike, now)
                except Exception as exc:
                    self.set_phase("PREPARING", f"Failed resolving option contracts: {exc}")
                    raise
            else:
                # Manual configuration
                call_sec_id = self.settings.vwma_call_security_id
                put_sec_id = self.settings.vwma_put_security_id
                if not call_sec_id or not put_sec_id:
                    self.set_phase("CONFIGURATION_REQUIRED", "VWMA call/put security IDs missing")
                    return []

                try:
                    meta = rest.instrument_metadata({call_sec_id, put_sec_id}, self.settings.option_exchange_segment)
                except Exception as exc:
                    LOG.warning("[VWMA] Could not fetch instrument metadata from Dhan: %s. Using fallback defaults.", exc)
                    meta = {}

                call_meta = meta.get(call_sec_id, {})
                put_meta = meta.get(put_sec_id, {})

                call_inst = Instrument(
                    call_sec_id, self.settings.option_exchange_segment,
                    self.settings.option_instrument_type,
                    call_meta.get("symbol", self.settings.vwma_call_symbol or f"{getattr(self.settings, 'index_name', 'NIFTY')}_{call_sec_id}"),
                    self.settings.vwma_call_strike, "CALL", None,
                    call_meta.get("lot_size", self.settings.vwma_option_lot_size),
                    call_meta.get("tick_size", 0.05))

                put_inst = Instrument(
                    put_sec_id, self.settings.option_exchange_segment,
                    self.settings.option_instrument_type,
                    put_meta.get("symbol", self.settings.vwma_put_symbol or f"{getattr(self.settings, 'index_name', 'NIFTY')}_{put_sec_id}"),
                    self.settings.vwma_put_strike, "PUT", None,
                    put_meta.get("lot_size", self.settings.vwma_option_lot_size),
                    put_meta.get("tick_size", 0.05))

            self.call = call_inst
            self.put = put_inst
            self.security_to_side = {call_inst.security_id: "CALL", put_inst.security_id: "PUT"}

            # Re-init strategy instruments
            self.strategy.nifty = self.nifty
            self.strategy.set_contracts(call_inst, put_inst)

            # Backfill 1M and 3M candles for Nifty, Call, Put
            instruments = [self.nifty, call_inst, put_inst]
            for inst in instruments:
                self._ensure_candles_backfilled(inst, now, rest)

            self.strategy.update_orb(now)

            # Restore day state from store
            saved = self.store.load_day(now.date(), self.mode, strategy_id=self.strategy_id)
            self.supertrend_trail = dict(saved.get("extra", {}).get("supertrend_trail") or self.supertrend_trail)
            self.strategy.restore_day_state(
                trades_today=saved.get("trade_count", 0),
                consecutive_losses=saved.get("consecutive_losses", 0),
                realized_pnl=saved.get("realized_pnl", 0.0),
                day_locked=False,
                position=saved.get("position"),
                manual_paused=self.manual_paused,
                last_exit_at=(datetime.fromisoformat(saved["extra"]["last_exit_at"])
                              if saved.get("extra", {}).get("last_exit_at") else None))

            if saved.get("position") is not None:
                pos = saved["position"]
                if self.mode == "live" and isinstance(self.broker, DhanLiveBroker):
                    self.broker.ensure_protected(pos)

            self.prepared = True
            self.save_day()
            self.set_phase("MONITORING", f"CALL: {call_inst.symbol}, PUT: {put_inst.symbol}")
            return [self.nifty, call_inst, put_inst]

    def check_dynamic_strike_switch(
        self, spot_price: float, now: datetime, rest: DhanRestClient,
        on_new_instruments_cb: Callable[[list[Instrument]], None]
    ) -> bool:
        with self.lock:
            self.last_spot_price = spot_price
            if not self.prepared or not self.settings.vwma_enabled or not self.settings.vwma_auto_strike:
                return False
            # Only switch strikes while flat
            if self.strategy.position is not None:
                return False
            # Preserve the option candles that produced the current arm.
            if self.strategy.armed_side is not None:
                return False
            bars = self.strategy.candles_1m.get(self.nifty.security_id, [])
            if not bars:
                return False
            confirmed = bars[-1]
            age = (now - confirmed.timestamp - timedelta(minutes=1)).total_seconds()
            if not 0 <= age < 120:
                return False
            desired_call_strike, desired_put_strike = buffered_straddle_strikes(
                confirmed.close,
                self.call.strike if self.call else None,
                self.put.strike if self.put else None,
                self.settings.strike_step)
            if (self.call is not None and self.call.strike == desired_call_strike
                    and self.put is not None and self.put.strike == desired_put_strike):
                return False

            LOG.info("[VWMA] Spot price %.2f crossed boundary; dynamically selecting CALL %.0f, PUT %.0f",
                     spot_price, desired_call_strike, desired_put_strike)

            try:
                call_inst, put_inst = self._resolve_option_contracts(rest, desired_call_strike, desired_put_strike, now)
            except Exception as exc:
                LOG.error("[VWMA] Failed resolving dynamic contracts for %.0f/%.0f: %s",
                          desired_call_strike, desired_put_strike, exc)
                return False

            self.call = call_inst
            self.put = put_inst
            self.strategy.set_contracts(call_inst, put_inst)
            self.security_to_side = {call_inst.security_id: "CALL", put_inst.security_id: "PUT"}

            self._ensure_candles_backfilled(call_inst, now, rest)
            self._ensure_candles_backfilled(put_inst, now, rest)

            on_new_instruments_cb([call_inst, put_inst])
            return True

    def evaluate_entry(self, now, check_can_enter, tick=None):
        if self.position is not None or self.manual_paused:
            return
        sig_side, reason = self.strategy.check_entry_signal(now, require_fresh=True)
        conditions = self.strategy.entry_conditions(now)
        if not self.cycle_allows_entry(conditions.entry_side, conditions.valid):
            self.strategy.blocking_reason = 'Re-entry locked after two consecutive re-entry SL hits; waiting for a fresh signal'
            return
        self.strategy.blocking_reason = reason
        if sig_side is not None:
            allowed, why = check_can_enter(self.strategy_id, sig_side)
            if allowed:
                selected = self.call if sig_side == "CALL" else self.put
                bars = self.strategy.candles_1m.get(selected.security_id, [])
                if tick is not None and tick.security_id != selected.security_id:
                    return
                self.enter(sig_side, tick.price if tick is not None else bars[-1].close, now)
            else:
                self.strategy.blocking_reason = why

    def on_completed_candle_1m(self, candle: Candle, now: datetime,
                               check_can_enter: Callable[[str, Side], tuple[bool, str]],
                               rest: DhanRestClient | None = None,
                               on_new_instruments_cb: Callable[[list[Instrument]], None] | None = None) -> None:
        with self.lock:
            if not self.prepared or not self.settings.vwma_enabled or not self.call or not self.put:
                return
            if candle.security_id not in {self.nifty.security_id, self.call.security_id, self.put.security_id}:
                return
            self.strategy.on_candle_1m_completed(candle)
            self.strategy.candles_3m[candle.security_id] = aggregate_1m_to_3m(
                self.strategy.candles_1m[candle.security_id])
            self._can_enter_callback = check_can_enter
            if self.position is not None:
                if not self.position.exit_plan:
                    self.start_exit_plan(self.position)
                self.plan_candle(candle, now)
                return
            self.evaluate_entry(now, check_can_enter)

    def on_completed_candle_3m(self, candle: Candle) -> None:
        with self.lock:
            if not self.prepared or not self.settings.vwma_enabled:
                return
            self.strategy.on_candle_3m_completed(candle)

    def on_tick(self, tick: Tick) -> None:
        with self.lock:
            if not self.prepared or not self.settings.vwma_enabled:
                return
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
            pos = self.strategy.position
            if pos is None or pos.security_id != tick.security_id:
                return
            if self.plan_tick(tick):
                return
            pos.last_price = tick.price
            if tick.price > pos.entry_price:
                pos.in_profit_zone = True

            trail = self.supertrend_trail
            if tick.price >= pos.target_price and trail["lots"] and not tick_age.stale():
                inst = self.call if pos.side == "CALL" else self.put
                lot_size = inst.lot_size if inst else 1
                if not trail["target_exited"]:
                    fixed_lots = max(0, (pos.remaining_quantity or pos.quantity) // lot_size - int(trail["lots"]))
                    trail["target_exited"] = True
                    self.save_day()
                    if fixed_lots:
                        self.partial_close(fixed_lots, "Fixed Target Hit", tick.price)
                return

            # Update 1M VWMA trailing stop
            inst = self.call if pos.side == "CALL" else self.put
            tick_size = inst.tick_size if inst else 0.05
            old_stop = pos.hard_stop_price
            self.strategy.update_trailing_stop(tick_size)
            if (self.mode == "live" and isinstance(self.broker, DhanLiveBroker)
                    and pos.hard_stop_price != old_stop):
                self.broker.update_protective_stop(pos)

            reason = self.strategy.check_live_exits(tick.price, tick.timestamp)
            if reason is not None:
                self.close(reason, tick.price)

    def _correlation(self, action: str) -> str:
        assert self.trading_date is not None
        prefix = ("VWM" if self.mode == "live" else "PVWM") if getattr(self.settings, 'index_name', 'NIFTY') == "NIFTY" else ("SVWM" if self.mode == "live" else "SPVWM")
        return f"{prefix}-{self.trading_date:%Y%m%d}-{uuid4().hex[:8]}-{action}"[:30]

    def enter(self, side: Side, reference_price: float, timestamp: datetime) -> None:
        with self.lock:
            self.load_trade_controls()
            instrument = self.call if side == "CALL" else self.put
            if instrument is None:
                return
            corr = self._correlation("E")
            inst_candles = self.strategy.candles_1m.get(instrument.security_id, [])
            ref_price = reference_price
            cycle_stage = int(self._entry_cycle()['fills'])
            if cycle_stage == 0 and getattr(self, "_entering_reentry", False):
                cycle_stage = 1
            is_reentry = cycle_stage > 0
            controls = self.trade_controls()
            entry_lots = self.cycle_entry_lots(self.runtime_entry_lots)
            target_points, stop_points = self.cycle_entry_distances()
            stop_price = round_to_tick(max(instrument.tick_size, ref_price - stop_points),
                                       instrument.tick_size, "down")
            target_price = round_to_tick(ref_price + target_points, instrument.tick_size, "up")
            partial_target_price = self.strategy.calculate_partial_target_price(ref_price, instrument.tick_size)
            signal = EntrySignal(
                side=side, timestamp=timestamp,
                trigger_price=ref_price, running_vwap=ref_price)

            self.store.record_intent(
                corr, "ENTRY", {
                    "side": side, "security_id": instrument.security_id,
                    "lots": entry_lots,
                    "ref_price": ref_price, "stop": stop_price, "target": target_price,
                    "partial_target": partial_target_price},
                strategy_id=self.strategy_id, product_type=self.product_type,
                execution_mode=self.mode)
            self.set_phase("PLACING_ENTRY", f"{side} {instrument.strike:g}")
            self.strategy.entry_attempts_today += 1
            try:
                pos = self.broker.enter(
                    instrument, signal, lots=entry_lots,
                    target_points=target_points, risk=None, correlation_id=corr,
                    product_type=self.product_type, strategy_id=self.strategy_id,
                    stop_price=stop_price, with_protective_stop=True)
                pos.partial_target_price = partial_target_price
                pos.is_reentry = is_reentry
                pos.entry_stage = cycle_stage
            except Exception as exc:
                self.strategy.entry_failed(side)
                self.store.update_order_intent(corr, "FAILED", reason=str(exc))
                self.store.event("ERROR", "ENTRY_FAILED", side=side, error=str(exc),
                                 strategy_id=self.strategy_id)
                if not isinstance(exc, PositionSyncPending):
                    self._pause_after_live_entry_failure(side, str(exc), corr)
                self.set_phase("ENTRY_FAILED", str(exc))
                return

            self.strategy.on_entry_filled(pos)
            self.record_cycle_entry()
            self.start_exit_plan(pos)
            self.store.update_order_intent(corr, "FILLED", broker_order_id=pos.broker_order_id)
            self.store.record_entry(pos, self.mode)
            self.save_day()
            self.set_phase("POSITION_OPEN", f"{pos.symbol} @ {pos.entry_price:.2f}")
            self.store.event(
                "INFO", "ENTRY_FILLED", trade_id=pos.trade_id,
                side=pos.side, strike=pos.strike, lots=pos.lots,
                quantity=pos.quantity, entry_price=pos.entry_price,
                target=pos.target_price, hard_stop=pos.hard_stop_price,
                strategy_id=self.strategy_id, product_type=self.product_type,
                execution_mode=self.mode)
            self.telegram.notify_entry_filled(
                side=pos.side, strike=pos.strike, lots=pos.lots,
                quantity=pos.quantity, entry_price=pos.entry_price,
                target_price=pos.target_price,
                hard_stop_price=pos.hard_stop_price,
                mode=self.mode,
                strategy_name=f"{getattr(self.settings, 'index_name', 'NIFTY')} VWMA (S2)",
                symbol=pos.symbol,
                entry_time=pos.entry_time,
                trade_id=pos.trade_id, expiry=instrument.expiry,
                product_type=pos.product_type, entry_order_id=pos.broker_order_id,
                protective_order_id=pos.protective_order_id,
                signal_reference=ref_price)

    def partial_close(self, lots: int | None = None, reason: str = "Manual Partial Exit", reference_price: float | None = None) -> dict[str, Any]:
        with self.lock:
            pos = self.strategy.position
            if pos is None:
                return {"ok": False, "status_code": 400, "error": "VWMA strategy has no open position"}
            instrument = self.call if pos.side == "CALL" else self.put
            if instrument is None:
                return {"ok": False, "status_code": 400, "error": "VWMA contract is unavailable"}
            target_lots = lots if (lots is not None and lots > 0) else self.runtime_partial_exit_lots
            if target_lots <= 0:
                return {"ok": False, "status_code": 400, "error": "Invalid partial exit lots"}
            qty = target_lots * instrument.lot_size
            curr_qty = pos.remaining_quantity or pos.quantity
            if qty >= curr_qty:
                return {"ok": False, "status_code": 400, "error": f"Partial exit quantity ({qty}) must be less than remaining quantity ({curr_qty})"}
            ref_price = reference_price or pos.last_price or pos.entry_price
            corr = self._correlation("P")
            self.store.record_intent(
                corr, "PARTIAL_EXIT", {
                    "trade_id": pos.trade_id, "reason": reason,
                    "reference_price": ref_price, "quantity": qty},
                strategy_id=self.strategy_id, product_type=self.product_type,
                execution_mode=self.mode)
            try:
                result = self.broker.partial_close(
                    pos, quantity=qty, reason=reason,
                    reference_price=ref_price, correlation_id=corr)
                if pos.exit_plan:
                    self.strategy.realized_pnl += result.pnl
                    pos.partial_exit_filled = True
                else:
                    self.strategy.on_partial_exit_filled(
                        result.exit_fill.quantity, result.pnl,
                        remaining_quantity_already_updated=True)
                pos.lots = max(1, (pos.remaining_quantity or 0) // instrument.lot_size)
                self.store.record_partial_exit(
                    pos.trade_id, pos.remaining_quantity or 0, result.exit_fill, result.pnl)
                self.store.update_order_intent(corr, "FILLED", broker_order_id=result.exit_fill.order_id)
                self.save_day()
                self.store.event(
                    "INFO", "PARTIAL_EXIT_FILLED", trade_id=pos.trade_id,
                    side=pos.side, strike=pos.strike, quantity=result.exit_fill.quantity,
                    exit_price=result.exit_fill.average_price, reason=reason,
                    profit_loss=result.pnl, strategy_id=self.strategy_id)
                self.telegram.notify_partial_exit_filled(
                    side=pos.side,
                    strike=pos.strike,
                    sold_quantity=result.exit_fill.quantity,
                    remaining_quantity=pos.remaining_quantity or 0,
                    exit_price=result.exit_fill.average_price,
                    reason=reason,
                    trade_pnl=result.pnl,
                    mode=self.mode,
                    strategy_name=f"{getattr(self.settings, 'index_name', 'NIFTY')} VWMA (S2)",
                    symbol=pos.symbol, entry_price=pos.entry_price,
                    entry_time=pos.entry_time, exit_time=result.exit_fill.timestamp,
                    trade_id=pos.trade_id,
                    sold_lots=result.exit_fill.quantity // instrument.lot_size,
                    remaining_lots=(pos.remaining_quantity or 0) // instrument.lot_size,
                    day_pnl=self.strategy.realized_pnl,
                    exit_order_id=result.exit_fill.order_id)
                return {"ok": True, "message": f"Exited {target_lots} lot(s) ({result.exit_fill.quantity} qty) at ₹{result.exit_fill.average_price:.2f}"}
            except Exception as exc:
                LOG.exception("[VWMA] Partial exit failed")
                self.store.update_order_intent(corr, "RECONCILIATION_REQUIRED" if pos.execution_pending else "FAILED", reason=str(exc))
                self.save_day()
                self.store.event("ERROR", "PARTIAL_EXIT_FAILED", trade_id=pos.trade_id,
                                 error=str(exc), strategy_id=self.strategy_id)
                return {"ok": False, "status_code": 502, "error": f"Partial exit failed: {exc}"}

    def modify_position(self, target_price: float | None = None, stop_price: float | None = None) -> dict[str, Any]:
        with self.lock:
            pos = self.strategy.position
            if pos is None:
                return {"ok": False, "status_code": 400, "error": "VWMA strategy has no open position"}
            if stop_price is not None:
                pos.hard_stop_price = float(stop_price)
            if target_price is not None:
                pos.target_price = float(target_price)
            try:
                if self.mode == "live" and isinstance(self.broker, DhanLiveBroker):
                    self.broker.update_protective_stop(pos)
            except Exception as exc:
                return {"ok": False, "status_code": 502, "error": f"broker stop could not be updated: {exc}"}
            self.save_day()
            return {"ok": True, "message": f"VWMA Position updated: SL ₹{pos.hard_stop_price:.2f}, Target ₹{pos.target_price:.2f}"}

    def enable_cost_trailing(self) -> dict[str, Any]:
        with self.lock:
            pos = self.strategy.position
            if pos is None:
                return {"ok": False, "status_code": 400, "error": "VWMA strategy has no open position"}
            old_stop = pos.hard_stop_price
            pos.hard_stop_price = pos.entry_price
            try:
                if self.mode == "live" and isinstance(self.broker, DhanLiveBroker) and pos.hard_stop_price != old_stop:
                    self.broker.update_protective_stop(pos)
            except Exception as exc:
                return {"ok": False, "status_code": 502, "error": f"broker stop could not be updated: {exc}"}
            self.save_day()
            return {"ok": True, "message": f"VWMA SL moved to breakeven: ₹{pos.entry_price:.2f}"}

    def enable_1m_vwma_trailing(self) -> dict[str, Any]:
        with self.lock:
            pos = self.strategy.position
            if pos is None:
                return {"ok": False, "status_code": 400, "error": "VWMA strategy has no open position"}
            self.strategy.enable_trailing_sl = True
            self.strategy.trailing_sl_condition = "1M_VWMA"
            pos.in_profit_zone = True
            inst = self.call if pos.side == "CALL" else self.put
            tick_size = inst.tick_size if inst else 0.05
            self.use_indicator_trailing()
            old_stop = pos.hard_stop_price
            self.strategy.update_trailing_stop(tick_size)
            try:
                if self.mode == "live" and isinstance(self.broker, DhanLiveBroker) and pos.hard_stop_price != old_stop:
                    self.broker.update_protective_stop(pos)
            except Exception as exc:
                return {"ok": False, "status_code": 502, "error": f"broker stop could not be updated: {exc}"}
            self.save_day()
            return {"ok": True, "message": f"1M VWMA trailing enabled; SL ₹{old_stop:.2f} -> ₹{pos.hard_stop_price:.2f}"}

    def enable_3m_vwma_trailing(self):
        if self.position is None:
            return {"ok": False, "status_code": 409, "error": "No open position"}
        return self.configure_trailing("VWMA_3M", self.position.remaining_quantity // self._lot_size(self.position))

    def enable_supertrend_trailing(self, lots: int) -> dict[str, Any]:
        return self.configure_supertrend(lots)

    def close(self, reason: str, reference_price: float) -> None:
        with self.lock:
            if self.closing or self.strategy.position is None:
                return
            self.closing = True
            pos = self.strategy.position
            corr = self._correlation("X")
            self.store.record_intent(
                corr, "EXIT", {
                    "trade_id": pos.trade_id, "reason": reason,
                    "reference_price": reference_price,
                    "quantity": pos.remaining_quantity or pos.quantity},
                strategy_id=self.strategy_id, product_type=self.product_type,
                execution_mode=self.mode)
            self.set_phase("CLOSING_POSITION", reason)
            try:
                result = self.broker.close(pos, reason, reference_price, corr)
                self.store.update_order_intent(corr, "FILLED",
                                               broker_order_id=result.exit_fill.order_id)
                self.finish_close(result)
            except Exception as exc:
                self.store.update_order_intent(corr, "FAILED", reason=str(exc))
                self.save_day()
                self.store.event("CRITICAL", "EXIT_FAILED", trade_id=pos.trade_id,
                                 reason=reason, error=str(exc),
                                 strategy_id=self.strategy_id)
                self.telegram.notify_alert(
                    "[VWMA] Exit Failed",
                    f"Trade {pos.trade_id}; exit order reference {corr}; {reason}; {exc}. Position status requires review.",
                    mode=self.mode)
                self.set_phase("EXIT_FAILED", str(exc))
            finally:
                self.closing = False

    def finish_close(self, result: TradeResult) -> None:
        self._target_reentry = result.reason == "Fixed Target Hit"
        self.record_cycle_exit(result.reason)
        self._last_exit_security = result.exit_fill.security_id
        with self.lock:
            pos = self.strategy.position
            if pos is None:
                return
            self.store.record_exit(pos.trade_id, result,
                                   max(pos.highest_price or pos.entry_price,
                                       result.exit_fill.average_price))
            self.strategy.on_position_closed(result)
            self.save_day()
            self.set_phase("MONITORING",
                           f"{result.reason}; P/L {result.pnl:+.2f}")
            self.pause_after_alternating_losses()
            self.store.event(
                "INFO", "EXIT_FILLED", trade_id=pos.trade_id,
                side=pos.side, strike=pos.strike,
                quantity=result.exit_fill.quantity,
                exit_price=result.exit_fill.average_price,
                reason=result.reason, profit_loss=result.pnl,
                day_profit_loss=self.strategy.realized_pnl,
                strategy_id=self.strategy_id)
            now_ist = datetime.now(IST)
            exit_time = result.exit_fill.timestamp if result.exit_fill else now_ist
            self.telegram.notify_exit_filled(
                side=pos.side, strike=pos.strike,
                quantity=result.exit_fill.quantity,
                exit_price=result.exit_fill.average_price,
                reason=f"[VWMA] {result.reason}", trade_pnl=result.pnl,
                day_pnl=self.strategy.realized_pnl,
                mode=self.mode,
                strategy_name=f"{getattr(self.settings, 'index_name', 'NIFTY')} VWMA (S2)",
                symbol=pos.symbol,
                entry_price=pos.entry_price,
                entry_time=pos.entry_time,
                exit_time=exit_time,
                trade_id=pos.trade_id,
                expiry=(self.call.expiry if self.call else None) if pos.side == "CALL" else (self.put.expiry if self.put else None),
                product_type=pos.product_type, lots=pos.lots,
                entry_order_id=pos.broker_order_id,
                exit_order_id=result.exit_fill.order_id)

    def save_day(self) -> None:
        if self.trading_date is None:
            return
        self.store.save_day(
            self.trading_date, self.mode, strategy_id=self.strategy_id,
            used_sides=set(), realized_pnl=self.strategy.realized_pnl,
            day_locked=False, position=self.strategy.position,
            trade_count=self.strategy.trades_today,
            consecutive_losses=self.strategy.consecutive_losses,
            extra={"state": self.strategy.state,
                   "supertrend_trail": self.supertrend_trail,
                   "last_exit_at": (self.strategy.last_exit_at.isoformat()
                                    if self.strategy.last_exit_at else None)})

    def status(self, latest_prices: dict[str, float]) -> dict[str, Any]:
        with self.lock:
            pos = self.strategy.position
            cond_data = None
            if self.prepared and self.strategy:
                try:
                    c_snap = self.strategy.get_conditions_snapshot(datetime.now(IST))
                    cond_data = {
                        "state": c_snap.state,
                        "armed_side": c_snap.armed_side,
                        "entry_side": c_snap.entry_side,
                        "nifty_1m_close": c_snap.nifty_1m_close,
                        "nifty_1m_ema": c_snap.nifty_1m_ema,
                        "nifty_3m_close": c_snap.nifty_3m_close,
                        "nifty_3m_ema": c_snap.nifty_3m_ema,
                        "call_1m_close": c_snap.call_1m_close,
                        "call_1m_vwma": c_snap.call_1m_vwma,
                        "call_3m_close": c_snap.call_3m_close,
                        "call_3m_vwma": c_snap.call_3m_vwma,
                        "put_1m_close": c_snap.put_1m_close,
                        "put_1m_vwma": c_snap.put_1m_vwma,
                        "put_3m_close": c_snap.put_3m_close,
                        "put_3m_vwma": c_snap.put_3m_vwma,
                        "call_3m_pass": c_snap.call_3m_pass,
                        "put_3m_pass": c_snap.put_3m_pass,
                        "call_1m_pass": c_snap.call_1m_pass,
                        "put_1m_pass": c_snap.put_1m_pass,
                        "call_supertrend": c_snap.call_supertrend,
                        "put_supertrend": c_snap.put_supertrend,
                        "call_supertrend_trend": c_snap.call_supertrend_trend,
                        "put_supertrend_trend": c_snap.put_supertrend_trend,
                        "call_supertrend_pass": c_snap.call_supertrend_pass,
                        "put_supertrend_pass": c_snap.put_supertrend_pass,
                        "orb_call_pass": c_snap.orb_call_pass,
                        "orb_put_pass": c_snap.orb_put_pass,
                        "entry_eligible": c_snap.entry_eligible,
                        "blocking_reason": c_snap.blocking_reason,
                    }
                except Exception as ex:
                    LOG.debug("Error generating conditions snapshot in status: %s", ex)

            return {
                "strategy_id": self.strategy_id,
                "product_type": self.product_type,
                "mode": self.mode,
                "enabled": self.settings.vwma_enabled,
                "phase": self._phase,
                "message": self._message,
                "state": self.strategy.state,
                "prepared": self.prepared,
                "trading_date": self.trading_date.isoformat() if self.trading_date else None,
                "realized_pnl": self.strategy.realized_pnl,
                "trades_today": self.strategy.trades_today,
                "consecutive_losses": self.strategy.consecutive_losses,
                "last_exit_at": (self.strategy.last_exit_at.isoformat()
                                 if self.strategy.last_exit_at else None),
                "manual_paused": self.manual_paused,
                "day_locked": False,
                "position": pos.to_dict() if pos else None,
                "supertrend_trail": self.supertrend_trail,
                "nifty_spot": latest_prices.get(self.nifty.security_id) if self.nifty else None,
                "contracts": {
                    "CALL": {
                        "symbol": self.call.symbol if self.call else None,
                        "strike": self.call.strike if self.call else None,
                        "security_id": self.call.security_id if self.call else None,
                        "last_price": latest_prices.get(self.call.security_id) if self.call else None,
                    },
                    "PUT": {
                        "symbol": self.put.symbol if self.put else None,
                        "strike": self.put.strike if self.put else None,
                        "security_id": self.put.security_id if self.put else None,
                        "last_price": latest_prices.get(self.put.security_id) if self.put else None,
                    },
                },
                "parameters": {
                    "enable_orb_filter": self.runtime_enable_orb_filter,
                    "points_sl": self.runtime_points_sl,
                    "points_target": self.runtime_points_target,
                    "entry_lots": self.runtime_entry_lots,
                    "exit_lots": self.runtime_exit_lots,
                    "enable_partial_exit": self.runtime_enable_partial_exit,
                    "partial_exit_lots": self.runtime_partial_exit_lots,
                    "partial_target_points": self.runtime_partial_target_points,
                    "after_partial_sl_action": self.runtime_after_partial_sl_action,
                    "remaining_exit_condition": self.runtime_remaining_exit_condition,
                    "trailing_sl_condition": self.runtime_trailing_sl_condition,
                },
                "conditions": cond_data,
                "eight_conditions": self.strategy.entry_conditions(datetime.now(IST)).to_dict(),
                "supertrend_reversal": self.reversal_status(),
            }

    def conditions_snapshot(self, now: datetime) -> VwmaConditionsSnapshot:
        with self.lock:
            return self.strategy.get_conditions_snapshot(now)
