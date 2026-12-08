"""Runtime-deployable instances (variations) of Quick Scalp and Nifty Supertrend (N2).

Each deployment is an extra worker with its own unique ``strategy_id``.  Every
persistence table, order correlation and dashboard grouping is already keyed by
``strategy_id``, so a deployment needs no schema change: its id *is* its
trades' ``strategy_id``.

Paper deployments are built without a live broker, so even a bug elsewhere
cannot send them to the real market.  Live deployments need the service-level
live confirmation, an explicit ``confirm: "LIVE"`` on creation, and stay inside
the live caps below.  They are always created (and restored) paused.

Live N2 deployments with identical entry settings share one entry order
(``CombinedEntryBroker``): the fill is split into separate positions, each
with its own protective stop, exit plan and dashboard row.  Exits stay per
deployment because each one has its own targets and trail.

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

from uuid import uuid4

from .broker import BrokerError, round_to_tick
from .deployment_names import auto_name, unique_name
from .index_consensus_worker import IndexConsensusWorker
from .models import Position
from .nifty_st_worker import NiftySt3mWorker, NiftyStWorker
from .exit_ladder import ST_RULES as LADDER_ST_RULES
from . import sl_rules
from .trade_controls import QS_ST_RULES, QS_STRIKE_RANKS
from .workers import ExistingStrategyWorker

LOG = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
MARKET_OPEN = time(9, 15)

REGISTRY_MODE, REGISTRY_KEY = "system", "DEPLOYMENTS"
# Set in the registry once the typed names of existing deployments were replaced by generated ones.
AUTO_NAMES_FLAG = "auto_names_v1"
MAX_ACTIVE = 10
# Live deployments running at once. 5 since 1 Dec 2026, when the built-in Quick Scalp and N2
# workers were parked and the user's live set (Nifty / Sensex QS, Nifty N2, two ST variants)
# moved to deployments.
MAX_LIVE_ACTIVE = 5
MAX_LIVE_LOTS = 10         # per live deployment, including funds-based sizing
MAX_COMBINED_LOTS = 30     # one combined entry order
RETRY_SECONDS = 10.0
MODES = ("paper", "live")
LIVE_CONFIRMATION = "LIVE"

# The id *format* is load-bearing (see trade_controls.is_s1, broker exchange and
# stop-anchoring rules): QS ids must end _EXISTING, Sensex ids must start
# SENSEX_ (BSE_FNO orders), N2-family ids (N2 and Sensex ST) must end
# _INDEX_CONSENSUS; a Nifty N2 id must not start SENSEX_.
TYPES: dict[str, dict[str, str]] = {
    "QS_NIFTY": dict(label="Nifty Quick Scalp", prefix="NIFTY_QS", suffix="_EXISTING"),
    "QS_SENSEX": dict(label="Sensex Quick Scalp", prefix="SENSEX_QS", suffix="_EXISTING"),
    "N2": dict(label="Nifty Supertrend (N2)", prefix="NIFTY_N2", suffix="_INDEX_CONSENSUS"),
    # N2's rules on Sensex: Sensex 5m+3m ST(21,1) arm, option 1m confirmation, weekly expiry.
    "ST_SENSEX": dict(label="Sensex ST", prefix="SENSEX_ST", suffix="_INDEX_CONSENSUS"),
    # N2 without the 5m gate: Nifty 3m ST(21,1) arm, option 1m confirmation.
    "ST3_NIFTY": dict(label="Nifty ST 3m (no 5m gate)", prefix="NIFTY_ST3M", suffix="_INDEX_CONSENSUS"),
}
ST_TYPES = ("N2", "ST_SENSEX", "ST3_NIFTY")   # NiftyStWorker deployments (combined entries allowed)
SENSEX_TYPES = ("QS_SENSEX", "ST_SENSEX")  # built on the Sensex settings
ID_PATTERN = re.compile(r"^(NIFTY_QS|SENSEX_QS|NIFTY_N2|SENSEX_ST|NIFTY_ST3M)\d{1,5}(_EXISTING|_INDEX_CONSENSUS)$")

# Parameters accepted from the UI. Values are validated by the workers' own
# update_trade_controls(), the single source of truth for ranges and rules.
QS_PARAMS = ("entry_lots", "funds_percent", "target_points", "target_percent", "sl_points", "trailing_mode",
             "trailing_lots", "retrace_multiplier", "retrace_percent", "exit_ladder",
             "st_exit_rule", "st_partial_rule", "st_partial_lots",
             "strike_premium_min", "strike_premium_max", "strike_rank",
             "profit_lock_after", "profit_lock_points",
             "strike_rule", "call_strike_offset", "put_strike_offset")
N2_PARAMS = ("entry_lots", "target_points", "target_percent", "sl_points", "exit_rule",
             "exit_ladder", "partial_exit_lots", "partial_exit_price", "partial_exit_rule",
             "retrace_points", "retrace_percent", "funds_percent", "strike_mode",
             "call_strike_offset", "put_strike_offset", "target_premium", "target_delta", "premium_use",
             "option_3m_selected", "option_3m_opposite", "runner",
             "profit_lock_after", "profit_lock_points", "sl_rule", "sl_multiple", "max_trend_entries")
ALLOWED_PARAMS = {"QS_NIFTY": QS_PARAMS, "QS_SENSEX": QS_PARAMS, "N2": N2_PARAMS, "ST_SENSEX": N2_PARAMS,
                  "ST3_NIFTY": N2_PARAMS}


def param_specs() -> dict[str, list[dict[str, Any]]]:
    """Form schema per deployment type, so the Strategy page needs no copy of the rules.

    Ranges mirror the workers' own validators (which remain the real gate).
    """
    funds = dict(key="funds_percent", label="% of available funds", kind="int", min=1, max=100, default=50,
                 show_if=dict(entry_lots=0),
                 help="Whole lots that fit in this share of available funds at the entry premium "
                      "(Rs 50 + 1% kept aside). E.g. 26k funds, premium 100, lot 65: "
                      "100% = 3 lots, 60% = 2 lots")
    lock = [
        dict(key="profit_lock_after", label="Profit lock: after (points up)", kind="number", min=0, default=0,
             help="0 = off. Once the trade is up this many points, it exits if the price falls back to "
                  "entry + the locked points below, so a working trade cannot turn into a loss. "
                  "Must be below the target. Nifty ST re-enters straight after a lock exit when the "
                  "entry conditions still hold, as after a target"),
        dict(key="profit_lock_points", label="Profit lock: keep (points above entry)", kind="number",
             min=0, default=1,
             help="Used when the lock is on. 1 = exit at entry + 1 (covers most of the charges)"),
    ]
    qs = [
        dict(key="entry_lots", label="Lots", kind="int", min=0, max=100, default=1,
             help="0 = size each entry from available funds"),
        funds,
        dict(key="target_points", label="Final target (points)", kind="number", min=0.05, default=10),
        dict(key="target_percent", label="Final target (% of premium)", kind="number", min=0, default=0,
             help="0 = use points; e.g. 30 = entry premium + 30%"),
        dict(key="sl_points", label="Stop-loss (points)", kind="number", min=0, default=0,
             help="0 = no fixed stop; the trailing rule protects the trade"),
        *lock,
        dict(key="strike_rule", label="Strike from the 09:15 close", kind="select", default="ITM+1",
             options=["ITM+1", "ATM"],
             help="ITM+1 = the original rule (second strike in the money). ATM = the nearest strike to "
                  "the 09:15 close (the price at 09:16), moved by the offsets below"),
        dict(key="call_strike_offset", label="CE strike offset", kind="int", min=-10, max=10, default=0,
             show_if=dict(strike_rule="ATM"),
             help="Strikes from ATM: 1 = one strike ITM, -1 = one strike OTM, 0 = ATM"),
        dict(key="put_strike_offset", label="PE strike offset", kind="int", min=-10, max=10, default=0,
             show_if=dict(strike_rule="ATM"),
             help="Strikes from ATM: 1 = one strike ITM, -1 = one strike OTM, 0 = ATM"),
        dict(key="strike_premium_min", label="Strike premium from (Rs)", kind="number", min=0, default=0,
             help="With the field below: trade the strike priced in this range with the most volume "
                  "(or OI), picked once at 09:16. 0 and 0 = ITM+1 from the 09:15 close"),
        dict(key="strike_premium_max", label="Strike premium to (Rs)", kind="number", min=0, default=0,
             help="E.g. 200 to 400. A side with no tradable strike in range uses its ITM+1 strike"),
        dict(key="strike_rank", label="Pick the in-range strike by", kind="select", default="VOLUME",
             options=list(QS_STRIKE_RANKS),
             help="VOLUME = most traded today (ticks most often); OI = most open interest"),
        dict(key="exit_ladder", label="Profit-booking ladder", kind="ladder", default=[],
             st_rules=list(LADDER_ST_RULES),
             help="Up to 3 levels: target in points or % of premium, or a completed-candle Supertrend "
                  "(21,1) reversal (index 3m/5m, held strike 1m/3m/5m); exit lots or % of open lots. "
                  "Lots waiting for a Supertrend level are kept out of the final target"),
        dict(key="trailing_mode", label="Trailing", kind="select", default="VWAP_1M",
             options=["VWAP_1M", "SUPERTREND_1M", "SUPERTREND_3M", "SUPERTREND_10_2_1M", "MA_CROSSOVER_1M"]),
        dict(key="trailing_lots", label="Trailing lots", kind="int", min=0, max=100, default=0,
             help="Lots the indicator trail closes; must not exceed Lots"),
        dict(key="retrace_multiplier", label="Retrace multiplier", kind="number", min=0.05, default=1.5),
        dict(key="retrace_percent", label="Retrace %", kind="select", default=0, options=[0, 10, 20]),
        dict(key="st_exit_rule", label="Supertrend final exit", kind="select", default="OFF",
             options=list(QS_ST_RULES),
             help="Exit all remaining lots when this completed-candle Supertrend (21,1) reverses after "
                  "agreeing with the trade: INDEX = the strategy's index, HELD = the held option. "
                  "Works alongside the trail, target and stop; the first to trigger wins"),
        dict(key="st_partial_rule", label="Supertrend partial exit", kind="select", default="OFF",
             options=list(QS_ST_RULES),
             help="Exit the lots below once, on this Supertrend (21,1) reversal"),
        dict(key="st_partial_lots", label="Supertrend partial lots", kind="int", min=0, max=99, default=0,
             help="Used only when a Supertrend partial exit is selected"),
    ]
    def st_specs(index):
      return [
        dict(key="entry_lots", label="Lots", kind="int", min=0, max=100, default=1,
             help="0 = size each entry from available funds"),
        funds,
        dict(key="target_points", label="Final target (points)", kind="number", min=0, default=0,
             help="0 = no fixed target; the remainder trails on the exit rule"),
        dict(key="target_percent", label="Final target (% of premium)", kind="number", min=0, default=0,
             help="0 = use points; e.g. 30 = entry premium + 30%"),
        dict(key="sl_rule", label="Stop-loss from", kind="select", default="POINTS",
             options=list(sl_rules.RULES),
             help="POINTS = the points typed below. TARGET = a multiple of the Final target points. "
                  "MEDIAN_MOVE = a multiple of the median best move of past live trades with the same "
                  "days to expiry (the table below the form), worked out again each trading day"),
        dict(key="sl_points", label="Stop-loss (points)", kind="number", min=0, default=0,
             show_if=dict(sl_rule="POINTS"), help="0 = no fixed stop"),
        dict(key="sl_multiple", label="Stop-loss multiple", kind="number", min=0.5, max=10,
             default=sl_rules.DEFAULT_MULTIPLE, show_if=dict(sl_rule=["TARGET", "MEDIAN_MOVE"]),
             help="3 with a +9 target = stop 27 points below entry, so a small dip does not end the trade"),
        *lock,
        dict(key="max_trend_entries", label="Max entries per 5m trend", kind="int", min=0, max=50, default=0,
             help=f"0 = no limit. 3 = the first entry and 2 re-entries on the same side; the count starts "
                  f"again when the {index} 5m Supertrend turns. Lots a Runner buys back are not counted. "
                  "The dashboard can allow more for the current trend"),
        dict(key="option_3m_selected", label="Armed strike 3m ST", kind="bool", default=False,
             help="Also require the strike to buy green on its completed 3m Supertrend (21,1)"),
        dict(key="option_3m_opposite", label="Opposite strike 3m ST", kind="bool", default=False,
             help="Also require the opposite strike red on its completed 3m Supertrend (21,1)"),
        dict(key="runner", label="Runner: book n-1 lots at the target, 1 lot rides", kind="bool",
             default=False,
             help="Needs 2+ lots and Final target (points). n-1 lots book at entry + target and are "
                  "bought back at once; each buy-back aims for its own fill + target, with the "
                  "stop-loss points below its own fill. The last lot has no target and exits on the "
                  "trail / exit rule. Leave unticked for 1-lot deployments"),
        dict(key="exit_rule", label="Trail / exit rule", kind="select", default="INDEX_ST_ADAPTIVE_15M",
             options=sorted(NiftyStWorker.EXIT_RULES),
             help=f"INDEX_ST_ADAPTIVE_15M (default) = {index} 5m ST reversal while the {index} 15m ST "
                  f"agrees with the position, 3m ST reversal while it does not. "
                  f"INDEX_ST_3M = hold until the {index} 3m Supertrend reverses"),
        dict(key="exit_ladder", label="Profit-booking ladder", kind="ladder", default=[],
             help="Up to 3 levels: target in points or % of premium, exit lots or % of open lots. "
                  "Use instead of the single partial exit below."),
        dict(key="partial_exit_lots", label="Partial exit lots", kind="int", min=0, max=99, default=0),
        dict(key="partial_exit_price", label="Partial exit price", kind="number", min=0, default=0),
        dict(key="partial_exit_rule", label="Partial exit rule", kind="select", default="OFF",
             options=sorted(IndexConsensusWorker.PARTIAL_ST_RULES)),
        dict(key="retrace_points", label="Retrace points", kind="number", min=0, default=0),
        dict(key="retrace_percent", label="Retrace %", kind="select", default=0, options=[0, 10, 20]),
        dict(key="strike_mode", label="Strike selection", kind="select", default="ATM",
             options=["ATM", "PREMIUM", "DELTA"],
             help="ATM = ATM +/- the offsets below; PREMIUM = strike whose premium is nearest the target; "
                  "DELTA = strike whose delta is nearest the target delta"),
        dict(key="call_strike_offset", label="CE strike offset", kind="int", min=-10, max=10, default=0,
             help="Strikes from ATM: 2 = two strikes ITM, -3 = three strikes OTM (up to ±10)"),
        dict(key="put_strike_offset", label="PE strike offset", kind="int", min=-10, max=10, default=0,
             help="Strikes from ATM: 2 = two strikes ITM, -3 = three strikes OTM (up to ±10)"),
        dict(key="target_premium", label="Target premium (Rs)", kind="number", min=5, default=200,
             show_if=dict(strike_mode="PREMIUM")),
        dict(key="target_delta", label="Target delta", kind="number", min=0.05, max=0.95, default=0.5,
             show_if=dict(strike_mode="DELTA"),
             help="0.50 = ATM-like; 0.30 = OTM; 0.70 = ITM. Uses the option chain's greeks, refreshed every minute"),
        dict(key="premium_use", label="Picked strike is used for", kind="select", default="TRADE",
             options=["TRADE", "BOTH"], show_if=dict(strike_mode=["PREMIUM", "DELTA"]),
             help="TRADE = ATM/ITM gives the signal, the order buys the picked strike; "
                  "BOTH = the picked strike gives the signal and is traded"),
      ]
    return {"QS_NIFTY": qs, "QS_SENSEX": qs, "N2": st_specs("Nifty"), "ST_SENSEX": st_specs("Sensex"),
            "ST3_NIFTY": st_specs("Nifty")}


def _fail(status: int, message: str) -> dict[str, Any]:
    return {"ok": False, "status_code": status, "error": message}


def is_deployment_id(strategy_id: str) -> bool:
    return bool(ID_PATTERN.match(str(strategy_id or "")))


class CombinedEntryBroker:
    """Live broker wrapper for live N2 deployments.

    ``enter`` asks the manager for peers that would take the identical entry
    right now (same signature, same order contract, own entry gate and risk
    policy passing).  With peers it places ONE order for the summed lots, then
    splits the confirmed fill: every member gets its own Position, its own
    protective stop and its own bookkeeping.  Everything else delegates.
    """

    def __init__(self, live: Any, manager: "DeploymentManager"):
        self._live = live
        self._manager = manager

    def __getattr__(self, name: str) -> Any:
        return getattr(self._live, name)

    def enter(self, instrument: Any, signal: Any, *, lots: int, correlation_id: str,
              strategy_id: str = "EXISTING", stop_price: float | None = None,
              with_protective_stop: bool = True, target_points: float = 10.0,
              product_type: str = "INTRADAY", **kwargs: Any) -> Position:
        peers = self._manager.combinable_peers(strategy_id, instrument, signal.side,
                                               float(signal.trigger_price), lots,
                                               getattr(signal, "timestamp", None))
        if not peers:
            return self._live.enter(instrument, signal, lots=lots, correlation_id=correlation_id,
                                    strategy_id=strategy_id, stop_price=stop_price,
                                    with_protective_stop=with_protective_stop,
                                    target_points=target_points, product_type=product_type,
                                    **kwargs)
        total = lots + sum(peer_lots for _, peer_lots in peers)
        kwargs.pop("target_price", None)
        kwargs.pop("risk", None)
        combined = self._live.enter(instrument, signal, lots=total, correlation_id=correlation_id,
                                    strategy_id=strategy_id, stop_price=None, risk=None,
                                    with_protective_stop=False, target_points=target_points,
                                    product_type=product_type, **kwargs)
        fill = float(combined.entry_price)
        leader_sl = (float(signal.trigger_price) - float(stop_price)
                     if with_protective_stop and stop_price is not None else 0.0)
        members = [strategy_id] + [peer.strategy_id for peer, _ in peers]
        audit = dict(combined_order_id=correlation_id, combined_leader=strategy_id,
                     combined_members=members, combined_lots=total)
        self._manager.bot.store.event("INFO", "COMBINED_ENTRY_FILLED", strategy_id=strategy_id,
                                      correlation_id=correlation_id, members=members,
                                      lots=total, security_id=instrument.security_id,
                                      average_price=fill, broker_order_id=combined.broker_order_id)
        for peer, peer_lots in peers:
            _, peer_sl = peer.cycle_entry_distances()
            peer_target = peer.runtime_target_points
            corr = (f"NICL-{datetime.now(IST):%Y%m%d}-{uuid4().hex[:8]}-E")[:30]
            try:
                position = self._slice(combined, instrument, corr, peer.strategy_id, peer_lots,
                                       float(peer_sl), float(peer_target), product_type, audit)
                peer.adopt_combined_entry(signal.side, signal.timestamp, position, signal)
            except Exception as exc:   # the shares are at the broker: never lose track silently
                LOG.error("Combined entry share for %s failed: %s", peer.strategy_id, exc)
                self._manager.bot.store.event("ERROR", "COMBINED_ENTRY_SHARE_FAILED",
                                              strategy_id=peer.strategy_id, error=str(exc),
                                              correlation_id=correlation_id)
        # The leader's share returns to the leader's normal enter() bookkeeping.
        return self._slice(combined, instrument, correlation_id, strategy_id, lots, leader_sl,
                           float(target_points), product_type, audit)

    def _slice(self, combined: Position, instrument: Any, trade_id: str, strategy_id: str,
               lots: int, sl_points: float, target_points: float, product_type: str,
               audit: dict[str, Any]) -> Position:
        tick = instrument.tick_size
        fill = float(combined.entry_price)
        quantity = lots * instrument.lot_size
        stop = 0.0
        if sl_points > 0:
            stop = max(tick, round_to_tick(fill - sl_points, tick, "down"))
            if stop >= fill:
                stop = max(tick, round_to_tick(fill - tick, tick, "down"))
        position = Position(
            trade_id=trade_id, side=combined.side, security_id=combined.security_id,
            symbol=combined.symbol, strike=combined.strike, quantity=quantity, lots=lots,
            entry_price=fill, target_price=round_to_tick(fill + target_points, tick, "up"),
            hard_stop_price=stop, tick_size=tick, opened_at=combined.opened_at,
            broker_order_id=combined.broker_order_id, last_price=fill,
            strategy_id=strategy_id, product_type=product_type, remaining_quantity=quantity,
            execution_broker=combined.execution_broker)
        position.exit_plan = dict(audit)
        if stop > 0:
            try:
                position.protective_order_id = self._live._place_protective_stop(
                    instrument, quantity, stop, trade_id + "S", product_type=product_type)
            except Exception:
                # Same rule as a single entry: never hold an unprotected share.
                self._live._emergency_flatten_partial(instrument.security_id, quantity,
                                                      trade_id + "F", product_type=product_type)
                raise BrokerError(f"Protective stop failed for {strategy_id}; its share was flattened")
        return position


class DeploymentManager:
    def __init__(self, bot: Any):
        self.bot = bot
        self.specs: dict[str, dict[str, Any]] = {}
        self.deployed: dict[str, Any] = {}          # strategy_id -> worker (active only)
        self._next = 1
        self._attempt_at: dict[str, float] = {}
        self._backfilled_generation: dict[str, int] = {}
        self._auto_named = False
        self._day_refreshed: dict[str, tuple[Any, int]] = {}

    # ------------------------------------------------------------ persistence
    def _save(self) -> None:
        self.bot.store.save_runtime_settings(
            REGISTRY_MODE, {"next": self._next, "items": list(self.specs.values()),
                            AUTO_NAMES_FLAG: self._auto_named}, REGISTRY_KEY)

    def restore(self) -> None:
        """Rebuild saved deployments. They always come back paused (restart policy)."""
        doc = self.bot.store.load_runtime_settings(REGISTRY_MODE, REGISTRY_KEY) or {}
        self._next = max(1, int(doc.get("next", 1) or 1))
        self._auto_named = bool(doc.get(AUTO_NAMES_FLAG))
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
        if not self._auto_named:
            self._rename_all_once()

    # ----------------------------------------------------------------- names
    def _name_for(self, sid: str, kind: str, worker: Any, mode: str) -> str:
        """The generated name, unique among the other active deployments in the same book."""
        taken = [spec["name"] for other, spec in self.specs.items()
                 if other != sid and spec.get("status") == "active" and spec.get("mode", "paper") == mode]
        return unique_name(auto_name(kind, worker.trade_controls(), self._dte(kind, worker)), taken)

    def _index_expiry(self, kind: str) -> date | None:
        """The day's expiry from the built-in Quick Scalp worker, which is prepared first."""
        builtin = getattr(self.bot, "sensex_existing_worker" if kind in SENSEX_TYPES else "existing_worker", None)
        return getattr(builtin, "expiry", None)

    def _dte(self, kind: str, worker: Any) -> int | None:
        """Days to expiry of the contracts this deployment trades today; None until known."""
        expiry = getattr(worker, "expiry", None) or self._index_expiry(kind)
        today = self.bot.trading_date or datetime.now(IST).date()
        return (expiry - today).days if isinstance(expiry, date) and expiry >= today else None

    def _refresh_day(self, sid: str, worker: Any) -> bool:
        """Once a day, while flat: today's 0DTE / 1DTE in the name and a stop taken from data.
        Returns True when it did the day's work."""
        kind = self.specs[sid]["type"]
        dte = self._dte(kind, worker)
        key = (self.bot.trading_date, dte)
        if dte is None or self._day_refreshed.get(sid) == key or worker.position is not None:
            return False
        self._day_refreshed[sid] = key
        try:
            if kind in ST_TYPES:
                worker.refresh_sl_from_data()
                self._record_rule_sl(self.specs[sid].setdefault("params", {}), worker)
            if self._rename(sid, worker, "new trading day", history=False) is not None:
                self._save()
        except Exception as exc:          # a label must never stop the engine
            LOG.warning("Could not refresh deployment %s for the day: %s", sid, exc)
        return True

    def _rename(self, sid: str, worker: Any, why: str, history: bool = True) -> str | None:
        """Regenerate a deployment's name from its settings; returns the old name if it changed."""
        spec = self.specs[sid]
        new = self._name_for(sid, spec["type"], worker, spec.get("mode", "paper"))
        old = spec.get("name")
        if new == old:
            return None
        spec["name"] = worker.strategy_name = new
        if not history:                   # the daily DTE change would push real changes out
            return old
        names = list(spec.get("previous_names") or [])
        names.append(dict(name=old, until=datetime.now(IST).isoformat(), why=why))
        spec["previous_names"] = names[-10:]
        self.bot.store.event("INFO", "DEPLOYMENT_RENAMED", strategy_id=sid, old=old, new=new, why=why)
        return old

    def _rename_all_once(self) -> None:
        """Replace the typed names of active deployments by generated ones (once, 1 Dec 2026)."""
        for sid, worker in self.deployed.items():
            try:
                self._rename(sid, worker, "generated names replace typed names")
            except Exception as exc:     # a name must never stop the bot booting
                LOG.error("Could not rename deployment %s: %s", sid, exc)
        self._auto_named = True
        self._save()

    # ---------------------------------------------------------------- queries
    def workers(self) -> tuple[Any, ...]:
        return tuple(self.deployed.values())

    def active_count(self) -> int:
        return len(self.deployed)

    def live_count(self) -> int:
        return sum(1 for worker in self.deployed.values() if worker.mode == "live")

    def describe(self, strategy_id: str, prices: dict[str, float]) -> dict[str, Any]:
        spec, worker = self.specs[strategy_id], self.deployed[strategy_id]
        result = dict(worker.status(prices))
        result["mode"] = worker.mode
        result.update(
            deployment=dict(id=spec["id"], name=spec["name"], type=spec["type"],
                            label=TYPES[spec["type"]]["label"], mode=spec.get("mode", "paper"),
                            created_at=spec.get("created_at"), params=spec.get("params", {}),
                            source=spec.get("source")),
            entry_signature=(list(worker.entry_signature())
                             if hasattr(worker, "entry_signature") else None),
            strategy_id=strategy_id,
            restart_paused=strategy_id in getattr(self.bot, "_restart_paused_strategy_ids", set()),
            trade_controls=worker.trade_controls(),
            exit_plan=worker.position.exit_plan if worker.position else None,
            contracts={side: {**(result.get("contracts") or {}).get(side, {}), **info}
                       for side, info in self._contracts(worker).items()})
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
        return self.bot._sensex_settings if kind in SENSEX_TYPES else self.bot._paper_settings

    def _build(self, spec: dict[str, Any]) -> Any:
        bot, kind, sid = self.bot, spec["type"], spec["id"]
        settings = self._settings_for(kind)
        live = spec.get("mode", "paper") == "live"
        live_broker = None   # paper deployments can never reach the real market
        if live:
            if getattr(bot, "live_broker", None) is None:
                raise ValueError("Live broker is not configured")
            live_broker = (CombinedEntryBroker(bot.live_broker, self) if kind in ST_TYPES
                           else bot.live_broker)
        if kind in ("QS_NIFTY", "QS_SENSEX"):
            worker = ExistingStrategyWorker(
                settings, bot.store, bot.paper_broker, bot.telegram,
                live_broker=live_broker, paper_broker=bot.paper_broker, strategy_id=sid)
        else:
            worker_class = NiftySt3mWorker if kind == "ST3_NIFTY" else NiftyStWorker
            worker = worker_class(
                settings, bot.store, bot.paper_broker, bot.telegram,
                live_broker=live_broker, paper_broker=bot.paper_broker, strategy_id=sid)
            worker.history_executor = bot._history_executor
            worker.subscribe = bot._on_new_instruments
            worker._can_enter_callback = bot.check_can_enter
            worker.expiry_provider = lambda: self._index_expiry(kind)
        worker.strategy_name = spec["name"]
        live_funds = getattr(getattr(bot, "live_broker", None), "available_entry_funds", None)
        if live_funds is not None:
            # Read-only: lets paper variations size from real available funds.
            worker.funds_provider = live_funds
        if live:
            worker.set_mode("live")   # enforces the service-level live confirmation
            self._cap_live_lots(worker)
        else:
            worker.mode = "paper"
        return worker

    @staticmethod
    def _cap_live_lots(worker: Any) -> None:
        if hasattr(worker, "entry_lots_for_order"):
            sized = worker.entry_lots_for_order

            def capped(side: Any, price: Any) -> int:
                return min(int(sized(side, price)), MAX_LIVE_LOTS)
            worker.entry_lots_for_order = capped

    # ------------------------------------------------------ combined entries
    def combinable_peers(self, strategy_id: str, instrument: Any, side: str, price: float,
                         leader_lots: int, now: datetime | None = None) -> list[tuple[Any, int]]:
        """Live N2 deployments that would take this exact entry right now."""
        leader = self.deployed.get(strategy_id)
        if leader is None or getattr(leader, "mode", "") != "live" \
                or not hasattr(leader, "entry_signature"):
            return []
        signature = leader.entry_signature()
        now = now or datetime.now(IST)
        peers: list[tuple[Any, int]] = []
        total = int(leader_lots)
        for sid, worker in self.deployed.items():
            if sid == strategy_id or not isinstance(worker, NiftyStWorker) or worker.mode != "live":
                continue
            try:
                if worker.entry_signature() != signature:
                    continue
                target = worker.order_instrument(side)
                if target is None or target.security_id != instrument.security_id:
                    continue
                if sid in getattr(self.bot, "_restart_paused_strategy_ids", set()):
                    continue
                if not worker.would_enter_now(side, now):
                    continue
                allowed, _ = self.bot.check_can_enter(sid, side)
                if not allowed:
                    continue
                lots = int(worker.entry_lots_for_order(side, price))
            except Exception as exc:   # a peer problem only means "not combined"
                LOG.info("[DEPLOYMENT %s] not combined: %s", sid, exc)
                continue
            if lots >= 1 and total + lots <= MAX_COMBINED_LOTS:
                peers.append((worker, lots))
                total += lots
        return peers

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
        clean = dict(params)
        if "entry_lots" in clean:
            # Lots 0 means "size from available funds"; any fixed lot count
            # switches funds sizing off.
            try:
                lots = float(clean["entry_lots"])
            except (TypeError, ValueError):
                return clean     # the worker's validator reports the bad value
            if lots == 0:
                try:
                    percent = float(clean.get("funds_percent") or 0)
                except (TypeError, ValueError):
                    percent = 0
                if not 1 <= percent <= 100:
                    raise ValueError("With 0 lots, set the % of available funds (1-100) "
                                     "used to size each entry")
                clean.pop("entry_lots")
            else:
                clean["funds_percent"] = 0
        return clean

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
            if command == "clone":
                return self._clone(sid, payload)
            if command == "ladder":
                return worker.configure_exit_ladder(payload.get("exit_ladder") or [],
                                                    payload.get("target_percent"))
            if command == "allow-entries":
                if not hasattr(worker, "allow_trend_entries"):
                    return _fail(422, "Only the Supertrend strategies have an entry limit")
                return worker.allow_trend_entries(payload.get("count", 1))
            if command in ("position", "trail"):
                return self._edit_position(worker, command, payload)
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

    @staticmethod
    def _edit_position(worker: Any, command: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Open-position exit edits, mirroring the built-in strategies' modify-position
        and position-trailing actions. Saved deployment parameters are untouched."""
        if worker.position is None:
            return _fail(409, "No open position")
        if command == "trail":
            # Quick Scalp: trailing mode + lots it closes; N2: exit rule for all remaining lots.
            return worker.configure_trailing(payload.get("mode"), payload.get("lots", 1))
        if "retrace_points" in payload or "retrace_percent" in payload:
            return worker.modify_retrace_points(payload.get("retrace_points"),
                                                payload.get("retrace_percent", 0))
        if (getattr(worker, "is_s1", False)
                and any(key in payload for key in ("st_exit_rule", "st_partial_rule", "st_partial_lots"))):
            return worker.configure_st_exits(payload.get("st_exit_rule"), payload.get("st_partial_rule"),
                                             payload.get("st_partial_lots"))
        if "partial_exit_lots" in payload:
            if not isinstance(worker, IndexConsensusWorker):
                return _fail(422, "Partial exits are not available for Quick Scalp")
            return worker.configure_partial_exit(payload["partial_exit_lots"],
                                                 payload.get("partial_exit_price"),
                                                 payload.get("partial_exit_rule"))
        target, stop = payload.get("target_price"), payload.get("stop_price")
        if target is None and stop is None:
            return _fail(422, "Nothing to change on the open position")
        return worker.modify_position(target, stop)

    def _create(self, payload: dict[str, Any]) -> dict[str, Any]:
        kind = str(payload.get("type", "")).upper()
        if kind not in TYPES:
            return _fail(422, "type must be one of " + ", ".join(TYPES))
        mode = str(payload.get("mode", "paper")).lower()
        if mode not in MODES:
            return _fail(422, "mode must be paper or live")
        if self.active_count() >= MAX_ACTIVE:
            return _fail(409, f"At most {MAX_ACTIVE} active deployments; retire one first")
        if kind in SENSEX_TYPES and not getattr(self.bot.settings, "sensex_enabled", False):
            return _fail(422, "Sensex is disabled in configuration")
        params = self._clean_params(kind, payload.get("params"))
        if mode == "live":
            refused = self._live_refusal(payload, params)
            if refused:
                return refused

        seq = self._next
        sid = f"{TYPES[kind]['prefix']}{seq}{TYPES[kind]['suffix']}"
        # Placeholder until the worker's validated controls give the generated name below.
        spec = dict(id=sid, seq=seq, name=sid, type=kind, params=params, mode=mode,
                    status="active", created_at=datetime.now(IST).isoformat())
        if payload.get("source"):
            spec["source"] = str(payload["source"])
        worker = self._build(spec)
        if params:
            result = worker.update_trade_controls(params)   # validates; ValueError -> 422
            if isinstance(result, dict) and result.get("ok") is False:
                return result
        worker.load_trade_controls()
        self._record_rule_sl(params, worker)
        name = self._name_for(sid, kind, worker, mode)
        spec["name"] = worker.strategy_name = name
        # Only now is anything registered or persisted.
        self._next = seq + 1
        self.specs[sid], self.deployed[sid] = spec, worker
        self._adopt(worker)
        self._save()
        self.bot.store.event("INFO", "DEPLOYMENT_CREATED", strategy_id=sid, type=kind,
                             name=name, params=params, execution_mode=mode)
        if mode == "live":
            starter = getattr(self.bot, "_ensure_order_feed_started", None)
            if starter is not None:
                starter()
        return {"ok": True, "message": f"{name} deployed to {mode.upper()} (paused). Press Start to run it.",
                "deployment": self.describe(sid, self.bot.latest_prices)}

    def _live_refusal(self, payload: dict[str, Any], params: dict[str, Any]) -> dict[str, Any] | None:
        if str(payload.get("confirm", "")).upper() != LIVE_CONFIRMATION:
            return _fail(422, 'Live deployments place real orders; send confirm: "LIVE"')
        if getattr(self.bot.settings, "live_confirmation", "") != "I_UNDERSTAND_REAL_ORDERS":
            return _fail(422, "Live trading is locked for this service")
        if self.live_count() >= MAX_LIVE_ACTIVE:
            return _fail(409, f"At most {MAX_LIVE_ACTIVE} live deployments; retire one first")
        return self._live_lots_refusal(params)

    @staticmethod
    def _live_lots_refusal(params: dict[str, Any]) -> dict[str, Any] | None:
        try:
            lots = int(float(params.get("entry_lots", 1)))
        except (TypeError, ValueError):
            return None   # the worker's own validator reports the bad value
        if lots > MAX_LIVE_LOTS:
            return _fail(422, f"Live deployments are capped at {MAX_LIVE_LOTS} lots")
        return None

    def _clone(self, sid: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Run the same setup in the other mode (or a copy in the same mode)."""
        spec = self.specs[sid]
        mode = str(payload.get("mode", "paper")).lower()
        return self._create({"type": spec["type"], "mode": mode,
                             "params": dict(spec.get("params", {})),
                             "confirm": payload.get("confirm"), "source": sid})

    def _update(self, sid: str, worker: Any, payload: dict[str, Any]) -> dict[str, Any]:
        spec = self.specs[sid]
        if "name" in payload and "params" not in payload:
            return _fail(422, "Deployment names are generated from their settings; change the settings instead")
        if "params" in payload:
            params = self._clean_params(spec["type"], payload["params"])
            if worker.mode == "live":
                refused = self._live_lots_refusal(params)
                if refused:
                    return refused
            if params:
                result = worker.update_trade_controls(params)
                if isinstance(result, dict) and result.get("ok") is False:
                    return result
                before = dict(spec.get("params", {}))
                merged = {**before, **params}
                if "entry_lots" not in params and float(params.get("funds_percent") or 0) > 0:
                    merged.pop("entry_lots", None)    # switched to funds-based sizing
                self._record_rule_sl(merged, worker)
                spec["params"] = merged
                changes = {key: [before.get(key), merged.get(key)]
                           for key in sorted(set(before) | set(merged)) if before.get(key) != merged.get(key)}
                old_name = self._rename(sid, worker, "settings changed")
                # Reviews read this: which settings a deployment traded with, and when they changed.
                self.bot.store.event("INFO", "DEPLOYMENT_UPDATED", strategy_id=sid, changes=changes,
                                     name=spec["name"], previous_name=old_name,
                                     execution_mode=spec.get("mode", "paper"))
        self._save()
        return {"ok": True, "message": "Saved for the next entry; an open position keeps its own exit plan",
                "deployment": self.describe(sid, self.bot.latest_prices)}

    @staticmethod
    def _record_rule_sl(params: dict[str, Any], worker: Any) -> None:
        """Keep the points a stop rule came to in the saved parameters (and the change log)."""
        if params.get("sl_rule", "POINTS") != "POINTS":
            params["sl_points"] = worker.trade_controls()["sl_points"]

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
        renamed = False
        for sid, worker in self.deployed.items():
            worker.reset_day(trading_date)
            # Yesterday's days to expiry leave the name until today's expiry is known.
            try:
                renamed = self._rename(sid, worker, "new trading day", history=False) is not None or renamed
            except Exception as exc:
                LOG.warning("Could not rename deployment %s for the day: %s", sid, exc)
        self._day_refreshed.clear()
        if renamed:
            self._save()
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
        # One per pass: each may write to disk, and the open is the busiest moment.
        next((True for sid, worker in self.deployed.items() if self._refresh_day(sid, worker)), None)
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
        self._refresh_day(worker.strategy_id, worker)     # before this worker can take an entry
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
