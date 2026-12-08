from __future__ import annotations

from datetime import date, datetime, time, timedelta
from dataclasses import is_dataclass, replace
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import logging
import math
import os
from pathlib import Path
import queue
import signal
import threading
from types import SimpleNamespace
import time as time_module
from uuid import uuid4
from typing import Any
from zoneinfo import ZoneInfo

from .broker import (BrokerError, DhanLiveBroker, ExecutionBroker, PaperBroker,
                     OPEN_ORDER_STATUSES, SnapshotRefreshing)
from .config import Settings
from . import tick_age
from . import levels as price_levels
from . import oi_profile
from .dashboard import DashboardServer
from .marketdata import (DhanApiError, DhanMarketFeed, DhanOrderFeed,
                         DhanRestClient, MinuteCandleBuilder,
                         ThreeMinuteCandleAggregator, aggregate_1m_to_3m,
                         aggregate_1m_to_5m, aggregate_1m_to_15m)
from .models import Candle, Instrument, Side, Tick
from .store import StateStore
from .telegram import TelegramBot
from . import token_renewal
from .workers import ExistingStrategyWorker, VwmaStrategyWorker
from .ma_worker import MaCrossoverWorker
from .supertrend_worker import SupertrendWorker
from .index_consensus_worker import IndexConsensusWorker
from .nifty_st_worker import NiftyStWorker, migrate_to_adaptive_exit
from .sensex_st_worker import SensexStWorker
from .nifty_st_arm_worker import NiftyStArmWorker

IST = ZoneInfo("Asia/Kolkata")
LOG = logging.getLogger(__name__)
MARKET_OPEN = time(9, 15)
QUICK_SCALP_PREWARM_AT = time(9, 15, 5)
PREPARE_AT = time(9, 16)
PREPARE_RETRY_SECONDS = 10.0
# Prepare works in slices: after a step that took longer than this, the trading loop drains the
# tick queue before the next worker prepares (each finished step is kept for the day).
PREPARE_SLICE_SECONDS = 0.5
# At 09:16 Dhan's finalized 09:15 candles load in the background, so the first
# prepare usually fails with "refreshing in background". That data lands in about
# a second; a 10 s retry held every entry (Quick Scalp's 09:16 trigger included)
# until about 09:16:33 on most mornings. Retry such failures every second for up
# to 30 s, then fall back to 10 s.
PREPARE_FAST_RETRY_SECONDS = 1.0
PREPARE_FAST_RETRY_WINDOW = 30.0
MARKET_CLOSED = time(15, 31)
DEFAULT_PROFIT_HALT_RUPEES = 20000.0


def _profit_halt_value(raw: Any) -> float | None:
    """A saved/entered profit-halt threshold: positive rupees, or None (disabled)."""
    if raw in (None, '', 0, 0.0):
        return None
    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise ValueError('Profit halt must be a positive amount, or blank to disable it')
    return value


# Trailing profit floor on today's live algo P&L (booked + open, before charges).
# It arms once the day's peak reaches the activation level, then exits and pauses
# the live strategies if P&L falls back to keep_pct % of that peak.
DEFAULT_TRAILING_FLOOR_ACTIVATE_RUPEES = 20000.0
DEFAULT_TRAILING_FLOOR_KEEP_PCT = 60.0
TRAILING_FLOOR_PEAK_SAVE_STEP = 100.0     # persist the armed peak each time it rises this much


def _trailing_floor_activate_value(raw: Any) -> float | None:
    """Activation level: positive rupees, or None (floor off)."""
    if raw in (None, '', 0, 0.0):
        return None
    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise ValueError('Trailing floor activation must be a positive amount, or blank to turn it off')
    return value


def _trailing_floor_keep_value(raw: Any) -> float:
    """Share of the day's peak the floor keeps, strictly between 0 and 100 %."""
    value = float(raw)
    if not math.isfinite(value) or not 0 < value < 100:
        raise ValueError('Trailing floor keep % must be between 0 and 100')
    return value


# Manual no-trade zones (4 Dec 2026): index price ranges, per index, where no strategy may
# open a position or re-enter. Edges are inside the zone. Exits are never affected.
NO_TRADE_ZONE_INDICES = ("NIFTY", "SENSEX")
MAX_NO_TRADE_ZONES = 5


def _no_trade_zones_value(raw: Any) -> dict[str, list[list[float]]]:
    """Validate {"NIFTY": [[from, to], ...], "SENSEX": [...]}; missing indices have no zones."""
    if raw in (None, ''):
        return {}
    if not isinstance(raw, dict):
        raise ValueError('No-trade zones must be given per index')
    out: dict[str, list[list[float]]] = {}
    for name, zones in raw.items():
        index = str(name).upper()
        if index not in NO_TRADE_ZONE_INDICES:
            raise ValueError(f'No-trade zones are for {" / ".join(NO_TRADE_ZONE_INDICES)}, not {name}')
        if zones in (None, ''):
            zones = []
        if not isinstance(zones, list) or len(zones) > MAX_NO_TRADE_ZONES:
            raise ValueError(f'{index}: give at most {MAX_NO_TRADE_ZONES} zones as [from, to] pairs')
        clean = []
        for zone in zones:
            if isinstance(zone, dict):
                zone = [zone.get('from'), zone.get('to')]
            if not isinstance(zone, (list, tuple)) or len(zone) != 2:
                raise ValueError(f'{index}: each zone needs a from and a to price')
            low, high = sorted(float(v) for v in zone)
            if not (math.isfinite(low) and math.isfinite(high)) or low <= 0 or low == high:
                raise ValueError(f'{index}: a zone needs two different positive prices')
            clean.append([low, high])
        if clean:
            out[index] = sorted(clean)
    return out


GREEKS_REFRESH_SECONDS = 30      # option-chain delta refresh for the dashboard and trade records
GREEKS_MAX_AGE_SECONDS = 120     # older deltas are not shown or recorded
# Option exchange -> the index whose option chain carries those contracts' greeks.
OPTION_UNDERLYING = {'NSE_FNO': ('13', 'IDX_I'), 'BSE_FNO': ('51', 'IDX_I')}


def next_minute(value: datetime) -> datetime:
    return value.replace(second=0, microsecond=0) + timedelta(minutes=1)


