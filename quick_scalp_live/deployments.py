"""Runtime-deployable *paper* instances of Quick Scalp and Nifty Supertrend (N2).

Each deployment is an extra worker with its own unique ``strategy_id``.  Every
persistence table, order correlation and dashboard grouping is already keyed by
``strategy_id``, so a deployment needs no schema change: its id *is* its
trades' ``strategy_id``.

Release 1 is paper only.  Deployed workers are built without a live broker, so
even a bug elsewhere cannot send them to the real market.

Everything here runs on the trading event-loop thread (control actions,
ticks, timer), exactly like the built-in workers.
"""
from __future__ import annotations

import logging
import re
import time as time_module
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .index_consensus_worker import IndexConsensusWorker
from .nifty_st_worker import NiftyStWorker
from .workers import ExistingStrategyWorker

LOG = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
MARKET_OPEN = time(9, 15)

REGISTRY_MODE, REGISTRY_KEY = "system", "DEPLOYMENTS"
MAX_ACTIVE = 6
RETRY_SECONDS = 10.0

# The id *format* is load-bearing (see trade_controls.is_s1, broker exchange and
# stop-anchoring rules): QS ids must end _EXISTING, Sensex ids must start
# SENSEX_, N2 ids must end _INDEX_CONSENSUS and must not start SENSEX_.
TYPES: dict[str, dict[str, str]] = {
    "QS_NIFTY": dict(label="Nifty Quick Scalp", prefix="NIFTY_QS", suffix="_EXISTING"),
    "QS_SENSEX": dict(label="Sensex Quick Scalp", prefix="SENSEX_QS", suffix="_EXISTING"),
    "N2": dict(label="Nifty Supertrend (N2)", prefix="NIFTY_N2", suffix="_INDEX_CONSENSUS"),
}
ID_PATTERN = re.compile(r"^(NIFTY_QS|SENSEX_QS|NIFTY_N2)\d{1,5}(_EXISTING|_INDEX_CONSENSUS)$")

# Parameters accepted from the UI. Values are validated by the workers' own
# update_trade_controls(), the single source of truth for ranges and rules.
QS_PARAMS = ("entry_lots", "target_points", "sl_points", "trailing_mode", "trailing_lots",
             "retrace_multiplier", "retrace_percent")
N2_PARAMS = ("entry_lots", "target_points", "sl_points", "exit_rule", "partial_exit_lots",
             "partial_exit_price", "partial_exit_rule", "retrace_points", "retrace_percent",
             "funds_percent", "call_strike_offset", "put_strike_offset")
ALLOWED_PARAMS = {"QS_NIFTY": QS_PARAMS, "QS_SENSEX": QS_PARAMS, "N2": N2_PARAMS}


def param_specs() -> dict[str, list[dict[str, Any]]]:
    """Form schema per deployment type, so the Strategy page needs no copy of the rules.

    Ranges mirror the workers' own validators (which remain the real gate).
    """
    qs = [
        dict(key="entry_lots", label="Lots", kind="int", min=1, max=100, default=1),
        dict(key="target_points", label="Target (points)", kind="number", min=0.05, default=10),
        dict(key="sl_points", label="Stop-loss (points)", kind="number", min=0, default=0,
             help="0 = no fixed stop; the trailing rule protects the trade"),
        dict(key="trailing_mode", label="Trailing", kind="select", default="VWAP_1M",
             options=["VWAP_1M", "SUPERTREND_1M", "SUPERTREND_3M", "SUPERTREND_10_2_1M", "MA_CROSSOVER_1M"]),
        dict(key="trailing_lots", label="Trailing lots", kind="int", min=0, max=100, default=0,
             help="Lots the indicator trail closes; must not exceed Lots"),
        dict(key="retrace_multiplier", label="Retrace multiplier", kind="number", min=0.05, default=1.5),
        dict(key="retrace_percent", label="Retrace %", kind="select", default=0, options=[0, 10, 20]),
    ]
    n2 = [
        dict(key="entry_lots", label="Lots", kind="int", min=1, max=100, default=1),
        dict(key="target_points", label="Target (points)", kind="number", min=0, default=0,
             help="0 = no fixed target"),
        dict(key="sl_points", label="Stop-loss (points)", kind="number", min=0, default=0,
             help="0 = no fixed stop"),
        dict(key="exit_rule", label="Exit rule", kind="select", default="INDEX_ST_3M",
             options=sorted(NiftyStWorker.EXIT_RULES)),
        dict(key="partial_exit_lots", label="Partial exit lots", kind="int", min=0, max=99, default=0),
        dict(key="partial_exit_price", label="Partial exit price", kind="number", min=0, default=0),
        dict(key="partial_exit_rule", label="Partial exit rule", kind="select", default="OFF",
             options=sorted(IndexConsensusWorker.PARTIAL_ST_RULES)),
        dict(key="retrace_points", label="Retrace points", kind="number", min=0, default=0),
        dict(key="retrace_percent", label="Retrace %", kind="select", default=0, options=[0, 10, 20]),
        dict(key="funds_percent", label="Funds % (0 = fixed lots)", kind="int", min=0, max=100, default=0),
        dict(key="call_strike_offset", label="CE strike offset", kind="int", min=-1, max=1, default=0),
        dict(key="put_strike_offset", label="PE strike offset", kind="int", min=-1, max=1, default=0),
    ]
    return {"QS_NIFTY": qs, "QS_SENSEX": qs, "N2": n2}


