from __future__ import annotations

from datetime import date, datetime, time, timedelta
from dataclasses import is_dataclass, replace
import logging
import math
import os
from pathlib import Path
import queue
import signal
import threading
from types import SimpleNamespace
import time as time_module
from typing import Any
from zoneinfo import ZoneInfo

from .broker import BrokerError, DhanLiveBroker, ExecutionBroker, PaperBroker
from .config import Settings
from .dashboard import DashboardServer
from .marketdata import (DhanApiError, DhanMarketFeed, DhanOrderFeed,
                         DhanRestClient, MinuteCandleBuilder,
                         ThreeMinuteCandleAggregator)
from .models import Candle, Instrument, Side, Tick
from .store import StateStore
from .telegram import TelegramBot
from .workers import ExistingStrategyWorker, VwmaStrategyWorker
from .ma_worker import MaCrossoverWorker

IST = ZoneInfo("Asia/Kolkata")
LOG = logging.getLogger(__name__)
MARKET_OPEN = time(9, 15)
PREPARE_AT = time(9, 16)
MARKET_CLOSED = time(15, 31)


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
        # Every strategy starts in paper mode. Live trading remains an explicit,
        # per-card dashboard choice and is never inferred from the process mode.
        paper_values = {"mode": "paper"}
        paper_settings = (replace(settings, **paper_values) if is_dataclass(settings)
                          else SimpleNamespace(**{**vars(settings), **paper_values}))
        self.broker: ExecutionBroker = self.paper_broker
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=20000)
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
            vwma_enabled=sensex_enabled and settings.vwma_enabled,
            ma_crossover_enabled=sensex_enabled and getattr(settings, "ma_crossover_enabled", False),
        )
        sensex_settings = (replace(paper_settings, **sensex_values) if is_dataclass(paper_settings)
                           else SimpleNamespace(**{**vars(settings), **sensex_values}))
        self.sensex_existing_worker = ExistingStrategyWorker(
            sensex_settings, self.store, self.paper_broker, self.telegram,
            live_broker=self.live_broker, paper_broker=self.paper_broker)
        self.sensex_vwma_worker = VwmaStrategyWorker(
            sensex_settings, self.store, self.paper_broker, self.telegram,
            live_broker=self.live_broker, paper_broker=self.paper_broker)
        self.sensex_ma_worker = MaCrossoverWorker(
            sensex_settings, self.store, self.paper_broker, self.telegram,
            live_broker=self.live_broker, paper_broker=self.paper_broker)
        self.sensex_workers = (
            self.sensex_existing_worker, self.sensex_vwma_worker,
            self.sensex_ma_worker)
        for worker in (self.vwma_worker, self.ma_worker, self.sensex_vwma_worker, self.sensex_ma_worker):
            worker._can_enter_callback = self.check_can_enter
        if self.live_broker is not None:
            self.live_broker.tracked_positions = lambda: [
                worker.position for worker in (self.existing_worker, self.vwma_worker, self.ma_worker, *self.sensex_workers)
                if worker.mode == "live" and worker.position is not None]

        has_live = (
            settings.mode == "live"
            or getattr(self.existing_worker, "mode", settings.mode) == "live"
            or getattr(self.vwma_worker, "mode", settings.mode) == "live"
            or getattr(self.ma_worker, "mode", settings.mode) == "live"
            or any(worker.mode == "live" for worker in self.sensex_workers)
        )
        self.order_feed = (DhanOrderFeed(
            settings.client_id, settings.access_token, settings.order_feed_url,
            lambda update: self._enqueue("order", update))
            if (has_live and settings.client_id and settings.access_token) else None)

        # Backwards compatibility handles for legacy tests / references
        self.strategy = self.existing_worker.strategy
        self.risk = self.existing_worker.risk

        self.dashboard = DashboardServer(
            settings.dashboard_host, settings.dashboard_port,
            settings.dashboard_username, settings.dashboard_password,
            self.status, self.control,
            conditions_provider=self.vwma_worker.conditions_snapshot,
            store=self.store)

        self.stop_requested = threading.Event()
        self.trading_date: date | None = None
        self.latest_prices: dict[str, float] = {}
        self.tick_directions: dict[str, int] = {}
        self.prepared = False
        self.feed_safe = False
        self.needs_backfill = False
        self.entry_resume_at: datetime | None = None
        self.last_prepare_attempt = 0.0
        self.last_stale_reconnect = 0.0
        self.credentials_ready = False
        self._status_lock = threading.RLock()
        self.started_at: datetime = datetime.now(IST)
        self._account_snapshot: dict[str, Any] = {
            "available": None, "utilized": None, "withdrawable": None,
            "overall_pnl": None, "error": None,
        }
        self._account_snapshot_at = 0.0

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

    def check_can_enter(self, requesting_strategy_id: str, side: Side) -> tuple[bool, str]:
        """Cross-strategy validation: global risk and directional conflicts."""
        if not getattr(self, "feed_safe", True) or getattr(self, "needs_backfill", False):
            return False, "FEED_RECOVERY_OR_STALE_DATA"
        workers = (self.existing_worker, self.vwma_worker)
        ma_worker = getattr(self, "ma_worker", None)
        if ma_worker is not None:
            workers = workers + (ma_worker,)
        workers = workers + tuple(getattr(self, "sensex_workers", ()))
        requesting_worker = next(
            (worker for worker in workers if worker.strategy_id == requesting_strategy_id), None)
        requesting_mode = getattr(requesting_worker, "mode", self.settings.mode)
        same_mode_workers = tuple(
            worker for worker in workers if getattr(worker, "mode", self.settings.mode) == requesting_mode)

        # A protective stop may fill just before another strategy enters.
        # Book confirmed exits before comparing the shared account quantity.
        live_broker = getattr(self, "live_broker", None)
        if requesting_mode == "live" and live_broker is not None:
            for worker in same_mode_workers:
                if worker.position is None:
                    continue
                try:
                    result = live_broker.reconcile(worker.position)
                except Exception as exc:
                    LOG.warning("Entry deferred during position reconciliation: %s", exc)
                    return False, "POSITION_RECONCILIATION_PENDING"
                if result is not None:
                    worker.finish_close(result)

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
        for other_worker in same_mode_workers:
            if other_worker.strategy_id == requesting_strategy_id:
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

    def _all_workers(self) -> tuple[Any, ...]:
        return (self.existing_worker, self.vwma_worker, self.ma_worker,
                *self.sensex_workers)

    @staticmethod
    def _threshold_reached(value: float, threshold: float) -> bool:
        # P/L locks are trailing floors, not profit targets. They fire only
        # when running P/L falls back to (or through) the chosen level.
        return value <= threshold

    def _save_worker_state(self, worker: Any) -> None:
        if worker in (self.existing_worker, self.vwma_worker,
                      self.sensex_existing_worker, self.sensex_vwma_worker):
            worker.persist_runtime()
        if getattr(worker, "trading_date", None) is not None:
            worker.save_day()

    def _close_worker(self, worker: Any, reason: str) -> bool:
        position = worker.position
        if position is None:
            return True
        price = position.last_price or position.entry_price
        if worker in (self.existing_worker, self.sensex_existing_worker):
            worker.close(reason, price, datetime.now(IST))
        else:
            worker.close(reason, price)
        return worker.position is None

    def _algo_running_pnl(self) -> float:
        return sum(float(worker.realized_pnl)
                   + (worker.position.unrealized_pnl if worker.position else 0.0)
                   for worker in self._all_workers())

    def _persist_global_policy(self) -> None:
        values = {
            "allow_parallel_strategy_positions": self.settings.allow_parallel_strategy_positions,
            "allow_opposite_strategy_positions": self.settings.allow_opposite_strategy_positions,
            "global_max_daily_loss_rupees": self.settings.global_max_daily_loss_rupees,
            "global_pnl_lock": getattr(self, "global_pnl_lock", None),
            "global_pnl_lock_triggered": getattr(
                self, "global_pnl_lock_triggered", False),
        }
        self.store.save_runtime_settings("global", values, strategy_id="GLOBAL")

    def _enforce_pnl_locks(self) -> None:
        for worker in self._all_workers():
            position = worker.position
            if position is None:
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

    def _dhan_account_snapshot(self) -> dict[str, Any]:
        now = time_module.monotonic()
        if now - self._account_snapshot_at < 10:
            return dict(self._account_snapshot)
        self._account_snapshot_at = now
        try:
            funds = self.rest.fund_limits()
            positions = self.rest.positions()
            overall = sum(self._number(row, "realizedProfit", "realizedPnl")
                          + self._number(row, "unrealizedProfit", "unrealizedPnl")
                          for row in positions)
            self._account_snapshot = {
                "available": self._number(
                    funds, "availabelBalance", "availableBalance"),
                "utilized": self._number(funds, "utilizedAmount"),
                "withdrawable": self._number(funds, "withdrawableBalance"),
                "overall_pnl": overall,
                "error": None,
            }
        except DhanApiError as exc:
            self._account_snapshot["error"] = str(exc)
        return dict(self._account_snapshot)

    def _enqueue(self, kind: str, value: Any) -> None:
        try:
            self.events.put_nowait((kind, value))
        except queue.Full:
            self.feed_safe = False
            self.store.event("ERROR", "EVENT_QUEUE_FULL", kind=kind, strategy_id="GLOBAL")

    def _ensure_order_feed_started(self) -> None:
        client_id = getattr(self.settings, "client_id", None)
        access_token = getattr(self.settings, "access_token", None)
        order_feed_url = getattr(self.settings, "order_feed_url", None)
        if self.order_feed is None and client_id and access_token and order_feed_url:
            self.order_feed = DhanOrderFeed(
                client_id, access_token, order_feed_url,
                lambda update: self._enqueue("order", update))
            if not self.stop_requested.is_set():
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

    def _update_access_token(self, token: str) -> dict[str, Any]:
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

        self._persist_access_token(token)
        self.rest.access_token = token
        object.__setattr__(self.settings, "access_token", token)
        self.market_feed.update_credentials(self.settings.client_id, token)
        self.credentials_ready = True
        if not self.stop_requested.is_set():
            self.market_feed.start()
        if self.order_feed is not None:
            self.order_feed.update_credentials(self.settings.client_id, token)
            if not self.stop_requested.is_set():
                self.order_feed.start()
        self.feed_safe = False
        self.needs_backfill = self.prepared
        self.last_prepare_attempt = 0.0
        self.store.event("INFO", "DHAN_ACCESS_TOKEN_UPDATED", source="dashboard",
                         strategy_id="GLOBAL")
        return {"ok": True, "message": "Access token verified and applied",
                "token_validity": profile.get("tokenValidity")}

    def _reset_dhan_connections(self) -> dict[str, Any]:
        """Revalidate the configured token, then reconnect both Dhan feeds."""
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
        self.feed_safe = False
        self.needs_backfill = self.prepared
        self.last_prepare_attempt = 0.0
        self.store.event("INFO", "DHAN_CONNECTIONS_RESET", source="dashboard",
                         strategy_id="GLOBAL")
        return {"ok": True,
                "message": "Dhan credentials verified; market and order feeds are reconnecting",
                "token_validity": profile.get("tokenValidity")}

    def _restart_service_from_dashboard(self) -> dict[str, Any]:
        """Request the systemd-managed service restart itself after responding."""
        enabled = os.getenv("DASHBOARD_ALLOW_SERVICE_RESTART", "").strip().lower()
        if enabled not in {"1", "true", "yes", "on"}:
            return {"ok": False, "status_code": 403,
                    "error": "Dashboard service restart is disabled on this host"}
        open_positions = [worker.strategy_id for worker in (
            self.existing_worker, self.vwma_worker, self.ma_worker,
            *self.sensex_workers) if worker.position is not None]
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
        if self.settings.mode == "live":
            result.update(DhanLiveBroker(self.rest).preflight())
        return result

    def run(self) -> None:
        self.dashboard.start()
        self.telegram.start()
        self.credentials_ready = False
        try:
            preflight = self.preflight()
            LOG.info("[GLOBAL] preflight passed: %s", preflight)
            self.credentials_ready = True
        except (DhanApiError, BrokerError) as exc:
            LOG.error("[GLOBAL] preflight failed; dashboard remains available: %s", exc)
            for worker in (self.existing_worker, self.vwma_worker, self.ma_worker, *self.sensex_workers):
                worker.set_phase("CREDENTIALS_REQUIRED", str(exc))
            self.store.event("ERROR", "PREFLIGHT_FAILED", error=str(exc),
                             strategy_id="GLOBAL")
        self.store.event("INFO", "BOT_START", mode=self.settings.mode,
                         strategy_id="GLOBAL")
        if self.credentials_ready:
            self.market_feed.start()
        else:
            LOG.warning("[GLOBAL] market feed not started because Dhan credentials are invalid")
        if self.credentials_ready and self.order_feed:
            self.order_feed.start()
        try:
            while not self.stop_requested.is_set():
                self._drain_controls()
                try:
                    kind, value = self.events.get(timeout=0.2)
                    self._dispatch(kind, value)
                except queue.Empty:
                    pass
                except Exception as exc:
                    self.feed_safe = False
                    self.needs_backfill = self.prepared
                    self.store.event("ERROR", "EVENT_PROCESSING_FAILED", error=str(exc))
                self._timer(datetime.now(IST))
        finally:
            self._shutdown()

    def _shutdown(self) -> None:
        self.feed_safe = False
        for worker in (self.existing_worker, self.vwma_worker, self.ma_worker, *self.sensex_workers):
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
        self.market_feed.stop()
        self.telegram.stop()
        self.dashboard.stop()
        self.existing_worker.set_phase("STOPPED")
        self.vwma_worker.set_phase("STOPPED")
        self.ma_worker.set_phase("STOPPED")
        for worker in self.sensex_workers:
            worker.set_phase("STOPPED")
        self.store.event("INFO", "BOT_STOP", strategy_id="GLOBAL")

    def _dispatch(self, kind: str, value: Any) -> None:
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
            if self.existing_worker.position is not None:
                self.existing_worker.last_reconcile = 0.0
            if self.vwma_worker.position is not None:
                self.vwma_worker.last_reconcile = 0.0
            if self.ma_worker.position is not None:
                self.ma_worker.last_reconcile = 0.0
            for worker in self.sensex_workers:
                if worker.position is not None:
                    worker.last_reconcile = 0.0

    def _drain_controls(self) -> None:
        while True:
            try:
                action, payload, response = self.control_events.get_nowait()
            except queue.Empty:
                return
            try:
                try:
                    result = self._handle_control(action, payload)
                except Exception as exc:
                    LOG.exception("dashboard command failed: %s", action)
                    result = {"ok": False, "status_code": 500, "error": str(exc)}
                response.put_nowait(result)
            except queue.Full:
                continue

    def _handle_control(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if action == "sensex_control":
            key = str(payload.get("strategy", "")).lower()
            command = str(payload.get("action", "")).lower()
            workers = {
                "s1": self.sensex_existing_worker,
                "s2": self.sensex_vwma_worker,
                "s3": self.sensex_ma_worker,
            }
            worker = workers.get(key)
            if worker is None:
                return {"ok": False, "status_code": 404, "error": "Unknown Sensex strategy"}
            try:
                if command == "mode":
                    worker.set_mode(str(payload.get("mode", "")))
                    if worker.mode == "live":
                        self._ensure_order_feed_started()
                    return {"ok": True, "message": f"Sensex {key.upper()} set to {worker.mode.upper()}"}
                if command in {"pause", "resume"}:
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
                    return worker.partial_close(int(payload.get("lots", 1)))
                if command == "modify_position":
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
            workers = {"existing": self.existing_worker, "vwma": self.vwma_worker, "ma-crossover": self.ma_worker}
            worker = workers.get(payload.get("strategy"))
            if worker is None:
                return {"ok": False, "status_code": 404, "error": "Unknown strategy"}
            try:
                return worker.configure_trailing(payload.get("mode"), payload.get("lots", 1))
            except (ValueError, TypeError) as exc:
                return {"ok": False, "status_code": 422, "error": str(exc)}
        if action == "trade_controls":
            workers = {"existing": self.existing_worker, "vwma": self.vwma_worker,
                       "ma-crossover": self.ma_worker}
            worker = workers.get(payload.get("strategy"))
            if worker is None:
                return {"ok": False, "status_code": 404, "error": "Unknown strategy"}
            try:
                return worker.update_trade_controls({k: v for k, v in payload.items() if k != "strategy"})
            except (ValueError, TypeError, KeyError) as exc:
                return {"ok": False, "status_code": 422, "error": str(exc)}
        if action == "update_access_token":
            return self._update_access_token(str(payload.get("access_token", "")))
        if action == "reset_dhan_connections":
            return self._reset_dhan_connections()
        if action == "restart_service":
            return self._restart_service_from_dashboard()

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

        # Legacy control compatibility (applies to Existing Strategy)
        if action == "pause":
            self.existing_worker.manual_paused = True
            self.existing_worker.persist_runtime()
            self.store.event("WARNING", "ENTRIES_PAUSED_FROM_DASHBOARD", strategy_id=self.existing_worker.strategy_id)
            return {"ok": True, "message": "Existing strategy entries paused"}
        if action == "resume":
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
                self.existing_worker.set_mode(mode)
                if str(mode).lower() == "live":
                    self._ensure_order_feed_started()
                self.store.event("INFO", "STRATEGY_MODE_CHANGED",
                                 strategy_id=self.existing_worker.strategy_id, mode=str(mode).lower())
                return {"ok": True, "message": f"Strategy 1 mode switched to {str(mode).upper()}"}
            except ValueError as exc:
                return {"ok": False, "status_code": 400, "error": str(exc)}

        # Strategy-Specific Controls
        if action == "existing_start":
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
            lots = int(payload.get("lots", 1))
            return self.existing_worker.partial_close(lots)
        if action == "existing_trail_cost":
            return self.existing_worker.enable_cost_trailing()
        if action == "existing_trail_vwap":
            return self.existing_worker.enable_vwap_trailing()
        if action == "existing_trail_supertrend":
            return self.existing_worker.enable_supertrend_trailing(payload.get("lots", 1))
        if action == "existing_modify_position":
            return self.existing_worker.modify_position(payload.get("target_price"), payload.get("stop_price"))
        if action == "existing_unlock":
            self.existing_worker.unlock()
            return {"ok": True, "message": "Strategy 1 unlocked manually"}

        if action == "vwma_start":
            if not self.settings.vwma_enabled:
                return {"ok": False, "status_code": 400, "error": "VWMA strategy is disabled in config"}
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
            lots = int(payload.get("lots", 1))
            return self.vwma_worker.partial_close(lots)
        if action == "vwma_trail_cost":
            return self.vwma_worker.enable_cost_trailing()
        if action == "vwma_trail_1m_vwma":
            return self.vwma_worker.enable_1m_vwma_trailing()
        if action == "vwma_trail_3m_vwma":
            return self.vwma_worker.enable_3m_vwma_trailing()
        if action == "vwma_trail_supertrend":
            return self.vwma_worker.enable_supertrend_trailing(payload.get("lots", 1))
        if action == "vwma_modify_position":
            return self.vwma_worker.modify_position(payload.get("target_price"), payload.get("stop_price"))
        if action == "vwma_unlock":
            self.vwma_worker.unlock_day()
            return {"ok": True, "message": "VWMA strategy unlocked and daily counters reset"}
        if action == "vwma_set_mode":
            mode = payload.get("mode")
            if not mode:
                return {"ok": False, "status_code": 400, "error": "mode is required"}
            try:
                self.vwma_worker.set_mode(mode)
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
            lots = int(payload.get("lots", 1))
            return self.ma_worker.partial_close(lots)
        if action == "ma_modify_position":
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
                self.ma_worker.set_mode(str(payload.get("mode", "")))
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
            for worker in self.sensex_workers:
                worker.manual_paused = True
                if worker is self.sensex_vwma_worker:
                    worker.strategy.manual_paused = True
                if worker in (self.sensex_existing_worker, self.sensex_vwma_worker):
                    worker.persist_runtime()
                else:
                    worker.save_day()
                pos = worker.position
                if pos is not None:
                    price = pos.last_price or pos.entry_price
                    if worker is self.sensex_existing_worker:
                        worker.close("Global Emergency Exit", price, datetime.now(IST))
                    else:
                        worker.close("Global Emergency Exit", price)
            self.ma_worker.manual_paused = True
            self.ma_worker.save_day()
            self.existing_worker.manual_paused = True
            self.vwma_worker.manual_paused = True
            self.vwma_worker.strategy.manual_paused = True
            self.existing_worker.persist_runtime()
            self.vwma_worker.persist_runtime()
            if self.existing_worker.position is not None:
                pos = self.existing_worker.position
                price = pos.last_price or pos.entry_price
                self.existing_worker.close("Global Emergency Exit", price, datetime.now(IST))
            if self.vwma_worker.position is not None:
                pos = self.vwma_worker.position
                price = pos.last_price or pos.entry_price
                self.vwma_worker.close("Global Emergency Exit", price)
            if self.ma_worker.position is not None:
                pos = self.ma_worker.position
                self.ma_worker.close("Global Emergency Exit", pos.last_price or pos.entry_price)
            self.store.event("CRITICAL", "GLOBAL_EMERGENCY_EXIT_ALL", strategy_id="GLOBAL")
            if (self.existing_worker.position is not None
                    or self.vwma_worker.position is not None
                    or self.ma_worker.position is not None
                    or any(worker.position is not None for worker in self.sensex_workers)):
                return {"ok": False, "status_code": 502,
                        "error": "one or more exits failed; inspect the broker and protective orders"}
            return {"ok": True, "message": "All positions exited and all strategies paused"}

        if action == "global_lock":
            return {"ok": False, "status_code": 410,
                    "error": "Day locks are disabled; use the individual Pause controls"}

        return {"ok": False, "status_code": 404, "error": f"unknown control action: {action}"}

    def _timer(self, now: datetime) -> None:
        if self.trading_date != now.date():
            self.trading_date = now.date()
            self.builder = MinuteCandleBuilder()
            self.three_minute_aggregator = ThreeMinuteCandleAggregator()
            self.existing_worker.reset_day(now.date())
            self.vwma_worker.reset_day(now.date())
            self.ma_worker.reset_day(now.date())
            for worker in self.sensex_workers:
                worker.reset_day(now.date())
            self.prepared = False
            self.feed_safe = False
            self.needs_backfill = False
            self.latest_prices.clear()
            self.tick_directions.clear()
            self.global_pnl_lock_triggered = False
            self._persist_global_policy()

        self._enforce_pnl_locks()

        # Flush 1-minute builder candles
        for candle in self.builder.flush(now):
            self._on_completed_candle(candle)

        trading_window = (now.weekday() < 5 and MARKET_OPEN <= now.time() <= MARKET_CLOSED)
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
            self.vwma_worker.set_phase("MARKET_CLOSED", "weekend")
            for worker in self.sensex_workers:
                worker.set_phase("MARKET_CLOSED", "weekend")
            return

        # Prepare strategies after 09:15
        if not self.prepared and now.time() >= PREPARE_AT and now.time() < MARKET_CLOSED:
            if not self.credentials_ready:
                for worker in (self.existing_worker, self.vwma_worker, self.ma_worker, *self.sensex_workers):
                    if worker.phase != "CREDENTIALS_REQUIRED":
                        worker.set_phase("CREDENTIALS_REQUIRED", "waiting for valid Dhan token")
                return
            if time_module.monotonic() - self.last_prepare_attempt >= 10:
                self.last_prepare_attempt = time_module.monotonic()
                try:
                    self._prepare_all(now)
                except (DhanApiError, BrokerError, ValueError) as exc:
                    self.existing_worker.set_phase("PREPARING", str(exc))
                    self.store.event("WARNING", "PREPARE_RETRY", error=str(exc), strategy_id="GLOBAL")

        # Backfill candles if needed
        if (self.prepared and self.needs_backfill and self.market_feed.connected
                and (self.entry_resume_at is None or now >= self.entry_resume_at)):
            try:
                self._backfill(now)
            except (DhanApiError, BrokerError) as exc:
                self.feed_safe = False
                self.existing_worker.set_phase("BACKFILL_RETRY", str(exc))

        # Reconcile open positions
        if self.prepared and any(w.mode == "live" for w in (self.existing_worker, self.vwma_worker, self.ma_worker, *self.sensex_workers)):
            self._reconcile_positions()

        # Check square-off / mandatory exit times
        if self.prepared:
            ma_pos = self.ma_worker.position
            if ma_pos is not None and now.time() >= self.settings.ma_crossover_mandatory_exit_time:
                self.ma_worker.close("Mandatory Session Exit", ma_pos.last_price or ma_pos.entry_price)
            # Existing square off
            exg_pos = self.existing_worker.position
            if exg_pos is not None and now.time() >= self.settings.square_off:
                price = exg_pos.last_price or exg_pos.entry_price
                self.existing_worker.close("15:15 Universal Exit", price, now)

            # VWMA mandatory exit
            vwm_pos = self.vwma_worker.position
            if vwm_pos is not None and now.time() >= self.settings.vwma_mandatory_exit_time:
                price = vwm_pos.last_price or vwm_pos.entry_price
                self.vwma_worker.close("15:10 Mandatory Exit", price)
            for worker in self.sensex_workers:
                pos = worker.position
                if pos is None:
                    continue
                exit_at = (worker.settings.square_off if worker is self.sensex_existing_worker
                           else worker.settings.vwma_mandatory_exit_time if worker is self.sensex_vwma_worker
                           else worker.settings.ma_crossover_mandatory_exit_time)
                if now.time() >= exit_at:
                    if worker is self.sensex_existing_worker:
                        worker.close("Mandatory Session Exit", pos.last_price or pos.entry_price, now)
                    else:
                        worker.close("Mandatory Session Exit", pos.last_price or pos.entry_price)

    def _prepare_all(self, now: datetime) -> None:
        exg_contracts = self.existing_worker.prepare(now, self.rest, self.started_at)
        vwm_contracts = self.vwma_worker.prepare(now, self.rest, self.started_at)
        ma_contracts = self.ma_worker.prepare(now, self.rest, self.started_at)
        sensex_contracts = [
            worker.prepare(now, self.rest, self.started_at)
            for worker in self.sensex_workers
        ]

        # The candle builder keys by security ID; reject cross-exchange ID collisions.
        all_instruments: dict[str, Instrument] = {}
        for inst in (self.spot, self.bank_nifty,
                     self.sensex_existing_worker.spot,
                     *exg_contracts, *vwm_contracts, *ma_contracts,
                     *(inst for contracts in sensex_contracts for inst in contracts)):
            previous = all_instruments.get(inst.security_id)
            if previous is not None and previous.exchange_segment != inst.exchange_segment:
                raise BrokerError(f"Security ID {inst.security_id} is shared by {previous.exchange_segment} and {inst.exchange_segment}; cannot safely subscribe")
            all_instruments[inst.security_id] = inst

        self.market_feed.set_instruments(list(all_instruments.values()))
        self._subscribed_instruments = all_instruments
        self.prepared = True
        self.needs_backfill = True
        self.entry_resume_at = now
        self.existing_worker.entry_resume_at = self.entry_resume_at
        self.sensex_existing_worker.entry_resume_at = self.entry_resume_at
        LOG.info("[GLOBAL] All strategies prepared. Subscribed to %d instruments.", len(all_instruments))

    def _backfill(self, now: datetime) -> None:
        current_minute = now.replace(second=0, microsecond=0)
        day_start = datetime.combine(now.date(), MARKET_OPEN, IST)
        # Backfill NIFTY spot for existing worker
        spot_history = self.rest.intraday(self.spot, day_start, now)
        for candle in spot_history:
            if candle.timestamp < current_minute:
                self.existing_worker.on_completed_candle(candle, from_rest=True)
        for side, instrument in self.existing_worker.contracts.items():
            last = self.existing_worker.last_completed.get(
                instrument.security_id, day_start - timedelta(minutes=1))
            start = max(day_start, last)
            history = self.rest.intraday(instrument, start, now)
            for candle in history:
                if candle.timestamp >= current_minute or candle.timestamp <= last:
                    continue
                self.existing_worker.on_completed_candle(candle, from_rest=True)
        sensex_spot = self.sensex_existing_worker.spot
        for candle in (self.rest.intraday(sensex_spot, day_start, now)
                       if self.sensex_existing_worker.settings.existing_strategy_enabled else []):
            if candle.timestamp < current_minute:
                self.sensex_existing_worker.on_completed_candle(candle, from_rest=True)
        for instrument in self.sensex_existing_worker.contracts.values():
            last = self.sensex_existing_worker.last_completed.get(
                instrument.security_id, day_start - timedelta(minutes=1))
            for candle in self.rest.intraday(instrument, max(day_start, last), now):
                if last < candle.timestamp < current_minute:
                    self.sensex_existing_worker.on_completed_candle(candle, from_rest=True)
        for worker in (self.vwma_worker, self.ma_worker, self.sensex_vwma_worker, self.sensex_ma_worker):
            if not worker.prepared or not (worker.settings.vwma_enabled if worker in (self.vwma_worker, self.sensex_vwma_worker) else worker.settings.ma_crossover_enabled):
                continue
            for inst in (worker.nifty, worker.call, worker.put):
                if inst is None:
                    continue
                bars = [c for c in self.rest.intraday(inst, day_start, now)
                        if c.timestamp < current_minute]
                if worker in (self.ma_worker, self.sensex_ma_worker):
                    worker.candles[inst.security_id] = bars
                    if inst.security_id == worker.nifty.security_id:
                        from .marketdata import aggregate_1m_to_3m
                        worker.nifty_candles_3m = aggregate_1m_to_3m(bars)
                else:
                    from .marketdata import aggregate_1m_to_3m
                    worker.strategy.candles_1m[inst.security_id] = bars
                    worker.strategy.candles_3m[inst.security_id] = aggregate_1m_to_3m(bars)
        if self.vwma_worker.call is not None:
            bars = self.vwma_worker.strategy.candles_3m.get(self.vwma_worker.call.security_id, [])
            if bars:
                self.vwma_worker.strategy._evaluate_3m_setup(bars[-1].timestamp)
        if self.sensex_vwma_worker.call is not None:
            bars = self.sensex_vwma_worker.strategy.candles_3m.get(self.sensex_vwma_worker.call.security_id, [])
            if bars:
                self.sensex_vwma_worker.strategy._evaluate_3m_setup(bars[-1].timestamp)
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
            except Exception as exc:
                self.store.event("ERROR", "RECONCILE_FAILED", error=str(exc),
                                 strategy_id=self.existing_worker.strategy_id)

        vwm_pos = self.vwma_worker.position
        if (vwm_pos is not None
                and self.vwma_worker.mode == "live"
                and vwm_pos.broker_order_id
                and now_mono - self.vwma_worker.last_reconcile >= self.settings.reconcile_seconds):
            self.vwma_worker.last_reconcile = now_mono
            try:
                result = self.vwma_worker.broker.reconcile(vwm_pos)
                if result is not None:
                    self.vwma_worker.finish_close(result)
            except Exception as exc:
                self.store.event("ERROR", "RECONCILE_FAILED", error=str(exc),
                                 strategy_id=self.vwma_worker.strategy_id)

        for worker in self.sensex_workers:
            if (worker.position is None or worker.mode != "live"
                    or now_mono - worker.last_reconcile < self.settings.reconcile_seconds):
                continue
            worker.last_reconcile = now_mono
            try:
                result = worker.broker.reconcile(worker.position)
                if result is not None:
                    worker.finish_close(result)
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
        # 1. Aggregate 3-Minute Candle & Feed to VWMA first so 3M setup is updated
        three_m = self.three_minute_aggregator.add_1m_candle(candle)
        if three_m is not None:
            self.vwma_worker.on_completed_candle_3m(three_m)
            self.ma_worker.on_completed_candle_3m(three_m)
            self.sensex_vwma_worker.on_completed_candle_3m(three_m)
            self.sensex_ma_worker.on_completed_candle_3m(three_m)

        # 2. Feed to Existing Strategy
        self.existing_worker.on_completed_candle(candle)

        # 3. Feed to VWMA 1-Minute Strategy
        self.vwma_worker.on_completed_candle_1m(
            candle, now, self.check_can_enter,
            rest=self.rest, on_new_instruments_cb=self._on_new_instruments)
        self.ma_worker.on_completed_candle(candle, now, self.check_can_enter)
        self.sensex_existing_worker.on_completed_candle(candle)
        self.sensex_vwma_worker.on_completed_candle_1m(
            candle, now, self.check_can_enter,
            rest=self.rest, on_new_instruments_cb=self._on_new_instruments)
        self.sensex_ma_worker.on_completed_candle(candle, now, self.check_can_enter)

    def _handle_tick(self, tick: Tick) -> None:
        previous = self.latest_prices.get(tick.security_id)
        if previous is not None:
            self.tick_directions[tick.security_id] = (
                1 if tick.price > previous else -1 if tick.price < previous else 0)
        self.latest_prices[tick.security_id] = tick.price

        # Ingest tick into 1-minute candle builder
        completed = self.builder.ingest(tick)
        for candle in completed:
            self._on_completed_candle(candle)

        if not self.prepared:
            return

        # Check dynamic strike switch for strategies on spot ticks
        if tick.security_id == self.spot.security_id:
            self.vwma_worker.check_dynamic_strike_switch(
                tick.price, tick.timestamp, self.rest, self._on_new_instruments
            )
            self.ma_worker.check_dynamic_strike_switch(
                tick.price, tick.timestamp, self.rest, self._on_new_instruments)
        if tick.security_id == self.sensex_existing_worker.spot.security_id:
            for worker in (self.sensex_vwma_worker, self.sensex_ma_worker):
                worker.check_dynamic_strike_switch(
                    tick.price, tick.timestamp, self.rest, self._on_new_instruments)

        # Pass tick to Existing Strategy
        running = self.builder.running(tick.security_id)
        self.existing_worker.on_tick(
            tick, running_candle=running, feed_safe=self.feed_safe,
            needs_backfill=self.needs_backfill, check_can_enter=self.check_can_enter)
        self.ma_worker.on_tick(tick)
        self.sensex_existing_worker.on_tick(
            tick, running_candle=running, feed_safe=self.feed_safe,
            needs_backfill=self.needs_backfill, check_can_enter=self.check_can_enter)
        self.sensex_vwma_worker.on_tick(tick)
        self.sensex_ma_worker.on_tick(tick)

        # Pass tick to VWMA Strategy
        self.vwma_worker.on_tick(tick)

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

    def status(self) -> dict[str, Any]:
        exg_status = self.existing_worker.status(self.latest_prices)
        vwm_status = self.vwma_worker.status(self.latest_prices)
        ma_worker = getattr(self, "ma_worker", None)
        ma_status = ma_worker.status(self.latest_prices) if ma_worker is not None else {"enabled": False, "phase": "DISABLED"}
        sensex_workers = tuple(getattr(self, "sensex_workers", ()))
        sensex_statuses = [worker.status(self.latest_prices) for worker in sensex_workers]
        sensex_statuses.extend({"enabled": False, "phase": "DISABLED"}
                                for _ in range(3 - len(sensex_statuses)))
        for worker, result in ((self.existing_worker, exg_status), (self.vwma_worker, vwm_status),
                               (ma_worker, ma_status),
                               *zip(sensex_workers, sensex_statuses)):
            if worker is not None and hasattr(worker, "trade_controls"):
                result["trade_controls"] = worker.trade_controls()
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
        combined_pnl = sum(values["total_pnl"] for values in pnl_by_mode.values())
        account = (self._dhan_account_snapshot()
                   if getattr(self, "credentials_ready", False)
                   else dict(getattr(self, "_account_snapshot", {
                       "available": None, "utilized": None,
                       "withdrawable": None, "overall_pnl": None,
                       "error": None})))
        bank_nifty = getattr(self, "bank_nifty", None)
        nifty_spot = getattr(self, "spot", None)
        sensex_worker = getattr(self, "sensex_existing_worker", None)
        sensex_spot = getattr(sensex_worker, "spot", None)
        directions = getattr(self, "tick_directions", {})

        return {
            "ok": all(value.get("phase") not in {"ENTRY_FAILED", "EXIT_FAILED_PROTECTIVE_STOP_ACTIVE"}
                      for value in (exg_status, vwm_status, ma_status, *sensex_statuses)),
            "timestamp": datetime.now(IST).isoformat(),
            "mode": self.settings.mode,
            "existing_mode": exg_status.get("mode", self.settings.mode),
            "vwma_mode": vwm_status.get("mode", self.settings.mode),
            "phase": exg_status["phase"],
            "message": exg_status["message"],
            "market_feed_connected": self.market_feed.connected,
            "feed_safe_for_entries": self.feed_safe and not self.needs_backfill,
            "trading_date": self.trading_date.isoformat() if self.trading_date else None,
            "credentials": {
                "client_id": getattr(self.settings, "client_id", ""),
                "access_token_configured": bool(getattr(self.settings, "access_token", "")),
                "restart_service_enabled": os.getenv(
                    "DASHBOARD_ALLOW_SERVICE_RESTART", "").strip().lower()
                    in {"1", "true", "yes", "on"},
            },
            "expiry": self.existing_worker.expiry.isoformat() if self.existing_worker.expiry else None,
            "nifty_spot": vwm_status.get("nifty_spot") or exg_status.get("nifty_spot"),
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
            "existing_strategy": exg_status,
            "vwma_strategy": vwm_status,
            "ma_crossover_strategy": ma_status,
            "sensex_existing_strategy": sensex_statuses[0],
            "sensex_vwma_strategy": sensex_statuses[1],
            "sensex_ma_crossover_strategy": sensex_statuses[2],
            "global_risk": {
                "combined_realized_pnl": combined_pnl,
                "live_realized_pnl": pnl_by_mode["live"]["realized_pnl"],
                "paper_realized_pnl": pnl_by_mode["paper"]["realized_pnl"],
                "global_max_daily_loss": getattr(self.settings, "global_max_daily_loss_rupees", None),
                "global_pnl_lock": getattr(self, "global_pnl_lock", None),
                "global_pnl_lock_triggered": getattr(
                    self, "global_pnl_lock_triggered", False),
                "algo_running_pnl": combined_pnl,
                "allow_parallel_strategy_positions": getattr(self.settings, "allow_parallel_strategy_positions", True),
                "allow_opposite_strategy_positions": getattr(self.settings, "allow_opposite_strategy_positions", False),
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