class TradingBot:
    """Orchestrates Nifty and Sensex strategy workers over shared feeds and state."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.rest = DhanRestClient(
            settings.client_id, settings.access_token, settings.api_base_url,
            settings.request_timeout)
        self.store = StateStore(settings.state_database)
        self.store.market_context = self._trade_market_context
        self.store.entry_config = self._trade_entry_config
        self.store.price_extremes = lambda trade_id: self.__dict__.get('_extremes', {}).get(trade_id)
        self._parked_builtins = self._load_parked_builtins()
        migrated = migrate_to_adaptive_exit(self.store)   # once; before any worker reads its controls
        if migrated:
            LOG.info("Exit rule default: switched to the 15m-adaptive trail: %s", ", ".join(migrated))
        retired_positions = self.store.retired_live_positions()
        if retired_positions:
            raise BrokerError("Close or reconcile saved live positions before removing their strategies: "
                              + ", ".join(retired_positions))
        saved_policy = self.store.load_runtime_settings(
            "global", strategy_id="GLOBAL") or {}
        self.global_pnl_lock: float | None = None
        saved_pnl_lock = saved_policy.get("global_pnl_lock")
        if (isinstance(saved_pnl_lock, (int, float))
                and not isinstance(saved_pnl_lock, bool)
                and math.isfinite(float(saved_pnl_lock))):
            self.global_pnl_lock = float(saved_pnl_lock)
        self.global_pnl_lock_triggered = bool(
            saved_policy.get("global_pnl_lock_triggered", False))
        self.operational_halted = bool(saved_policy.get("operational_halted", False))
        # Why / when the bot halted (shown on the Dashboard); kept until monitoring resumes.
        self.halt_reason = saved_policy.get("halt_reason") if self.operational_halted else None
        self.halted_at = saved_policy.get("halted_at") if self.operational_halted else None
        # After-charges profit halt: Rs20,000 unless changed on the Dashboard; None disables it.
        self.closed_profit_halt_rupees = (
            _profit_halt_value(saved_policy["closed_profit_halt_rupees"])
            if "closed_profit_halt_rupees" in saved_policy else DEFAULT_PROFIT_HALT_RUPEES)
        try:
            self.trailing_floor_activate_rupees = (
                _trailing_floor_activate_value(saved_policy["trailing_floor_activate_rupees"])
                if "trailing_floor_activate_rupees" in saved_policy
                else DEFAULT_TRAILING_FLOOR_ACTIVATE_RUPEES)
            self.trailing_floor_keep_pct = _trailing_floor_keep_value(
                saved_policy.get("trailing_floor_keep_pct", DEFAULT_TRAILING_FLOOR_KEEP_PCT))
        except (TypeError, ValueError):
            self.trailing_floor_activate_rupees = DEFAULT_TRAILING_FLOOR_ACTIVATE_RUPEES
            self.trailing_floor_keep_pct = DEFAULT_TRAILING_FLOOR_KEEP_PCT
        # Today's peak and trigger state survive a restart on the same trading date.
        self.trailing_floor_date = saved_policy.get("trailing_floor_date")
        saved_peak = saved_policy.get("trailing_floor_peak")
        self.trailing_floor_peak = (
            float(saved_peak) if isinstance(saved_peak, (int, float)) and not isinstance(saved_peak, bool)
            and math.isfinite(float(saved_peak)) else None)
        self._trailing_floor_saved_peak = self.trailing_floor_peak
        self.trailing_floor_triggered = bool(saved_policy.get("trailing_floor_triggered", False))
        try:
            self.no_trade_zones = _no_trade_zones_value(saved_policy.get("no_trade_zones"))
        except (TypeError, ValueError):
            self.no_trade_zones = {}
        for name in (
                "allow_parallel_strategy_positions",
                "allow_opposite_strategy_positions"):
            value = saved_policy.get(name)
            if isinstance(value, bool):
                object.__setattr__(self.settings, name, value)
        if "global_max_daily_loss_rupees" in saved_policy:
            saved_loss_limit = saved_policy["global_max_daily_loss_rupees"]
            if saved_loss_limit is None:
                object.__setattr__(self.settings, "global_max_daily_loss_rupees", None)
            elif isinstance(saved_loss_limit, (int, float)) and not isinstance(saved_loss_limit, bool):
                object.__setattr__(self.settings, "global_max_daily_loss_rupees",
                                   float(saved_loss_limit) if saved_loss_limit > 0 else None)
        self.paper_broker = PaperBroker()
        from .order_audit import AuditedOrderClient
        self.live_broker = DhanLiveBroker(
            AuditedOrderClient(self.rest, self.store),
            option_stop_limit_buffer_ticks=getattr(settings, "option_stop_limit_buffer_ticks", 2))
        # Entry safety reads use their own HTTP client so slow account endpoints
        # never hold the market-tick event loop or the order-submission client.
        self.entry_guard_rest = DhanRestClient(
            settings.client_id, settings.access_token, settings.api_base_url,
            settings.request_timeout)
        from .execution_budget import ExecutionBudget
        self.live_broker.execution_budget = ExecutionBudget(DhanRestClient(
            settings.client_id, settings.access_token, settings.api_base_url, 5))
        # Every strategy starts in paper mode. Live trading remains an explicit,
        # per-card dashboard choice and is never inferred from the process mode.
        paper_values = {"mode": "paper"}
        paper_settings = (replace(settings, **paper_values) if is_dataclass(settings)
                          else SimpleNamespace(**{**vars(settings), **paper_values}))
        self.broker: ExecutionBroker = self.paper_broker
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=20000)
        self._history_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='contract-history')
        # Option deltas come from Dhan's option chain on their own thread, so they never
        # queue behind (or delay) contract history work.
        self._greeks_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='option-greeks')
        # Dhan token renewal runs off the trading thread; see _maybe_renew_token.
        self._token_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='token-renewal')
        self._token_renewal_future = None
        self._token_renewal_attempted: float | None = None
        self._renewed_token_pending: str | None = None
        self._token_renewal_state: dict[str, Any] = {'last_renewed_at': None, 'last_error': None}
        self._option_greeks: dict[str, dict[str, Any]] = {}
        self._greeks_future = None
        self._greeks_checked = 0.0
        # trade_id -> {'sec', 'low', 'high', ...}: the option's low and high since entry,
        # for the dashboard. Display only; exits keep using each position's own state.
        self._extremes: dict[str, dict[str, Any]] = {}
        self._extreme_by_sec: dict[str, list[dict[str, Any]]] = {}
        self._published_status = None
        self._last_status_publish = 0.0
        self.control_events: queue.Queue[tuple[str, dict[str, Any],
                                               queue.Queue[dict[str, Any]]]] = queue.Queue(
                                                   maxsize=100)
        self.builder = MinuteCandleBuilder()
        self.three_minute_aggregator = ThreeMinuteCandleAggregator()
        self.market_feed = DhanMarketFeed(
            settings.client_id, settings.access_token, settings.market_feed_url,
            lambda tick: self._enqueue("tick", tick),
            lambda state, detail: self._enqueue("feed", (state, detail)))

        self.telegram = TelegramBot(
            settings.telegram_bot_token, settings.telegram_chat_id,
            self.status, self.control)
        self.telegram.set_muted(self.operational_halted, discard_pending=True)

        # Initialize Workers
        self.existing_worker = ExistingStrategyWorker(
            paper_settings, self.store, self.broker, self.telegram,
            live_broker=self.live_broker, paper_broker=self.paper_broker)
        self.vwma_worker = VwmaStrategyWorker(
            paper_settings, self.store, self.broker, self.telegram,
            live_broker=self.live_broker, paper_broker=self.paper_broker)
        self.ma_worker = MaCrossoverWorker(
            paper_settings, self.store, self.broker, self.telegram,
            live_broker=self.live_broker, paper_broker=self.paper_broker)
        self.supertrend_worker = SupertrendWorker(
            paper_settings, self.store, self.broker, self.telegram,
            live_broker=self.live_broker, paper_broker=self.paper_broker)
        self.ma_worker.strategy_name = "Nifty MA + Supertrend"
        sensex_enabled = getattr(settings, "sensex_enabled", False)
        sensex_id = getattr(settings, "sensex_security_id", "51")
        sensex_values = dict(
            index_name="SENSEX", mode="paper",
            target_points=20.0, vwma_points_target=20.0, ma_crossover_target_points=20.0,
            nifty_security_id=sensex_id,
            vwma_nifty_security_id=sensex_id,
            vwma_auto_strike=True,
            vwma_call_security_id="", vwma_put_security_id="",
            vwma_call_symbol="", vwma_put_symbol="",
            ma_crossover_nifty_security_id=sensex_id,
            option_exchange_segment="BSE_FNO",
            strike_step=getattr(settings, "sensex_strike_step", 100),
            existing_strategy_enabled=sensex_enabled and settings.existing_strategy_enabled,
            # Sensex uses one merged option-only MA + Supertrend strategy.
            # The former Sensex VWMA and separate Supertrend workers remain
            # constructible only for state compatibility and are not active.
            vwma_enabled=False,
            ma_crossover_enabled=sensex_enabled and getattr(settings, "ma_crossover_enabled", False),
            supertrend_enabled=False,
        )
        sensex_settings = (replace(paper_settings, **sensex_values) if is_dataclass(paper_settings)
                           else SimpleNamespace(**{**vars(settings), **sensex_values}))
        self._paper_settings, self._sensex_settings = paper_settings, sensex_settings
        self.sensex_existing_worker = ExistingStrategyWorker(
            sensex_settings, self.store, self.paper_broker, self.telegram,
            live_broker=self.live_broker, paper_broker=self.paper_broker)
        self.sensex_vwma_worker = VwmaStrategyWorker(
            sensex_settings, self.store, self.paper_broker, self.telegram,
            live_broker=self.live_broker, paper_broker=self.paper_broker)
        self.sensex_ma_worker = MaCrossoverWorker(
            sensex_settings, self.store, self.paper_broker, self.telegram,
            live_broker=self.live_broker, paper_broker=self.paper_broker)
        self.sensex_supertrend_worker = SupertrendWorker(
            sensex_settings, self.store, self.paper_broker, self.telegram,
            live_broker=self.live_broker, paper_broker=self.paper_broker)
        self.sensex_ma_worker.strategy_name = "Sensex MA + Supertrend"
        self.index_consensus_worker = NiftyStWorker(
            paper_settings, self.store, self.paper_broker, self.telegram,
            live_broker=self.live_broker, paper_broker=self.paper_broker)
        self.nifty_st_arm_worker = NiftyStArmWorker(
            paper_settings, self.store, self.paper_broker, self.telegram,
            live_broker=self.live_broker, paper_broker=self.paper_broker)
        self.sensex_index_consensus_worker = SensexStWorker(
            sensex_settings, self.store, self.paper_broker, self.telegram,
            live_broker=self.live_broker, paper_broker=self.paper_broker)
        for worker in (self.index_consensus_worker, self.nifty_st_arm_worker,
                       self.sensex_index_consensus_worker):
            worker.history_executor = self._history_executor
            worker.subscribe = self._on_new_instruments
            worker._can_enter_callback = self.check_can_enter
        self.sensex_workers = (
            self.sensex_existing_worker, self.sensex_ma_worker, self.sensex_index_consensus_worker)
        # A live position must recover under its originating worker before the
        # manual-position scanner runs. Some strategy workers intentionally
        # start in paper mode, so their selected mode alone cannot safely
        # identify ownership after a service restart.
        self._backfill_generation = 0
        self.deployments.restore()
        self._restore_selected_modes()
        self._restore_live_modes_for_open_positions(datetime.now(IST).date())
        self._restart_paused_strategy_ids = {
            worker.strategy_id for worker in self._all_workers()}
        self._startup_pause_pending = True
        self._pause_all_after_restart(record_event=False)
        for worker in (self.ma_worker, self.sensex_ma_worker, self.index_consensus_worker,
                       self.nifty_st_arm_worker, self.sensex_index_consensus_worker):
            worker._can_enter_callback = self.check_can_enter
        if self.live_broker is not None:
            for worker in (self.ma_worker, self.sensex_ma_worker):
                worker.history_executor = self._history_executor
            self.live_broker.tracked_positions = lambda: [
                worker.position for worker in self._all_workers()
                if worker.mode == "live" and worker.position is not None
                and getattr(worker.position, "execution_broker", "dhan") == "dhan"]
        from .broker_selection import BrokerSelection
        self.broker_selection = BrokerSelection(self.live_broker, self.store, settings, self._all_workers())

        has_live = (
            settings.mode == "live"
            or getattr(self.existing_worker, "mode", settings.mode) == "live"
            or getattr(self.ma_worker, "mode", settings.mode) == "live"
            or any(worker.mode == "live" for worker in self.sensex_workers)
            or any(worker.mode == "live" for worker in self.deployments.workers())
        )
        self.order_feed = (DhanOrderFeed(
            settings.client_id, settings.access_token, settings.order_feed_url,
            self._on_order_update)
            if (has_live and settings.client_id and settings.access_token) else None)

        # Backwards compatibility handles for legacy tests / references
        self.strategy = self.existing_worker.strategy
        self.risk = self.existing_worker.risk

        self.dashboard = DashboardServer(
            settings.dashboard_host, settings.dashboard_port,
            settings.dashboard_username, settings.dashboard_password,
            self.status, self.control,
            conditions_provider=None,
            store=self.store,
            simulation_settings_provider=lambda: self.settings,
            candles_provider=self.candles,
            autopsy_provider=self.trade_autopsy)

        self.stop_requested = threading.Event()
        self.trading_date: date | None = None
        self.latest_prices: dict[str, float] = {}
        self._completed_candle_cache: dict[str, Candle] = {}
        self.tick_directions: dict[str, int] = {}
        self.prepared = False
        self.feed_safe = False
        self.needs_backfill = False
        self.entry_resume_at: datetime | None = None
        self.last_prepare_attempt = 0.0
        self.last_quick_scalp_prewarm_attempt = 0.0
        self.quick_scalp_prewarmed_date: date | None = None
        self.last_stale_reconnect = 0.0
        self.data_degraded = False
        self._data_health: dict[str, Any] = {'state': 'INITIALIZING', 'instruments': {}}
        self._last_data_health_check = 0.0
        self._data_health_started_at = time_module.monotonic()
        self._last_instrument_resubscribe: dict[str, float] = {}
        self._data_health_counters = {'stale_incidents': 0, 'resubscriptions': 0,
                                      'reconnects': 0, 'recoveries': 0}
        self.credentials_ready = False
        self._status_lock = threading.RLock()
        self.started_at: datetime = datetime.now(IST)
        self._account_snapshot: dict[str, Any] = {
            "available": None, "utilized": None, "withdrawable": None,
            "overall_pnl": None, "estimated_charges": None,
            "approx_pnl_after_charges": None, "charges_captured_at": None,
            "error": None,
        }
        self._account_snapshot_at = 0.0
        saved_charges = self.store.load_runtime_settings(
            "global", strategy_id="GLOBAL_CHARGES") or {}
        today = datetime.now(IST).date().isoformat()
        saved_amount = saved_charges.get("estimated_charges")
        self._estimated_charges = (
            float(saved_amount)
            if (saved_charges.get("trading_date") == today
                and isinstance(saved_amount, (int, float))
                and not isinstance(saved_amount, bool)
                and math.isfinite(float(saved_amount)))
            else None)
        self._charges_trading_date = today
        self._charges_captured_at = (
            saved_charges.get("captured_at")
            if self._estimated_charges is not None else None)
        self._charges_source = str(saved_charges.get("source") or "NOT_CHECKED")
        self._charges_checked_at = 0.0

        spot = Instrument(
            settings.nifty_security_id, settings.nifty_exchange_segment,
            settings.nifty_instrument_type, "NIFTY")
        self.spot = spot
        self.bank_nifty = Instrument("25", settings.nifty_exchange_segment,
                                     settings.nifty_instrument_type, "BANK NIFTY")
        sensex_spot = self.sensex_existing_worker.spot
        initial_indices = (spot, self.bank_nifty, sensex_spot)
        self._subscribed_instruments = {
            instrument.security_id: instrument for instrument in initial_indices}
        self.market_feed.set_instruments(list(initial_indices))
        from .manual_positions import ManualPositions
        self.manual_positions = ManualPositions(
            self.rest, self.live_broker, self.store,
            lambda: [w.position for w in self._all_workers()
                     if w.mode == 'live' and w.position is not None
                     and getattr(w.position, 'execution_broker', 'dhan') == 'dhan'],
            self._on_new_instruments, initial_indices)
        self.manual_positions.account_snapshot_provider = self.live_broker.account_snapshot
        from .governance import Governance
        self.governance = Governance(self)
        self.governance.apply()


    # Compatibility properties
    @property
    def runtime_lots(self) -> int:
        return self.existing_worker.runtime_lots

    @property
    def runtime_max_loss_per_trade(self) -> float:
        return self.existing_worker.runtime_max_loss_per_trade

    @property
    def runtime_target_points(self) -> float:
        return self.existing_worker.runtime_target_points

    @property
    def manual_paused(self) -> bool:
        return self.existing_worker.manual_paused

    @property
    def contracts(self) -> dict[Side, Instrument]:
        return self.existing_worker.contracts

    @property
    def expiry(self) -> date | None:
        return self.existing_worker.expiry

    def _restore_selected_modes(self) -> None:
        saved = self.store.load_runtime_settings('system', 'SELECTED_STRATEGY_MODES') or {}
        for worker in self._all_workers():
            mode = saved.get(worker.strategy_id)
            if mode in {'live', 'paper'} and worker.mode != mode:
                worker.set_mode(mode)

    def _restore_live_modes_for_open_positions(self, trading_date: date) -> None:
        """Select live mode when today's saved live state owns an open trade."""
        for worker in self._all_workers():
            saved = self.store.load_day(trading_date, "live", worker.strategy_id)
            if saved.get("position") is None or worker.mode == "live":
                continue
            worker.set_mode("live")
            LOG.warning("[%s] Restoring live mode for saved open position",
                        worker.strategy_id)

    def _check_can_enter_before_prepare(self, requesting_strategy_id: str,
                                        side: Side) -> tuple[bool, str]:
        """The entry gate for built-in Quick Scalp's 09:16 fast path (see _handle_tick)."""
        return self.check_can_enter(requesting_strategy_id, side, qs_fast_path=True)

    def _qs_fast_path_feed_ok(self) -> bool:
        """Before the 09:16 prepare finishes, the bot-wide feed flags stay unsafe until the
        backfill that follows it. Quick Scalp's own prepare already loaded its candles from
        Dhan, so it may trade on a connected feed. Its worker still waits out a reconnect
        (entry_resume_at), and every other gate below still applies."""
        return (not getattr(self, "prepared", False)
                and bool(getattr(getattr(self, "market_feed", None), "connected", False)))

    def check_can_enter(self, requesting_strategy_id: str, side: Side, *,
                        qs_fast_path: bool = False) -> tuple[bool, str]:
        """Cross-strategy validation: global risk and directional conflicts."""
        if getattr(self, "operational_halted", False):
            return False, "OPERATIONAL_HALT_ACTIVE"
        expiry = self._token_expiry_iso()
        if expiry and datetime.fromisoformat(expiry) <= datetime.now(IST):
            return False, 'DHAN_TOKEN_EXPIRED'
        if requesting_strategy_id in getattr(self, "_restart_paused_strategy_ids", set()):
            return False, "PAUSED_AFTER_RESTART"
        if requesting_strategy_id in getattr(self, "_parked_builtins", set()):
            return False, "BUILTIN_PARKED"
        if ((not getattr(self, "feed_safe", True) or getattr(self, "needs_backfill", False))
                and not (qs_fast_path and self._qs_fast_path_feed_ok())):
            return False, "FEED_RECOVERY_OR_STALE_DATA"
        # An entry is a market order priced off the tick: never act on one that waited in the
        # queue longer than FRESH_TICK_SECONDS (the policy may set a lower limit, not a higher one).
        lag_limit = min(float(getattr(getattr(self, 'governance', None), 'policy', {}).get('consumer_lag_limit_seconds', 10)),
                        tick_age.FRESH_TICK_SECONDS)
        if getattr(self, '_consumer_lag_seconds', 0) > lag_limit:
            return False, 'MARKET_EVENT_CONSUMER_BEHIND'
        if self._strategy_data_degraded(requesting_strategy_id):
            return False, 'DATA_DEGRADED_REQUIRED_INSTRUMENT_STALE'
        workers = self._all_workers()
        requesting_worker = next(
            (worker for worker in workers if worker.strategy_id == requesting_strategy_id), None)
        requesting_mode = getattr(requesting_worker, "mode", self.settings.mode)
        zone_block = self._no_trade_zone_block(requesting_strategy_id, requesting_worker)
        if zone_block:
            return False, zone_block
        if requesting_mode == 'live' and self.store.has_unknown_execution(requesting_strategy_id):
            return False, 'PREVIOUS_ORDER_OUTCOME_UNCONFIRMED'
        funds_retry = getattr(requesting_worker, 'funds_retry_pending', None)
        if requesting_mode == 'live' and callable(funds_retry) and funds_retry():
            # The last signal found the balance short (no order sent): wait for the next minute.
            return False, 'FUNDS_SHORT_RETRY_NEXT_MINUTE'
        if (requesting_worker is not None
                and hasattr(requesting_worker, 'pause_after_alternating_losses')
                and requesting_worker.pause_after_alternating_losses()):
            return False, 'ALTERNATING_LOSS_PAUSED'
        same_mode_workers = tuple(
            worker for worker in workers if getattr(worker, "mode", self.settings.mode) == requesting_mode)

        live_broker = (getattr(requesting_worker, "broker", None)
                       if requesting_worker is not None else None)
        if (requesting_mode == "live" and live_broker is not None
                and hasattr(live_broker, "entry_snapshot")):
            try:
                snapshot = live_broker.entry_snapshot()
            except BrokerError as exc:
                LOG.warning("Entry deferred: %s", exc)
                return False, "ENTRY_SAFETY_SNAPSHOT_STALE"
            broker_quantities: dict[tuple[str, str], int] = {}
            for row in snapshot["positions"]:
                key = (str(row.get("securityId")), str(row.get("productType", "")).upper())
                broker_quantities[key] = int(float(row.get("netQty") or 0))
            for worker in same_mode_workers:
                position = worker.position
                if (position is None
                        or getattr(position, "execution_broker", "dhan")
                        != getattr(requesting_worker, "execution_broker", "dhan")):
                    continue
                local = position.remaining_quantity if position.remaining_quantity is not None else position.quantity
                if broker_quantities.get((position.security_id, position.product_type.upper()), 0) < local:
                    worker.last_reconcile = 0.0
                    return False, "POSITION_RECONCILIATION_PENDING"
            # The same flat-account profit rule now uses the sub-second entry
            # snapshot instead of making a blocking account request here.
            if (getattr(requesting_worker, "execution_broker", "dhan") == "dhan"
                    and not any(int(float(row.get("netQty") or 0)) != 0
                                for row in snapshot["positions"])):
                charges = getattr(self, "_estimated_charges", None)
                if charges is not None:
                    overall = sum(self._number(row, "realizedProfit", "realizedPnl")
                                  + self._number(row, "unrealizedProfit", "unrealizedPnl")
                                  for row in snapshot["positions"])
                    limit = getattr(self, 'closed_profit_halt_rupees', DEFAULT_PROFIT_HALT_RUPEES)
                    if limit is not None and overall - charges > limit:
                        self._emergency_halt(reason=f'Profit halt: after-charges P&L Rs{overall - charges:,.0f} '
                                                    f'above Rs{limit:,.0f}')
                        return False, "AFTER_CHARGES_PROFIT_HALT"

        # The overall daily loss gate applies only to real-money entries.
        if (requesting_mode == "live"
                and self.settings.global_max_daily_loss_rupees is not None):
            total_pnl = sum(worker.realized_pnl for worker in same_mode_workers)
            if total_pnl <= -abs(self.settings.global_max_daily_loss_rupees):
                LOG.warning("[GLOBAL:%s] Daily loss limit reached (₹%.2f <= -₹%.2f)",
                            requesting_mode.upper(), total_pnl,
                            self.settings.global_max_daily_loss_rupees)
                self.store.event("WARNING", "GLOBAL_DAILY_LOSS_LIMIT_REACHED",
                                 total_pnl=total_pnl,
                                 limit=self.settings.global_max_daily_loss_rupees,
                                 execution_mode=requesting_mode,
                                 strategy_id="GLOBAL")
                return False, "GLOBAL_DAILY_LOSS_LIMIT_REACHED"

        # 2. Opposite direction policy
        from .deployments import is_deployment_id
        requesting_is_deployment = is_deployment_id(requesting_strategy_id)
        for other_worker in same_mode_workers:
            if other_worker.strategy_id == requesting_strategy_id:
                continue
            # Paper deployments are independent experiments: they neither block
            # nor are blocked by the cross-strategy direction policy.
            if requesting_is_deployment or is_deployment_id(other_worker.strategy_id):
                continue
            other_pos = other_worker.position
            if other_pos is None:
                continue
            if other_pos.side != side:
                if not self.settings.allow_opposite_strategy_positions:
                    return False, f"OPPOSITE_STRATEGY_POSITION_OPEN ({other_worker.strategy_id} holds {other_pos.side})"
            else:
                if not self.settings.allow_parallel_strategy_positions:
                    return False, f"PARALLEL_STRATEGY_POSITIONS_DISALLOWED ({other_worker.strategy_id} holds {other_pos.side})"

        return True, "OK"

    def control(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Marshal dashboard and API commands onto the trading event-loop thread."""
        response: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        try:
            self.control_events.put((action, payload, response), timeout=1)
            return response.get(timeout=20)
        except queue.Full:
            return {"ok": False, "status_code": 503, "error": "trading event queue is busy"}
        except queue.Empty:
            return {"ok": False, "status_code": 504, "error": "trading engine did not answer in time"}

    def trade_autopsy(self, trade_id: str) -> dict[str, Any]:
        """How far one trade's option and its index ran (dashboard trade details).

        Runs on a web-server thread. The traded contract is rebuilt from the trade
        row, so a contract that is no longer subscribed still works, and its 1m
        candles come from the paced history service (``pending`` until loaded).
        """
        from .trade_autopsy import compute
        trade = self.store.trade(str(trade_id))
        if not trade:
            return {"ok": False, "status_code": 404, "error": "Trade not found"}
        rest = getattr(self, "rest", None)
        if rest is None:
            return {"ok": False, "status_code": 503, "error": "Candle history is unavailable"}
        sid = str(trade.get("security_id"))
        sensex = str(trade.get("strategy_id", "")).startswith("SENSEX_")
        known = getattr(self, "_subscribed_instruments", {}).get(sid)
        option = Instrument(sid, getattr(known, "exchange_segment", "BSE_FNO" if sensex else "NSE_FNO"),
                            "OPTIDX", str(trade.get("symbol") or sid))
        index = Instrument("51" if sensex else "13", "IDX_I", "INDEX", "SENSEX" if sensex else "NIFTY")
        now = datetime.now(IST)
        try:
            entered = datetime.fromisoformat(str(trade.get("entry_time")))
        except ValueError:
            return {"ok": False, "status_code": 422, "error": "Trade has no valid entry time"}
        entered = entered if entered.tzinfo else entered.replace(tzinfo=IST)
        start = datetime.combine(entered.date(), MARKET_OPEN, IST)
        try:
            exited = datetime.fromisoformat(str(trade.get("exit_time"))) if trade.get("exit_time") else None
        except ValueError:
            exited = None
        if exited is not None and exited.tzinfo is None:
            exited = exited.replace(tzinfo=IST)
        close = datetime.combine((exited or entered).date(), time(15, 30), IST)
        end = min(now, max(close, (exited or now) + timedelta(minutes=1)))
        try:
            option_bars = list(rest.cached_intraday(option, start, end))
            index_bars = list(rest.cached_intraday(index, start, end))
        except DhanApiError as exc:
            return {"ok": False, "status_code": 202, "pending": True, "error": str(exc)}
        open_trade = str(trade.get("status", "")).upper() == "OPEN"
        if open_trade:
            builder = getattr(self, "builder", None)
            for bars, key in ((option_bars, sid), (index_bars, index.security_id)):
                running = builder.running(key) if builder is not None else None
                if running is not None and (not bars or running.timestamp > bars[-1].timestamp):
                    bars.append(running)
        last = getattr(self, "latest_prices", {}).get(sid) if open_trade else None
        return compute(trade, option_bars, index_bars, now=now, last_price=last)

    CHART_TIMEFRAMES = (1, 3, 5, 15)

    @staticmethod
    def _chart_aggregate(bars: list[Candle], tf: int) -> list[Candle]:
        if tf == 3:
            return aggregate_1m_to_3m(bars)
        if tf == 5:
            return aggregate_1m_to_5m(bars)
        if tf == 15:
            return aggregate_1m_to_15m(bars)
        return bars

    def candles(self, security_id: str, tf: int = 1,
                st: tuple[int, float] | None = None,
                st_tfs: tuple[int, ...] = ()) -> dict[str, Any]:
        """Today's candles for the dashboard charts.

        Runs on a web-server thread and never touches the trading queue. It reads
        the history service (no HTTP in the caller; refreshes happen on its own
        paced thread) and appends the forming 1m bar from the live builder.
        Times are shifted +5:30 so Lightweight Charts, which labels in UTC, shows IST.

        With ``st=(period, multiplier)`` the payload also carries that Supertrend for
        today's bars, computed over the same 7-day warm-up the strategies use, so the
        chart line matches the bot's values. Until the warm-up is cached the candles
        are returned without it (``st_pending``). ``st_tfs`` adds the same Supertrend
        on other timeframes (``st_multi``), from the one history read, for the strike popup.
        """
        sid = str(security_id)
        if tf not in self.CHART_TIMEFRAMES:
            return {"ok": False, "status_code": 422, "error": "tf must be 1, 3, 5 or 15"}
        try:
            st_tfs = tuple(sorted({int(x) for x in st_tfs or ()}))
        except (TypeError, ValueError):
            st_tfs = (0,)
        if any(x not in self.CHART_TIMEFRAMES for x in st_tfs):
            return {"ok": False, "status_code": 422, "error": "st_tfs must be from 1, 3, 5, 15"}
        if st is not None:
            try:
                period, multiplier = int(st[0]), float(st[1])
            except (TypeError, ValueError, IndexError):
                return {"ok": False, "status_code": 422, "error": "st must be period,multiplier"}
            if not (2 <= period <= 100 and 0.1 <= multiplier <= 10 and math.isfinite(multiplier)):
                return {"ok": False, "status_code": 422, "error": "Supertrend period 2-100, multiplier 0.1-10"}
            st = (period, multiplier)
            return self._candles_with_supertrend(sid, tf, st, st_tfs)
        instrument = getattr(self, "_subscribed_instruments", {}).get(sid)
        if instrument is None:
            return {"ok": False, "status_code": 404, "error": "Instrument is not subscribed yet"}
        rest = getattr(self, "rest", None)
        if rest is None or getattr(rest, "_history_service", None) is None:
            return {"ok": False, "status_code": 503, "error": "Candle history is unavailable"}
        lock = self.__dict__.setdefault("_candle_lock", threading.Lock())
        cache = self.__dict__.setdefault("_candle_cache", {})
        mono = time_module.monotonic()
        with lock:
            hit = cache.get((sid, tf))
            if hit and mono - hit[0] < 2.0:
                return hit[1]
        now = datetime.now(IST)
        try:
            bars = list(rest.cached_intraday(
                instrument, datetime.combine(now.date(), MARKET_OPEN, IST), now))
        except DhanApiError as exc:
            return {"ok": False, "status_code": 202, "pending": True, "error": str(exc)}
        running = self.builder.running(sid)
        if running is not None and (not bars or running.timestamp > bars[-1].timestamp):
            bars.append(running)
        bars = self._chart_aggregate(bars, tf)
        payload = {"ok": True, "security_id": sid, "symbol": instrument.symbol, "tf": tf,
                   "candles": [{"time": int(bar.timestamp.timestamp()) + 19800,
                                "open": bar.open, "high": bar.high, "low": bar.low,
                                "close": bar.close, "volume": bar.volume} for bar in bars]}
        with lock:
            cache[(sid, tf)] = (mono, payload)
            if len(cache) > 64:
                cache.clear()
        return payload

    def _check_quick_scalp_st_exits(self, now: datetime) -> None:
        """Quick Scalp ST(21,1) 3m/5m reversal exits (opt-in), on the 250 ms timer."""
        for worker in self._all_workers():
            if not getattr(worker, "is_s1", False) or getattr(worker, "position", None) is None:
                continue
            try:
                worker.check_st_exits(now, self._completed_st_reading)
            except Exception as exc:
                LOG.warning("[%s] Supertrend exit check skipped: %s",
                            getattr(worker, "strategy_id", "?"), exc)

    def _completed_st_reading(self, sid: str, tf: int, now: datetime) -> dict[str, Any] | None:
        """Close and ST(21,1) of the last fully completed ``tf``-minute candle.

        Built from the finalized 1m history cache (7-day warm-up, like the
        strategies) and never waits for HTTP: None until every minute of that
        candle is in the cache. Cached per candle.
        """
        instrument = getattr(self, "_subscribed_instruments", {}).get(str(sid))
        rest = getattr(self, "rest", None)
        if instrument is None or rest is None or getattr(rest, "_history_service", None) is None:
            return None
        day_open = datetime.combine(now.date(), MARKET_OPEN, IST)
        minute = now.replace(second=0, microsecond=0)
        elapsed = int((minute - day_open).total_seconds() // 60)
        if elapsed < tf:
            return None
        bucket_end = day_open + timedelta(minutes=(elapsed // tf) * tf)
        bucket_start = bucket_end - timedelta(minutes=tf)
        cache = self.__dict__.setdefault("_st_reading_cache", {})
        key = (str(sid), tf, bucket_start)
        if key in cache:
            return cache[key]
        try:
            bars = [bar for bar in rest.cached_intraday(instrument, day_open - timedelta(days=7), now)
                    if bar.timestamp < bucket_end]
        except DhanApiError:
            return None
        if not bars or bars[-1].timestamp < bucket_end - timedelta(minutes=1):
            return None                      # the candle's last minute is not final yet
        grouped = aggregate_1m_to_3m(bars) if tf == 3 else aggregate_1m_to_5m(bars) if tf == 5 else bars
        if not grouped or grouped[-1].timestamp != bucket_start:
            return None
        from .indicators import calculate_supertrend
        reading = calculate_supertrend(grouped, 21, 1.0)
        result = {"bucket_start": bucket_start, "close": grouped[-1].close,
                  "value": reading.supertrend, "trend": reading.trend}
        if len(cache) > 256:
            cache.clear()
        cache[key] = result
        return result

    def _candles_with_supertrend(self, sid: str, tf: int, st: tuple[int, float],
                                 st_tfs: tuple[int, ...] = ()) -> dict[str, Any]:
        from .indicators import supertrend_series
        instrument = getattr(self, "_subscribed_instruments", {}).get(sid)
        if instrument is None:
            return {"ok": False, "status_code": 404, "error": "Instrument is not subscribed yet"}
        rest = getattr(self, "rest", None)
        if rest is None or getattr(rest, "_history_service", None) is None:
            return {"ok": False, "status_code": 503, "error": "Candle history is unavailable"}
        lock = self.__dict__.setdefault("_candle_lock", threading.Lock())
        cache = self.__dict__.setdefault("_candle_cache", {})
        mono = time_module.monotonic()
        key = (sid, tf, st, st_tfs)
        with lock:
            hit = cache.get(key)
            if hit and mono - hit[0] < 2.0:
                return hit[1]
        now = datetime.now(IST)
        day_open = datetime.combine(now.date(), MARKET_OPEN, IST)
        try:
            # Same warm-up window as the strategies' indicator history.
            bars = list(rest.cached_intraday(instrument, day_open - timedelta(days=7), now))
        except DhanApiError:
            plain = self.candles(sid, tf)       # today's chart now; the line follows once cached
            if plain.get("ok"):
                plain = dict(plain, st_pending=True,
                             st={"period": st[0], "multiplier": st[1]})
            return plain
        running = self.builder.running(sid)
        if running is not None and (not bars or running.timestamp > bars[-1].timestamp):
            bars.append(running)
        minutes = bars
        bars = self._chart_aggregate(minutes, tf)
        series = supertrend_series(bars, st[0], st[1])
        candles, line = [], []
        closed_value = closed_trend = None
        for bar, (value, trend) in zip(bars, series):
            if bar.timestamp < day_open:
                continue
            stamp = int(bar.timestamp.timestamp()) + 19800
            candles.append({"time": stamp, "open": bar.open, "high": bar.high, "low": bar.low,
                            "close": bar.close, "volume": bar.volume})
            if value is not None and trend in ("UP", "DOWN"):
                line.append({"time": stamp, "value": round(value, 2), "trend": trend})
                if bar.timestamp + timedelta(minutes=tf) <= now:
                    closed_value, closed_trend = round(value, 2), trend
        last = line[-1] if line else None
        payload = {"ok": True, "security_id": sid, "symbol": instrument.symbol, "tf": tf,
                   "candles": candles, "supertrend": line,
                   "st": {"period": st[0], "multiplier": st[1],
                          "value": last["value"] if last else None,
                          "trend": last["trend"] if last else None,
                          "closed_value": closed_value, "closed_trend": closed_trend}}
        if st_tfs:
            payload["st_multi"] = {
                str(other): self._supertrend_summary(self._chart_aggregate(minutes, other), other,
                                                     st, day_open, now)
                for other in st_tfs}
        with lock:
            cache[key] = (mono, payload)
            if len(cache) > 64:
                cache.clear()
        return payload

    @staticmethod
    def _supertrend_summary(bars: list[Candle], tf: int, st: tuple[int, float],
                            day_open: datetime, now: datetime) -> dict[str, Any]:
        """One timeframe's Supertrend for the chart legend and its optional line.

        ``series`` holds today's points plus the last one before the open, so a
        higher timeframe has a value from 09:15. ``closed_*`` is the last candle
        that has fully closed, which is what the exits act on.
        """
        from .indicators import supertrend_series
        out: list[dict[str, Any]] = []
        before = None
        closed_value = closed_trend = None
        for bar, (value, trend) in zip(bars, supertrend_series(bars, st[0], st[1])):
            if value is None or trend not in ("UP", "DOWN"):
                continue
            point = {"time": int(bar.timestamp.timestamp()) + 19800, "value": round(value, 2), "trend": trend}
            if bar.timestamp < day_open:
                before = point
            else:
                out.append(point)
            if bar.timestamp + timedelta(minutes=tf) <= now:
                closed_value, closed_trend = point["value"], trend
        last = out[-1] if out else before
        return {"tf": tf, "period": st[0], "multiplier": st[1],
                "series": ([before] if before else []) + out,
                "value": last["value"] if last else None, "trend": last["trend"] if last else None,
                "closed_value": closed_value, "closed_trend": closed_trend}

    @property
    def deployments(self):
        """Runtime paper deployments (created lazily so bare test bots work)."""
        manager = self.__dict__.get('_deployments')
        if manager is None:
            from .deployments import DeploymentManager
            manager = self._deployments = DeploymentManager(self)
        return manager

    @property
    def _st_arm_active(self) -> bool:
        """N4 runs unless disabled; a restored open position keeps it managed."""
        worker = getattr(self, 'nifty_st_arm_worker', None)
        return (bool(getattr(getattr(self, 'settings', None), 'nifty_st_arm_enabled', True))
                or getattr(worker, 'position', None) is not None)

    @property
    def _sensex_st_active(self) -> bool:
        """S2 runs unless disabled; a restored open position keeps it managed."""
        worker = getattr(self, 'sensex_index_consensus_worker', None)
        return (bool(getattr(getattr(self, 'settings', None), 'sensex_st_enabled', True))
                or getattr(worker, 'position', None) is not None)

    def _all_workers(self) -> tuple[Any, ...]:
        workers = [
            getattr(self, "existing_worker", None),
            getattr(self, "ma_worker", None),
            getattr(self, "index_consensus_worker", None),
            getattr(self, "nifty_st_arm_worker", None),
            *getattr(self, "sensex_workers", ()),
            *(getattr(self, "deployments", None).workers()
              if getattr(self, "deployments", None) is not None else ()),
        ]
        return tuple(worker for worker in workers if worker is not None)

    @staticmethod
    def _threshold_reached(value: float, threshold: float) -> bool:
        # P/L locks are trailing floors, not profit targets. They fire only
        # when running P/L falls back to (or through) the chosen level.
        return value <= threshold

    def _save_worker_state(self, worker: Any) -> None:
        if (worker in (self.existing_worker, self.sensex_existing_worker)
                or isinstance(worker, ExistingStrategyWorker)):
            worker.persist_runtime()
        if getattr(worker, "trading_date", None) is not None:
            worker.save_day()

    def _pause_all_after_restart(self, *, record_event: bool = True) -> None:
        """Require an explicit mode choice before entries resume after boot."""
        for worker in self._all_workers():
            worker.manual_paused = True
            strategy = getattr(worker, "strategy", None)
            if strategy is not None and hasattr(strategy, "manual_paused"):
                strategy.manual_paused = True
            self._save_worker_state(worker)
        if record_event:
            self.store.event("WARNING", "STARTUP_ENTRIES_PAUSED", strategy_id="GLOBAL")

    def _enforce_restart_pause_flags(self) -> None:
        """Keep restored/prepared state from bypassing the startup entry gate."""
        paused_ids = getattr(self, "_restart_paused_strategy_ids", set())
        for worker in self._all_workers():
            if worker.strategy_id not in paused_ids:
                continue
            worker.manual_paused = True
            strategy = getattr(worker, "strategy", None)
            if strategy is not None and hasattr(strategy, "manual_paused"):
                strategy.manual_paused = True

    def _clear_restart_pause(self, worker: Any) -> None:
        getattr(self, "_restart_paused_strategy_ids", set()).discard(worker.strategy_id)

    def _set_worker_mode_preserving_pause(self, worker: Any, mode: str) -> None:
        paused = worker.manual_paused
        worker.set_mode(mode)
        if paused:
            worker.manual_paused = True
            strategy = getattr(worker, "strategy", None)
            if strategy is not None and hasattr(strategy, "manual_paused"):
                strategy.manual_paused = True
            self._save_worker_state(worker)

    def _close_worker(self, worker: Any, reason: str) -> bool:
        position = worker.position
        if position is None:
            return True
        price = position.last_price or position.entry_price
        if (worker in (self.existing_worker, self.sensex_existing_worker)
                or isinstance(worker, ExistingStrategyWorker)):
            worker.close(reason, price, datetime.now(IST))
        else:
            worker.close(reason, price)
        return worker.position is None

    def _algo_running_pnl(self) -> float:
        from .deployments import is_deployment_id
        # Paper deployments must never feed the live global P/L lock; live
        # deployments trade real money and always do.
        workers = self._all_workers()
        return sum(float(worker.realized_pnl)
                   + (worker.position.unrealized_pnl if worker.position else 0.0)
                   for worker in workers
                   if not is_deployment_id(worker.strategy_id)
                   or getattr(worker, "mode", "paper") == "live"
                   ) + self._retired_live_pnl({worker.strategy_id for worker in workers})

    def _retired_live_pnl(self, active_ids: set[str]) -> float:
        """Today's booked live P/L of deployments that are no longer running.

        Retiring a deployment removes its worker, not its money: on 8 Dec 2026 retiring one with
        +Rs11,271 booked made the daily P/L lock see Rs315 instead of ~Rs12,000 and fire.
        """
        from .deployments import is_deployment_id
        today = getattr(self, "trading_date", None) or datetime.now(IST).date()
        key = (str(today), frozenset(active_ids))
        cache = getattr(self, "_retired_pnl_cache", None)
        if cache is None or cache[0] != key:          # a retired deployment is flat: its total is final
            booked = self.store.live_pnl_by_strategy(today)
            cache = (key, sum(pnl for sid, pnl in booked.items()
                              if is_deployment_id(sid) and sid not in active_ids))
            self._retired_pnl_cache = cache
        return cache[1]

    def _persist_global_policy(self) -> None:
        values = {
            "allow_parallel_strategy_positions": self.settings.allow_parallel_strategy_positions,
            "allow_opposite_strategy_positions": self.settings.allow_opposite_strategy_positions,
            "global_max_daily_loss_rupees": self.settings.global_max_daily_loss_rupees,
            "global_pnl_lock": getattr(self, "global_pnl_lock", None),
            "global_pnl_lock_triggered": getattr(
                self, "global_pnl_lock_triggered", False),
            "operational_halted": getattr(self, "operational_halted", False),
            "halt_reason": getattr(self, "halt_reason", None),
            "halted_at": getattr(self, "halted_at", None),
            "closed_profit_halt_rupees": getattr(self, "closed_profit_halt_rupees",
                                                 DEFAULT_PROFIT_HALT_RUPEES),
            "trailing_floor_activate_rupees": getattr(self, "trailing_floor_activate_rupees",
                                                      DEFAULT_TRAILING_FLOOR_ACTIVATE_RUPEES),
            "trailing_floor_keep_pct": getattr(self, "trailing_floor_keep_pct",
                                               DEFAULT_TRAILING_FLOOR_KEEP_PCT),
            "trailing_floor_date": getattr(self, "trailing_floor_date", None),
            "trailing_floor_peak": getattr(self, "trailing_floor_peak", None),
            "trailing_floor_triggered": getattr(self, "trailing_floor_triggered", False),
            "no_trade_zones": getattr(self, "no_trade_zones", {}),
        }
        self.store.save_runtime_settings("global", values, strategy_id="GLOBAL")

    def _strategy_index(self, strategy_id: str, worker: Any = None) -> str:
        name = str(getattr(getattr(worker, "settings", None), "index_name", "") or "").upper()
        if name in NO_TRADE_ZONE_INDICES:
            return name
        return "SENSEX" if str(strategy_id).startswith("SENSEX") else "NIFTY"

    def _index_price(self, index: str) -> float | None:
        sid = (getattr(self.settings, "sensex_security_id", "51") if index == "SENSEX"
               else self.settings.nifty_security_id)
        price = getattr(self, "latest_prices", {}).get(str(sid))
        try:
            return float(price) if price is not None else None
        except (TypeError, ValueError):
            return None

    def _no_trade_zone_block(self, strategy_id: str, worker: Any = None) -> str | None:
        """The reason an entry is refused by a manual no-trade zone, or None."""
        index = self._strategy_index(strategy_id, worker)
        zones = getattr(self, "no_trade_zones", {}).get(index) or []
        if not zones:
            return None
        price = self._index_price(index)
        if price is None:
            return f"NO_TRADE_ZONE_{index}_PRICE_UNKNOWN"
        for low, high in zones:
            if low <= price <= high:
                return f"NO_TRADE_ZONE_{index}_{low:g}-{high:g}"
        return None

    def _no_trade_zones_status(self) -> dict[str, Any]:
        out = {}
        for index in NO_TRADE_ZONE_INDICES:
            zones = getattr(self, "no_trade_zones", {}).get(index) or []
            price = self._index_price(index)
            inside = next(([low, high] for low, high in zones
                           if price is not None and low <= price <= high), None)
            out[index] = {"zones": zones, "price": price, "inside": inside}
        return out

    def _enforce_pnl_locks(self) -> None:
        for worker in self._all_workers():
            position = worker.position
            if position is None:
                continue
            plan = position.exit_plan or {}
            target = plan.get("pnl_target_rupees")
            if (isinstance(target, (int, float)) and not isinstance(target, bool)
                    and not plan.get("pnl_target_triggered")
                    and position.unrealized_pnl >= float(target)):
                # Consume before submitting so a rejected/uncertain broker exit
                # is not resubmitted on every timer cycle.
                plan["pnl_target_triggered"] = True
                self._save_worker_state(worker)
                self.store.event("INFO", "POSITION_PNL_TARGET_TRIGGERED",
                                 strategy_id=worker.strategy_id,
                                 trade_id=position.trade_id,
                                 pnl=position.unrealized_pnl,
                                 threshold=float(target))
                self._close_worker(worker, "Position Profit P/L Target")
                if worker.position is None:
                    continue
            raw = (position.exit_plan or {}).get("pnl_lock_rupees")
            if not isinstance(raw, (int, float)) or isinstance(raw, bool):
                continue
            threshold = float(raw)
            if self._threshold_reached(position.unrealized_pnl, threshold):
                self.store.event("WARNING", "POSITION_PNL_LOCK_TRIGGERED",
                                 strategy_id=worker.strategy_id,
                                 trade_id=position.trade_id,
                                 pnl=position.unrealized_pnl, threshold=threshold)
                self._close_worker(worker, "Position P/L Lock")

        if self.global_pnl_lock is None or self.global_pnl_lock_triggered:
            return
        running = self._algo_running_pnl()
        if not self._threshold_reached(running, self.global_pnl_lock):
            return
        self.global_pnl_lock_triggered = True
        self._persist_global_policy()
        self.store.event("CRITICAL", "GLOBAL_PNL_LOCK_TRIGGERED",
                         strategy_id="GLOBAL", pnl=running,
                         threshold=self.global_pnl_lock)
        for worker in self._all_workers():
            worker.manual_paused = True
            if worker in (self.vwma_worker, self.sensex_vwma_worker):
                worker.strategy.manual_paused = True
            self._save_worker_state(worker)
            self._close_worker(worker, "Global Daily P/L Lock")

    def _live_running_pnl(self) -> float:
        """Today's live algo P&L before charges: booked live trades plus open live positions.

        Paper strategies and paper deployments never count. Booked P&L comes from the
        trade records and is re-read whenever the set of open live positions (or their
        remaining quantity) changes, so a closing trade moves from open to booked P&L
        in the same timer cycle instead of briefly vanishing from the total.
        """
        today = getattr(self, "trading_date", None) or datetime.now(IST).date()
        open_pnl, open_key = 0.0, []
        for worker in self._all_workers():
            position = getattr(worker, "position", None)
            if position is None or getattr(worker, "mode", "paper") != "live":
                continue
            open_pnl += float(position.unrealized_pnl)
            open_key.append(f"{worker.strategy_id}|{position.trade_id}|{position.remaining_quantity}")
        key = (str(today), tuple(sorted(open_key)))
        now = time_module.monotonic()
        cache = getattr(self, "_live_booked_cache", None)
        if cache is None or cache[0] != key or now - cache[1] > 5:
            booked = float(self.store.pnl_by_mode(today)["live"]["realized_pnl"])
            cache = (key, now, booked)
            self._live_booked_cache = cache
        return cache[2] + open_pnl

    def _trailing_floor_level(self) -> float | None:
        """The floor in rupees once armed today, else None."""
        activate = getattr(self, "trailing_floor_activate_rupees", None)
        peak = getattr(self, "trailing_floor_peak", None)
        if activate is None or peak is None or peak < activate:
            return None
        return peak * getattr(self, "trailing_floor_keep_pct", DEFAULT_TRAILING_FLOOR_KEEP_PCT) / 100.0

    def _roll_trailing_floor_day(self) -> None:
        today = (getattr(self, "trading_date", None) or datetime.now(IST).date()).isoformat()
        if getattr(self, "trailing_floor_date", None) != today:
            self.trailing_floor_date = today
            self.trailing_floor_peak = None
            self._trailing_floor_saved_peak = None
            self.trailing_floor_triggered = False
            self._persist_global_policy()

    def _enforce_trailing_profit_floor(self) -> None:
        """Exit and pause the live strategies when live P&L gives back too much of the day's peak."""
        activate = getattr(self, "trailing_floor_activate_rupees", None)
        if activate is None:
            return
        self._roll_trailing_floor_day()
        if self.trailing_floor_triggered:
            return
        running = self._live_running_pnl()
        if not math.isfinite(running):
            return
        if self.trailing_floor_peak is None or running > self.trailing_floor_peak:
            self.trailing_floor_peak = running
            saved = getattr(self, "_trailing_floor_saved_peak", None)
            newly_armed = running >= activate and (saved is None or saved < activate)
            if newly_armed or (running >= activate
                               and running - saved >= TRAILING_FLOOR_PEAK_SAVE_STEP):
                if newly_armed:
                    self.store.event("WARNING", "TRAILING_PROFIT_FLOOR_ARMED", strategy_id="GLOBAL",
                                     pnl=running, activate=activate,
                                     floor=self._trailing_floor_level())
                self._trailing_floor_saved_peak = running
                self._persist_global_policy()
        floor = self._trailing_floor_level()
        if floor is None or running > floor:
            return
        self.trailing_floor_triggered = True
        self._persist_global_policy()
        self.store.event("CRITICAL", "TRAILING_PROFIT_FLOOR_TRIGGERED", strategy_id="GLOBAL",
                         pnl=running, peak=self.trailing_floor_peak, floor=floor,
                         keep_pct=self.trailing_floor_keep_pct, activate=activate)
        for worker in self._all_workers():
            if getattr(worker, "mode", "paper") != "live":
                continue
            worker.manual_paused = True
            strategy = getattr(worker, "strategy", None)
            if strategy is not None and hasattr(strategy, "manual_paused"):
                strategy.manual_paused = True
            self._save_worker_state(worker)
            if worker.position is not None:
                self._close_worker(worker, "Trailing Profit Floor")

    def _trailing_floor_status(self) -> dict[str, Any]:
        activate = getattr(self, "trailing_floor_activate_rupees", None)
        try:
            live_pnl = self._live_running_pnl()
        except Exception:
            live_pnl = None
        today = (getattr(self, "trading_date", None) or datetime.now(IST).date()).isoformat()
        current = getattr(self, "trailing_floor_date", None) == today
        floor = self._trailing_floor_level() if current else None
        return {
            "activate_rupees": activate,
            "keep_pct": getattr(self, "trailing_floor_keep_pct", DEFAULT_TRAILING_FLOOR_KEEP_PCT),
            "peak": getattr(self, "trailing_floor_peak", None) if current else None,
            "floor": floor,
            "armed": floor is not None,
            "triggered": bool(getattr(self, "trailing_floor_triggered", False)) and current,
            "live_pnl": live_pnl,
        }

    @staticmethod
    def _number(row: dict[str, Any], *names: str) -> float:
        for name in names:
            value = row.get(name)
            if value not in (None, ""):
                try:
                    return float(value)
                except (TypeError, ValueError):
                    pass
        return 0.0

    def _dhan_account_snapshot(self, *, force_refresh: bool = False, client=None) -> dict[str, Any]:
        if getattr(self, '_snapshot_only', False) and client is None:
            snapshot = dict(self._account_snapshot)
            if time_module.monotonic() - self._account_snapshot_at > 30:
                snapshot['error'] = 'Account snapshot is refreshing'
            return snapshot
        rest = client or self.rest
        now = time_module.monotonic()
        if not force_refresh and now - self._account_snapshot_at < 10:
            return dict(self._account_snapshot)
        self._account_snapshot_at = now
        try:
            funds = rest.fund_limits()
            positions = rest.positions()
            overall = sum(self._number(row, "realizedProfit", "realizedPnl")
                          + self._number(row, "unrealizedProfit", "unrealizedPnl")
                          for row in positions)
            utilized = self._number(funds, "utilizedAmount")
            has_open_positions = any(abs(self._number(
                row, "netQty", "netQuantity", "netPositionQuantity")) > 0
                for row in positions)
            timestamp = datetime.now(IST)
            today = timestamp.date().isoformat()
            if self._charges_trading_date != today:
                self._charges_trading_date = today
                self._estimated_charges = None
                self._charges_captured_at = None
                self._charges_source = "NOT_CHECKED"
                self._charges_checked_at = 0.0
            # utilizedAmount is margin/fund utilization, never trading charges.
            # Dhan's trade-history statement exposes the exact charge components.
            # Statements can lag intraday and are comparatively expensive.
            # Refresh them at most once every five minutes; a statement/rate-limit
            # failure must never suppress otherwise valid funds and position P/L.
            if now - self._charges_checked_at >= 300:
                self._charges_checked_at = now
                try:
                    rows = []
                    for page in range(100):
                        batch = rest.trade_history(
                            timestamp.date(), timestamp.date(), page)
                        rows.extend(batch)
                        if not batch:
                            break
                    charge_fields = ('sebiTax', 'stt', 'brokerageCharges', 'serviceTax',
                                     'exchangeTransactionCharges', 'stampDuty')
                    if rows:
                        captured = sum(max(0.0, self._number(row, field))
                                       for row in rows for field in charge_fields)
                        self._charges_source = 'DHAN_TRADE_HISTORY'
                    else:
                        orders = rest.orders()
                        traded_today = any(
                            str(row.get('orderStatus', '')).upper() == 'TRADED'
                            and str(row.get('exchangeTime') or row.get('createTime') or '').startswith(today)
                            for row in orders)
                        if traded_today:
                            captured = self._estimate_intraday_option_charges(
                                rest.trade_book())
                            self._charges_source = ('ESTIMATED_DHAN_TRADE_BOOK'
                                                    if captured is not None
                                                    else 'PENDING_DHAN_TRADE_HISTORY')
                        else:
                            captured = 0.0
                            self._charges_source = 'NO_TRADES'
                    if (captured is None or self._estimated_charges is None
                            or abs(captured - self._estimated_charges) >= 0.01):
                        self._estimated_charges = captured
                        self._charges_captured_at = timestamp.isoformat()
                        self.store.save_runtime_settings("global", {
                            "trading_date": today,
                            "estimated_charges": captured,
                            "captured_at": self._charges_captured_at,
                            "source": self._charges_source,
                        }, strategy_id="GLOBAL_CHARGES")
                except DhanApiError as exc:
                    self._charges_source = 'DHAN_TRADE_HISTORY_ERROR'
                    LOG.warning("Dhan charge statement refresh deferred: %s", exc)
            if not has_open_positions and not self._account_traded_today(rest, today, now):
                # Before today's first fill Dhan can still list the previous
                # session's closed positions (19 Nov's +9,085.75 showed up on
                # 20 Nov). Flat with nothing traded today, today's P/L is zero.
                overall = 0.0
            charges = self._estimated_charges
            self._account_snapshot = {
                "available": self._number(
                    funds, "availabelBalance", "availableBalance"),
                "utilized": utilized,
                "withdrawable": self._number(funds, "withdrawableBalance"),
                "sod_limit": self._number(funds, "sodLimit"),
                "receivable": self._number(
                    funds, "receiveableAmount", "receivableAmount"),
                "collateral": self._number(funds, "collateralAmount"),
                "blocked_payout": self._number(funds, "blockedPayoutAmount"),
                "overall_pnl": overall,
                "estimated_charges": charges,
                "approx_pnl_after_charges": (
                    overall - charges if charges is not None else None),
                "charges_captured_at": self._charges_captured_at,
                "charges_source": self._charges_source,
                "has_open_positions": has_open_positions,
                "error": None,
            }
        except DhanApiError as exc:
            self._account_snapshot["error"] = str(exc)
        return dict(self._account_snapshot)

    def _account_traded_today(self, rest, today: str, now: float) -> bool:
        """Whether any Dhan order has traded today (sticky once seen).

        A charge statement or trade book for today already proves it. Otherwise
        the order book is read at most every 15 s; if it cannot be read, Dhan's
        position P/L is kept as before.
        """
        if getattr(self, '_charges_source', None) in {
                'DHAN_TRADE_HISTORY', 'ESTIMATED_DHAN_TRADE_BOOK', 'PENDING_DHAN_TRADE_HISTORY'}:
            return True
        if getattr(self, '_traded_today_date', None) != today:
            self._traded_today_date, self._traded_today = today, False
            self._traded_today_checked = float('-inf')
        if self._traded_today:
            return True
        if now - self._traded_today_checked < 15:
            return False
        self._traded_today_checked = now
        try:
            orders = rest.orders()
        except Exception:
            return True
        self._traded_today = any(
            str(row.get('orderStatus', '')).upper() in {'TRADED', 'PART_TRADED'}
            and str(row.get('exchangeTime') or row.get('createTime') or '').startswith(today)
            for row in orders or [])
        return self._traded_today

    @classmethod
    def _estimate_intraday_option_charges(cls, trades: list[dict[str, Any]]) -> float | None:
        """Estimate option charges until Dhan's exact statement is populated."""
        def is_option(row):
            option_type = str(row.get('drvOptionType') or '').upper()
            symbol = str(row.get('tradingSymbol') or row.get('customSymbol') or '').upper()
            segment = str(row.get('exchangeSegment') or '').upper()
            return (option_type in {'CALL', 'PUT'}
                    or (segment in {'NSE_FNO', 'BSE_FNO'}
                        and (symbol.endswith('-CE') or symbol.endswith('-PE'))))

        option_rows = [row for row in trades if is_option(row)]
        if not option_rows or len(option_rows) != len(trades):
            return None
        buy_turnover = sell_turnover = exchange = sebi = 0.0
        order_ids: set[str] = set()
        trade_ids: set[tuple] = set()
        for row in option_rows:
            trade_id = (str(row.get('exchangeTradeId') or ''),)
            if not trade_id[0]:
                trade_id = tuple(str(row.get(name) or '') for name in (
                    'orderId', 'transactionType', 'tradedQuantity', 'tradedPrice', 'exchangeTime'))
            if trade_id in trade_ids:
                continue
            trade_ids.add(trade_id)
            quantity = cls._number(row, 'tradedQuantity', 'filledQty', 'quantity')
            price = cls._number(row, 'tradedPrice', 'averageTradedPrice', 'price')
            if quantity <= 0 or price <= 0:
                return None
            value = quantity * price
            side = str(row.get('transactionType') or '').upper()
            if side == 'BUY':
                buy_turnover += value
            elif side == 'SELL':
                sell_turnover += value
            else:
                return None
            segment = str(row.get('exchangeSegment') or '').upper()
            # Published exchange option rates vary by venue. Exact statement
            # charges supersede this estimate as soon as Dhan returns them.
            exchange += value * (0.0003503 if segment == 'NSE_FNO' else 0.000325)
            sebi += value * 0.000001
            order_ids.add(str(row.get('orderId') or row.get('exchangeOrderId') or id(row)))
        brokerage = 20.0 * len(order_ids)
        stt = sell_turnover * 0.001
        stamp = buy_turnover * 0.00003
        gst = 0.18 * (brokerage + exchange + sebi)
        return round(brokerage + stt + stamp + exchange + sebi + gst, 2)

    @staticmethod
    def _dashboard_dhan_account(account: dict[str, Any], algo_pnl: float,
                                manual_pnl: float) -> dict[str, Any]:
        """Use the dashboard's complete tracked live ledger for displayed Dhan P/L."""
        result = dict(account)
        result["broker_reported_pnl"] = result.get("overall_pnl")
        combined = float(algo_pnl) + float(manual_pnl)
        result["overall_pnl"] = combined
        charges = result.get("estimated_charges")
        result["approx_pnl_after_charges"] = (
            combined - float(charges) if charges is not None else None)
        return result

    def _enforce_closed_profit_halt(self, *, before_entry: bool = False) -> bool:
        """Halt above the profit-halt threshold (net account profit), only once live exposure is flat."""
        if getattr(self, 'operational_halted', False):
            return True
        limit = getattr(self, 'closed_profit_halt_rupees', DEFAULT_PROFIT_HALT_RUPEES)
        if limit is None:
            return False
        if not hasattr(self, '_account_snapshot_at'):
            return False
        if any(worker.position is not None and worker.mode == 'live'
               for worker in self._all_workers()):
            return False
        account = self._dhan_account_snapshot(force_refresh=before_entry)
        net = account.get('approx_pnl_after_charges')
        if (account.get('error') or account.get('has_open_positions') is not False
                or not isinstance(net, (int, float)) or isinstance(net, bool)
                or not math.isfinite(net) or net <= limit):
            return False
        self.store.event('CRITICAL', 'CLOSED_PROFIT_KILL_SWITCH',
                         strategy_id='GLOBAL', threshold=limit,
                         approx_pnl_after_charges=net,
                         estimated_charges=account.get('estimated_charges'))
        self._emergency_halt(reason=f'Profit halt: after-charges P&L Rs{net:,.0f} above Rs{limit:,.0f}')
        return True

    def _enqueue(self, kind: str, value: Any) -> None:
        if getattr(self, "operational_halted", False):
            return
        try:
            self.events.put_nowait((kind, value, time_module.monotonic()))
        except queue.Full:
            self.feed_safe = False
            self.needs_backfill = self.prepared
            now = time_module.monotonic()
            if now - getattr(self, '_last_queue_full_log', float('-inf')) >= 5:
                self._last_queue_full_log = now
                self.store.event("ERROR", "EVENT_QUEUE_FULL", kind=kind, strategy_id="GLOBAL")

    def _on_order_update(self, update: dict[str, Any]) -> None:
        # Wake the live broker directly on the feed thread. The event-loop copy
        # still performs persistence/reconciliation bookkeeping.
        self.live_broker.observe_order_update(update)
        self._enqueue("order", update)

    def _start_entry_snapshot_refresh(self) -> None:
        if (getattr(self, "credentials_ready", False) and not self.operational_halted
                and hasattr(self.live_broker, "start_entry_snapshot_refresh")):
            self.live_broker.start_entry_snapshot_refresh(self.entry_guard_rest)
            self._start_account_refresh()

    def _start_account_refresh(self):
        thread = getattr(self, '_account_refresh_thread', None)
        if thread is not None and thread.is_alive() and not self._account_refresh_stop.is_set():
            return
        stop = threading.Event()
        self._account_refresh_stop = stop
        def refresh():
            client = DhanRestClient(self.settings.client_id, self.settings.access_token,
                                    self.settings.api_base_url, min(self.settings.request_timeout, 5))
            while not stop.is_set():
                client.access_token = self.rest.access_token
                try:
                    self._dhan_account_snapshot(force_refresh=True, client=client)
                except Exception as exc:
                    LOG.warning('Account refresh deferred: %s', exc)
                stop.wait(10)
        self._account_refresh_thread = threading.Thread(target=refresh, name='account-reporting', daemon=True)
        self._account_refresh_thread.start()

    def _stop_entry_snapshot_refresh(self) -> None:
        signal = getattr(self, '_account_refresh_stop', None)
        if signal is not None:
            signal.set()
        stop = getattr(self.live_broker, "stop_entry_snapshot_refresh", None)
        if stop is not None:
            stop()

    def _ensure_order_feed_started(self) -> None:
        client_id = getattr(self.settings, "client_id", None)
        access_token = getattr(self.settings, "access_token", None)
        order_feed_url = getattr(self.settings, "order_feed_url", None)
        if self.order_feed is None and client_id and access_token and order_feed_url:
            self.order_feed = DhanOrderFeed(
                client_id, access_token, order_feed_url,
                self._on_order_update)
            if not self.stop_requested.is_set() and not self.operational_halted:
                self.order_feed.start()

    def _token_path(self) -> Path:
        return self.settings.state_database.parent / "dhan_access_token"

    def _persist_access_token(self, token: str) -> None:
        path = self._token_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(token + "\n", encoding="utf-8")
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        temporary.replace(path)

    def _maybe_renew_token(self, now: datetime) -> None:
        """Renew the Dhan Web token before it expires (token_renewal has the schedule).

        RenewToken revokes the current token, so the new one is written to disk
        before it is applied; a failed apply is retried with the same token.
        """
        future = getattr(self, '_token_renewal_future', None)
        state = getattr(self, '_token_renewal_state', None)
        if state is None:
            return                                   # partially built bot (tests)
        if future is not None:
            if not future.done():
                return
            self._token_renewal_future = None
            try:
                token = future.result()
            except Exception as exc:
                self._token_renewal_failed(str(exc), now)
                return
            self._persist_access_token(token)
            self._renewed_token_pending = token
        pending = self._renewed_token_pending
        if pending is not None:
            mono = time_module.monotonic()
            retry_at = getattr(self, '_renewed_token_retry_at', None)
            if retry_at is not None and mono < retry_at:
                return
            self._renewed_token_retry_at = mono + 30
            result = self._update_access_token(pending, source='renewal')
            if result.get('ok'):
                self._renewed_token_pending = self._renewed_token_retry_at = None
                requested = state.pop('requested_by', None)
                state.update(last_renewed_at=now.isoformat(), last_error=None)
                self._token_fail_notified_at = None
                self.store.event('INFO', 'DHAN_ACCESS_TOKEN_RENEWED', strategy_id='GLOBAL',
                                 token_validity=result.get('token_validity'))
                self._notify_token(
                    'Dhan token renewed',
                    f"New token valid until {result.get('token_validity') or 'unknown'}"
                    + (f" (renewal requested from {requested})" if requested else "")
                    + '. Saved and applied; the feeds reconnect by themselves. No action needed.')
            else:
                self._token_renewal_failed('renewed token could not be applied yet: '
                                           + str(result.get('error')), now)
            return
        if not getattr(self, 'credentials_ready', False):
            return
        expiry = self._token_expiry_iso()
        if not token_renewal.renewal_due(now, datetime.fromisoformat(expiry) if expiry else None):
            return
        mono = time_module.monotonic()
        last = self._token_renewal_attempted
        if last is not None and mono - last < token_renewal.RETRY_SECONDS:
            return
        self._token_renewal_attempted = mono
        self._token_renewal_future = self._token_executor.submit(
            token_renewal.renew_access_token, self.settings.client_id,
            self.settings.access_token, self.settings.api_base_url,
            float(getattr(self.settings, 'request_timeout', 10) or 10))

    def _token_renewal_failed(self, error: str, now: datetime | None = None) -> None:
        self._token_renewal_state['last_error'] = error
        self._token_renewal_state.pop('requested_by', None)
        expiry = self._token_expiry_iso()
        self.store.event('WARNING', 'DHAN_TOKEN_RENEW_FAILED', strategy_id='GLOBAL', error=error,
                         token_expires_at=expiry)
        # The bot retries every 10 min; tell the operator on the first failure, then at most
        # hourly, and every time once under an hour is left.
        mono = time_module.monotonic()
        last = getattr(self, '_token_fail_notified_at', None)
        left = None
        if expiry:
            try:
                left = datetime.fromisoformat(expiry) - (now or datetime.now(IST))
            except ValueError:
                left = None
        if last is None or mono - last >= 3600 or (left is not None and left <= timedelta(hours=1)):
            self._token_fail_notified_at = mono
            self._notify_token(
                'Dhan token renewal failed',
                f'{error}. The token expires {expiry or "soon"}; the bot retries every 10 min. '
                'Send /renewtoken to retry now, /token for status, or update the token '
                '(dashboard or the update script) and send /reloadtoken.')

    def _notify_token(self, title: str, detail: str) -> None:
        """Token notices go out even when routine alerts are muted: a lapsed token stops everything."""
        telegram = getattr(self, 'telegram', None)
        if telegram is None:
            return
        notify = getattr(telegram, 'notify_token', None) or getattr(telegram, 'notify_alert', None)
        if notify is not None:
            notify(title, detail)

    def _token_status(self) -> dict[str, Any]:
        expiry = self._token_expiry_iso()
        remaining = None
        if expiry:
            try:
                remaining = int((datetime.fromisoformat(expiry) - datetime.now(IST)).total_seconds() // 60)
            except ValueError:
                remaining = None
        state = dict(getattr(self, '_token_renewal_state', None) or {})
        future = getattr(self, '_token_renewal_future', None)
        path = self._token_path()
        saved_at = None
        try:
            saved_at = datetime.fromtimestamp(path.stat().st_mtime, IST).isoformat()
        except OSError:
            pass
        return {"ok": True, "credentials_ready": bool(getattr(self, 'credentials_ready', False)),
                "token_expires_at": expiry, "minutes_left": remaining,
                "last_renewed_at": state.get('last_renewed_at'), "last_error": state.get('last_error'),
                "renewal_running": bool(future is not None and not future.done()),
                "renewed_token_pending": getattr(self, '_renewed_token_pending', None) is not None,
                "token_file_saved_at": saved_at,
                "operational_halted": bool(getattr(self, 'operational_halted', False))}

    def _renew_token_now(self, confirm: bool = False, requested_by: str = 'Telegram',
                         now: datetime | None = None) -> dict[str, Any]:
        """Start a renewal now (Telegram /renewtoken). The result arrives as a token notice."""
        if not self.settings.access_token:
            return {"ok": False, "status_code": 409, "error": "No Dhan access token is configured"}
        future = getattr(self, '_token_renewal_future', None)
        if future is not None and not future.done():
            return {"ok": True, "message": "A renewal is already running; the result follows shortly."}
        if getattr(self, '_renewed_token_pending', None) is not None:
            return {"ok": False, "status_code": 409,
                    "error": "A renewed token is saved and waiting to be applied (retried every 30 s). "
                             "Send /reloadtoken to apply it now."}
        expiry = self._token_expiry_iso()
        now = now or datetime.now(IST)
        if expiry:
            try:
                if datetime.fromisoformat(expiry) <= now:
                    return {"ok": False, "status_code": 409,
                            "error": f"The token expired at {expiry}; Dhan cannot renew an expired token. "
                                     "Generate a new one, update it (dashboard or the update script), "
                                     "then send /reloadtoken."}
            except ValueError:
                pass
        if not getattr(self, 'credentials_ready', False):
            return {"ok": False, "status_code": 409,
                    "error": "Dhan is rejecting the current token, so it cannot be renewed. Update the "
                             "token (dashboard or the update script), then send /reloadtoken."}
        if token_renewal.SESSION_START <= now.time() < token_renewal.SESSION_END and not confirm:
            return {"ok": False, "status_code": 409, "needs_confirm": True,
                    "error": "Market hours: a renewal reconnects both feeds and holds new entries until "
                             "the backfill completes (open positions keep their broker stops). "
                             "Send /renewtoken confirm to go ahead."}
        self._token_renewal_attempted = time_module.monotonic()
        self._token_renewal_state['requested_by'] = requested_by
        self._token_renewal_future = self._token_executor.submit(
            token_renewal.renew_access_token, self.settings.client_id,
            self.settings.access_token, self.settings.api_base_url,
            float(getattr(self.settings, 'request_timeout', 10) or 10))
        self.store.event('INFO', 'DHAN_TOKEN_RENEW_REQUESTED', strategy_id='GLOBAL', source=requested_by)
        return {"ok": True, "message": "Renewal started. A message with the result follows in a few seconds."}

    def _saved_token(self) -> str | None:
        try:
            token = self._token_path().read_text(encoding='utf-8').strip()
        except OSError:
            return None
        return token if len(token) >= 20 and not any(ch.isspace() for ch in token) else None

    def _reload_access_token(self, force: bool = False) -> dict[str, Any]:
        """Re-initialize Dhan credentials (Telegram /reloadtoken).

        Uses the saved token file when it holds a different token (the update script and
        renewals write it); otherwise re-validates the current token and reconnects.
        """
        saved = self._saved_token()
        current = str(self.settings.access_token or '')
        if saved and saved != current:
            result = self._update_access_token(saved, source='telegram-reload')
            if result.get('ok'):
                self._token_renewal_state.update(last_error=None)
                self._renewed_token_pending = None
                result['message'] = 'Saved token verified and applied; the feeds are reconnecting.'
            return result
        if getattr(self, 'credentials_ready', False) and not force:
            status = self._token_status()
            return {"ok": True, "message": "The current token is already working; nothing to reload. "
                                           "Send /reloadtoken force to re-validate and reconnect anyway.",
                    "token_validity": getattr(self, '_token_validity', None),
                    "token_expires_at": status.get('token_expires_at')}
        result = self._reset_dhan_connections()
        if result.get('ok'):
            self._token_renewal_state.update(last_error=None)
        return result

    def _maybe_restore_credentials(self, now: datetime) -> None:
        """While Dhan rejects the token, re-check the saved token every 5 minutes off-thread."""
        if getattr(self, '_token_renewal_state', None) is None or getattr(self, 'credentials_ready', True):
            self._credential_restore_future = None
            return
        if getattr(self, 'operational_halted', False):
            return
        future = getattr(self, '_credential_restore_future', None)
        if future is not None:
            if not future.done():
                return
            self._credential_restore_future = None
            try:
                token, profile = future.result()
            except Exception as exc:
                mono = time_module.monotonic()
                last = getattr(self, '_credential_fail_notified_at', None)
                if last is None or mono - last >= 3600:
                    self._credential_fail_notified_at = mono
                    self._notify_token('Dhan token still rejected',
                                       f'{exc}. The bot re-checks the saved token every 5 min. Update the '
                                       'token (dashboard or the update script), then send /reloadtoken.')
                return
            self._apply_access_token(token, profile, source='auto-restore')
            self._credential_fail_notified_at = None
            self._notify_token('Dhan credentials restored',
                               f"The saved token is valid until {profile.get('tokenValidity') or 'unknown'}; "
                               'feeds are reconnecting. Strategies keep their paused or running state.')
            return
        mono = time_module.monotonic()
        last = getattr(self, '_credential_restore_attempted', None)
        if last is not None and mono - last < 300:
            return
        self._credential_restore_attempted = mono
        candidates = [t for t in dict.fromkeys([self._saved_token(), str(self.settings.access_token or '')]) if t]
        if not candidates:
            return
        self._credential_restore_future = self._token_executor.submit(
            self._validate_tokens, list(candidates))

    def _validate_tokens(self, tokens: list[str]) -> tuple[str, dict[str, Any]]:
        """Runs on the token executor: the first token Dhan accepts for this client id."""
        error: Exception | None = None
        for token in tokens:
            try:
                return token, self._validate_access_token(token)
            except (DhanApiError, BrokerError, ValueError) as exc:
                error = exc
        raise error or ValueError('no token to check')

    def _validate_access_token(self, token: str) -> dict[str, Any]:
        candidate = DhanRestClient(
            self.settings.client_id, token, self.settings.api_base_url,
            self.settings.request_timeout)
        profile = candidate.profile()
        if str(profile.get("dhanClientId", self.settings.client_id)) != self.settings.client_id:
            raise ValueError("The access token belongs to a different Dhan Client ID")
        return profile

    def _update_access_token(self, token: str, source: str = "dashboard") -> dict[str, Any]:
        token = token.strip()
        if len(token) < 20 or any(ch.isspace() for ch in token):
            return {"ok": False, "status_code": 422,
                    "error": "Enter a valid Dhan access token"}

        candidate = DhanRestClient(
            self.settings.client_id, token, self.settings.api_base_url,
            self.settings.request_timeout)
        try:
            profile = candidate.profile()
        except (DhanApiError, BrokerError) as exc:
            return {"ok": False, "status_code": 401,
                    "error": f"Dhan rejected the access token: {exc}"}
        if str(profile.get("dhanClientId", self.settings.client_id)) != self.settings.client_id:
            return {"ok": False, "status_code": 409,
                    "error": "The access token belongs to a different Dhan Client ID"}
        return self._apply_access_token(token, profile, source)

    def _apply_access_token(self, token: str, profile: dict[str, Any], source: str) -> dict[str, Any]:
        """Save and apply a token Dhan has already accepted (no network calls here)."""
        self._persist_access_token(token)
        self._token_validity = profile.get("tokenValidity")
        self.rest.access_token = token
        if self.live_broker.execution_budget is not None:
            self.live_broker.execution_budget.client.access_token = token
        self._stop_entry_snapshot_refresh()
        self.entry_guard_rest = DhanRestClient(
            self.settings.client_id, token, self.settings.api_base_url,
            self.settings.request_timeout)
        object.__setattr__(self.settings, "access_token", token)
        self.market_feed.update_credentials(self.settings.client_id, token)
        self.credentials_ready = True
        self._start_entry_snapshot_refresh()
        if not self.operational_halted:
            self.rest.start_history_service()
        if not self.stop_requested.is_set() and not self.operational_halted:
            self.market_feed.start()
        if self.order_feed is not None:
            self.order_feed.update_credentials(self.settings.client_id, token)
            if not self.stop_requested.is_set() and not self.operational_halted:
                self.order_feed.start()
        self.feed_safe = False
        self.needs_backfill = self.prepared
        self.last_prepare_attempt = 0.0
        self.store.event("INFO", "DHAN_ACCESS_TOKEN_UPDATED", source=source,
                         strategy_id="GLOBAL")
        return {"ok": True, "message": "Access token verified and applied",
                "token_validity": profile.get("tokenValidity")}

    def _reset_dhan_connections(self) -> dict[str, Any]:
        """Revalidate the configured token, then reconnect both Dhan feeds."""
        if self.operational_halted:
            return {"ok": False, "status_code": 409,
                    "error": "Operational halt is active; resume monitoring first"}
        if not self.settings.access_token:
            return {"ok": False, "status_code": 409,
                    "error": "No Dhan access token is configured"}
        try:
            profile = self.rest.profile()
        except (DhanApiError, BrokerError) as exc:
            self.credentials_ready = False
            self.feed_safe = False
            return {"ok": False, "status_code": 401,
                    "error": f"Dhan credential validation failed: {exc}"}
        if str(profile.get("dhanClientId", self.settings.client_id)) != self.settings.client_id:
            return {"ok": False, "status_code": 409,
                    "error": "Configured token belongs to a different Dhan Client ID"}

        # Credential updates deliberately close the active sockets. Their existing
        # reconnect loops retain every selected instrument and resubscribe safely.
        self.market_feed.update_credentials(self.settings.client_id, self.settings.access_token)
        self.market_feed.start()
        if self.order_feed is not None:
            self.order_feed.update_credentials(self.settings.client_id, self.settings.access_token)
            self.order_feed.start()
        self.credentials_ready = True
        invalidate = getattr(self.live_broker, "invalidate_entry_snapshot", None)
        if invalidate is not None:
            invalidate()
        self._start_entry_snapshot_refresh()
        self.feed_safe = False
        self.needs_backfill = self.prepared
        self.last_prepare_attempt = 0.0
        self.store.event("INFO", "DHAN_CONNECTIONS_RESET", source="dashboard",
                         strategy_id="GLOBAL")
        return {"ok": True,
                "message": "Dhan credentials verified; market and order feeds are reconnecting",
                "token_validity": profile.get("tokenValidity")}

    def _emergency_halt(self, reason: str = 'Emergency Halt pressed') -> dict[str, Any]:
        """Stop engine inputs and alerts while leaving the dashboard available."""
        self.operational_halted = True
        self.halt_reason = reason
        self.halted_at = datetime.now(IST).isoformat(timespec='seconds')
        self._stop_entry_snapshot_refresh()
        manual = getattr(self, 'manual_positions', None)
        if manual is not None:
            manual.pause('Emergency Halt')
        self.feed_safe = False
        self.needs_backfill = True
        for worker in self._all_workers():
            worker.manual_paused = True
            strategy = getattr(worker, "strategy", None)
            if strategy is not None and hasattr(strategy, "manual_paused"):
                strategy.manual_paused = True
            worker.set_phase("HALTED", "Operational halt; manual recovery required")
            self._save_worker_state(worker)
        self._restart_paused_strategy_ids.update(w.strategy_id for w in self._all_workers())
        self._persist_global_policy()
        self.telegram.set_muted(True, discard_pending=True)
        if self.order_feed is not None:
            self.order_feed.stop()
        self.market_feed.stop()
        service = getattr(self.rest, '_history_service', None)
        if service is not None:
            service.stop()
        self.store.event("CRITICAL", "OPERATIONAL_HALT", source="dashboard", reason=reason,
                         strategy_id="GLOBAL")
        return {"ok": True,
                "message": "Bot halted: entries, feeds and Telegram alerts stopped; dashboard remains available"}

    def _resume_monitoring(self) -> dict[str, Any]:
        governance = getattr(self, 'governance', None)
        if governance is not None and governance.maintenance_running():
            return dict(ok=False, status_code=409, error='Wait for database maintenance to finish before resuming monitoring')
        try:
            self.rest.profile()
        except (DhanApiError, BrokerError) as exc:
            return {"ok": False, "status_code": 401,
                    "error": f"Dhan credential validation failed: {exc}"}
        self.operational_halted = False
        self.halt_reason = self.halted_at = None
        start_history = getattr(self.rest, 'start_history_service', None)
        if start_history is not None:
            start_history()
        self.store.start_diagnostics()
        if hasattr(self, 'governance'):
            self.governance.apply()
        self.telegram.set_muted(False)
        self._persist_global_policy()
        self.market_feed.start()
        self._start_entry_snapshot_refresh()
        self._ensure_order_feed_started()
        if self.order_feed is not None:
            self.order_feed.start()
        self.feed_safe = False
        self.needs_backfill = True
        self.last_prepare_attempt = 0.0
        self.store.event("WARNING", "OPERATIONAL_MONITORING_RESUMED",
                         source="dashboard", strategy_id="GLOBAL")
        return {"ok": True,
                "message": "Monitoring and Telegram resumed; all strategies remain paused"}

    def _clear_bot_state(self, confirmation: str) -> dict[str, Any]:
        if confirmation != "CLEAR BOT STATE":
            return {"ok": False, "status_code": 422,
                    "error": "Type CLEAR BOT STATE exactly"}
        if not self.operational_halted:
            return {"ok": False, "status_code": 409,
                    "error": "Use Emergency Halt before clearing bot state"}
        try:
            positions = self.rest.positions()
            orders = self.rest.orders()
        except (DhanApiError, BrokerError) as exc:
            return {"ok": False, "status_code": 502,
                    "error": f"Cannot verify Dhan is flat: {exc}"}
        holdings = [row for row in positions if int(float(row.get("netQty") or 0)) != 0]
        nonterminal = [row for row in orders if str(row.get("orderStatus", "")).upper()
                       not in {"TRADED", "CANCELLED", "REJECTED", "EXPIRED"}]
        if holdings or nonterminal:
            return {"ok": False, "status_code": 409,
                    "error": (f"Dhan is not clear: {len(holdings)} open position(s), "
                              f"{len(nonterminal)} active order(s). Clear them manually first.")}
        result = self.store.backup_and_clear_transient_state()
        today = self.trading_date or datetime.now(IST).date()
        self.builder = MinuteCandleBuilder()
        self.three_minute_aggregator = ThreeMinuteCandleAggregator()
        self.prepared = False
        self._prepare_steps_done = None
        self.needs_backfill = True
        self.latest_prices.clear()
        self.tick_directions.clear()
        self.global_pnl_lock_triggered = False
        self.trailing_floor_triggered = False
        self.trailing_floor_peak = self._trailing_floor_saved_peak = None
        self._live_booked_cache = None
        for worker in self._all_workers():
            with worker.lock:
                worker.reset_day(today)
                if isinstance(worker, (ExistingStrategyWorker, VwmaStrategyWorker)):
                    worker.strategy.position = None
                else:
                    worker.position = None
                worker.closing = False
                worker.manual_paused = True
                worker._target_reentry = False
                worker.set_phase("HALTED", "State cleared; monitoring remains halted")
                self._save_worker_state(worker)
        self._restart_paused_strategy_ids.update(w.strategy_id for w in self._all_workers())
        self._persist_global_policy()
        self.store.event("WARNING", "MANUAL_RECOVERY_STATE_CLEAR_COMPLETE",
                         backup=result["backup"], strategy_id="GLOBAL")
        return {"ok": True, **result,
                "message": "Transient bot state cleared and backed up; monitoring remains halted"}

    def _restart_service_from_dashboard(self) -> dict[str, Any]:
        """Request the systemd-managed service restart itself after responding."""
        enabled = os.getenv("DASHBOARD_ALLOW_SERVICE_RESTART", "").strip().lower()
        if enabled not in {"1", "true", "yes", "on"}:
            return {"ok": False, "status_code": 403,
                    "error": "Dashboard service restart is disabled on this host"}
        open_positions = [worker.strategy_id for worker in self._all_workers()
                          if worker.position is not None]
        if open_positions:
            return {"ok": False, "status_code": 409,
                    "error": "Service restart is blocked while positions are open: "
                             + ", ".join(open_positions)}
        self.store.event("WARNING", "SERVICE_RESTART_REQUESTED", source="dashboard",
                         strategy_id="GLOBAL")
        # The control response is sent before the event loop observes this flag.
        # On Lightsail, systemd Restart=always starts a clean replacement process.
        self.request_stop()
        return {"ok": True, "message": "AWS service restart requested; dashboard will reconnect shortly"}

    def request_stop(self) -> None:
        self.stop_requested.set()

    def preflight(self) -> dict[str, Any]:
        profile = self.rest.profile()
        self._token_validity = profile.get("tokenValidity")
        if str(profile.get("dhanClientId", self.settings.client_id)) != self.settings.client_id:
            raise BrokerError("configured Dhan Client ID does not match the access token")
        result: dict[str, Any] = {
            "client_id": self.settings.client_id,
            "token_validity": profile.get("tokenValidity"),
            "data_plan": profile.get("dataPlan"),
            "active_segment": profile.get("activeSegment"),
            "mode": self.settings.mode,
            "existing_strategy_product_type": self.settings.existing_strategy_product_type,
            "vwma_enabled": self.settings.vwma_enabled,
            "vwma_product_type": self.settings.vwma_product_type,
        }
        dhan_live_required = any(
            worker.mode == "live" and getattr(worker, "execution_broker", "dhan") == "dhan"
            for worker in self._all_workers())
        if (self.settings.mode == "live" and dhan_live_required
                and not self.broker_selection.enabled):
            result.update(DhanLiveBroker(self.rest).preflight())
        return result

    def run(self) -> None:
        self._snapshot_only = True
        self.rest.start_history_service()
        self.store.start_diagnostics()
        self.governance.apply()
        if self.operational_halted:
            self.rest._history_service.stop()
        self.dashboard.start()
        self.telegram.start()
        self.credentials_ready = False
        try:
            preflight = self.preflight()
            LOG.info("[GLOBAL] preflight passed: %s", preflight)
            self.credentials_ready = True
        except (DhanApiError, BrokerError) as exc:
            LOG.error("[GLOBAL] preflight failed; dashboard remains available: %s", exc)
            for worker in self._all_workers():
                worker.set_phase("CREDENTIALS_REQUIRED", str(exc))
            self.store.event("ERROR", "PREFLIGHT_FAILED", error=str(exc),
                             strategy_id="GLOBAL")
            self._credential_fail_notified_at = time_module.monotonic()
            self._notify_token('Dhan token rejected at startup',
                               f'{exc}. Nothing trades until it is fixed. The bot re-checks the saved token '
                               'every 5 min; or update the token (dashboard or the update script) and send '
                               '/reloadtoken.')
        self.store.event("INFO", "BOT_START", mode=self.settings.mode,
                         strategy_id="GLOBAL")
        if self.credentials_ready and not self.operational_halted:
            self.market_feed.start()
            self._start_entry_snapshot_refresh()
        elif self.operational_halted:
            LOG.warning("[GLOBAL] operational halt active; feeds and alerts remain stopped")
        else:
            LOG.warning("[GLOBAL] market feed not started because Dhan credentials are invalid")
        if self.credentials_ready and self.order_feed and not self.operational_halted:
            self.order_feed.start()
        try:
            while not self.stop_requested.is_set():
                self._drain_controls()
                self._process_market_events()
                now_mono = time_module.monotonic()
                if now_mono - getattr(self, '_last_timer_run', float('-inf')) >= 0.25:
                    self._last_timer_run = now_mono
                    self._timer(datetime.now(IST))
                if now_mono - self._last_status_publish >= 1:
                    self._last_status_publish = now_mono
                    try:
                        self._published_status = deepcopy(self._build_status())
                    except Exception as exc:
                        LOG.warning('Status publication deferred: %s', exc)
        finally:
            self._shutdown()

    def _process_market_events(self):
        """Drain ticks in order without running maintenance after every packet."""
        deadline = time_module.monotonic() + 0.1
        processed = 0
        while processed < 256:
            try:
                item = self.events.get(timeout=0.05 if processed == 0 else 0)
                kind, value = item[:2]
                if len(item) > 2:
                    self._consumer_lag_seconds = max(0, time_module.monotonic() - item[2])
                tick_age.set_age(time_module.monotonic() - item[2] if len(item) > 2 else 0.0)
            except queue.Empty:
                break
            try:
                self._dispatch(kind, value)
            except Exception as exc:
                self.feed_safe = False
                self.needs_backfill = self.prepared
                self.store.event("ERROR", "EVENT_PROCESSING_FAILED", error=str(exc))
            processed += 1
            if time_module.monotonic() >= deadline:
                break
        return processed

    def _shutdown(self) -> None:
        self.feed_safe = False
        for worker in self._all_workers():
            pos = worker.position
            if pos is not None and datetime.now(IST).time() < MARKET_CLOSED:
                LOG.critical("[%s] service stopping with open position; broker protective SL remains active",
                             worker.strategy_id)
                self.store.event("CRITICAL", "STOP_WITH_OPEN_POSITION",
                                 trade_id=pos.trade_id,
                                 protective_order_id=pos.protective_order_id,
                                 strategy_id=worker.strategy_id)
                self.telegram.notify_alert(
                    f"Bot Shutdown with Open Position ({worker.strategy_id})",
                    f"Trade {pos.trade_id} is open. Check broker position and protective order {pos.protective_order_id or 'unknown'}.",
                    mode=worker.mode)

        if self.order_feed:
            self.order_feed.stop()
        self._stop_entry_snapshot_refresh()
        selection = getattr(self, "broker_selection", None)
        if selection is not None:
            selection.stop()
        self.market_feed.stop()
        service = getattr(self.rest, '_history_service', None)
        if service is not None:
            service.stop()
        for name in ('_history_executor', '_greeks_executor', '_token_executor'):
            executor = getattr(self, name, None)
            if executor is not None:
                executor.shutdown(wait=False, cancel_futures=True)
        self.telegram.stop()
        self.dashboard.stop()
        self.existing_worker.set_phase("STOPPED")
        self.ma_worker.set_phase("STOPPED")
        self.index_consensus_worker.set_phase("STOPPED")
        self.nifty_st_arm_worker.set_phase("STOPPED")
        for worker in self.sensex_workers:
            worker.set_phase("STOPPED")
        self.store.event("INFO", "BOT_STOP", strategy_id="GLOBAL")
        self.store.stop_diagnostics()
        governance = getattr(self, 'governance', None)
        if governance is not None:
            governance.executor.shutdown(wait=False, cancel_futures=True)
        budget = getattr(self.live_broker, 'execution_budget', None)
        if budget is not None:
            budget.executor.shutdown(wait=False, cancel_futures=True)

    def _dispatch(self, kind: str, value: Any) -> None:
        if self.operational_halted:
            return
        if kind == "tick":
            self._handle_tick(value)
        elif kind == "feed":
            state, detail = value
            if state == "CONNECTED":
                self.feed_safe = False
                self.needs_backfill = self.prepared
                self.entry_resume_at = next_minute(datetime.now(IST))
                self.existing_worker.entry_resume_at = self.entry_resume_at
                self.sensex_existing_worker.entry_resume_at = self.entry_resume_at
                for deployed in self.deployments.workers():
                    if isinstance(deployed, ExistingStrategyWorker):
                        deployed.entry_resume_at = self.entry_resume_at
                if self.prepared:
                    self.builder = MinuteCandleBuilder()
                    self.three_minute_aggregator = ThreeMinuteCandleAggregator()
            else:
                self.feed_safe = False
                if self.prepared:
                    self.needs_backfill = True
            self.store.event("INFO" if state == "CONNECTED" else "WARNING",
                             "MARKET_FEED_" + state, detail=detail, strategy_id="GLOBAL")
        elif kind == "order":
            if isinstance(value, dict):
                order = value.get("Data", value.get("data", value))
                if isinstance(order, dict):
                    order_id = order.get("orderId", order.get("OrderNo"))
                    status = order.get("orderStatus", order.get("Status"))
                    if order_id and status:
                        self.store.update_broker_orders(str(order_id), str(status),
                                                       order.get("omsErrorDescription"))
            for worker in self._all_workers():
                if worker.position is not None:
                    worker.last_reconcile = 0.0

    def _reconcile_position(self, strategy_id: str, trade_id: str, apply: bool) -> dict[str, Any]:
        """Dashboard Reconcile: check one live position against Dhan, and settle it when asked.

        No buy or sell is sent. Without ``apply`` it only reports what it would do."""
        worker = next((w for w in self._all_workers() if w.strategy_id == strategy_id), None)
        if worker is None:
            return {"ok": False, "status_code": 404, "error": "Unknown strategy"}
        with worker.lock:
            position = worker.position
            if worker.mode != "live" or position is None or position.trade_id != trade_id:
                return {"ok": False, "status_code": 409,
                        "error": "The displayed live trade changed; refresh before reconciling"}
            if getattr(position, "execution_broker", "dhan") != "dhan":
                return {"ok": False, "status_code": 422, "error": "Reconcile supports Dhan positions only"}
            mark = position.execution_pending
            try:
                reentries = [dict(row, quantity=int(row["lots"]) * worker._lot_size(position))
                             for row in self.store.reentry_intents_for_trade(trade_id)]
                outcome = worker.broker.manual_reconcile(
                    position, self.store.exit_intents_for_trade(trade_id), reentries, apply=apply)
            except Exception as exc:
                self.store.event("WARNING", "MANUAL_RECONCILE_REFUSED", strategy_id=strategy_id,
                                 trade_id=trade_id, apply=apply, error=str(exc))
                return {"ok": False, "status_code": 409, "error": str(exc)}
            result = outcome.pop("result", None)
            kind, quantity = outcome["action"], outcome["bot_quantity"]
            if kind == "book_exit":
                text = (f"Dhan shows all {quantity} sold at an average of Rs {outcome['exit_price']:.2f}, "
                        f"P/L Rs {result.pnl:,.2f} on this quantity before charges.")
                todo = " Record this exit and close the trade in the bot"
                if outcome["open_stops"]:
                    todo += f", and cancel {outcome['open_stops']} leftover SL order(s)"
                todo += "?"
                done = " The trade is now closed in the bot."
            else:
                text = f"Dhan and the bot both hold {quantity}, and no sell is unaccounted for."
                if position.hard_stop_price > 0 and outcome["stop_quantity"] != quantity:
                    text += f" WARNING: open SL orders in Dhan cover {outcome['stop_quantity']} of {quantity}."
                todo = (" Clear the block so the bot manages this position again? "
                        "Its exit rules can then sell at once.")
                done = " The block is cleared. Check the target and SL: a target that failed may not be retried."
            if apply and kind != "in_sync":
                if kind == "book_exit":
                    worker.finish_close(result)
                else:
                    self.store.settle_uncertain_exits(trade_id)
                    self._save_worker_state(worker)
                self.store.event("WARNING", "MANUAL_RECONCILE_APPLIED", strategy_id=strategy_id,
                                 trade_id=trade_id, cleared_mark=mark, **outcome)
            message = text + (" Nothing to settle." if kind == "in_sync" else done if apply else todo)
            return {"ok": True, "trade_id": trade_id, "can_apply": kind != "in_sync" and not apply,
                    "message": message, **outcome}

    def _exit_and_reset(self, strategy_id: str) -> dict[str, Any]:
        workers = [w for w in self._all_workers() if strategy_id == "ALL" or w.strategy_id == strategy_id]
        if not workers:
            return {"ok": False, "status_code": 404, "error": "Unknown strategy"}
        # Pause every selected strategy before touching the first order.
        for worker in workers:
            worker.manual_paused = True
            if hasattr(worker, "strategy") and hasattr(worker.strategy, "manual_paused"):
                worker.strategy.manual_paused = True
            self._save_worker_state(worker)
        completed, failures = [], []
        for worker in workers:
            with worker.lock:
                try:
                    pos = worker.position
                    if pos is not None:
                        corr = "RESET-" + uuid4().hex[:24]
                        intents = self.store.exit_intents_for_trade(pos.trade_id)
                        def record():
                            self.store.record_intent(corr, "RESET_EXIT", {"trade_id": pos.trade_id},
                                                     strategy_id=worker.strategy_id, product_type=pos.product_type,
                                                     execution_mode=worker.mode)
                        if worker.mode == "live":
                            reentries = [dict(row, quantity=int(row["lots"]) * worker._lot_size(pos))
                                         for row in self.store.reentry_intents_for_trade(pos.trade_id)]
                            result = worker.broker.reset_close(pos, corr, intents, before_submit=record,
                                                               booked_pnl=self.store.booked_trade_pnl(pos.trade_id),
                                                               reentries=reentries)
                        else:
                            record()
                            result = worker.broker.close(pos, "Manual Exit & Reset", pos.last_price or pos.entry_price, corr)
                        worker.finish_close(result)
                        self.store.update_order_intent(corr, "FILLED", broker_order_id=result.exit_fill.order_id)
                    if worker.position is not None:
                        raise BrokerError("Position is still open")
                    unresolved = self.store.open_trade_ids(worker.strategy_id)
                    if unresolved:
                        raise BrokerError("Persisted open trades require reconciliation: " + ", ".join(unresolved))
                    if worker.mode == "live":
                        worker.broker.verify_strategy_reset(self.store.strategy_order_references(worker.strategy_id))
                        # A missing local position must not hide an unmatched broker holding.
                        contracts = list(getattr(worker, "contracts", {}).values())
                        contracts += [getattr(worker, name, None) for name in ("call", "put")]
                        for instrument in contracts:
                            if instrument is not None:
                                worker.broker.assert_flat(instrument.security_id, worker.product_type)
                    strategy = getattr(worker, "strategy", None)
                    if strategy is not None:
                        strategy.day_locked = False
                        for leg in getattr(strategy, "legs", {}).values():
                            leg.pending = False
                            leg.used = False
                        if hasattr(strategy, "state"):
                            strategy.state = "MONITORING"
                        for name in ("armed_side", "armed_candle_time"):
                            if hasattr(strategy, name):
                                setattr(strategy, name, None)
                        if hasattr(strategy, "consecutive_losses"):
                            strategy.consecutive_losses = 0
                    elif hasattr(worker, "day_locked"):
                        worker.day_locked = False
                    worker.closing = False
                    worker._target_reentry = False
                    if hasattr(worker, "_consumed_setup_side"):
                        worker._consumed_setup_side = None
                    if hasattr(worker, "trailing_ma_mode"):
                        worker.trailing_ma_mode = None
                    worker.supertrend_trail = {"lots": 0, "target_exited": False, "seen_green": False}
                    worker.set_phase("PAUSED", "Exit & Reset complete; resume when ready")
                    self._save_worker_state(worker)
                    completed.append(worker.strategy_id)
                    self.store.event("WARNING", "MANUAL_EXIT_RESET", strategy_id=worker.strategy_id)
                except Exception as exc:
                    worker.set_phase("RESET_BLOCKED", str(exc))
                    self._save_worker_state(worker)
                    failures.append(f"{worker.strategy_id}: {exc}")
                    self.store.event("ERROR", "MANUAL_EXIT_RESET_FAILED", strategy_id=worker.strategy_id, error=str(exc))
        if failures:
            return {"ok": False, "status_code": 409, "completed": completed,
                    "error": "Reset incomplete; strategies remain paused. " + "; ".join(failures)}
        if strategy_id == "ALL" and hasattr(self, "global_pnl_lock_triggered"):
            self.global_pnl_lock_triggered = False
            self._persist_global_policy()
        return {"ok": True, "completed": completed,
                "message": "Exit & Reset complete. Strategies remain paused; history, P/L and trade counts retained."}

    def _drain_controls(self) -> None:
        while True:
            try:
                action, payload, response = self.control_events.get_nowait()
            except queue.Empty:
                return
            try:
                try:
                    before = self._exit_settings_snapshot()
                    paused_before = self._paused_snapshot()
                    result = self._handle_control(action, payload)
                    if result.get('ok', True) is not False:
                        self._record_exit_edits(before, action, payload)
                    self._record_pause_changes(paused_before, action, payload)
                    if result.get('ok'):
                        self.store.save_runtime_settings('system', {
                            worker.strategy_id: worker.mode for worker in self._all_workers()
                        }, 'SELECTED_STRATEGY_MODES')
                except Exception as exc:
                    LOG.exception("dashboard command failed: %s", action)
                    result = {"ok": False, "status_code": 500, "error": str(exc)}
                response.put_nowait(result)
            except queue.Full:
                continue

    def _handle_control(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if action == 'deployment_control':
            return self.deployments.handle(payload)
        if action == 'governance_settings':
            try:
                return self.governance.save(payload)
            except ValueError as exc:
                return dict(ok=False, status_code=422, error=str(exc))
        if action == 'governance_action':
            try:
                return self.governance.submit(str(payload.get('action', '')))
            except ValueError as exc:
                return dict(ok=False, status_code=409, error=str(exc))
        if action == 'governance_refresh_candles':
            now = datetime.now(IST)
            start = now.replace(hour=9, minute=15, second=0, microsecond=0) - timedelta(days=7)
            count = 0
            for instrument in self._subscribed_instruments.values():
                try:
                    self.rest.cached_intraday(instrument, start, now, require_current=True)
                except DhanApiError:
                    pass
                count += 1
            return dict(ok=True, message=f'Refresh requested for {count} instruments')
        if action == 'manual_position':
            manager = getattr(self, 'manual_positions', None)
            if manager is None or manager.broker is None:
                return {'ok': False, 'status_code': 503, 'error': 'Dhan live execution unavailable'}
            command = payload.get('action')
            recovery_actions = {'reconcile', 'clear_stale'}
            if getattr(self, 'operational_halted', False) and command not in recovery_actions:
                return {'ok': False, 'status_code': 409, 'error': 'Resume monitoring before managing manual exits'}
            if command not in recovery_actions and self.settings.live_confirmation != 'I_UNDERSTAND_REAL_ORDERS':
                return {'ok': False, 'status_code': 409, 'error': 'Live trading confirmation is not configured'}
            try:
                key, trade_id = str(payload.get('key', '')), str(payload.get('trade_id', ''))
                if command == 'configure':
                    return manager.configure(key, trade_id, payload.get('settings') or {})
                if command == 'exit':
                    return manager.sell(key, trade_id, payload.get('lots'))
                if command == 'add':
                    return manager.add(key, trade_id, payload.get('lots'))
                if command == 'reconcile':
                    return manager.reconcile(key, trade_id)
                if command == 'clear_stale':
                    return manager.clear_stale(key, trade_id)
                return {'ok': False, 'status_code': 422, 'error': 'Unknown manual position action'}
            except (ValueError, TypeError, BrokerError, DhanApiError) as exc:
                return {'ok': False, 'status_code': 409, 'error': str(exc)}

        if action == "transfer_position_ownership":
            strategy_id = str(payload.get("strategy_id", "")).strip()
            trade_id = str(payload.get("trade_id", "")).strip()
            destination = str(payload.get("destination", "")).strip().lower()
            worker = next((candidate for candidate in self._all_workers()
                           if candidate.strategy_id == strategy_id), None)
            manager = getattr(self, "manual_positions", None)
            if worker is None or manager is None:
                return {"ok": False, "status_code": 404,
                        "error": "Position owner is unavailable"}
            try:
                if destination == "manual":
                    position = worker.position
                    if (worker.mode != "live" or position is None
                            or position.trade_id != trade_id):
                        raise ValueError("The algo position changed; refresh before transfer")
                    if position.protective_order_id:
                        raise ValueError(
                            "Cancel or reconcile the broker protective order before transfer")
                    manager.adopt_algo_position(position)
                    with worker.lock:
                        strategy = getattr(worker, "strategy", None)
                        if strategy is not None and hasattr(strategy, "position"):
                            strategy.position = None
                        else:
                            worker.position = None
                        worker.manual_paused = True
                        worker.set_phase("PAUSED", "Position ownership transferred to Manual")
                        self._save_worker_state(worker)
                    manager.refresh(force=True)
                    return {"ok": True,
                            "message": "Ownership transferred to Manual; exits are display-only until saved"}
                if destination == "algo":
                    key = str(payload.get("key", ""))
                    if worker.position is not None:
                        raise ValueError("The destination strategy already owns a position")
                    if trade_id not in self.store.open_trade_ids(strategy_id):
                        raise ValueError("The original algo trade is no longer open")
                    position = manager.release_to_algo(key, trade_id, strategy_id)
                    with worker.lock:
                        if worker.mode != "live":
                            worker.set_mode("live")
                        strategy = getattr(worker, "strategy", None)
                        if strategy is not None and hasattr(strategy, "position"):
                            strategy.position = position
                        else:
                            worker.position = position
                        worker.manual_paused = True
                        worker.set_phase("MONITORING", "Position ownership returned from Manual")
                        self._save_worker_state(worker)
                    return {"ok": True,
                            "message": "Ownership returned to " + strategy_id}
                raise ValueError("Destination must be manual or algo")
            except (ValueError, TypeError, BrokerError, DhanApiError) as exc:
                return {"ok": False, "status_code": 409, "error": str(exc)}

        if action == "reconcile_position":
            return self._reconcile_position(str(payload.get("strategy_id", "")).strip(),
                                            str(payload.get("trade_id", "")).strip(),
                                            payload.get("apply") is True)

        if action == "clear_stale_position":
            strategy_id = str(payload.get("strategy_id", "")).strip()
            trade_id = str(payload.get("trade_id", "")).strip()
            if payload.get("confirmation") != "CLEAR STALE ORDER":
                return {"ok": False, "status_code": 422,
                        "error": "Type CLEAR STALE ORDER exactly"}
            worker = next((candidate for candidate in self._all_workers()
                           if candidate.strategy_id == strategy_id), None)
            if worker is None:
                return {"ok": False, "status_code": 404, "error": "Unknown strategy"}
            position = worker.position
            if worker.mode != "live" or position is None or position.trade_id != trade_id:
                return {"ok": False, "status_code": 409,
                        "error": "The displayed live trade changed; refresh before clearing"}
            try:
                rows = self.rest.positions()
                matching = [row for row in rows
                            if str(row.get("securityId")) == position.security_id
                            and str(row.get("productType", "")).upper()
                            == position.product_type.upper()]
                if any(int(float(row.get("netQty") or 0)) != 0 for row in matching):
                    raise BrokerError("Dhan still has an open quantity for this contract")
                active = [row for row in self.rest.orders()
                          if str(row.get("securityId")) == position.security_id
                          and str(row.get("productType", "")).upper()
                          == position.product_type.upper()
                          and str(row.get("orderStatus", "")).upper() in OPEN_ORDER_STATUSES]
                if active:
                    ids = ", ".join(str(row.get("orderId", "?")) for row in active)
                    raise BrokerError("Dhan still has active order(s): " + ids)
            except (BrokerError, DhanApiError, ValueError) as exc:
                return {"ok": False, "status_code": 409, "error": str(exc)}
            reason = "Manual Dhan exit confirmed broker-flat; stale local order cleared"
            with worker.lock:
                worker.manual_paused = True
                strategy = getattr(worker, "strategy", None)
                if strategy is not None and hasattr(strategy, "manual_paused"):
                    strategy.manual_paused = True
                self.store.clear_stale_trade(trade_id, strategy_id, reason=reason)
                if strategy is not None and hasattr(strategy, "position"):
                    strategy.position = None
                else:
                    worker.position = None
                worker.closing = False
                worker._target_reentry = False
                if hasattr(worker, "trailing_ma_mode"):
                    worker.trailing_ma_mode = None
                worker.set_phase("PAUSED", reason + "; resume when ready")
                self._save_worker_state(worker)
            return {"ok": True, "trade_id": trade_id,
                    "message": "Stale local order cleared. Strategy remains paused."}

        if action == "add_algo_position":
            strategy_id = str(payload.get("strategy_id", "")).strip()
            trade_id = str(payload.get("trade_id", "")).strip()
            worker = next((candidate for candidate in self._all_workers()
                           if candidate.strategy_id == strategy_id), None)
            if worker is None or worker.position is None:
                return {"ok": False, "status_code": 409,
                        "error": "That strategy has no open position"}
            if worker.position.trade_id != trade_id:
                return {"ok": False, "status_code": 409,
                        "error": "The displayed trade is stale; refresh before adding"}
            if not hasattr(worker, "add_position_lots"):
                return {"ok": False, "status_code": 422,
                        "error": "Validated position adds are not supported by this strategy"}
            try:
                return worker.add_position_lots(payload.get("lots"))
            except (ValueError, TypeError, BrokerError, DhanApiError) as exc:
                return {"ok": False, "status_code": 409, "error": str(exc)}

        if action == "select_execution_broker":
            try:
                return self.broker_selection.select(str(payload.get("strategy_id", "")), str(payload.get("broker", "")))
            except (ValueError, BrokerError) as exc:
                return {"ok": False, "status_code": 409, "error": str(exc)}
        if action.startswith("vwma_") or action == "supertrend_control":
            return {"ok": False, "status_code": 410,
                    "error": "This strategy was retired into Nifty MA + Supertrend"}
        if action == "exit_and_reset":
            return self._exit_and_reset(str(payload.get("strategy_id", "ALL")))
        if action == "exit_live_position":
            strategy_id = str(payload.get("strategy_id", "")).strip()
            trade_id = str(payload.get("trade_id", "")).strip()
            worker = next((candidate for candidate in self._all_workers()
                           if candidate.strategy_id == strategy_id), None)
            if worker is None:
                return {"ok": False, "status_code": 404,
                        "error": "Unknown strategy"}
            if worker.mode != "live":
                return {"ok": False, "status_code": 409,
                        "error": "This command can close live positions only"}
            position = worker.position
            if position is None:
                return {"ok": False, "status_code": 409,
                        "error": "The position is already closed"}
            if position.trade_id != trade_id:
                return {"ok": False, "status_code": 409,
                        "error": "The displayed trade is stale; refresh before exiting"}
            price = position.last_price or position.entry_price
            try:
                if worker in (self.existing_worker, self.sensex_existing_worker):
                    worker.close("Dashboard Manual Exit", price, datetime.now(IST))
                else:
                    worker.close("Dashboard Manual Exit", price)
            except Exception as exc:
                self.store.event("ERROR", "DASHBOARD_MANUAL_EXIT_FAILED",
                                 strategy_id=strategy_id, trade_id=trade_id,
                                 error=str(exc))
                return {"ok": False, "status_code": 502,
                        "error": f"Broker exit failed: {exc}"}
            if worker.position is not None:
                phase = str(getattr(worker, "phase", ""))
                detail = str(getattr(worker, "message", "")).strip()
                error = "Broker exit was not confirmed; the position remains open"
                if detail:
                    error += f": {detail}"
                return {"ok": False, "status_code": 502, "error": error,
                        "phase": phase, "trade_id": trade_id}
            self.store.event("INFO", "DASHBOARD_MANUAL_EXIT_CONFIRMED",
                             strategy_id=strategy_id, trade_id=trade_id)
            return {"ok": True, "trade_id": trade_id,
                    "message": f"{strategy_id} position closed and confirmed"}
        if action in {"supertrend_control", "index_consensus_control", "nifty_st_arm_control"}:
            worker = (self.index_consensus_worker if action == 'index_consensus_control' else
                      self.nifty_st_arm_worker if action == 'nifty_st_arm_control' else
                      self.supertrend_worker)
            command = str(payload.get("action", "")).replace("-", "_")
            try:
                if command == "mode":
                    self._set_worker_mode_preserving_pause(worker, str(payload.get("mode", "")))
                    if worker.mode == "live":
                        self._ensure_order_feed_started()
                elif command in {"start", "resume", "stop", "pause"}:
                    if command in {"start", "resume"}:
                        if not worker.settings.ma_crossover_enabled:
                            raise ValueError("Supertrend strategy is disabled in configuration")
                        self._clear_restart_pause(worker)
                    worker.manual_paused = command in {"stop", "pause"}
                    if command in {"start", "resume"} and worker.position is None:
                        worker.set_phase("MONITORING", "Resumed; waiting for entry conditions")
                    worker.save_day()
                elif command == "enter" and action == "nifty_st_arm_control":
                    return worker.dashboard_enter(payload.get("side"), datetime.now(IST))
                elif command == "exit":
                    if worker.position is None:
                        return {"ok": False, "status_code": 409, "error": "No open position"}
                    worker.close("Dashboard Emergency Exit", worker.position.last_price or worker.position.entry_price)
                    return {"ok": worker.position is None, "message": "Supertrend position exit requested"}
                elif command == "modify_position":
                    if "exit_ladder" in payload and hasattr(worker, "configure_exit_ladder"):
                        return worker.configure_exit_ladder(payload["exit_ladder"], payload.get("target_percent"))
                    if "partial_exit_lots" in payload and isinstance(worker, IndexConsensusWorker):
                        return worker.configure_partial_exit(payload["partial_exit_lots"], payload.get("partial_exit_price"), payload.get("partial_exit_rule"))
                    if payload.get("retrace_points") is not None:
                        return worker.modify_retrace_points(payload.get("retrace_points"), payload.get("retrace_percent", 0))
                    return worker.modify_position(payload.get("target_price"), payload.get("stop_price"))
                elif command in {"trail", "position_trailing"}:
                    return worker.configure_trailing(payload.get("mode"), payload.get("lots", 1))
                elif command == "trade_controls":
                    return worker.update_trade_controls(payload.get("settings") or {
                        k: v for k, v in payload.items() if k not in {"strategy", "action"}})
                elif command == "settings":
                    return worker.update_runtime_settings(payload.get("settings") or {
                        k: v for k, v in payload.items() if k not in {"strategy", "action"}})
                else:
                    return {"ok": False, "status_code": 404, "error": "Unknown Supertrend action"}
                return {"ok": True, "message": f"{worker.strategy_name}: {command} saved"}
            except (ValueError, TypeError, KeyError) as exc:
                return {"ok": False, "status_code": 422, "error": str(exc)}
        if action == "sensex_control":
            key = str(payload.get("strategy", "")).lower()
            command = str(payload.get("action", "")).lower()
            workers = {
                "s1": self.sensex_existing_worker,
                "s3": self.sensex_ma_worker,
                "s7": self.sensex_index_consensus_worker,
            }
            worker = workers.get(key)
            if worker is None:
                return {"ok": False, "status_code": 404, "error": "Unknown Sensex strategy"}
            try:
                if command == "mode":
                    self._set_worker_mode_preserving_pause(
                        worker, str(payload.get("mode", "")))
                    if worker.mode == "live":
                        self._ensure_order_feed_started()
                    return {"ok": True, "message": f"Sensex {key.upper()} set to {worker.mode.upper()}"}
                if command in {"pause", "resume"}:
                    if command == "resume":
                        self._clear_restart_pause(worker)
                    worker.manual_paused = command == "pause"
                    if key == "s2":
                        worker.strategy.manual_paused = worker.manual_paused
                    if key in {"s1", "s2"}:
                        worker.persist_runtime()
                    else:
                        worker.save_day()
                    return {"ok": True, "message": f"Sensex {key.upper()} {command}d"}
                if command == "exit":
                    pos = worker.position
                    if pos is None:
                        return {"ok": False, "status_code": 409, "error": "No open position"}
                    price = pos.last_price or pos.entry_price
                    if key == "s1":
                        worker.close("Dashboard Emergency Exit", price, datetime.now(IST))
                    else:
                        worker.close("Dashboard Emergency Exit", price)
                    return {"ok": worker.position is None, "message": "Sensex position exit requested"}
                if command == "settings":
                    return worker.update_runtime_settings(payload.get("settings") or {})
                if command == "trade_controls":
                    return worker.update_trade_controls(payload.get("settings") or {})
                if command == "trail_supertrend":
                    return worker.enable_supertrend_trailing(int(payload.get("lots", 1)))
                if command == "trail" and payload.get("mode"):
                    return worker.configure_trailing(payload["mode"], payload.get("lots", 1))
                if command == "trail":
                    options = {
                        "s1": {"cost": "enable_cost_trailing", "vwap": "enable_vwap_trailing"},
                        "s2": {"cost": "enable_cost_trailing", "vwma_1m": "enable_1m_vwma_trailing", "vwma_3m": "enable_3m_vwma_trailing"},
                        "s3": {"cost": "enable_cost_trailing", "ema9": "enable_ema9_trailing", "sma9": "enable_sma9_trailing", "sma20": "enable_sma20_trailing"},
                    }
                    method = options[key].get(str(payload.get("type", "")))
                    if method is None:
                        raise ValueError("Unsupported trailing mode for this strategy")
                    return getattr(worker, method)()
                if command == "partial_exit":
                    return {"ok": False, "status_code": 410, "error": "Partial exits are disabled"}
                if command == "modify_position":
                    if (getattr(worker, "is_s1", False)
                            and any(k in payload for k in ("st_exit_rule", "st_partial_rule", "st_partial_lots"))):
                        return worker.configure_st_exits(
                            payload.get("st_exit_rule"), payload.get("st_partial_rule"), payload.get("st_partial_lots"))
                    if "exit_ladder" in payload and hasattr(worker, "configure_exit_ladder"):
                        return worker.configure_exit_ladder(payload["exit_ladder"], payload.get("target_percent"))
                    if "partial_exit_lots" in payload and isinstance(worker, IndexConsensusWorker):
                        return worker.configure_partial_exit(payload["partial_exit_lots"], payload.get("partial_exit_price"), payload.get("partial_exit_rule"))
                    if payload.get("retrace_points") is not None:
                        return worker.modify_retrace_points(payload.get("retrace_points"), payload.get("retrace_percent", 0))
                    return worker.modify_position(payload.get("target_price"), payload.get("stop_price"))
                if command == "unlock":
                    if key == "s1":
                        worker.unlock()
                    elif key == "s2":
                        worker.unlock_day()
                    else:
                        worker.manual_paused = False
                        worker.day_locked = False
                        worker.save_day()
                    return {"ok": True, "message": f"Sensex {key.upper()} unlocked"}
                if command == "defaults" and key in {"s1", "s2"}:
                    return worker.save_defaults(payload.get("settings") or {})
                if command == "reset" and key in {"s1", "s2"}:
                    return worker.reset_runtime_settings()
            except (ValueError, TypeError) as exc:
                return {"ok": False, "status_code": 422, "error": str(exc)}
            return {"ok": False, "status_code": 404, "error": "Unknown Sensex action"}
        if action == "position_trailing":
            workers = {"existing": self.existing_worker, "vwma": self.vwma_worker, "ma-crossover": self.ma_worker,
                       "supertrend": self.supertrend_worker}
            worker = workers.get(payload.get("strategy"))
            if worker is None:
                return {"ok": False, "status_code": 404, "error": "Unknown strategy"}
            try:
                return worker.configure_trailing(payload.get("mode"), payload.get("lots", 1))
            except (ValueError, TypeError) as exc:
                return {"ok": False, "status_code": 422, "error": str(exc)}
        if action == "trade_controls":
            workers = {"existing": self.existing_worker, "vwma": self.vwma_worker,
                       "ma-crossover": self.ma_worker,
                       "supertrend": self.supertrend_worker}
            worker = workers.get(payload.get("strategy"))
            if worker is None:
                return {"ok": False, "status_code": 404, "error": "Unknown strategy"}
            try:
                return worker.update_trade_controls({k: v for k, v in payload.items() if k != "strategy"})
            except (ValueError, TypeError, KeyError) as exc:
                return {"ok": False, "status_code": 422, "error": str(exc)}
        if action == "builtin_park":
            return self._set_builtin_parked(str(payload.get("strategy_id", "")),
                                            bool(payload.get("parked", True)))
        if action == "update_access_token":
            return self._update_access_token(str(payload.get("access_token", "")))
        if action == "emergency_halt":
            return self._emergency_halt()
        if action == "resume_monitoring":
            return self._resume_monitoring()
        if action == "clear_bot_state":
            return self._clear_bot_state(str(payload.get("confirmation", "")))
        if action == "reset_dhan_connections":
            return self._reset_dhan_connections()
        if action == "token_status":
            return self._token_status()
        if action == "renew_token_now":
            return self._renew_token_now(bool(payload.get("confirm")),
                                         str(payload.get("source") or "Telegram"))
        if action == "reload_access_token":
            return self._reload_access_token(bool(payload.get("force")))
        if action == "restart_service":
            return self._restart_service_from_dashboard()

        if action == "set_no_trade_zones":
            requested = payload.get("zones")
            if not isinstance(requested, dict):
                return {"ok": False, "status_code": 422,
                        "error": "Send zones per index, e.g. {\"NIFTY\": [[23755, 24000]]}"}
            try:
                changed = _no_trade_zones_value({key: value for key, value in requested.items()})
            except (TypeError, ValueError) as exc:
                return {"ok": False, "status_code": 422, "error": str(exc)}
            zones = dict(getattr(self, "no_trade_zones", {}))
            for name in requested:
                index = str(name).upper()
                if changed.get(index):
                    zones[index] = changed[index]
                else:
                    zones.pop(index, None)
            before = getattr(self, "no_trade_zones", {})
            self.no_trade_zones = zones
            self._persist_global_policy()
            self.store.event("WARNING", "NO_TRADE_ZONES_SET", strategy_id="GLOBAL",
                             before=before, after=zones)
            text = "; ".join(f"{index.title()} " + ", ".join(f"{low:g}–{high:g}" for low, high in ranges)
                             for index, ranges in zones.items()) or "none"
            return {"ok": True, "message": "No-trade zones: " + text,
                    "no_trade_zones": self._no_trade_zones_status()}

        if action == "set_trailing_profit_floor":
            try:
                activate = _trailing_floor_activate_value(payload.get("activate_rupees"))
                keep = _trailing_floor_keep_value(
                    payload.get("keep_pct", getattr(self, "trailing_floor_keep_pct",
                                                    DEFAULT_TRAILING_FLOOR_KEEP_PCT)))
            except (TypeError, ValueError) as exc:
                return {"ok": False, "status_code": 422, "error": str(exc)}
            self._roll_trailing_floor_day()
            running = self._live_running_pnl()
            if activate is not None:
                if self.trailing_floor_triggered or self.trailing_floor_peak is None:
                    # Re-arming after a trigger starts the peak again from here.
                    peak = running
                else:
                    peak = max(running, self.trailing_floor_peak)
                if peak >= activate and running <= peak * keep / 100.0:
                    return {"ok": False, "status_code": 422,
                            "error": (f"That would fire at once: live P&L Rs{running:,.0f} is at or below "
                                      f"{keep:g}% of today's peak Rs{peak:,.0f}. "
                                      "Lower the keep % or raise the activation.")}
                self.trailing_floor_peak = peak
            self.trailing_floor_activate_rupees = activate
            self.trailing_floor_keep_pct = keep
            self.trailing_floor_triggered = False
            self._trailing_floor_saved_peak = self.trailing_floor_peak
            self._persist_global_policy()
            self.store.event("WARNING", "TRAILING_PROFIT_FLOOR_SET", strategy_id="GLOBAL",
                             activate=activate, keep_pct=keep, peak=self.trailing_floor_peak)
            return {"ok": True,
                    "message": ("Trailing profit floor off" if activate is None else
                                f"Trailing floor arms at Rs{activate:,.0f} and keeps "
                                f"{keep:g}% of the day's peak"),
                    "trailing_floor": self._trailing_floor_status()}

        if action == "set_global_pnl_lock":
            raw = payload.get("threshold")
            if raw in (None, ""):
                self.global_pnl_lock = None
                self.global_pnl_lock_triggered = False
            else:
                try:
                    threshold = float(raw)
                except (TypeError, ValueError):
                    return {"ok": False, "status_code": 422,
                            "error": "Daily P/L lock must be a number or blank"}
                if not math.isfinite(threshold):
                    return {"ok": False, "status_code": 422,
                            "error": "Daily P/L lock must be finite"}
                running = self._algo_running_pnl()
                if threshold >= running:
                    return {"ok": False, "status_code": 422,
                            "error": (f"Daily P/L lock must be below the current "
                                      f"running P/L of {running:.2f}")}
                self.global_pnl_lock = threshold
                self.global_pnl_lock_triggered = False
            self._persist_global_policy()
            self._enforce_pnl_locks()
            return {"ok": True, "message": "Daily P/L lock updated",
                    "threshold": self.global_pnl_lock,
                    "triggered": self.global_pnl_lock_triggered}

        if action == "position_pnl_lock":
            strategy_id = str(payload.get("strategy_id", ""))
            worker = next((item for item in self._all_workers()
                           if item.strategy_id == strategy_id), None)
            if worker is None or worker.position is None:
                return {"ok": False, "status_code": 409,
                        "error": "That strategy has no open position"}
            raw = payload.get("threshold")
            if raw in (None, ""):
                worker.position.exit_plan.pop("pnl_lock_rupees", None)
            else:
                try:
                    threshold = float(raw)
                except (TypeError, ValueError):
                    return {"ok": False, "status_code": 422,
                            "error": "Position P/L lock must be a number or blank"}
                if not math.isfinite(threshold):
                    return {"ok": False, "status_code": 422,
                            "error": "Position P/L lock must be finite"}
                running = worker.position.unrealized_pnl
                if threshold >= running:
                    return {"ok": False, "status_code": 422,
                            "error": (f"Position P/L lock must be below the current "
                                      f"open P/L of {running:.2f}")}
                worker.position.exit_plan["pnl_lock_rupees"] = threshold
            self._save_worker_state(worker)
            self._enforce_pnl_locks()
            return {"ok": True, "message": "Position P/L lock updated"}

        if action == "position_pnl_target":
            strategy_id = str(payload.get("strategy_id", ""))
            worker = next((item for item in self._all_workers()
                           if item.strategy_id == strategy_id), None)
            if worker is None or worker.position is None:
                return {"ok": False, "status_code": 409,
                        "error": "That strategy has no open position"}
            raw = payload.get("threshold")
            if raw in (None, "", 0, 0.0):
                worker.position.exit_plan.pop("pnl_target_rupees", None)
                worker.position.exit_plan.pop("pnl_target_triggered", None)
            else:
                try:
                    threshold = float(raw)
                except (TypeError, ValueError):
                    return {"ok": False, "status_code": 422,
                            "error": "Profit P/L exit must be a positive number or blank"}
                if not math.isfinite(threshold) or threshold <= 0:
                    return {"ok": False, "status_code": 422,
                            "error": "Profit P/L exit must be finite and positive"}
                worker.position.exit_plan["pnl_target_rupees"] = threshold
                worker.position.exit_plan["pnl_target_triggered"] = False
            self._save_worker_state(worker)
            self._enforce_pnl_locks()
            return {"ok": True, "message": "Position profit P/L exit updated",
                    "threshold": worker.position.exit_plan.get("pnl_target_rupees")
                    if worker.position else threshold}

        # Legacy control compatibility (applies to Existing Strategy)
        if action == "pause":
            self.existing_worker.manual_paused = True
            self.existing_worker.persist_runtime()
            self.store.event("WARNING", "ENTRIES_PAUSED_FROM_DASHBOARD", strategy_id=self.existing_worker.strategy_id)
            return {"ok": True, "message": "Existing strategy entries paused"}
        if action == "resume":
            self._clear_restart_pause(self.existing_worker)
            self.existing_worker.manual_paused = False
            self.existing_worker.persist_runtime()
            self.store.event("INFO", "ENTRIES_RESUMED_FROM_DASHBOARD", strategy_id=self.existing_worker.strategy_id)
            return {"ok": True, "message": "Existing strategy entries resumed"}
        if action == "kill":
            self.existing_worker.manual_paused = True
            self.existing_worker.persist_runtime()
            pos = self.existing_worker.position
            if pos is None:
                return {"ok": True, "message": "Existing strategy flat; new entries paused"}
            price = pos.last_price or pos.entry_price
            self.existing_worker.close("Dashboard Emergency Exit", price, datetime.now(IST))
            if self.existing_worker.position is not None:
                return {"ok": False, "status_code": 502, "error": "Exit failed; protective stop remains active"}
            return {"ok": True, "message": "Existing strategy exited; new entries paused"}
        if action == "reset":
            return self.existing_worker.reset_runtime_settings()
        if action == "settings":
            res = self.existing_worker.update_runtime_settings(payload)
            if str(payload.get("mode", "")).lower() == "live":
                self._ensure_order_feed_started()
            self.store.event("INFO", "RUNTIME_SETTINGS_UPDATED", source="dashboard",
                             strategy_id=self.existing_worker.strategy_id)
            return res
        if action == "existing_defaults":
            return self.existing_worker.save_defaults(payload)

        if action == "existing_set_mode":
            mode = payload.get("mode")
            if not mode:
                return {"ok": False, "status_code": 400, "error": "mode is required"}
            try:
                self._set_worker_mode_preserving_pause(
                    self.existing_worker, mode)
                if str(mode).lower() == "live":
                    self._ensure_order_feed_started()
                self.store.event("INFO", "STRATEGY_MODE_CHANGED",
                                 strategy_id=self.existing_worker.strategy_id, mode=str(mode).lower())
                return {"ok": True, "message": f"Strategy 1 mode switched to {str(mode).upper()}"}
            except ValueError as exc:
                return {"ok": False, "status_code": 400, "error": str(exc)}

        # Strategy-Specific Controls
        if action == "existing_start":
            self._clear_restart_pause(self.existing_worker)
            self.existing_worker.manual_paused = False
            self.existing_worker.persist_runtime()
            return {"ok": True, "message": "Existing strategy started"}
        if action == "existing_stop":
            self.existing_worker.manual_paused = True
            self.existing_worker.persist_runtime()
            return {"ok": True, "message": "Existing strategy stopped"}
        if action == "existing_exit":
            pos = self.existing_worker.position
            if pos is None:
                return {"ok": True, "message": "Existing strategy already flat"}
            price = pos.last_price or pos.entry_price
            self.existing_worker.close("Dashboard Emergency Exit", price, datetime.now(IST))
            if self.existing_worker.position is not None:
                return {"ok": False, "status_code": 502, "error": "Strategy 1 exit was not confirmed"}
            return {"ok": True, "message": "Existing strategy exited"}
        if action == "existing_partial_exit":
            return {"ok": False, "status_code": 410, "error": "Partial exits are disabled"}
        if action == "existing_trail_cost":
            return self.existing_worker.enable_cost_trailing()
        if action == "existing_trail_vwap":
            return self.existing_worker.enable_vwap_trailing()
        if action == "existing_trail_supertrend":
            return self.existing_worker.enable_supertrend_trailing(payload.get("lots", 1))
        if action == "existing_modify_position":
            if any(key in payload for key in ("st_exit_rule", "st_partial_rule", "st_partial_lots")):
                return self.existing_worker.configure_st_exits(
                    payload.get("st_exit_rule"), payload.get("st_partial_rule"), payload.get("st_partial_lots"))
            if "exit_ladder" in payload:
                return self.existing_worker.configure_exit_ladder(payload["exit_ladder"], payload.get("target_percent"))
            if payload.get("retrace_points") is not None:
                return self.existing_worker.modify_retrace_points(payload.get("retrace_points"), payload.get("retrace_percent", 0))
            return self.existing_worker.modify_position(payload.get("target_price"), payload.get("stop_price"))
        if action == "existing_unlock":
            self.existing_worker.unlock()
            return {"ok": True, "message": "Strategy 1 unlocked manually"}

        if action == "vwma_start":
            if not self.settings.vwma_enabled:
                return {"ok": False, "status_code": 400, "error": "VWMA strategy is disabled in config"}
            self._clear_restart_pause(self.vwma_worker)
            self.vwma_worker.manual_paused = False
            self.vwma_worker.strategy.manual_paused = False
            self.vwma_worker.persist_runtime()
            return {"ok": True, "message": "VWMA strategy started"}
        if action == "vwma_stop":
            self.vwma_worker.manual_paused = True
            self.vwma_worker.strategy.manual_paused = True
            self.vwma_worker.persist_runtime()
            return {"ok": True, "message": "VWMA strategy stopped"}
        if action == "vwma_exit":
            pos = self.vwma_worker.position
            if pos is None:
                return {"ok": True, "message": "VWMA strategy already flat"}
            price = pos.last_price or pos.entry_price
            self.vwma_worker.close("Dashboard Emergency Exit", price)
            if self.vwma_worker.position is not None:
                return {"ok": False, "status_code": 502, "error": "VWMA strategy exit was not confirmed"}
            return {"ok": True, "message": "VWMA strategy exited"}
        if action == "vwma_partial_exit":
            return {"ok": False, "status_code": 410, "error": "Partial exits are disabled"}
        if action == "vwma_trail_cost":
            return self.vwma_worker.enable_cost_trailing()
        if action == "vwma_trail_1m_vwma":
            return self.vwma_worker.enable_1m_vwma_trailing()
        if action == "vwma_trail_3m_vwma":
            return self.vwma_worker.enable_3m_vwma_trailing()
        if action == "vwma_trail_supertrend":
            return self.vwma_worker.enable_supertrend_trailing(payload.get("lots", 1))
        if action == "vwma_modify_position":
            if payload.get("retrace_points") is not None:
                return self.vwma_worker.modify_retrace_points(payload.get("retrace_points"), payload.get("retrace_percent", 0))
            return self.vwma_worker.modify_position(payload.get("target_price"), payload.get("stop_price"))
        if action == "vwma_unlock":
            self.vwma_worker.unlock_day()
            return {"ok": True, "message": "VWMA strategy unlocked and daily counters reset"}
        if action == "vwma_set_mode":
            mode = payload.get("mode")
            if not mode:
                return {"ok": False, "status_code": 400, "error": "mode is required"}
            try:
                self._set_worker_mode_preserving_pause(
                    self.vwma_worker, mode)
                if str(mode).lower() == "live":
                    self._ensure_order_feed_started()
                self.store.event("INFO", "STRATEGY_MODE_CHANGED",
                                 strategy_id=self.vwma_worker.strategy_id, mode=str(mode).lower())
                return {"ok": True, "message": f"Strategy 2 mode switched to {str(mode).upper()}"}
            except ValueError as exc:
                return {"ok": False, "status_code": 400, "error": str(exc)}
        if action == "vwma_settings":
            res = self.vwma_worker.update_runtime_settings(payload)
            if str(payload.get("mode", "")).lower() == "live":
                self._ensure_order_feed_started()
            return res
        if action == "vwma_settings_reset":
            return self.vwma_worker.reset_runtime_settings()
        if action == "vwma_defaults":
            return self.vwma_worker.save_defaults(payload)

        if action == "ma_start":
            if not self.settings.ma_crossover_enabled:
                return {"ok": False, "status_code": 400, "error": "Nifty MA crossover strategy is disabled in config"}
            self._clear_restart_pause(self.ma_worker)
            self.ma_worker.manual_paused = False
            self.ma_worker.save_day()
            return {"ok": True, "message": "Nifty MA crossover strategy started"}
        if action == "ma_stop":
            self.ma_worker.manual_paused = True
            self.ma_worker.save_day()
            return {"ok": True, "message": "Nifty MA crossover strategy stopped"}
        if action == "ma_exit":
            pos = self.ma_worker.position
            if pos is None: return {"ok": True, "message": "Nifty MA crossover strategy already flat"}
            self.ma_worker.close("Dashboard Emergency Exit", pos.last_price or pos.entry_price)
            return {"ok": self.ma_worker.position is None, "message": "Nifty MA crossover strategy exited"}
        if action == "ma_partial_exit":
            return {"ok": False, "status_code": 410, "error": "Partial exits are disabled"}
        if action == "ma_modify_position":
            if payload.get("retrace_points") is not None:
                return self.ma_worker.modify_retrace_points(payload.get("retrace_points"), payload.get("retrace_percent", 0))
            return self.ma_worker.modify_position(payload.get("target_price"), payload.get("stop_price"))
        if action == "ma_trail_cost":
            return self.ma_worker.enable_cost_trailing()
        if action == "ma_trail_ema9":
            return self.ma_worker.enable_ema9_trailing()
        if action == "ma_trail_sma9":
            return self.ma_worker.enable_sma9_trailing()
        if action == "ma_trail_sma20":
            return self.ma_worker.enable_sma20_trailing()
        if action == "ma_trail_supertrend":
            return self.ma_worker.enable_supertrend_trailing(payload.get("lots", 1))
        if action == "ma_set_mode":
            try:
                self._set_worker_mode_preserving_pause(
                    self.ma_worker, str(payload.get("mode", "")))
                if self.ma_worker.mode == "live": self._ensure_order_feed_started()
                return {"ok": True, "message": f"Nifty MA crossover strategy set to {self.ma_worker.mode.upper()}"}
            except ValueError as exc: return {"ok": False, "status_code": 400, "error": str(exc)}
        if action == "ma_settings":
            try: return self.ma_worker.update_runtime_settings(payload)
            except ValueError as exc: return {"ok": False, "status_code": 400, "error": str(exc)}
        if action == "ma_unlock":
            self.ma_worker.manual_paused = False
            self.ma_worker.day_locked = False
            self.ma_worker.save_day()
            self.store.event("INFO", "STRATEGY_UNLOCKED", strategy_id=self.ma_worker.strategy_id)
            return {"ok": True, "message": "Nifty MA crossover strategy unlocked"}

        if action == "cross_strategy_settings":
            names = (
                "allow_parallel_strategy_positions",
                "allow_opposite_strategy_positions",
            )
            values: dict[str, Any] = {}
            for name in names:
                value = payload.get(name, getattr(self.settings, name))
                if not isinstance(value, bool):
                    return {"ok": False, "status_code": 422,
                            "error": f"{name} must be true or false"}
                values[name] = value
            raw_limit = payload.get(
                "global_max_daily_loss_rupees",
                getattr(self.settings, "global_max_daily_loss_rupees", None))
            if raw_limit in (None, "", 0, 0.0):
                loss_limit = None
            else:
                try:
                    loss_limit = float(raw_limit)
                except (TypeError, ValueError):
                    return {"ok": False, "status_code": 422,
                            "error": "global_max_daily_loss_rupees must be a positive number or blank"}
                if not math.isfinite(loss_limit) or loss_limit <= 0:
                    return {"ok": False, "status_code": 422,
                            "error": "global_max_daily_loss_rupees must be a positive number or blank"}
            values["global_max_daily_loss_rupees"] = loss_limit
            if "closed_profit_halt_rupees" in payload:
                try:
                    self.closed_profit_halt_rupees = _profit_halt_value(payload["closed_profit_halt_rupees"])
                except (TypeError, ValueError) as exc:
                    return {"ok": False, "status_code": 422, "error": str(exc)}
                self.store.event("WARNING", "PROFIT_HALT_THRESHOLD_SET", strategy_id="GLOBAL",
                                 threshold=self.closed_profit_halt_rupees)
            for name, value in values.items():
                object.__setattr__(self.settings, name, value)
            if hasattr(self, "global_pnl_lock"):
                self._persist_global_policy()
            else:
                self.store.save_runtime_settings(
                    "global", values, strategy_id="GLOBAL")
            self.store.event("INFO", "CROSS_STRATEGY_SETTINGS_UPDATED",
                             strategy_id="GLOBAL", **values)
            return {"ok": True,
                    "message": "Entry policy and live daily loss limit saved and applied",
                    **values}

        if action == "emergency_exit_all":
            # Close open positions only.  Pause/resume state is deliberately
            # preserved; use Exit & Reset when entries must also be paused.
            exited: list[str] = []
            failures: list[str] = []
            s1_workers = (self.existing_worker, self.sensex_existing_worker)
            for worker in self._all_workers():
                position = worker.position
                if position is None:
                    continue
                try:
                    price = position.last_price or position.entry_price
                    if worker in s1_workers:
                        worker.close("Exit All Positions", price, datetime.now(IST))
                    else:
                        worker.close("Exit All Positions", price)
                    if worker.position is None:
                        exited.append(worker.strategy_id)
                    else:
                        failures.append(f"{worker.strategy_id}: position remains open")
                except Exception as exc:
                    failures.append(f"{worker.strategy_id}: {exc}")
            self.store.event("WARNING" if failures else "INFO", "EXIT_ALL_POSITIONS",
                             strategy_id="GLOBAL", exited=exited, failures=failures)
            if failures:
                return {"ok": False, "status_code": 502,
                        "error": "one or more exits failed; inspect broker/protective orders: "
                                 + "; ".join(failures), "exited": exited}
            return {"ok": True, "exited": exited,
                    "message": "All open positions exited; strategy states were not changed"}

        if action == "exit_paper_positions":
            exited: list[str] = []
            failures: list[str] = []
            requested_strategy = str(payload.get("strategy_id", "")).strip()
            all_workers = self._all_workers()
            if requested_strategy:
                paper_workers = tuple(
                    worker for worker in all_workers
                    if worker.strategy_id == requested_strategy)
                if not paper_workers:
                    return {"ok": False, "status_code": 404,
                            "error": "Unknown strategy"}
            else:
                paper_workers = all_workers
            for worker in paper_workers:
                # This mode check is the safety boundary: a dashboard request
                # can never close a live broker position through this command.
                if worker.mode != "paper" or worker.position is None:
                    continue
                position = worker.position
                price = position.last_price or position.entry_price
                try:
                    if worker in (self.existing_worker, self.sensex_existing_worker):
                        worker.close("Dashboard Paper Exit", price, datetime.now(IST))
                    else:
                        worker.close("Dashboard Paper Exit", price)
                except Exception as exc:
                    failures.append(f"{worker.strategy_id}: {exc}")
                    continue
                if worker.position is None:
                    exited.append(worker.strategy_id)
                else:
                    failures.append(f"{worker.strategy_id}: position remains open")

            self.store.event(
                "WARNING" if failures else "INFO",
                "DASHBOARD_PAPER_EXIT",
                strategy_id="GLOBAL",
                exited=exited,
                failures=failures,
            )
            if failures:
                return {"ok": False, "status_code": 502,
                        "error": "one or more paper exits failed; " + "; ".join(failures),
                        "exited": exited}
            if requested_strategy and not exited:
                return {"ok": False, "status_code": 409,
                        "error": "That strategy has no open paper position",
                        "exited": []}
            return {"ok": True,
                    "message": f"Exited {len(exited)} paper position(s)",
                    "exited": exited}

        if action == "global_lock":
            return {"ok": False, "status_code": 410,
                    "error": "Day locks are disabled; use the individual Pause controls"}

        return {"ok": False, "status_code": 404, "error": f"unknown control action: {action}"}

    def _timer(self, now: datetime) -> None:
        try:
            self._maybe_renew_token(now)     # also during a halt, so the token never lapses
        except Exception as exc:
            LOG.warning("[GLOBAL] token renewal check failed: %s", exc)
        try:
            self._maybe_restore_credentials(now)
        except Exception as exc:
            LOG.warning("[GLOBAL] credential restore check failed: %s", exc)
        if self.operational_halted:
            self._enforce_restart_pause_flags()
            return
        if self.trading_date != now.date():
            self.trading_date = now.date()
            self.builder = MinuteCandleBuilder()
            self.three_minute_aggregator = ThreeMinuteCandleAggregator()
            self.existing_worker.reset_day(now.date())
            self.ma_worker.reset_day(now.date())
            self.index_consensus_worker.reset_day(now.date())
            self.nifty_st_arm_worker.reset_day(now.date())
            for worker in self.sensex_workers:
                worker.reset_day(now.date())
            self.deployments.reset_day(now.date())
            self._prepare_steps_done = None
            if getattr(self, "_startup_pause_pending", False):
                self._pause_all_after_restart()
                self._startup_pause_pending = False
            self.prepared = False
            self.feed_safe = False
            self.needs_backfill = False
            self.latest_prices.clear()
            self._completed_candle_cache.clear()
            self.tick_directions.clear()
            self.quick_scalp_prewarmed_date = None
            self.global_pnl_lock_triggered = False
            self._persist_global_policy()

        manual = getattr(self, 'manual_positions', None)
        if manual is not None and getattr(self, 'credentials_ready', False):
            manual.refresh()
        self._enforce_pnl_locks()
        self._enforce_trailing_profit_floor()
        self._check_quick_scalp_st_exits(now)
        if self._enforce_closed_profit_halt():
            return
        self._enforce_restart_pause_flags()

        # Flush 1-minute builder candles
        for candle in self.builder.flush(now):
            self._on_completed_candle(candle)

        trading_window = (now.weekday() < 5 and MARKET_OPEN <= now.time() <= MARKET_CLOSED)
        if trading_window and self.prepared:
            self._market_data_watchdog(now)
            self._prune_subscriptions()
            try:
                self._track_position_extremes(now)
            except Exception as exc:          # display data only; never stop the timer
                LOG.warning('Position high/low tracking skipped: %s', exc)
            try:
                self._refresh_option_greeks()
            except Exception as exc:          # display/analysis data only; never stop the timer
                LOG.warning('Option greeks refresh skipped: %s', exc)
        if (trading_window and self.market_feed.connected
                and self.market_feed.last_message_at > 0
                and time_module.monotonic() - self.market_feed.last_message_at
                > self.settings.feed_stale_seconds):
            self.feed_safe = False
            self.needs_backfill = self.prepared
            if time_module.monotonic() - self.last_stale_reconnect > 15:
                self.last_stale_reconnect = time_module.monotonic()
                self.store.event("WARNING", "MARKET_FEED_STALE", strategy_id="GLOBAL")
                self.market_feed.force_reconnect()

        if now.weekday() >= 5:
            self.existing_worker.set_phase("MARKET_CLOSED", "weekend")
            self.ma_worker.set_phase("MARKET_CLOSED", "weekend")
            self.index_consensus_worker.set_phase("MARKET_CLOSED", "weekend")
            self.nifty_st_arm_worker.set_phase("MARKET_CLOSED", "weekend")
            for worker in self.sensex_workers:
                worker.set_phase("MARKET_CLOSED", "weekend")
            self.deployments.set_phase_all("MARKET_CLOSED", "weekend")
            return

        # Prepare strategies after 09:15
        if (self.credentials_ready and QUICK_SCALP_PREWARM_AT <= now.time() < PREPARE_AT
                and self.quick_scalp_prewarmed_date != now.date()
                and time_module.monotonic() - self.last_quick_scalp_prewarm_attempt >= 2):
            self.last_quick_scalp_prewarm_attempt = time_module.monotonic()
            try:
                for worker in (self.existing_worker, self.sensex_existing_worker):
                    spot_price = self.latest_prices.get(worker.spot.security_id)
                    instruments = worker.prewarm_session(
                        now, self.rest, float(spot_price or 0))
                    self._on_new_instruments(instruments)
                self.quick_scalp_prewarmed_date = now.date()
                self.store.event('INFO', 'QUICK_SCALP_PREWARMED', strategy_id='GLOBAL')
            except (DhanApiError, ValueError) as exc:
                self.store.event('WARNING', 'QUICK_SCALP_PREWARM_RETRY',
                                 error=str(exc), strategy_id='GLOBAL')

        if not self.prepared and now.time() >= PREPARE_AT and now.time() < MARKET_CLOSED:
            if not self.credentials_ready:
                for worker in self._all_workers():
                    if worker.phase != "CREDENTIALS_REQUIRED":
                        worker.set_phase("CREDENTIALS_REQUIRED", "waiting for valid Dhan token")
                return
            mono = time_module.monotonic()
            if mono - self.last_prepare_attempt >= getattr(self, '_prepare_retry_seconds', PREPARE_RETRY_SECONDS):
                self.last_prepare_attempt = mono
                try:
                    if self._prepare_all(now) is False:
                        self._prepare_retry_seconds = 0.0   # continue on the next timer pass, after the ticks
                    else:
                        self._prepare_retry_seconds = PREPARE_RETRY_SECONDS
                        self._prepare_fast_since = None
                except (DhanApiError, BrokerError, ValueError) as exc:
                    self._prepare_retry_seconds = self._prepare_retry_delay(str(exc), mono)
                    self.existing_worker.set_phase("PREPARING", str(exc))
                    self.store.event("WARNING", "PREPARE_RETRY", error=str(exc), strategy_id="GLOBAL",
                                     retry_seconds=self._prepare_retry_seconds)

        # Backfill candles if needed
        if (self.prepared and self.needs_backfill and self.market_feed.connected
                and (self.entry_resume_at is None or now >= self.entry_resume_at)):
            self._try_backfill(now)

        if self.prepared and self.feed_safe and not self.needs_backfill:
            for worker in (self.index_consensus_worker, self.nifty_st_arm_worker,
                           self.sensex_index_consensus_worker):
                worker.scheduled_finalized_evaluation(now, self.check_can_enter)
            self.deployments.scheduled_evaluation(now)
            self.deployments.maintain(now)

        # Reconcile open positions
        if self.prepared and any(w.mode == "live" for w in self._all_workers()):
            self._reconcile_positions()

        # Session times stop new entries but no longer force-close positions at
        # 15:15. Targets, stops, retrace and configured signal exits remain live.
        # VWMA's separate 15:10 policy remains in its strategy implementation.

    # ------------------------------------------------------------ exit-edit audit
    EXIT_EDIT_PLAN_FIELDS = ('exit_rule', 'trailing_mode', 'trailing_lots', 'retrace_points',
                             'retrace_percent', 'partial_exit_lots', 'partial_exit_price',
                             'partial_exit_rule', 'target_enabled', 'target_percent')

    def _exit_settings_snapshot(self) -> dict[str, tuple[str, dict[str, Any]]]:
        """Every open position's exit settings, to diff around a control command."""
        out: dict[str, tuple[str, dict[str, Any]]] = {}
        try:
            for worker in self._all_workers():
                position = getattr(worker, 'position', None)
                if position is None or not getattr(position, 'trade_id', None):
                    continue
                plan = position.exit_plan or {}
                values: dict[str, Any] = {'target_price': position.target_price,
                                          'stop_price': position.hard_stop_price}
                for key in self.EXIT_EDIT_PLAN_FIELDS:
                    values[key] = plan.get(key)
                values['ladder'] = [[level.get('name'),
                                     level.get('price') if level.get('price') is not None else level.get('rule'),
                                     level.get('qty'), level.get('amount')]
                                    for level in plan.get('ladder') or [] if not level.get('done')]
                out[position.trade_id] = (worker.strategy_id, values)
        except Exception as exc:          # auditing must never block a command
            LOG.warning('Exit settings snapshot skipped: %s', exc)
        return out

    def _paused_snapshot(self) -> dict[str, bool]:
        """Whether each strategy is held from new entries (its own pause or the restart pause)."""
        try:
            restart = getattr(self, '_restart_paused_strategy_ids', set())
            return {worker.strategy_id: bool(getattr(worker, 'manual_paused', False)
                                             or worker.strategy_id in restart)
                    for worker in self._all_workers()}
        except Exception as exc:          # auditing must never block a command
            LOG.warning('Pause snapshot skipped: %s', exc)
            return {}

    def _record_pause_changes(self, before: dict[str, bool], action: str,
                              payload: dict[str, Any]) -> None:
        """Log STRATEGY_RESUMED / STRATEGY_PAUSED for strategies a dashboard or Telegram
        command started or stopped, so reviews can time how long an entry was held."""
        try:
            if not before:
                return
            detail = payload.get('command') or payload.get('action')
            label = f'{action}:{detail}' if detail else action
            for strategy_id, paused in self._paused_snapshot().items():
                was = before.get(strategy_id)
                if was is None or was == paused:
                    continue
                worker = next((w for w in self._all_workers() if w.strategy_id == strategy_id), None)
                self.store.event('INFO', 'STRATEGY_PAUSED' if paused else 'STRATEGY_RESUMED',
                                 strategy_id=strategy_id, action=label,
                                 execution_mode=getattr(worker, 'mode', None))
        except Exception as exc:
            LOG.warning('Pause audit skipped: %s', exc)

    def _record_exit_edits(self, before: dict[str, tuple[str, dict[str, Any]]], action: str,
                           payload: dict[str, Any]) -> None:
        """Log POSITION_EXIT_EDITED (old -> new) for open positions a command changed."""
        try:
            if not before:
                return
            detail = payload.get('command') or payload.get('action') or payload.get('strategy')
            label = f'{action}:{detail}' if detail else action
            stamp = datetime.now(IST).isoformat(timespec='seconds')
            log = self.__dict__.setdefault('_exit_edit_log', {})
            for trade_id, (strategy_id, new) in self._exit_settings_snapshot().items():
                old = before.get(trade_id)
                if old is None:
                    continue                      # a new position, not an edit
                changes = {key: [old[1].get(key), value] for key, value in new.items()
                           if old[1].get(key) != value}
                if not changes:
                    continue
                self.store.event('INFO', 'POSITION_EXIT_EDITED', strategy_id=strategy_id,
                                 trade_id=trade_id, action=label, changes=changes)
                log.setdefault(trade_id, []).append({'at': stamp, 'action': label, 'changes': changes})
        except Exception as exc:
            LOG.warning('Exit edit audit skipped: %s', exc)

    def _open_position_edits(self) -> dict[str, list[dict[str, Any]]]:
        """Edits of the open positions for the status (seeded from the event log once per trade)."""
        log = self.__dict__.setdefault('_exit_edit_log', {})
        seeded = self.__dict__.setdefault('_exit_edit_seeded', set())
        open_ids = {}
        for worker in self._all_workers():
            position = getattr(worker, 'position', None)
            if position is not None and getattr(position, 'trade_id', None):
                open_ids[position.trade_id] = position
        missing = [trade_id for trade_id in open_ids if trade_id not in seeded]
        if missing:
            try:
                day = min(open_ids[trade_id].opened_at.date() for trade_id in missing).isoformat()
                stored = self.store.exit_edits(start_day=day, trade_ids=set(missing))
                for trade_id in missing:
                    known = {(item['at'][:19], item['action']) for item in log.get(trade_id, [])}
                    extra = [item for item in stored.get(trade_id, [])
                             if (item['at'][:19], item['action']) not in known]
                    log[trade_id] = sorted(extra + log.get(trade_id, []), key=lambda item: item['at'])
                seeded.update(missing)
            except Exception as exc:
                LOG.warning('Exit edit history unavailable: %s', exc)
        return {trade_id: log.get(trade_id, []) for trade_id in open_ids if log.get(trade_id)}

    # ------------------------------------------------------------ floating peak
    def _peak_state(self, trading_date: date) -> dict[str, Any]:
        day = trading_date.isoformat()
        state = self.__dict__.get('_floating_peaks')
        if state is None or state.get('day') != day:
            saved = {}
            try:
                saved = self.store.load_runtime_settings('global', strategy_id='GLOBAL_FLOATING_PEAK') or {}
            except Exception:
                saved = {}
            same_day = saved.get('day') == day
            state = {'day': day,
                     'peaks': dict(saved.get('peaks') or {}) if same_day else {},
                     'booked': dict(saved.get('booked') or {}) if same_day else {},
                     'total': dict(saved.get('total') or {}) if same_day else {},
                     # v3: values from before the previous-session fix (v2) and the
                     # pre-open fix (v3) are dropped and re-seeded from the day's live
                     # high (see below).
                     'after_charges': (saved.get('after_charges')
                                       if same_day and saved.get('after_charges_v') == 3 else None),
                     'reseed_after_charges': same_day and saved.get('after_charges_v') != 3
                                             and saved.get('after_charges') is not None,
                     'saved_at': 0.0, 'dirty': False}
            self._floating_peaks = state
        return state

    def _raise_peak(self, state: dict[str, Any], table: dict[str, Any], key: str, value: Any) -> None:
        try:
            current = float(value)
        except (TypeError, ValueError):
            return
        if math.isfinite(current) and (table.get(key) is None or current > table[key]):
            table[key] = round(current, 2)
            state['dirty'] = True

    def _save_peaks(self, state: dict[str, Any]) -> None:
        mono = time_module.monotonic()
        if state['dirty'] and mono - state['saved_at'] >= 30:
            state['saved_at'], state['dirty'] = mono, False
            try:
                self.store.save_runtime_settings(
                    'global', {**{key: state.get(key) for key in ('day', 'peaks', 'booked', 'total', 'after_charges')},
                               'after_charges_v': 3},
                    strategy_id='GLOBAL_FLOATING_PEAK')
            except Exception as exc:
                LOG.warning('Dashboard peaks not saved: %s', exc)

    def _track_floating_peaks(self, trading_date: date, pnl_by_mode: dict[str, dict[str, Any]]) -> None:
        """Highest floating (open) and booked P/L reached today per mode, for the dashboard.

        Floating counts only moments with an open position. Saved at most every 30 s
        (and on a new day) so a restart keeps the day's peaks; display only, never
        used by any rule.
        """
        state = self._peak_state(trading_date)
        for mode, values in pnl_by_mode.items():
            if int(values.get('open_count') or 0) > 0:
                self._raise_peak(state, state['peaks'], mode, values.get('open_pnl') or 0.0)
            self._raise_peak(state, state['booked'], mode, values.get('realized_pnl'))
            values['open_pnl_peak'] = state['peaks'].get(mode)
            values['realized_pnl_peak'] = state['booked'].get(mode)
            # Day high and low of booked + floating, with times (the dashboard's hero line).
            total = values.get('total_pnl')
            if total is not None and math.isfinite(float(total)):
                mark = state['total'].setdefault(mode, {'high': None, 'high_at': None, 'low': None, 'low_at': None})
                stamp = datetime.now(IST).isoformat(timespec='seconds')
                if mark['high'] is None or float(total) > mark['high']:
                    mark['high'], mark['high_at'], state['dirty'] = round(float(total), 2), stamp, True
                if mark['low'] is None or float(total) < mark['low']:
                    mark['low'], mark['low_at'], state['dirty'] = round(float(total), 2), stamp, True
                values['total_pnl_high'], values['total_pnl_high_at'] = mark['high'], mark['high_at']
                values['total_pnl_low'], values['total_pnl_low_at'] = mark['low'], mark['low_at']
        self._save_peaks(state)

    def _track_after_charges_peak(self, trading_date: date, account: dict[str, Any],
                                  now: datetime | None = None) -> None:
        """Highest Dhan P/L after estimated charges reached today (display only).

        Counted from 09:15 only: the service runs overnight, and before the open Dhan can still
        report the previous session's P/L (on 1 Dec 2026 a 01:38 snapshot made 30 Nov's
        ~Rs20,229 that day's peak).
        """
        state = self._peak_state(trading_date)
        holder = {'value': state['after_charges']}
        in_session = (now or datetime.now(IST)) >= datetime.combine(trading_date, MARKET_OPEN, IST)
        if not in_session:
            account['approx_pnl_after_charges_peak'] = holder['value']
            return
        if state.get('reseed_after_charges') and not account.get('error'):
            # The day's live booked + floating high less today's charges so far is
            # a floor for the true after-charges peak (charges only grow).
            high = ((state.get('total') or {}).get('live') or {}).get('high')
            charges = account.get('estimated_charges')
            if high is not None and charges is not None:
                state['reseed_after_charges'] = False
                self._raise_peak(state, holder, 'value', float(high) - float(charges))
        if not account.get('error'):
            self._raise_peak(state, holder, 'value', account.get('approx_pnl_after_charges'))
        state['after_charges'] = holder['value']
        account['approx_pnl_after_charges_peak'] = holder['value']
        self._save_peaks(state)

    # ------------------------------------------------------------ position high / low
    def _track_position_extremes(self, now: datetime) -> None:
        """Follow every open position's option low and high since entry.

        Ticks update the values (``_handle_tick``); after a restart they are re-seeded
        from the 1m history after the entry minute, read from the history cache.
        """
        extremes = self.__dict__.setdefault('_extremes', {})
        open_positions = {}
        for worker in self._all_workers():
            position = getattr(worker, 'position', None)
            if position is not None and getattr(position, 'trade_id', None):
                open_positions[position.trade_id] = position
        for trade_id in [key for key in extremes if key not in open_positions]:
            extremes.pop(trade_id, None)
        mono = time_module.monotonic()
        for trade_id, position in open_positions.items():
            record = extremes.get(trade_id)
            price = position.last_price or position.entry_price
            if record is None or record['sec'] != str(position.security_id):
                record = extremes[trade_id] = {
                    'sec': str(position.security_id), 'low': min(position.entry_price, price),
                    'high': max(position.entry_price, price, position.highest_price or 0),
                    'seeded': False, 'seed_at': float('-inf')}
            record['high'] = max(record['high'], position.highest_price or 0)
            if not record['seeded'] and mono - record['seed_at'] >= 5:
                record['seed_at'] = mono
                instrument = getattr(self, '_subscribed_instruments', {}).get(record['sec'])
                rest = getattr(self, 'rest', None)
                if instrument is None or getattr(rest, '_history_service', None) is None:
                    continue
                # Bars after the entry minute are wholly after the entry.
                start = position.opened_at.replace(second=0, microsecond=0) + timedelta(minutes=1)
                if start < now:
                    try:
                        bars = rest.cached_intraday(instrument, start, now)
                    except DhanApiError:
                        continue                  # history is refreshing; try again shortly
                    for bar in bars:
                        record['low'] = min(record['low'], bar.low)
                        record['high'] = max(record['high'], bar.high)
                record['seeded'] = True
        by_security: dict[str, list[dict[str, Any]]] = {}
        for record in extremes.values():
            by_security.setdefault(record['sec'], []).append(record)
        self._extreme_by_sec = by_security

    # ------------------------------------------------------------ option greeks
    def _refresh_option_greeks(self) -> None:
        """Every 30 s, read deltas for the subscribed option contracts from Dhan's option
        chain (one paced request per index and expiry) on the greeks thread."""
        if not getattr(self, 'credentials_ready', False) or self.operational_halted:
            return
        if not hasattr(self, '_greeks_executor'):
            return
        future = self._greeks_future
        if future is not None:
            if not future.done():
                return
            self._greeks_future = None
            try:
                greeks, profiles = future.result()
                self._option_greeks.update(greeks)
                self._oi_profiles = {**getattr(self, '_oi_profiles', {}), **profiles}
            except Exception as exc:
                LOG.warning('Option greeks lookup failed: %s', exc)
        mono = time_module.monotonic()
        if mono - self._greeks_checked < GREEKS_REFRESH_SECONDS:
            return
        self._greeks_checked = mono
        wanted: dict[tuple[str, str, date], set[str]] = {}
        for instrument in list(self._subscribed_instruments.values()):
            underlying = OPTION_UNDERLYING.get(instrument.exchange_segment)
            if underlying and instrument.expiry is not None:
                wanted.setdefault((*underlying, instrument.expiry), set()).add(str(instrument.security_id))
        if not wanted:
            return
        rest = self.rest
        spots = {key[0]: self.latest_prices.get(key[0]) for key in wanted}

        def lookup() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
            found: dict[str, dict[str, Any]] = {}
            profiles: dict[str, dict[str, Any]] = {}
            for (index_id, segment, expiry), ids in wanted.items():
                try:
                    chain = rest.fresh_option_chain(expiry, index_id, segment)
                except Exception as exc:
                    LOG.warning('Option chain for greeks unavailable (%s %s): %s', index_id, expiry, exc)
                    continue
                stamp = time_module.monotonic()
                # The same chain gives the OI profile shown beside open trades (display only).
                try:
                    profile = oi_profile.build(chain, spots.get(index_id), tracked=ids)
                except Exception as exc:
                    profile = None
                    LOG.warning('OI profile skipped (%s %s): %s', index_id, expiry, exc)
                if profile is not None:
                    profiles[f'{index_id}|{expiry.isoformat()}'] = dict(
                        profile, index_id=index_id, expiry=expiry.isoformat(), mono=stamp,
                        at=datetime.now(IST).isoformat(timespec='seconds'))
                for row in chain.values():
                    for kind in ('ce', 'pe'):
                        option = row.get(kind) if isinstance(row, dict) else None
                        if not isinstance(option, dict) or str(option.get('security_id')) not in ids:
                            continue
                        greeks = option.get('greeks') or {}
                        try:
                            delta = float(greeks.get('delta'))
                        except (TypeError, ValueError):
                            continue
                        if not math.isfinite(delta):
                            continue
                        iv = option.get('implied_volatility')
                        found[str(option['security_id'])] = {
                            'delta': round(delta, 4),
                            'iv': round(float(iv), 2) if isinstance(iv, (int, float)) and math.isfinite(iv) else None,
                            'mono': stamp, 'at': datetime.now(IST).isoformat(timespec='seconds')}
            return found, profiles

        self._greeks_future = self._greeks_executor.submit(lookup)

    def _oi_profiles_snapshot(self) -> list[dict[str, Any]]:
        """OI profiles of the traded chains, refreshed with the deltas; stale ones are left out."""
        mono = time_module.monotonic()
        return [{k: v for k, v in profile.items() if k != 'mono'} | {'age_seconds': round(mono - profile['mono'])}
                for profile in list(getattr(self, '_oi_profiles', {}).values())
                if mono - profile['mono'] <= GREEKS_MAX_AGE_SECONDS]

    # ------------------------------------------------------- levels ahead (display only)
    def _position_levels(self, now: datetime | None = None) -> dict[str, dict[str, Any]]:
        """The next high / low / round / OI level in front of each open trade, by trade id."""
        out: dict[str, dict[str, Any]] = {}
        try:
            now = now or datetime.now(IST)
            for worker in self._all_workers():
                position = getattr(worker, 'position', None)
                if position is None:
                    continue
                index = self._strategy_index(worker.strategy_id, worker)
                index_id = str(getattr(self.settings, 'sensex_security_id', '51') if index == 'SENSEX'
                               else self.settings.nifty_security_id)
                profile = next((p for key, p in getattr(self, '_oi_profiles', {}).items()
                                if key.startswith(index_id + '|')
                                and time_module.monotonic() - p['mono'] <= GREEKS_MAX_AGE_SECONDS), None)
                out[position.trade_id] = price_levels.for_trade(
                    position.side, self._index_price(index), position.last_price or position.entry_price,
                    self._base_levels(index_id, now), self._base_levels(str(position.security_id), now),
                    profile, 500 if index == 'SENSEX' else 100)
        except Exception as exc:              # a hint on the page must never stop the engine
            LOG.warning('Levels for open trades skipped: %s', exc)
        return out

    def _base_levels(self, security_id: str, now: datetime) -> list[dict[str, Any]]:
        """Levels from a contract's cached 1m candles, worked out once a minute."""
        cache = self.__dict__.setdefault('_level_cache', {})
        minute, mono = now.replace(second=0, microsecond=0), time_module.monotonic()
        entry = cache.get(security_id)
        if entry is not None and (entry['minute'] == minute or mono - entry['tried'] < 5):
            return entry['levels']
        if len(cache) > 32:
            cache.clear()
        levels, done = entry['levels'] if entry else [], None
        instrument = getattr(self, '_subscribed_instruments', {}).get(security_id)
        rest = getattr(self, 'rest', None)
        if instrument is not None and getattr(rest, '_history_service', None) is not None:
            start = now.replace(hour=9, minute=15, second=0, microsecond=0) - timedelta(days=7)
            try:
                levels, done = price_levels.base_levels(rest.cached_intraday(instrument, start, now), now), minute
            except DhanApiError:
                pass                          # history is refreshing; keep the last levels
        cache[security_id] = dict(minute=done, tried=mono, levels=levels)
        return levels

    def _fresh_greeks(self, security_id: str) -> dict[str, Any] | None:
        value = getattr(self, '_option_greeks', {}).get(str(security_id))
        if value and time_module.monotonic() - value['mono'] <= GREEKS_MAX_AGE_SECONDS:
            return value
        return None

    def _greeks_snapshot(self) -> dict[str, dict[str, Any]]:
        mono = time_module.monotonic()
        return {sid: {'delta': value['delta'], 'iv': value['iv'], 'at': value['at'],
                      'age_seconds': round(mono - value['mono'])}
                for sid, value in list(getattr(self, '_option_greeks', {}).items())
                if mono - value['mono'] <= GREEKS_MAX_AGE_SECONDS}

    def _trade_entry_config(self, strategy_id: str) -> dict[str, Any]:
        """The settings snapshot stored with each new trade (name, type, mode and controls)."""
        worker = next((w for w in self._all_workers() if w.strategy_id == strategy_id), None)
        if worker is None:
            return {}
        manager = getattr(self, 'deployments', None)
        spec = getattr(manager, 'specs', {}).get(strategy_id) if manager is not None else None
        return {'name': getattr(worker, 'strategy_name', strategy_id),
                'type': spec['type'] if spec else 'BUILTIN',
                'mode': getattr(worker, 'mode', None),
                'controls': worker.trade_controls()}

    # The built-in Quick Scalp and N2 workers are templates since 1 Dec 2026: parked, they take
    # no entries and leave the dashboard, and the user runs auto-named deployments instead. A
    # parked worker keeps managing a position it already holds (and is listed until flat).
    PARKABLE_BUILTINS = ('EXISTING', 'SENSEX_EXISTING', 'NIFTY_INDEX_CONSENSUS')
    PARKED_KEY = 'PARKED_BUILTINS'

    def _load_parked_builtins(self) -> set[str]:
        saved = self.store.load_runtime_settings('system', self.PARKED_KEY)
        if saved is None:                         # first start with this feature: park them all
            parked = set(self.PARKABLE_BUILTINS)
            self.store.save_runtime_settings('system', {'parked': sorted(parked)}, self.PARKED_KEY)
            self.store.event('INFO', 'BUILTINS_PARKED', strategy_id='GLOBAL', parked=sorted(parked))
            return parked
        return {sid for sid in saved.get('parked', []) if sid in self.PARKABLE_BUILTINS}

    def _set_builtin_parked(self, strategy_id: str, parked: bool) -> dict[str, Any]:
        if strategy_id not in self.PARKABLE_BUILTINS:
            return {'ok': False, 'status_code': 404, 'error': 'Only the built-in Quick Scalp and N2 can be parked'}
        worker = next((w for w in self._all_workers() if w.strategy_id == strategy_id), None)
        if parked:
            self._parked_builtins.add(strategy_id)
        else:
            self._parked_builtins.discard(strategy_id)
            if worker is not None:                # back on the dashboard paused, never trading
                self._restart_paused_strategy_ids.add(strategy_id)
                worker.manual_paused = True
                strategy = getattr(worker, 'strategy', None)
                if strategy is not None and hasattr(strategy, 'manual_paused'):
                    strategy.manual_paused = True
                self._save_worker_state(worker)
        self.store.save_runtime_settings('system', {'parked': sorted(self._parked_builtins)}, self.PARKED_KEY)
        self.store.event('INFO', 'BUILTIN_PARKED' if parked else 'BUILTIN_UNPARKED', strategy_id=strategy_id)
        return {'ok': True, 'parked': sorted(self._parked_builtins),
                'message': f"{strategy_id} {'parked' if parked else 'unparked (paused)'}"}

    def _trade_market_context(self, strategy_id: str, security_id: str) -> dict[str, Any]:
        """Index level and option delta recorded with each trade entry and exit."""
        index_id = (getattr(self.settings, 'sensex_security_id', '51')
                    if str(strategy_id).startswith('SENSEX_') else self.settings.nifty_security_id)
        greeks = self._fresh_greeks(security_id)
        return {'index_price': self.latest_prices.get(str(index_id)),
                'delta': greeks['delta'] if greeks else None}

    def _required_market_instruments(self) -> dict[str, tuple[set[str], set[str], Instrument]]:
        required: dict[str, tuple[set[str], set[str], Instrument]] = {}
        for worker in self._all_workers():
            active = (getattr(worker, 'position', None) is not None or
                      (getattr(worker, 'mode', 'paper') == 'live'
                       and getattr(worker, 'manual_paused', True) is False))
            if not active:
                continue
            candidates = []
            spot = getattr(worker, 'spot', None) or getattr(worker, 'nifty', None)
            if spot:
                candidates.append(('INDEX', spot))
            contracts = getattr(worker, 'contracts', {}) or {}
            for side in ('CALL', 'PUT'):
                instrument = (contracts.get(side) if contracts else None) or getattr(
                    worker, 'call' if side == 'CALL' else 'put', None)
                if instrument:
                    candidates.append((side, instrument))
            for role, instrument in candidates:
                strategy_ids, roles, _ = required.setdefault(
                    instrument.security_id, (set(), set(), instrument))
                strategy_ids.add(worker.strategy_id)
                roles.add(role)
        return required

    def _strategy_data_degraded(self, strategy_id: str) -> bool:
        """Block only the strategy whose own required feed is degraded."""
        instruments = getattr(self, '_data_health', {}).get('instruments', {})
        return any(
            item.get('state') == 'DEGRADED'
            and strategy_id in item.get('strategy_ids', ())
            for item in instruments.values())

    def _market_data_watchdog(self, now: datetime) -> None:
        monotonic = time_module.monotonic()
        if monotonic - self._last_data_health_check < 1:
            return
        self._last_data_health_check = monotonic
        required = self._required_market_instruments()
        items, stale, resubscribe = {}, [], []
        startup_grace = monotonic - self._data_health_started_at < 30
        for security_id, (strategy_ids, roles, instrument) in required.items():
            last = self.market_feed.last_tick_at.get(security_id)
            age = max(0.0, monotonic-last) if last is not None else None
            state = (('WAITING' if startup_grace else 'DEGRADED') if age is None
                     else 'FRESH' if age <= 5
                     else 'LATE' if age <= 10 else 'STALE' if age <= 30 else 'DEGRADED')
            items[security_id] = {
                'label': ', '.join(sorted(strategy_ids)) + ':' + '/'.join(sorted(roles)),
                'strategy_ids': sorted(strategy_ids), 'roles': sorted(roles),
                'symbol': instrument.symbol,
                'age_seconds': round(age, 1) if age is not None else None,
                'last_tick': (self.market_feed.last_tick_timestamp[security_id].isoformat()
                              if security_id in self.market_feed.last_tick_timestamp else None),
                'state': state,
            }
            if (age is None and not startup_grace) or (age is not None and age > 30):
                stale.append((instrument, age))
            if age is not None and age > 10:
                last_retry = self._last_instrument_resubscribe.get(security_id, 0)
                if monotonic-last_retry >= 20:
                    self._last_instrument_resubscribe[security_id] = monotonic
                    resubscribe.append(instrument)
        if resubscribe and self.market_feed.resubscribe(resubscribe):
            self._data_health_counters['resubscriptions'] += 1
            self.store.event('WARNING', 'MARKET_INSTRUMENTS_RESUBSCRIBED',
                             strategy_id='GLOBAL',
                             security_ids=[item.security_id for item in resubscribe])
        degraded = bool(stale)
        previous = self.data_degraded
        self.data_degraded = degraded
        if degraded and not previous:
            self._data_health_counters['stale_incidents'] += 1
            self.store.event('WARNING', 'MARKET_DATA_DEGRADED', strategy_id='GLOBAL',
                             instruments=[item.security_id for item, _ in stale])
        elif previous and not degraded:
            self._data_health_counters['recoveries'] += 1
            self.store.event('INFO', 'MARKET_DATA_RECOVERED', strategy_id='GLOBAL')
        core_stale = any(item.instrument_type == 'INDEX' for item, _ in stale)
        if (degraded and core_stale and monotonic-self.last_stale_reconnect > 60):
            self.last_stale_reconnect = monotonic
            self._data_health_counters['reconnects'] += 1
            self.market_feed.force_reconnect()
        self._data_health = {
            'state': 'DEGRADED' if degraded else 'HEALTHY',
            'checked_at': now.isoformat(), 'instruments': items,
            'counters': dict(self._data_health_counters),
        }

    def _prune_subscriptions(self):
        if not self.prepared:
            return
        now = time_module.monotonic()
        if now - getattr(self, '_last_subscription_prune', 0) < 10:
            return
        self._last_subscription_prune = now
        wanted = {}
        def keep(instrument):
            if instrument is not None:
                wanted[instrument.security_id] = instrument
        for worker in self._all_workers():
            for name in ('spot', 'nifty', 'call', 'put'):
                keep(getattr(worker, name, None))
            for instrument in getattr(worker, 'contracts', {}).values():
                keep(instrument)
            for instrument in getattr(worker, 'indices', {}).values():
                keep(instrument)
            # Contracts a worker watches besides call/put, e.g. N2's premium order strikes.
            extra = getattr(worker, 'extra_market_instruments', None)
            for instrument in (extra() if callable(extra) else ()):
                keep(instrument)
            position = worker.position
            if position:
                keep(self._subscribed_instruments.get(position.security_id))
        manual = getattr(self, 'manual_positions', None)
        if manual is not None:
            for record in list(manual.records.values()):
                keep(manual._instrument(record))
            for order in list(getattr(manual, 'active_orders', [])):
                keep(self._subscribed_instruments.get(str(order.get('securityId'))))
        for order in list(getattr(self.live_broker, '_order_updates', {}).values()):
            if str(order.get('orderStatus', '')).upper() in OPEN_ORDER_STATUSES:
                keep(self._subscribed_instruments.get(str(order.get('securityId'))))
        unused = getattr(self, '_unused_subscriptions', {})
        for key, instrument in self._subscribed_instruments.items():
            if key in wanted:
                unused.pop(key, None)
            elif now - unused.setdefault(key, now) < 30:
                keep(instrument)
        self._unused_subscriptions = unused
        removed = set(self._subscribed_instruments) - set(wanted)
        if not removed:
            return
        self.market_feed.replace_instruments(wanted.values())
        self._subscribed_instruments = wanted
        for worker in self._all_workers():
            for mapping_name in ('candles', '_quotes'):
                mapping = getattr(worker, mapping_name, {})
                for key in removed:
                    mapping.pop(key, None)
        for key in removed:
            self.latest_prices.pop(key, None)
            self._completed_candle_cache.pop(key, None)
            unused.pop(key, None)
        service = getattr(self.rest, '_history_service', None)
        if service is not None:
            service.retain(wanted.values())
        self.store.event('INFO', 'UNUSED_SUBSCRIPTIONS_REMOVED', count=len(removed))

    def _prepare_retry_delay(self, error: str, mono: float) -> float:
        """Seconds until the next prepare attempt after ``error``."""
        if 'refreshing in background' not in error:
            self._prepare_fast_since = None
            return PREPARE_RETRY_SECONDS
        since = getattr(self, '_prepare_fast_since', None)
        if since is None:
            self._prepare_fast_since = since = mono
        return (PREPARE_FAST_RETRY_SECONDS if mono - since < PREPARE_FAST_RETRY_WINDOW
                else PREPARE_RETRY_SECONDS)

    def _prepare_all(self, now: datetime) -> bool:
        # One worker at a time, Quick Scalp (Nifty, then Sensex) first. A finished step is kept
        # for the day, so a retry (a later worker still loading history) does not redo its REST
        # calls, and after a slow step the loop drains the tick queue before the next: the trading
        # thread is never held for the whole prepare (on 26 Nov 2026 that queued ticks ~10 s
        # behind at 09:16). Returns False when it paused and should continue on the next pass.
        steps = [("qs", self.existing_worker), ("sensex_qs", self.sensex_existing_worker),
                 ("ma", self.ma_worker), ("consensus", self.index_consensus_worker)]
        if self._st_arm_active:
            steps.append(("st_arm", self.nifty_st_arm_worker))
        steps += [(f"sensex:{id(worker)}", worker) for worker in self.sensex_workers
                  if worker is not self.sensex_existing_worker
                  and (worker is not self.sensex_index_consensus_worker or self._sensex_st_active)]
        cache = getattr(self, '_prepare_steps_done', None)
        if not cache or cache[0] != now.date():
            cache = self._prepare_steps_done = (now.date(), {})
        done_steps = cache[1]
        for name, worker in steps:
            if name in done_steps:
                continue
            quick_scalp = name in ("qs", "sensex_qs")
            if quick_scalp and self._prepare_waits_for_option_chain(worker, now):
                return False                 # come back after the ticks instead of sleeping
            step_started = time_module.monotonic()
            if quick_scalp:
                done_steps[name] = worker.prepare(
                    now, self.rest, self.started_at, self._completed_candle_cache)
                self._on_new_instruments(done_steps[name])
            else:
                done_steps[name] = worker.prepare(now, self.rest, self.started_at)
            remaining = [n for n, _ in steps if n not in done_steps]
            if remaining and time_module.monotonic() - step_started > PREPARE_SLICE_SECONDS:
                LOG.info("[GLOBAL] Prepare paused after %s to drain ticks; %d step(s) left", name, len(remaining))
                return False
        exg_contracts = done_steps.get("qs", [])
        sensex_existing_contracts = done_steps.get("sensex_qs", [])
        ma_contracts = done_steps.get("ma", [])
        consensus_contracts = done_steps.get("consensus", [])
        st_arm_contracts = done_steps.get("st_arm", [])
        sensex_contracts = [done_steps[name] for name, _ in steps if name.startswith("sensex:")]

        # The candle builder keys by security ID; reject cross-exchange ID collisions.
        all_instruments: dict[str, Instrument] = {}
        for inst in (self.spot, self.bank_nifty,
                     self.sensex_existing_worker.spot, *sensex_existing_contracts,
                     *exg_contracts, *ma_contracts, *consensus_contracts, *st_arm_contracts,
                     *(inst for contracts in sensex_contracts for inst in contracts)):
            previous = all_instruments.get(inst.security_id)
            if previous is not None and previous.exchange_segment != inst.exchange_segment:
                raise BrokerError(f"Security ID {inst.security_id} is shared by {previous.exchange_segment} and {inst.exchange_segment}; cannot safely subscribe")
            all_instruments[inst.security_id] = inst

        self.market_feed.set_instruments(list(all_instruments.values()))
        self._subscribed_instruments = all_instruments
        self._prepare_steps_done = None          # a later re-prepare starts fresh
        self.prepared = True
        self._data_health_started_at = time_module.monotonic()
        self.needs_backfill = True
        self.entry_resume_at = now
        LOG.info("[GLOBAL] All strategies prepared. Subscribed to %d instruments.", len(all_instruments))
        return True

    def _prepare_waits_for_option_chain(self, worker, now: datetime) -> bool:
        """True when this Quick Scalp step would read the option chain before Dhan's ~3 s chain
        spacing has passed. That read would sleep out the gap on the trading thread (Nifty and
        Sensex share one pacing clock), so the step waits for a later timer pass instead."""
        reads_chain = getattr(worker, "prepare_reads_option_chain", None)
        chain_wait = getattr(self.rest, "option_chain_wait", None)
        if reads_chain is None or chain_wait is None or not reads_chain(now):
            return False
        wait = chain_wait()
        if wait <= 0:
            return False
        LOG.info("[GLOBAL] Prepare of %s waits %.1fs for Dhan's option-chain spacing",
                 getattr(worker, "strategy_id", "?"), wait)
        return True

    def _try_backfill(self, now: datetime) -> None:
        monotonic = time_module.monotonic()
        if monotonic < getattr(self, '_backfill_retry_at', 0):
            return
        try:
            self._backfill(now)
            self._backfill_error = None
            self._backfill_retry_at = 0
        except Exception as exc:
            # Keep reconciliation and exit maintenance alive while entries wait.
            self.feed_safe = False
            self.needs_backfill = True
            self._backfill_error = f'{type(exc).__name__}: {exc}'
            self._backfill_retry_at = monotonic + 5
            self.existing_worker.set_phase('BACKFILL_RETRY', self._backfill_error)
            self.store.event('ERROR', 'BACKFILL_RETRY', error=self._backfill_error,
                             strategy_id='GLOBAL')

    def _backfill(self, now: datetime) -> None:
        def history(instrument, start, end):
            cached = getattr(self.rest, 'cached_intraday', None)
            if cached is not None:
                return cached(instrument, start, end, require_current=True)
            return self.rest.intraday(instrument, start, end)
        current_minute = now.replace(second=0, microsecond=0)
        day_start = datetime.combine(now.date(), MARKET_OPEN, IST)
        indicator_history_start = day_start - timedelta(days=7)
        # Backfill NIFTY spot for existing worker
        spot_history = history(self.spot, day_start, now)
        for candle in spot_history:
            if candle.timestamp < current_minute:
                self.existing_worker.on_completed_candle(candle, from_rest=True)
        for side, instrument in self.existing_worker.contracts.items():
            last = self.existing_worker.last_completed.get(
                instrument.security_id, day_start - timedelta(minutes=1))
            start = max(day_start, last)
            candles = history(instrument, start, now)
            for candle in candles:
                if candle.timestamp >= current_minute or candle.timestamp <= last:
                    continue
                self.existing_worker.on_completed_candle(candle, from_rest=True)
        sensex_spot = self.sensex_existing_worker.spot
        for candle in (history(sensex_spot, day_start, now)
                       if self.sensex_existing_worker.settings.existing_strategy_enabled else []):
            if candle.timestamp < current_minute:
                self.sensex_existing_worker.on_completed_candle(candle, from_rest=True)
        for instrument in self.sensex_existing_worker.contracts.values():
            last = self.sensex_existing_worker.last_completed.get(
                instrument.security_id, day_start - timedelta(minutes=1))
            for candle in history(instrument, max(day_start, last), now):
                if last < candle.timestamp < current_minute:
                    self.sensex_existing_worker.on_completed_candle(candle, from_rest=True)
        for worker in (self.ma_worker, self.sensex_ma_worker, self.index_consensus_worker,
                       self.nifty_st_arm_worker, self.sensex_index_consensus_worker):
            if not worker.prepared or not worker.settings.ma_crossover_enabled:
                continue
            for inst in (worker.nifty, worker.call, worker.put):
                if inst is None:
                    continue
                bars = [c for c in history(inst, indicator_history_start, now)
                        if c.timestamp < current_minute]
                if isinstance(worker, MaCrossoverWorker):
                    worker.candles[inst.security_id] = bars
                    if inst.security_id == worker.nifty.security_id:
                        from .marketdata import aggregate_1m_to_3m
                        worker.nifty_candles_3m = aggregate_1m_to_3m(bars)
                else:
                    from .marketdata import aggregate_1m_to_3m
                    worker.strategy.candles_1m[inst.security_id] = bars
                    worker.strategy.candles_3m[inst.security_id] = aggregate_1m_to_3m(bars)
        for worker, active in ((self.index_consensus_worker, True),
                               (self.nifty_st_arm_worker, self._st_arm_active),
                               (self.sensex_index_consensus_worker, self._sensex_st_active)):
            if active:
                worker.backfill_indices(now, self.rest)
        manual = getattr(self, 'manual_positions', None)
        if manual is not None:
            manual.rewarm()
        # Deployments re-backfill whenever this changes.
        self._backfill_generation = getattr(self, '_backfill_generation', 0) + 1
        self.needs_backfill = False
        self.entry_resume_at = current_minute
        self.existing_worker.entry_resume_at = current_minute
        self.sensex_existing_worker.entry_resume_at = current_minute
        self.feed_safe = self.market_feed.connected
        if self.feed_safe:
            self.existing_worker.set_phase("MONITORING")
            if self.sensex_existing_worker.settings.existing_strategy_enabled:
                self.sensex_existing_worker.set_phase("MONITORING")

    def _reconcile_positions(self) -> None:
        now_mono = time_module.monotonic()
        worker = self.ma_worker
        if (worker.position is not None and worker.mode == "live"
                and now_mono - worker.last_reconcile >= self.settings.reconcile_seconds):
            worker.last_reconcile = now_mono
            try:
                result = worker.broker.reconcile(worker.position)
                if result is not None:
                    worker.finish_close(result)
            except SnapshotRefreshing:
                pass                     # our own fill's balance re-read is in flight
            except Exception as exc:
                self.store.event("ERROR", "RECONCILE_FAILED", error=str(exc), strategy_id=worker.strategy_id)
        exg_pos = self.existing_worker.position
        if (exg_pos is not None
                and self.existing_worker.mode == "live"
                and exg_pos.broker_order_id
                and now_mono - self.existing_worker.last_reconcile >= self.settings.reconcile_seconds):
            self.existing_worker.last_reconcile = now_mono
            try:
                result = self.existing_worker.broker.reconcile(exg_pos)
                if result is not None:
                    self.existing_worker.finish_close(result)
            except SnapshotRefreshing:
                pass                     # our own fill's balance re-read is in flight
            except Exception as exc:
                self.store.event("ERROR", "RECONCILE_FAILED", error=str(exc),
                                 strategy_id=self.existing_worker.strategy_id)

        # Deployments hold the live positions since the built-ins were parked: without this a
        # broker SL fill was only noticed if the worker's own exit happened to run.
        deployments = getattr(self, "deployments", None)
        for worker in (self.index_consensus_worker, self.nifty_st_arm_worker,
                       *self.sensex_workers,
                       *(deployments.workers() if deployments is not None else ())):
            if (worker is None or worker.position is None or worker.mode != "live"
                    or now_mono - worker.last_reconcile < self.settings.reconcile_seconds):
                continue
            worker.last_reconcile = now_mono
            try:
                settle = getattr(worker, "settle_filled_reentry_stop", None)
                if settle is not None:
                    settle()             # before the quantity check below, which it would fail
                result = worker.broker.reconcile(worker.position)
                if result is not None:
                    worker.finish_close(result)
            except SnapshotRefreshing:
                pass                     # our own fill's balance re-read is in flight
            except Exception as exc:
                self.store.event("ERROR", "RECONCILE_FAILED", error=str(exc),
                                 strategy_id=worker.strategy_id)

    def _on_new_instruments(self, new_instruments: list[Instrument]) -> None:
        if not new_instruments:
            return
        for inst in new_instruments:
            previous = self._subscribed_instruments.get(inst.security_id)
            if previous is not None and previous.exchange_segment != inst.exchange_segment:
                raise BrokerError(f"Security ID {inst.security_id} is shared by {previous.exchange_segment} and {inst.exchange_segment}; cannot safely subscribe")
        self.market_feed.set_instruments(new_instruments)
        self._subscribed_instruments.update({inst.security_id: inst for inst in new_instruments})
        LOG.info("[GLOBAL] Dynamic strike switch: subscribed to %d new instruments: %s",
                 len(new_instruments), [i.symbol for i in new_instruments])

    def _on_completed_candle(self, candle: Candle) -> None:
        now = datetime.now(IST)
        self._completed_candle_cache[candle.security_id] = candle
        manual = getattr(self, 'manual_positions', None)
        if manual is not None and self.feed_safe and not self.needs_backfill:
            manual.on_candle(candle, now)
        # 1. Aggregate 3-Minute Candle & Feed to VWMA first so 3M setup is updated
        three_m = self.three_minute_aggregator.add_1m_candle(candle)
        if three_m is not None:
            self.ma_worker.on_completed_candle_3m(three_m)
            self.sensex_ma_worker.on_completed_candle_3m(three_m)

        # 2. Feed to Existing Strategy
        self.existing_worker.on_completed_candle(candle)

        self.ma_worker.on_completed_candle(candle, now, self.check_can_enter)
        self.index_consensus_worker.on_completed_candle(candle, now, self.check_can_enter)
        if self._st_arm_active:
            self.nifty_st_arm_worker.on_completed_candle(candle, now, self.check_can_enter)
        if self._sensex_st_active:
            self.sensex_index_consensus_worker.on_completed_candle(candle, now, self.check_can_enter)
        self.sensex_existing_worker.on_completed_candle(candle)
        self.sensex_ma_worker.on_completed_candle(candle, now, self.check_can_enter)
        self.deployments.on_completed_candle(candle, now)

    def _handle_tick(self, tick: Tick) -> None:
        tick_received_ns = time_module.perf_counter_ns()
        previous = self.latest_prices.get(tick.security_id)
        if previous is not None:
            self.tick_directions[tick.security_id] = (
                1 if tick.price > previous else -1 if tick.price < previous else 0)
        self.latest_prices[tick.security_id] = tick.price
        for extreme in self.__dict__.get('_extreme_by_sec', {}).get(tick.security_id, ()):
            if tick.price < extreme['low']:
                extreme['low'] = tick.price
            if tick.price > extreme['high']:
                extreme['high'] = tick.price
        # Ingest tick into 1-minute candle builder
        completed = self.builder.ingest(tick)
        for candle in completed:
            self._on_completed_candle(candle)

        if not self.prepared:
            # Quick Scalp is deliberately prepared and subscribed first. It can
            # act on the first post-09:16 tick while slower strategies finish
            # their own REST preparation in the main loop.
            running = self.builder.running(tick.security_id)
            for worker in (self.existing_worker, self.sensex_existing_worker):
                if worker.prepared:
                    worker.on_tick(
                        tick, running_candle=running, feed_safe=True,
                        needs_backfill=False,
                        check_can_enter=self._check_can_enter_before_prepare,
                        received_ns=tick_received_ns)
            return

        # Check dynamic strike switch for strategies on spot ticks
        if tick.security_id == self.spot.security_id:
            self.ma_worker.check_dynamic_strike_switch(
                tick.price, tick.timestamp, self.rest, self._on_new_instruments)
        if tick.security_id == self.sensex_existing_worker.spot.security_id:
            self.sensex_ma_worker.check_dynamic_strike_switch(
                tick.price, tick.timestamp, self.rest, self._on_new_instruments)

        # Pass tick to Existing Strategy
        running = self.builder.running(tick.security_id)
        self.existing_worker.on_tick(
            tick, running_candle=running, feed_safe=self.feed_safe,
            needs_backfill=self.needs_backfill, check_can_enter=self.check_can_enter,
            received_ns=tick_received_ns)
        self.ma_worker.on_tick(tick)
        self.index_consensus_worker.on_tick(tick)
        if self._st_arm_active:
            self.nifty_st_arm_worker.on_tick(tick)
        if self._sensex_st_active:
            self.sensex_index_consensus_worker.on_tick(tick)
        self.sensex_existing_worker.on_tick(
            tick, running_candle=running, feed_safe=self.feed_safe,
            needs_backfill=self.needs_backfill, check_can_enter=self.check_can_enter,
            received_ns=tick_received_ns)
        self.sensex_ma_worker.on_tick(tick)
        self.deployments.on_tick(tick, running, tick_received_ns)

        # Manual-position bookkeeping may perform exit work. Keep it behind the
        # latency-sensitive Quick Scalp evaluation for the same market tick.
        manual = getattr(self, 'manual_positions', None)
        if manual is not None:
            manual.on_tick(
                tick,
                allow_exits=self.feed_safe and not self.needs_backfill,
            )


    def _status_recent_with_ltp(self, today_date: date) -> dict[str, Any]:
        recent = self.store.status(trading_date=today_date)
        trades = recent.get("trades", [])
        for tr in trades:
            sec_id = str(tr.get("security_id", ""))
            if tr.get("status") == "OPEN":
                tr["ltp"] = self.latest_prices.get(sec_id) or tr.get("entry_price")
            else:
                tr["ltp"] = tr.get("exit_price") or self.latest_prices.get(sec_id)
        return recent

    def _token_expiry_iso(self) -> str | None:
        validity = getattr(self, "_token_validity", None)
        if not validity:
            return None
        cached = getattr(self, "_token_expiry_cache", None)
        if cached and cached[0] == validity:
            return cached[1]
        parsed = self._parse_token_expiry(validity)
        self._token_expiry_cache = (validity, parsed)
        return parsed

    @staticmethod
    def _parse_token_expiry(validity) -> str | None:
        for pattern in ("%d/%m/%Y %H:%M", "%d/%m/%Y %H:%M:%S"):
            try:
                return datetime.strptime(str(validity), pattern).replace(tzinfo=IST).isoformat()
            except ValueError:
                pass
        try:
            expiry = datetime.fromisoformat(str(validity).replace("Z", "+00:00"))
            return (expiry if expiry.tzinfo else expiry.replace(tzinfo=IST)).isoformat()
        except ValueError:
            return None

    def status(self) -> dict[str, Any]:
        if getattr(self, '_snapshot_only', False):
            snapshot = getattr(self, '_published_status', None)
            return deepcopy(snapshot) if snapshot is not None else {
                'ok': True, 'phase': 'INITIALIZING', 'message': 'Preparing status',
                'timestamp': datetime.now(IST).isoformat(),
                'operational_halted': self.operational_halted,
                'feed_safe_for_entries': False}
        return self._build_status()

    def _build_status(self) -> dict[str, Any]:
        self._enforce_restart_pause_flags()
        exg_status = self.existing_worker.status(self.latest_prices)
        ma_worker = getattr(self, "ma_worker", None)
        ma_status = ma_worker.status(self.latest_prices) if ma_worker is not None else {"enabled": False, "phase": "DISABLED"}
        consensus_worker = getattr(self, "index_consensus_worker", None)
        consensus_status = consensus_worker.status(self.latest_prices) if consensus_worker else {}
        if consensus_worker and not consensus_worker.position and not consensus_worker.manual_paused:
            if not self.feed_safe or self.needs_backfill:
                consensus_status['conditions']['blocking_reason'] = 'WAITING_FOR_SAFE_FEED_AND_BACKFILL'
        st_arm_worker = getattr(self, "nifty_st_arm_worker", None)
        st_arm_status = st_arm_worker.status(self.latest_prices) if st_arm_worker else {}
        sensex_workers = tuple(getattr(self, "sensex_workers", ()))
        sensex_statuses = [worker.status(self.latest_prices) for worker in sensex_workers]
        disabled_sensex = {"enabled": False, "phase": "DISABLED"}
        sensex_existing_status = next((status for worker, status in zip(
            sensex_workers, sensex_statuses)
            if getattr(worker, 'strategy_id', '') == 'SENSEX_EXISTING'), disabled_sensex)
        sensex_merged_status = next((status for worker, status in zip(
            sensex_workers, sensex_statuses)
            if getattr(worker, 'strategy_id', '') == 'SENSEX_MA_CROSSOVER'), disabled_sensex)
        for worker, result in ((self.existing_worker, exg_status),
                               (ma_worker, ma_status), (consensus_worker, consensus_status),
                               (st_arm_worker, st_arm_status),
                               *zip(sensex_workers, sensex_statuses)):
            if worker is not None and hasattr(worker, "trade_controls"):
                result['restart_paused'] = worker.strategy_id in getattr(self, '_restart_paused_strategy_ids', set())
                result["execution_broker"] = getattr(worker, "execution_broker", "dhan")
                result["zerodha_execution_enabled"] = bool(getattr(getattr(self, "broker_selection", None), "enabled", False))
                result["trade_controls"] = worker.trade_controls()
                result['entry_lot_sizes'] = {}
                for side in ('CALL', 'PUT'):
                    instrument = (getattr(worker, 'contracts', {}).get(side)
                                  if getattr(worker, 'is_s1', False) else
                                  getattr(worker, 'call' if side == 'CALL' else 'put', None))
                    result['entry_lot_sizes'][side] = getattr(instrument, 'lot_size', None)
                result["exit_plan"] = worker.position.exit_plan if worker.position else None
        today_date = self.trading_date or datetime.now(IST).date()
        recent = self._status_recent_with_ltp(today_date)
        pnl_by_mode = self.store.pnl_by_mode(today_date)
        for trade in recent.get("trades", []):
            if trade.get("status") != "OPEN":
                continue
            mode = str(trade.get("execution_mode", "paper")).lower()
            if mode not in pnl_by_mode:
                continue
            quantity = int(trade.get("remaining_quantity") or trade.get("quantity") or 0)
            ltp = float(trade.get("ltp") or trade.get("entry_price") or 0)
            entry = float(trade.get("entry_price") or 0)
            pnl_by_mode[mode]["open_pnl"] = pnl_by_mode[mode].get("open_pnl", 0.0) + (ltp - entry) * quantity
        for values in pnl_by_mode.values():
            values.setdefault("open_pnl", 0.0)
            values["total_pnl"] = values["realized_pnl"] + values["open_pnl"]
        self._track_floating_peaks(today_date, pnl_by_mode)
        combined_pnl = sum(values["total_pnl"] for values in pnl_by_mode.values())
        account = (self._dhan_account_snapshot()
                   if getattr(self, "credentials_ready", False)
                   else dict(getattr(self, "_account_snapshot", {
                       "available": None, "utilized": None,
                       "withdrawable": None, "overall_pnl": None,
                       "estimated_charges": None,
                       "approx_pnl_after_charges": None,
                       "charges_captured_at": None,
                       "error": None})))
        manual_status = (self.manual_positions.status()
                         if getattr(self, 'manual_positions', None) else {})
        broker_pnl = account.get("overall_pnl")
        algo_pnl = float(pnl_by_mode["live"]["total_pnl"])
        if (not account.get("error") and broker_pnl is not None
                and math.isfinite(float(broker_pnl))):
            # Dhan's position ledger is authoritative for the whole account.
            # Manual fills can overlap in one contract, so summing reconstructed
            # cycles can double-count them. The residual keeps all three header
            # figures exact: Manual + Algo = Dhan.
            manual_status["order_book_total_pnl"] = manual_status.get("total_pnl")
            manual_status["total_pnl"] = float(broker_pnl) - algo_pnl
            manual_status["pnl_source"] = "DHAN_ACCOUNT_RESIDUAL"
        account = self._dashboard_dhan_account(
            account, algo_pnl,
            float(manual_status.get("total_pnl") or 0.0))
        self._track_after_charges_peak(today_date, account)
        bank_nifty = getattr(self, "bank_nifty", None)
        nifty_spot = getattr(self, "spot", None)
        sensex_worker = getattr(self, "sensex_existing_worker", None)
        sensex_spot = getattr(sensex_worker, "spot", None)
        directions = getattr(self, "tick_directions", {})

        return {
            "ok": all(value.get("phase") not in {"ENTRY_FAILED", "EXIT_FAILED_PROTECTIVE_STOP_ACTIVE"}
                      for value in (exg_status, ma_status, consensus_status, st_arm_status,
                                    *sensex_statuses)),
            "timestamp": datetime.now(IST).isoformat(),
            "mode": self.settings.mode,
            "existing_mode": exg_status.get("mode", self.settings.mode),
            "phase": exg_status["phase"],
            "message": exg_status["message"],
            "market_feed_connected": self.market_feed.connected,
            "feed_safe_for_entries": self.feed_safe and not self.needs_backfill,
            "pending_market_events": self.events.qsize() if hasattr(self, 'events') else 0,
            "operational_halted": getattr(self, 'operational_halted', False),
            "consumer_lag_seconds": getattr(self, '_consumer_lag_seconds', None),
            "history_service": self.rest._history_service.status() if getattr(getattr(self, 'rest', None), '_history_service', None) else {},
            "subscription_count": len(getattr(self, '_subscribed_instruments', {})),
            "execution_budget": self.live_broker.execution_budget.status() if getattr(self.live_broker, 'execution_budget', None) else {},
            "governance": self.governance.status() if hasattr(self, 'governance') else {},
            "data_health": getattr(self, '_data_health', {
                'state': 'INITIALIZING', 'instruments': {}, 'counters': {}}),
            "trading_date": self.trading_date.isoformat() if self.trading_date else None,
            "credentials": {
                "token_expires_at": self._token_expiry_iso(),
                "token_auto_renew": dict(getattr(self, "_token_renewal_state", None) or {}),
                "client_id": getattr(self.settings, "client_id", ""),
                "access_token_configured": bool(getattr(self.settings, "access_token", "")),
                "restart_service_enabled": os.getenv(
                    "DASHBOARD_ALLOW_SERVICE_RESTART", "").strip().lower()
                    in {"1", "true", "yes", "on"},
            },
            "recovery": {
                "backfill_pending": getattr(self, 'needs_backfill', False),
                "backfill_error": getattr(self, '_backfill_error', None),
                "restart_paused_strategies": sorted(getattr(self, '_restart_paused_strategy_ids', set())),
            },
            "expiry": self.existing_worker.expiry.isoformat() if self.existing_worker.expiry else None,
            "nifty_spot": ma_status.get("nifty_spot") or exg_status.get("nifty_spot"),
            "nifty_vwap": exg_status.get("nifty_vwap"),
            "index_ticks": {
                "NIFTY": {"ltp": self.latest_prices.get(nifty_spot.security_id) if nifty_spot else None,
                          "direction": directions.get(nifty_spot.security_id, 0) if nifty_spot else 0},
                "BANK_NIFTY": {"ltp": self.latest_prices.get(bank_nifty.security_id) if bank_nifty else None,
                               "direction": directions.get(bank_nifty.security_id, 0) if bank_nifty else 0},
                "SENSEX": {"ltp": self.latest_prices.get(sensex_spot.security_id) if sensex_spot else None,
                           "direction": directions.get(sensex_spot.security_id, 0) if sensex_spot else 0},
            },
            "parameters": exg_status["parameters"],
            "realized_pnl": exg_status["realized_pnl"],
            "manual_paused": exg_status["manual_paused"],
            "day_locked": exg_status["day_locked"],
            "legs": exg_status["legs"],
            "position": exg_status["position"],
            "recent": recent,
            "pnl_by_mode": pnl_by_mode,
            "dhan_account": account,
            "manual_positions": manual_status,
            "existing_strategy": exg_status,
            "ma_crossover_strategy": ma_status,
            "index_consensus_strategy": consensus_status,
            "nifty_st_arm_strategy": st_arm_status,
            "deployments": self.deployments.status(self.latest_prices),
            "parked_builtins": sorted(getattr(self, "_parked_builtins", set())),
            "option_greeks": self._greeks_snapshot(),
            "oi_profiles": self._oi_profiles_snapshot(),
            "position_levels": self._position_levels(),
            "position_edits": self._open_position_edits(),
            "position_extremes": {trade_id: {'low': value['low'], 'high': value['high'],
                                              'seeded': value['seeded']}
                                   for trade_id, value in self.__dict__.get('_extremes', {}).items()},
            "index_prices": {str(sid): self.latest_prices.get(str(sid)) for sid in (
                self.settings.nifty_security_id, getattr(self.settings, 'sensex_security_id', '51'))},
            "sensex_index_consensus_strategy": next((value for value in sensex_statuses if value.get("strategy_id") == "SENSEX_INDEX_CONSENSUS"), {}),
            "sensex_existing_strategy": sensex_existing_status,
            "sensex_ma_crossover_strategy": sensex_merged_status,
            "global_risk": {
                "halt_reason": getattr(self, "halt_reason", None),
                "halted_at": getattr(self, "halted_at", None),
                "closed_profit_halt_rupees": getattr(self, "closed_profit_halt_rupees",
                                                      DEFAULT_PROFIT_HALT_RUPEES),
                "trailing_floor": self._trailing_floor_status(),
                "combined_realized_pnl": combined_pnl,
                "live_realized_pnl": pnl_by_mode["live"]["realized_pnl"],
                "paper_realized_pnl": pnl_by_mode["paper"]["realized_pnl"],
                "global_max_daily_loss": getattr(self.settings, "global_max_daily_loss_rupees", None),
                "global_pnl_lock": getattr(self, "global_pnl_lock", None),
                "global_pnl_lock_triggered": getattr(
                    self, "global_pnl_lock_triggered", False),
                "algo_running_pnl": combined_pnl,
                "no_trade_zones": self._no_trade_zones_status(),
                "allow_parallel_strategy_positions": getattr(self.settings, "allow_parallel_strategy_positions", True),
                "allow_opposite_strategy_positions": getattr(self.settings, "allow_opposite_strategy_positions", False),
                "operational_halted": getattr(self, "operational_halted", False),
                "telegram_muted": getattr(self.telegram, "muted", False),
            },
        }


def configure_logging(log_file: Path, verbose: bool = False) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    level = logging.DEBUG if verbose else logging.INFO
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)
    root.addHandler(console)
    root.addHandler(file_handler)


def install_signal_handlers(bot: TradingBot) -> None:
    def stop(_signum: int, _frame: object) -> None:
        bot.request_stop()
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