def _fail(status: int, message: str) -> dict[str, Any]:
    return {"ok": False, "status_code": status, "error": message}


def is_deployment_id(strategy_id: str) -> bool:
    return bool(ID_PATTERN.match(str(strategy_id or "")))


class DeploymentManager:
    def __init__(self, bot: Any):
        self.bot = bot
        self.specs: dict[str, dict[str, Any]] = {}
        self.deployed: dict[str, Any] = {}          # strategy_id -> worker (active only)
        self._next = 1
        self._attempt_at: dict[str, float] = {}
        self._backfilled_generation: dict[str, int] = {}

    # ------------------------------------------------------------ persistence
    def _save(self) -> None:
        self.bot.store.save_runtime_settings(
            REGISTRY_MODE, {"next": self._next, "items": list(self.specs.values())}, REGISTRY_KEY)

    def restore(self) -> None:
        """Rebuild saved deployments. They always come back paused (restart policy)."""
        doc = self.bot.store.load_runtime_settings(REGISTRY_MODE, REGISTRY_KEY) or {}
        self._next = max(1, int(doc.get("next", 1) or 1))
        for spec in doc.get("items", []):
            if not isinstance(spec, dict) or not is_deployment_id(spec.get("id", "")):
                continue
            self.specs[spec["id"]] = spec
            self._next = max(self._next, int(spec.get("seq", 0)) + 1)
            if spec.get("status") != "active":
                continue
            try:
                worker = self._build(spec)
                worker.load_trade_controls()  # S1 does not reload saved controls itself
                self.deployed[spec["id"]] = worker
            except Exception as exc:  # one bad record must never stop the bot booting
                LOG.error("Could not restore deployment %s: %s", spec.get("id"), exc)
                self.bot.store.event("ERROR", "DEPLOYMENT_RESTORE_FAILED",
                                     strategy_id=spec.get("id", "GLOBAL"), error=str(exc))

    # ---------------------------------------------------------------- queries
    def workers(self) -> tuple[Any, ...]:
        return tuple(self.deployed.values())

    def active_count(self) -> int:
        return len(self.deployed)

    def describe(self, strategy_id: str, prices: dict[str, float]) -> dict[str, Any]:
        spec, worker = self.specs[strategy_id], self.deployed[strategy_id]
        result = dict(worker.status(prices))
        result.update(
            deployment=dict(id=spec["id"], name=spec["name"], type=spec["type"],
                            label=TYPES[spec["type"]]["label"], mode=spec.get("mode", "paper"),
                            created_at=spec.get("created_at"), params=spec.get("params", {})),
            strategy_id=strategy_id,
            restart_paused=strategy_id in getattr(self.bot, "_restart_paused_strategy_ids", set()),
            trade_controls=worker.trade_controls(),
            exit_plan=worker.position.exit_plan if worker.position else None,
            contracts=self._contracts(worker))
        return result

    @staticmethod
    def _contracts(worker: Any) -> dict[str, Any]:
        found = getattr(worker, "contracts", None) or {}
        if not found:
            found = {side: inst for side, inst in
                     (("CALL", getattr(worker, "call", None)), ("PUT", getattr(worker, "put", None)))
                     if inst is not None}
        return {side: dict(security_id=inst.security_id, symbol=inst.symbol,
                           strike=getattr(inst, "strike", None), lot_size=getattr(inst, "lot_size", None))
                for side, inst in found.items()}

    def status(self, prices: dict[str, float]) -> list[dict[str, Any]]:
        rows = [self.describe(sid, prices) for sid in self.deployed]
        retired = [dict(deployment=dict(id=s["id"], name=s["name"], type=s["type"],
                                        label=TYPES[s["type"]]["label"], mode=s.get("mode", "paper"),
                                        created_at=s.get("created_at"), params=s.get("params", {})),
                        strategy_id=s["id"], retired=True)
                   for s in self.specs.values() if s.get("status") == "retired"]
        return rows + retired

    # ----------------------------------------------------------------- build
    def _settings_for(self, kind: str) -> Any:
        return self.bot._sensex_settings if kind == "QS_SENSEX" else self.bot._paper_settings

    def _build(self, spec: dict[str, Any]) -> Any:
        bot, kind, sid = self.bot, spec["type"], spec["id"]
        settings = self._settings_for(kind)
        # live_broker=None on purpose: release 1 deployments can never go live.
        if kind in ("QS_NIFTY", "QS_SENSEX"):
            worker = ExistingStrategyWorker(
                settings, bot.store, bot.paper_broker, bot.telegram,
                live_broker=None, paper_broker=bot.paper_broker, strategy_id=sid)
        else:
            worker = NiftyStWorker(
                settings, bot.store, bot.paper_broker, bot.telegram,
                live_broker=None, paper_broker=bot.paper_broker, strategy_id=sid)
            worker.history_executor = bot._history_executor
            worker.subscribe = bot._on_new_instruments
            worker._can_enter_callback = bot.check_can_enter
        worker.strategy_name = spec["name"]
        worker.mode = "paper"
        return worker

    def _adopt(self, worker: Any) -> None:
        """Start a new worker paused, behind the restart gate, like every built-in worker."""
        self.bot._restart_paused_strategy_ids.add(worker.strategy_id)
        worker.reset_day(self.bot.trading_date or datetime.now(IST).date())
        worker.manual_paused = True
        strategy = getattr(worker, "strategy", None)   # reset_day rebuilds it
        if strategy is not None and hasattr(strategy, "manual_paused"):
            strategy.manual_paused = True
        self.bot._save_worker_state(worker)

    @staticmethod
    def _clean_params(kind: str, params: Any) -> dict[str, Any]:
        if params is None:
            return {}
        if not isinstance(params, dict):
            raise ValueError("params must be an object")
        allowed = ALLOWED_PARAMS[kind]
        unknown = sorted(set(params) - set(allowed))
        if unknown:
            raise ValueError("Unsupported parameter(s): " + ", ".join(unknown)
                             + ". Allowed: " + ", ".join(allowed))
        return dict(params)

    # ------------------------------------------------------- control actions
    def handle(self, payload: dict[str, Any]) -> dict[str, Any]:
        command = str(payload.get("command", "")).lower()
        try:
            if command == "create":
                return self._create(payload)
            sid = str(payload.get("id", ""))
            if sid not in self.specs or self.specs[sid].get("status") != "active" \
                    or sid not in self.deployed:
                return _fail(404, "Unknown or retired deployment")
            worker = self.deployed[sid]
            if command == "update":
                return self._update(sid, worker, payload)
            if command in ("start", "resume"):
                return self._start(worker)
            if command in ("pause", "stop"):
                return self._pause(worker)
            if command == "exit":
                return self._exit(worker)
            if command == "retire":
                return self._retire(sid, worker)
            return _fail(404, "Unknown deployment command")
        except (ValueError, TypeError, KeyError) as exc:
            return _fail(422, str(exc))

    def _create(self, payload: dict[str, Any]) -> dict[str, Any]:
        kind = str(payload.get("type", "")).upper()
        if kind not in TYPES:
            return _fail(422, "type must be one of " + ", ".join(TYPES))
        mode = str(payload.get("mode", "paper")).lower()
        if mode != "paper":
            return _fail(422, "Live deployments are not available yet; deploy to paper")
        name = " ".join(str(payload.get("name", "")).split())
        if not 1 <= len(name) <= 40:
            return _fail(422, "name must be 1-40 characters")
        if self.active_count() >= MAX_ACTIVE:
            return _fail(409, f"At most {MAX_ACTIVE} active deployments; retire one first")
        if kind == "QS_SENSEX" and not getattr(self.bot.settings, "sensex_enabled", False):
            return _fail(422, "Sensex is disabled in configuration")
        params = self._clean_params(kind, payload.get("params"))

        seq = self._next
        sid = f"{TYPES[kind]['prefix']}{seq}{TYPES[kind]['suffix']}"
        spec = dict(id=sid, seq=seq, name=name, type=kind, params=params, mode="paper",
                    status="active", created_at=datetime.now(IST).isoformat())
        worker = self._build(spec)
        if params:
            result = worker.update_trade_controls(params)   # validates; ValueError -> 422
            if isinstance(result, dict) and result.get("ok") is False:
                return result
        worker.load_trade_controls()
        # Only now is anything registered or persisted.
        self._next = seq + 1
        self.specs[sid], self.deployed[sid] = spec, worker
        self._adopt(worker)
        self._save()
        self.bot.store.event("INFO", "DEPLOYMENT_CREATED", strategy_id=sid, type=kind,
                             name=name, params=params, execution_mode="paper")
        return {"ok": True, "message": f"{name} deployed to paper (paused). Press Start to run it.",
                "deployment": self.describe(sid, self.bot.latest_prices)}

    def _update(self, sid: str, worker: Any, payload: dict[str, Any]) -> dict[str, Any]:
        spec = self.specs[sid]
        if "name" in payload:
            name = " ".join(str(payload["name"]).split())
            if not 1 <= len(name) <= 40:
                return _fail(422, "name must be 1-40 characters")
            spec["name"] = worker.strategy_name = name
        if "params" in payload:
            params = self._clean_params(spec["type"], payload["params"])
            if params:
                result = worker.update_trade_controls(params)
                if isinstance(result, dict) and result.get("ok") is False:
                    return result
                spec["params"] = {**spec.get("params", {}), **params}
        self._save()
        return {"ok": True, "message": "Saved for the next entry; an open position keeps its own exit plan",
                "deployment": self.describe(sid, self.bot.latest_prices)}

    def _start(self, worker: Any) -> dict[str, Any]:
        self.bot._clear_restart_pause(worker)
        worker.manual_paused = False
        strategy = getattr(worker, "strategy", None)
        if strategy is not None and hasattr(strategy, "manual_paused"):
            strategy.manual_paused = False
        if worker.position is None and worker.prepared:
            worker.set_phase("MONITORING", "Started; waiting for entry conditions")
        self.bot._save_worker_state(worker)
        self._attempt_at.pop(worker.strategy_id, None)   # prepare on the next timer tick
        return {"ok": True, "message": f"{worker.strategy_name} started"}

    def _pause(self, worker: Any) -> dict[str, Any]:
        worker.manual_paused = True
        strategy = getattr(worker, "strategy", None)
        if strategy is not None and hasattr(strategy, "manual_paused"):
            strategy.manual_paused = True
        self.bot._save_worker_state(worker)
        return {"ok": True, "message": f"{worker.strategy_name} paused (open positions stay managed)"}

    def _exit(self, worker: Any) -> dict[str, Any]:
        if worker.position is None:
            return {"ok": True, "message": "Already flat"}
        flat = self.bot._close_worker(worker, "Dashboard Emergency Exit")
        if not flat:
            return _fail(502, "Exit was not confirmed")
        return {"ok": True, "message": "Position exited"}

    def _retire(self, sid: str, worker: Any) -> dict[str, Any]:
        if worker.position is not None or self.bot.store.open_trade_ids(sid):
            return _fail(409, "Exit the open position before retiring this deployment")
        self._pause(worker)
        self.deployed.pop(sid, None)
        self.specs[sid]["status"] = "retired"
        self._attempt_at.pop(sid, None)
        self._backfilled_generation.pop(sid, None)
        self.bot._restart_paused_strategy_ids.discard(sid)
        self._save()
        self.bot.store.event("INFO", "DEPLOYMENT_RETIRED", strategy_id=sid)
        return {"ok": True, "message": "Deployment retired; its trade history is kept"}

    # --------------------------------------------------------- engine hooks
    def reset_day(self, trading_date: date) -> None:
        for worker in self.deployed.values():
            worker.reset_day(trading_date)
        self._backfilled_generation.clear()

    def set_phase_all(self, phase: str, message: str = "") -> None:
        for worker in self.deployed.values():
            worker.set_phase(phase, message)

    def _backfill_pending(self, sid: str) -> bool:
        return self._backfilled_generation.get(sid) != getattr(self.bot, "_backfill_generation", 0)

    def on_tick(self, tick: Any, running_candle: Any, received_ns: int | None) -> None:
        bot = self.bot
        for sid, worker in self.deployed.items():
            if not worker.prepared:
                continue
            pending = self._backfill_pending(sid)
            if isinstance(worker, ExistingStrategyWorker):
                worker.on_tick(tick, running_candle=running_candle,
                               feed_safe=bot.feed_safe,
                               needs_backfill=bot.needs_backfill or pending,
                               check_can_enter=bot.check_can_enter, received_ns=received_ns)
            elif not pending or worker.position is not None:
                worker.on_tick(tick)

    def on_completed_candle(self, candle: Any, now: datetime) -> None:
        for sid, worker in self.deployed.items():
            if not worker.prepared:
                continue
            if isinstance(worker, ExistingStrategyWorker):
                worker.on_completed_candle(candle)
            else:
                worker.on_completed_candle(candle, now, self.bot.check_can_enter)

    def scheduled_evaluation(self, now: datetime) -> None:
        for sid, worker in self.deployed.items():
            if isinstance(worker, IndexConsensusWorker) and worker.prepared \
                    and not self._backfill_pending(sid):
                worker.scheduled_finalized_evaluation(now, self.bot.check_can_enter)

    # --------------------------------------------- lazy prepare / backfill
    def _history(self, instrument: Any, start: datetime, end: datetime) -> list[Any]:
        rest = self.bot.rest
        cached = getattr(rest, "cached_intraday", None)
        if cached is not None:
            return cached(instrument, start, end, require_current=True)
        return rest.intraday(instrument, start, end)

    def maintain(self, now: datetime) -> None:
        """Prepare/back-fill at most one started deployment per call.

        Only started workers (or ones holding a restored open position) are
        prepared, so an idle deployment costs no REST calls or feed subscriptions.
        Runs after the built-in strategies are prepared and safe; a failure here
        never affects them.
        """
        bot = self.bot
        if not (self.deployed and bot.prepared and bot.feed_safe and not bot.needs_backfill
                and getattr(bot, "credentials_ready", False)):
            return
        mono = time_module.monotonic()
        for sid, worker in self.deployed.items():
            if mono - self._attempt_at.get(sid, 0.0) < RETRY_SECONDS:
                continue
            if not worker.prepared:
                if worker.manual_paused and not bot.store.open_trade_ids(sid):
                    self._attempt_at[sid] = mono
                    continue
                self._attempt_at[sid] = mono
                self._guarded(sid, self._prepare, worker, now)
                return
            if self._backfill_pending(sid):
                self._attempt_at[sid] = mono
                self._guarded(sid, self._backfill, worker, now)
                return

    def _guarded(self, sid: str, fn: Any, worker: Any, now: datetime) -> None:
        try:
            fn(worker, now)
        except Exception as exc:
            LOG.warning("[DEPLOYMENT %s] %s retry: %s", sid, fn.__name__, exc)
            self.bot.store.event("WARNING", "DEPLOYMENT_PREPARE_RETRY",
                                 strategy_id=sid, error=f"{type(exc).__name__}: {exc}")

    def _prepare(self, worker: Any, now: datetime) -> None:
        bot = self.bot
        if isinstance(worker, ExistingStrategyWorker):
            contracts = worker.prepare(now, bot.rest, bot.started_at, bot._completed_candle_cache)
        else:
            contracts = worker.prepare(now, bot.rest, bot.started_at)
        bot._on_new_instruments(list(contracts))
        # prepare() cleared any pause flag it restored; keep the restart gate honest.
        bot._enforce_restart_pause_flags()
        self._backfilled_generation.pop(worker.strategy_id, None)   # force a backfill next
        self._backfill(worker, now)

    def _backfill(self, worker: Any, now: datetime) -> None:
        current_minute = now.replace(second=0, microsecond=0)
        day_start = datetime.combine(now.date(), MARKET_OPEN, IST)
        if isinstance(worker, ExistingStrategyWorker):
            for candle in self._history(worker.spot, day_start, now):
                if candle.timestamp < current_minute:
                    worker.on_completed_candle(candle, from_rest=True)
            for instrument in worker.contracts.values():
                last = worker.last_completed.get(instrument.security_id, day_start - timedelta(minutes=1))
                for candle in self._history(instrument, max(day_start, last), now):
                    if last < candle.timestamp < current_minute:
                        worker.on_completed_candle(candle, from_rest=True)
            worker.entry_resume_at = current_minute
        else:
            from .marketdata import aggregate_1m_to_3m
            start = day_start - timedelta(days=7)
            for instrument in (worker.nifty, worker.call, worker.put):
                if instrument is None:
                    continue
                bars = [c for c in self._history(instrument, start, now) if c.timestamp < current_minute]
                worker.candles[instrument.security_id] = bars
                if instrument.security_id == worker.nifty.security_id:
                    worker.nifty_candles_3m = aggregate_1m_to_3m(bars)
            worker.backfill_indices(now, self.bot.rest)
        self._backfilled_generation[worker.strategy_id] = getattr(self.bot, "_backfill_generation", 0)
        if worker.position is None:
            worker.set_phase("MONITORING" if not worker.manual_paused else "PAUSED",
                             "" if not worker.manual_paused else "Paused")
