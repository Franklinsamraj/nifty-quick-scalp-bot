from __future__ import annotations

from dataclasses import dataclass
from functools import wraps
from threading import Condition, Event, RLock, Thread
from datetime import datetime
import time as time_module
import math
import re
from typing import Any, Callable, Protocol
from urllib.parse import quote
from zoneinfo import ZoneInfo

from .marketdata import DhanApiError, DhanRestClient
from .models import EntrySignal, Fill, Instrument, Position, TradeResult
from .strategy import RiskManager


IST = ZoneInfo("Asia/Kolkata")
FINAL_ORDER_STATUSES = {"TRADED", "REJECTED", "CANCELLED", "EXPIRED"}
OPEN_ORDER_STATUSES = {"TRANSIT", "PENDING", "PART_TRADED", "CONFIRM", "TRIGGERED"}
# Pending marks (Position.execution_pending) left by an SL change: no sell order was sent.
NO_SELL_MARKS = ("SL resize outcome unknown", "Partial exit rejected;",
                 "Added lots filled; broker SL resize", "Partial reentry SL ")
# Marks that name the sell order(s) whose outcome is unknown.
SELL_MARK = re.compile(r"(?:Partial exit|Exit) ([\w+-]+) (?:requires|outcome requires)")
MISSING_ORDER_SECONDS = 10.0


class BrokerError(RuntimeError):
    pass


class PositionSyncPending(BrokerError):
    """Entry was not submitted; broker and tracked positions must converge."""


# Dhan credits the money from a sell a moment after the fill (positions update first).
# An entry that finds the balance short this soon after one of our own sells is retried
# on a fresher balance instead of being treated as a real shortfall.
FUNDS_SETTLE_SECONDS = 5.0


class FundsSettling(PositionSyncPending):
    """The balance is short only because a just-filled sell is not credited yet.
    No order was sent; the entry retries on the next balance (no pause)."""


class SnapshotRefreshing(BrokerError):
    """Reconcile found no snapshot because our own fill just dropped it; the
    replacement read is in flight. The next reconcile pass retries; nothing to log."""


# How long after our own fill a missing snapshot counts as "refreshing", not a failure.
SNAPSHOT_REFRESH_GRACE_SECONDS = 5.0


def is_local_funds_shortfall(error: Any) -> bool:
    """The bot's own premium-vs-balance check refused the entry: no order was sent."""
    return str(error).lower().startswith('insufficient funds: estimated premium')


def serialized_execution(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._execution_lock:
            return method(self, *args, **kwargs)
    return wrapped


class ExecutionBroker(Protocol):
    def enter(self, instrument: Instrument, signal: Any, *, lots: int,
              target_points: float = 10.0, risk: RiskManager | None = None,
              correlation_id: str, product_type: str = "INTRADAY",
              strategy_id: str = "EXISTING",
              stop_price: float | None = None,
              target_price: float | None = None,
              with_protective_stop: bool = True) -> Position: ...

    def close(self, position: Position, reason: str, reference_price: float,
              correlation_id: str) -> TradeResult: ...

    def partial_close(self, position: Position, quantity: int, reason: str,
                      reference_price: float, correlation_id: str) -> TradeResult: ...

    def reconcile(self, position: Position) -> TradeResult | None: ...

    def update_protective_stop(self, position: Position, *, quantity: int | None = None) -> None: ...

    def add(self, instrument: Instrument, *, lots: int, reference_price: float,
            correlation_id: str, product_type: str = "INTRADAY") -> Fill: ...


def is_quick_scalp(strategy_id: str) -> bool:
    """Quick Scalp ids: EXISTING, SENSEX_EXISTING and *_EXISTING deployments."""
    strategy_id = str(strategy_id or "")
    return strategy_id == "EXISTING" or strategy_id.endswith("_EXISTING")


def skips_margin_calculator(strategy_id: str) -> bool:
    """Entries that check premium against balance only, without /margincalculator.

    Quick Scalp (17 Nov 2026: ~3.5 min of 400s delayed its 09:16 entry) and N2 /
    Sensex ST (*_INDEX_CONSENSUS). N2 evaluates at +3 s after the minute and retries
    once at +6 s; a cold estimate refused the +3 s attempt, so orders went at +6 s
    and, when the estimate was still pending, not at all that minute (45 refusals
    on 18 Nov 2026). A long option BUY needs only its premium plus charges.
    """
    strategy_id = str(strategy_id or "")
    return is_quick_scalp(strategy_id) or strategy_id.endswith("_INDEX_CONSENSUS")


def round_to_tick(value: float, tick_size: float, direction: str = "nearest") -> float:
    import math
    scaled = value / tick_size
    if direction == "up":
        units = math.ceil(scaled - 1e-12)
    elif direction == "down":
        units = math.floor(scaled + 1e-12)
    else:
        units = round(scaled)
    return round(units * tick_size, 10)


def _unwrap(value: Any) -> Any:
    if isinstance(value, dict) and value.get("status") == "success" and "data" in value:
        value = value["data"]
    if isinstance(value, list) and len(value) > 0 and isinstance(value[0], dict):
        return value[0]
    return value


def _number(row: dict[str, Any], *names: str, default: float = 0.0) -> float:
    for name in names:
        if row.get(name) not in (None, ""):
            try:
                return float(row[name])
            except (TypeError, ValueError):
                continue
    return default


def _integer(row: dict[str, Any], *names: str, default: int = 0) -> int:
    return int(_number(row, *names, default=float(default)))


def _timestamp(row: dict[str, Any]) -> datetime:
    for name in ("exchangeTime", "updateTime", "createTime"):
        raw = row.get(name)
        if raw:
            try:
                parsed = datetime.fromisoformat(str(raw))
                return parsed.replace(tzinfo=IST) if parsed.tzinfo is None else parsed.astimezone(IST)
            except ValueError:
                pass
    return datetime.now(IST)


def _protective_limit_price(stop: float, tick_size: float, buffer_ticks: int) -> float:
    raw_cushion = max(tick_size, buffer_ticks * tick_size)
    capped_cushion = min(raw_cushion, max(tick_size, stop * 0.05))
    return max(tick_size, round_to_tick(stop - capped_cushion, tick_size, "down"))


@dataclass
class PaperBroker:
    """Live-feed paper fills; it never invokes a Dhan order endpoint."""

    def enter(self, instrument: Instrument, signal: Any, *, lots: int,
              target_points: float = 10.0, risk: RiskManager | None = None,
              correlation_id: str, product_type: str = "INTRADAY",
              strategy_id: str = "EXISTING",
              stop_price: float | None = None,
              target_price: float | None = None,
              with_protective_stop: bool = True) -> Position:
        quantity = lots * instrument.lot_size
        price = round_to_tick(getattr(signal, "trigger_price", getattr(signal, "price", 100.0)), instrument.tick_size, "up")
        if stop_price is not None:
            stop = round_to_tick(stop_price, instrument.tick_size, "down")
            if strategy_id == "EXISTING" and risk is not None:
                stop = max(stop, risk.hard_stop_price(price, quantity, instrument.tick_size))
            if stop >= price:
                stop = max(instrument.tick_size, round_to_tick(price - instrument.tick_size, instrument.tick_size, "down"))
        elif risk is not None:
            stop = risk.hard_stop_price(price, quantity, instrument.tick_size)
        else:
            stop = price - 10.0

        if not with_protective_stop:
            stop = 0.0

        if target_price is not None:
            target = target_price
        else:
            target = round_to_tick(price + target_points, instrument.tick_size, "up")

        return Position(
            trade_id=correlation_id, side=signal.side,
            security_id=instrument.security_id, symbol=instrument.symbol,
            strike=float(instrument.strike or 0), quantity=quantity, lots=lots,
            entry_price=price, target_price=target, hard_stop_price=stop,
            tick_size=instrument.tick_size, opened_at=getattr(signal, "timestamp", datetime.now(IST)), broker_order_id=None,
            protective_order_id=None, last_price=price,
            strategy_id=strategy_id, product_type=product_type,
            remaining_quantity=quantity)

    def partial_close(self, position: Position, quantity: int, reason: str,
                      reference_price: float, correlation_id: str) -> TradeResult:
        price = float(reference_price)
        fill = Fill("PAPER", correlation_id, position.security_id, quantity,
                    price, datetime.now(IST), strategy_id=position.strategy_id,
                    product_type=position.product_type)
        rem = (position.remaining_quantity or position.quantity) - quantity
        position.remaining_quantity = max(0, rem)
        position.partial_exit_filled = True
        return TradeResult(fill, reason, (price - position.entry_price) * quantity,
                           is_partial=True, strategy_id=position.strategy_id)

    def close(self, position: Position, reason: str, reference_price: float,
              correlation_id: str) -> TradeResult:
        price = float(reference_price)
        qty = position.remaining_quantity if position.remaining_quantity is not None else position.quantity
        fill = Fill("PAPER", correlation_id, position.security_id, qty,
                    price, datetime.now(IST), strategy_id=position.strategy_id,
                    product_type=position.product_type)
        position.remaining_quantity = 0
        return TradeResult(fill, reason, (price - position.entry_price) * qty,
                           is_partial=False, strategy_id=position.strategy_id)

    def reconcile(self, position: Position) -> TradeResult | None:
        return None

    def update_protective_stop(self, position: Position, *, quantity: int | None = None) -> None:
        del position, quantity

    def add(self, instrument: Instrument, *, lots: int, reference_price: float,
            correlation_id: str, product_type: str = "INTRADAY") -> Fill:
        return Fill("PAPER", correlation_id, instrument.security_id,
                    lots * instrument.lot_size, float(reference_price),
                    datetime.now(IST), strategy_id="MANUAL", product_type=product_type)


class DhanLiveBroker:
    """Ordinary INTRADAY orders with a separate broker-side protective SLM."""

    def __init__(self, rest: DhanRestClient, *, fill_timeout: float = 12,
                 option_stop_limit_buffer_ticks: int = 2):
        self.rest = rest
        self.fill_timeout = fill_timeout
        self.option_stop_limit_buffer_ticks = option_stop_limit_buffer_ticks
        self.tracked_positions: Callable[[], list[Position]] | None = None
        self._missing_sells: dict[str, float] = {}
        self._exchange_by_security: dict[str, str] = {}
        self._execution_lock = RLock()
        self._order_updates: dict[str, dict[str, Any]] = {}
        self._order_condition = Condition()
        self._entry_snapshot: dict[str, Any] | None = None
        self._entry_snapshot_lock = RLock()
        self._entry_snapshot_stop = Event()
        self._entry_snapshot_thread: Thread | None = None
        self._entry_snapshot_error: str | None = None
        self.execution_budget = None
        self._orders_snapshot = None
        # Entry reads refuse a snapshot whose request started at or before this
        # (monotonic): our own last fill, or a snapshot already seen short of funds.
        self._entry_snapshot_not_before = 0.0
        self._last_sell_fill_at = float("-inf")
        # Set after our own fill: the refresh thread starts its next read at once
        # instead of sleeping out the rest of its interval.
        self._entry_snapshot_wake = Event()
        self._entry_snapshot_invalidated_at = float("-inf")

    def _wake_entry_snapshot(self) -> None:
        wake = getattr(self, "_entry_snapshot_wake", None)
        if wake is not None:
            wake.set()

    def snapshot_refreshing(self) -> bool:
        """The snapshot was dropped after our own fill a moment ago and its
        replacement read is in flight: not a broker or connectivity problem."""
        with self._entry_snapshot_lock:
            error = self._entry_snapshot_error
        invalidated = getattr(self, "_entry_snapshot_invalidated_at", float("-inf"))
        return (error is None and self._entry_snapshot_thread is not None
                and time_module.monotonic() - invalidated < SNAPSHOT_REFRESH_GRACE_SECONDS)

    def start_entry_snapshot_refresh(self, rest: DhanRestClient, *, interval: float = 0.5,
                                     on_snapshot: Callable[[dict[str, Any]], None] | None = None) -> None:
        """Refresh entry-only funds/ownership off the market-tick thread."""
        if self._entry_snapshot_thread and self._entry_snapshot_thread.is_alive() and not self._entry_snapshot_stop.is_set():
            return
        stop = Event()
        self._entry_snapshot_stop = stop
        if getattr(self, "_entry_snapshot_wake", None) is None:
            self._entry_snapshot_wake = Event()
        wake = self._entry_snapshot_wake
        def run() -> None:
            while not stop.is_set():
                wake.clear()
                started = time_module.monotonic()
                try:
                    snapshot = {"request_started_at": started,
                                "funds": rest.fund_limits(), "positions": rest.positions(),
                                "captured_at": time_module.monotonic()}
                    if stop.is_set():
                        return
                    self._publish_entry_snapshot(snapshot)
                    if on_snapshot:
                        on_snapshot(snapshot)
                    if self._orders_snapshot is None or started - self._orders_snapshot['captured_at'] >= 5:
                        orders = rest.orders()
                        self._orders_snapshot = dict(orders=orders, captured_at=time_module.monotonic())
                        for order in orders:
                            self.observe_order_update(order)
                except Exception as exc:  # fail closed; entry reads reject stale state
                    with self._entry_snapshot_lock:
                        self._entry_snapshot_error = str(exc)
                wake.wait(max(0.05, interval - (time_module.monotonic() - started)))
        self._entry_snapshot_thread = Thread(target=run, name="dhan-entry-snapshot", daemon=True)
        self._entry_snapshot_thread.start()

    def _publish_entry_snapshot(self, snapshot):
        # Reconcile even while holding a trade, when no new sizing is requested.
        if self.execution_budget is not None:
            self.execution_budget.available(snapshot)
        with self._entry_snapshot_lock:
            self._entry_snapshot = snapshot
            self._entry_snapshot_error = None

    def stop_entry_snapshot_refresh(self) -> None:
        self._entry_snapshot_stop.set()
        self._wake_entry_snapshot()
        thread = self._entry_snapshot_thread
        if thread and thread.is_alive():
            thread.join(timeout=2)

    def invalidate_entry_snapshot(self) -> None:
        with self._entry_snapshot_lock:
            self._entry_snapshot = None
        self._entry_snapshot_invalidated_at = time_module.monotonic()
        self._wake_entry_snapshot()

    def entry_snapshot(self, *, max_age: float = 1.0, after_own_fills: bool = True) -> dict[str, Any]:
        with self._entry_snapshot_lock:
            snapshot = self._entry_snapshot
            error = self._entry_snapshot_error
        if snapshot is None or time_module.monotonic() - snapshot["captured_at"] > max_age:
            raise BrokerError("entry safety snapshot is stale" + (f": {error}" if error else ""))
        # A balance/positions read that began before our own last fill cannot show it:
        # right after an exit it still lists the sold lots and not the money they freed.
        if (after_own_fills and self._snapshot_started(snapshot)
                <= getattr(self, "_entry_snapshot_not_before", 0.0)):
            raise BrokerError("entry safety snapshot is stale: waiting for a balance read "
                              "after the last fill")
        return snapshot

    @staticmethod
    def _snapshot_started(snapshot: dict[str, Any]) -> float:
        return float(snapshot.get("request_started_at", snapshot["captured_at"]))

    def available_entry_funds(self):
        snapshot = self.entry_snapshot()
        if self.execution_budget is not None:
            return self.execution_budget.available(snapshot)
        funds = snapshot['funds']
        return float(funds.get('availabelBalance', funds.get('availableBalance')))

    def account_snapshot(self):
        snapshot = dict(self.entry_snapshot(max_age=3, after_own_fills=False))
        orders = self._orders_snapshot
        if orders is None or time_module.monotonic() - orders['captured_at'] > 15:
            raise BrokerError('Account order snapshot is stale')
        snapshot['orders'] = orders['orders']
        return snapshot

    def prewarm_entry_budget(self, instrument, lots, price, product):
        """Refresh the margin estimate before a likely entry (non-blocking, never raises).

        Deliberately not @serialized_execution: it must never queue behind an order.
        """
        if (self.execution_budget is None or lots < 1 or not math.isfinite(price)
                or price <= 0):
            return
        try:
            self.execution_budget.prewarm(
                instrument, lots * instrument.lot_size, price, product)
        except Exception:
            pass

    def affordable_lots(self, instrument, lots, price, product, budget):
        if self.execution_budget is None or lots < 1:
            return lots
        cost = self.execution_budget.estimate(instrument, lots * instrument.lot_size, price, product)
        if cost <= budget:
            return lots
        reduced = min(lots - 1, max(0, math.floor(lots * max(0, budget - 50) / cost)))
        if reduced > 0:
            actual = self.execution_budget.estimate(instrument, reduced * instrument.lot_size, price, product)
            return reduced if actual <= budget else 0
        return 0

    def _reserve_entry_budget(self, instrument, quantity, price, product, correlation):
        if self.execution_budget is None:
            return
        try:
            amount = self.execution_budget.estimate(instrument, quantity, price, product)
            self.execution_budget.reserve(correlation, amount, instrument, quantity, product, self.entry_snapshot())
        except ValueError as exc:
            raise PositionSyncPending(str(exc)) from exc

    def _settle_entry_budget(self, correlation):
        if self.execution_budget is not None:
            self.execution_budget.settle(correlation)

    def _reject_entry_budget(self, correlation, order):
        if (self.execution_budget is not None and order is not None
                and str(order.get('orderStatus', '')).upper() in {'REJECTED', 'CANCELLED', 'EXPIRED'}
                and _integer(order, 'filledQty', 'tradedQty') == 0):
            self.execution_budget.reject(correlation)

    def observe_order_update(self, update: dict[str, Any]) -> None:
        """Wake fill waiters from Dhan's order feed; REST remains the fallback."""
        value = update.get("Data", update.get("data", update))
        if not isinstance(value, dict):
            return
        order_id = value.get("orderId", value.get("OrderNo", value.get("OrderId")))
        if not order_id:
            return
        normalized = dict(value)
        if "orderStatus" not in normalized and value.get("Status") is not None:
            normalized["orderStatus"] = value["Status"]
        aliases = {
            "filledQty": ("TradedQty", "tradedQty", "FilledQty"),
            "averageTradedPrice": ("AvgTradedPrice", "avgTradedPrice", "AverageTradedPrice"),
        }
        for target, sources in aliases.items():
            if target not in normalized:
                source = next((name for name in sources if value.get(name) is not None), None)
                if source:
                    normalized[target] = value[source]
        with self._order_condition:
            previous = self._order_updates.get(str(order_id))
            if (previous and str(previous.get('orderStatus', '')).upper() == 'TRADED'
                    and str(normalized.get('orderStatus', '')).upper() != 'TRADED'):
                return
            changed = self._order_updates.get(str(order_id)) != normalized
            self._order_updates[str(order_id)] = normalized
            self._order_condition.notify_all()
        store = getattr(self.rest, 'store', None)
        if changed and store is not None and hasattr(store, 'resolve_order_correlation'):
            store.resolve_order_correlation(str(normalized.get('correlationId', '')), str(order_id),
                                            str(normalized.get('orderStatus', 'UNKNOWN')).upper(),
                                            normalized.get('omsErrorDescription'))
        if self.execution_budget is not None:
            correlation = str(normalized.get('correlationId', ''))
            self._reject_entry_budget(correlation, normalized)

    def preflight(self) -> dict[str, Any]:
        profile = self.rest.profile()
        returned_client = str(profile.get("dhanClientId", ""))
        if returned_client and returned_client != self.rest.client_id:
            raise BrokerError("access token belongs to a different Dhan client ID")
        active = str(profile.get("activeSegment", "")).lower()
        active_codes = {part.strip() for part in active.split(",") if part.strip()}
        if active and "derivative" not in active and "d" not in active_codes:
            raise BrokerError("Dhan profile does not show an active Derivative segment")
        ips = self.rest.static_ips()
        if not ips.get("primaryIP") and not ips.get("secondaryIP"):
            raise BrokerError("no static IP is whitelisted in DhanHQ")
        return {"client_id": returned_client or self.rest.client_id,
                "token_validity": profile.get("tokenValidity"),
                "active_segment": profile.get("activeSegment"),
                "primary_ip": ips.get("primaryIP"),
                "secondary_ip": ips.get("secondaryIP")}

    def order_by_correlation(self, correlation_id: str) -> dict[str, Any] | None:
        value = self.rest.request(
            "GET", f"/orders/external/{quote(correlation_id, safe='')}", allow_404=True)
        value = _unwrap(value)
        if isinstance(value, list) and len(value) > 0 and isinstance(value[0], dict):
            value = value[0]
        return value if isinstance(value, dict) else None

    def order_by_id(self, order_id: str) -> dict[str, Any]:
        raw = self.rest.request("GET", f"/orders/{quote(order_id, safe='')}")
        value = _unwrap(raw)
        if isinstance(value, list) and len(value) > 0 and isinstance(value[0], dict):
            value = value[0]
        if not isinstance(value, dict):
            raise BrokerError(f"Dhan returned invalid order {order_id}: {raw}")
        return value

    def _place_once_or_recover(self, payload: dict[str, Any],
                               correlation_id: str) -> dict[str, Any]:
        existing = self.order_by_correlation(correlation_id)
        if existing is not None:
            status = str(existing.get("orderStatus", "")).upper()
            if status in FINAL_ORDER_STATUSES and status not in {"TRADED", "TRANSIT"}:
                detail = existing.get("omsErrorDescription") or existing.get("omsErrorCode") or status
                raise BrokerError(
                    f"Order with correlation ID {correlation_id} was previously {status} by broker: {detail}")
            return existing
        try:
            response = _unwrap(self.rest.request(
                "POST", "/orders", payload=payload, retry_safe=False))
            if isinstance(response, list) and len(response) > 0 and isinstance(response[0], dict):
                response = response[0]
            if not isinstance(response, dict):
                raise BrokerError("Dhan order placement returned an invalid response")
            return response
        except DhanApiError as original:
            # A POST timeout has an unknown outcome. Resolve it by correlation ID;
            # never blind-retry and risk creating a duplicate live order.
            for _ in range(4):
                time_module.sleep(0.5)
                existing = self.order_by_correlation(correlation_id)
                if existing is not None:
                    return existing
            raise BrokerError(str(original)) from original

    def _wait_order(self, order_id: str) -> dict[str, Any]:
        deadline = time_module.monotonic() + self.fill_timeout
        latest: dict[str, Any] = {}
        while time_module.monotonic() < deadline:
            with self._order_condition:
                observed = self._order_updates.get(order_id)
                if observed and self._usable_terminal_update(observed):
                    return dict(observed)
                self._order_condition.wait(timeout=0.05)
                observed = self._order_updates.get(order_id)
                if observed and self._usable_terminal_update(observed):
                    return dict(observed)
            try:
                latest = self.order_by_id(order_id)
            except (BrokerError, DhanApiError):
                pass
            if str(latest.get("orderStatus", "")).upper() in FINAL_ORDER_STATUSES:
                return latest
            time_module.sleep(0.05)
        return latest

    @staticmethod
    def _usable_terminal_update(order: dict[str, Any]) -> bool:
        status = str(order.get("orderStatus", "")).upper()
        if status not in FINAL_ORDER_STATUSES:
            return False
        if status != "TRADED":
            return True
        return (_integer(order, "filledQty", "tradedQty") > 0
                and _number(order, "averageTradedPrice", "avgTradedPrice") > 0)

    def _position_row(self, security_id: str, product_type: str = "INTRADAY") -> dict[str, Any] | None:
        return next((row for row in self.rest.positions()
                     if str(row.get("securityId")) == security_id
                     and str(row.get("productType", "")).upper() == product_type.upper()), None)

    def assert_flat(self, security_id: str, product_type: str = "INTRADAY") -> None:
        if self._entry_snapshot_thread is not None:
            rows = self.entry_snapshot()["positions"]
            row = next((item for item in rows if str(item.get("securityId")) == security_id
                        and str(item.get("productType", "")).upper() == product_type.upper()), None)
            net = _integer(row or {}, "netQty")
            tracked = sum((p.remaining_quantity if p.remaining_quantity is not None else p.quantity)
                          for p in (self.tracked_positions() if self.tracked_positions else [])
                          if p.security_id == security_id and p.product_type.upper() == product_type.upper())
            if net != tracked:
                raise PositionSyncPending(
                    f"security {security_id} ({product_type}) has {net} Dhan quantity versus {tracked} "
                    "tracked bot quantity; refusing to mix untracked positions")
            return
        for attempt in range(3):
            row = self._position_row(security_id, product_type)
            net = _integer(row or {}, "netQty")
            tracked = sum((p.remaining_quantity if p.remaining_quantity is not None else p.quantity)
                          for p in (self.tracked_positions() if self.tracked_positions else [])
                          if p.security_id == security_id and p.product_type.upper() == product_type.upper())
            if net == tracked:
                return
            if attempt < 2:
                time_module.sleep(0.25)
        raise PositionSyncPending(
            f"security {security_id} ({product_type}) has {net} Dhan quantity versus {tracked} "
            "tracked bot quantity; refusing to mix untracked positions; entry deferred until reconciliation")

    def _position_exchange(self, position: Position) -> str:
        segment = "BSE_FNO" if position.strategy_id.startswith("SENSEX_") else "NSE_FNO"
        self._exchange_by_security[position.security_id] = segment
        return segment

    def _order_payload(self, *, correlation_id: str, transaction: str,
                       security_id: str, quantity: int, order_type: str = "MARKET",
                       trigger_price: float = 0.0,
                       price: float = 0.0,
                       product_type: str = "INTRADAY") -> dict[str, Any]:
        return {
            "dhanClientId": self.rest.client_id,
            "correlationId": correlation_id[:30],
            "transactionType": transaction,
            "exchangeSegment": self._exchange_by_security.get(security_id, "NSE_FNO"),
            "productType": product_type.upper(),
            "orderType": order_type,
            "validity": "DAY",
            "securityId": security_id,
            "quantity": quantity,
            "disclosedQuantity": 0,
            "price": price,
            "triggerPrice": trigger_price,
            "afterMarketOrder": False,
        }

    def _place_and_wait(self, payload: dict[str, Any]) -> Fill:
        correlation_id = str(payload["correlationId"])
        response = self._place_once_or_recover(payload, correlation_id)
        order_id = str(response.get("orderId", ""))
        if not order_id:
            raise BrokerError(f"Dhan accepted no order ID: {response}")
        order = self._wait_order(order_id)
        status = str(order.get("orderStatus", response.get("orderStatus", ""))).upper()
        filled = _integer(order, "filledQty", "tradedQty")
        average = _number(order, "averageTradedPrice", "avgTradedPrice")
        requested = int(payload["quantity"])
        if status != "TRADED" or filled != requested or average <= 0:
            detail = order.get("omsErrorDescription") or order.get("omsErrorCode") or status
            raise BrokerError(f"order did not fill completely ({filled}/{requested}): {detail}")
        filled_at = time_module.monotonic()
        self._entry_snapshot_not_before = max(
            getattr(self, "_entry_snapshot_not_before", 0.0), filled_at)
        if str(payload.get("transactionType", "")).upper() == "SELL":
            self._last_sell_fill_at = filled_at
        self._wake_entry_snapshot()      # the next entry needs a balance read after this fill
        return Fill(order_id, correlation_id, str(payload["securityId"]),
                    filled, average, _timestamp(order), status,
                    product_type=str(payload.get("productType", "INTRADAY")))

    def _place_protective_stop(self, instrument: Instrument, quantity: int,
                               stop: float, correlation_id: str,
                               product_type: str = "INTRADAY") -> str:
        self._exchange_by_security[instrument.security_id] = instrument.exchange_segment
        # Dhan does not permit SLM orders for options. Use an SL-L sell order with
        # a configurable limit cushion below the trigger instead.
        limit_price = _protective_limit_price(
            stop, instrument.tick_size, self.option_stop_limit_buffer_ticks)
        payload = self._order_payload(
            correlation_id=correlation_id, transaction="SELL",
            security_id=instrument.security_id, quantity=quantity,
            order_type="STOP_LOSS", trigger_price=stop, price=limit_price,
            product_type=product_type)
        response = self._place_once_or_recover(payload, payload["correlationId"])
        order_id = str(response.get("orderId", ""))
        if not order_id:
            raise BrokerError("Dhan accepted no protective stop order ID")
        order: dict[str, Any] = {}
        for attempt in range(3):
            try:
                order = self.order_by_id(order_id)
                break
            except Exception:
                if attempt < 2:
                    time_module.sleep(0.3)
        else:
            # Dhan gave the stop an ID, so keep it with the position. Raising here left the lots
            # just bought untracked; the bot's own price check backs the stop up.
            return order_id
        status = str(order.get("orderStatus", response.get("orderStatus", ""))).upper()
        if status not in OPEN_ORDER_STATUSES and status != "TRADED":
            detail = order.get("omsErrorDescription") or status
            raise BrokerError(f"protective stop was not accepted: {detail}")
        return order_id

    @serialized_execution
    def update_protective_stop(self, position: Position, *, quantity: int | None = None) -> None:
        """Synchronize the pending SL-L with a ratcheted stop and remaining quantity."""
        if position.execution_pending:
            raise PositionSyncPending(position.execution_pending)
        if not position.protective_order_id:
            self.ensure_protected(position)
            # ensure_protected creates the SL-L at the requested price and
            # quantity. Do not immediately modify the newly accepted order.
            if position.protective_order_id:
                return
        if not position.protective_order_id:
            raise BrokerError("protective order is unavailable")
        current = self.order_by_id(position.protective_order_id)
        if (str(current.get("orderStatus", "")).upper() not in {"PENDING", "CONFIRM"}
                or _integer(current, "filledQty", "tradedQty") > 0):
            raise PositionSyncPending("protective order is not pending; reconcile before modifying")
        qty = quantity if quantity is not None else (position.remaining_quantity or position.quantity)
        if qty <= 0:
            return
        limit_price = _protective_limit_price(
            position.hard_stop_price, position.tick_size,
            self.option_stop_limit_buffer_ticks)
        payload = {
            "dhanClientId": self.rest.client_id,
            "orderId": position.protective_order_id,
            "orderType": "STOP_LOSS",
            "quantity": qty,
            "price": max(position.tick_size, limit_price),
            "disclosedQuantity": 0,
            "triggerPrice": round_to_tick(position.hard_stop_price, position.tick_size, "down"),
            "validity": "DAY",
        }
        def matches(order: dict[str, Any]) -> bool:
            return (str(order.get("orderStatus", "")).upper() in {"PENDING", "CONFIRM"}
                    and _integer(order, "filledQty", "tradedQty") == 0
                    and _integer(order, "quantity") == qty
                    and abs(_number(order, "triggerPrice") - payload["triggerPrice"]) < position.tick_size / 2)

        # Dhan answers 400 "Nothing To Modify" when the stop is already as asked (7 Dec 2026: the
        # stop still had the runner's quantity after a re-entry, and every later exit was refused).
        if matches(current):
            return
        try:
            self.rest.request("PUT", f"/orders/{quote(position.protective_order_id, safe='')}",
                              payload=payload, retry_safe=False)
        except Exception:
            if matches(self.order_by_id(position.protective_order_id)):
                return
            raise
        deadline = time_module.monotonic() + self.fill_timeout
        while True:
            order = self.order_by_id(position.protective_order_id)
            status = str(order.get("orderStatus", "")).upper()
            if status in {"PENDING", "CONFIRM"} and _integer(order, "quantity") == qty:
                return
            if status in FINAL_ORDER_STATUSES or _integer(order, "filledQty", "tradedQty") > 0:
                raise PositionSyncPending("protective stop changed or filled during modification; reconciliation required")
            if time_module.monotonic() >= deadline:
                raise PositionSyncPending("protective stop modification was not confirmed; reconciliation required")
            time_module.sleep(0.2)

    def _cancel_order(self, order_id: str) -> str:
        current = self.order_by_id(order_id)
        status = str(current.get("orderStatus", "")).upper()
        if status not in OPEN_ORDER_STATUSES:
            return status
        refused: Exception | None = None
        try:
            self.rest.request("DELETE", f"/orders/{quote(order_id, safe='')}",
                              retry_safe=False)
        except Exception as exc:
            # The order can fill between the read above and this cancel (Dhan: "Order Has
            # Traded"). The order book decides the outcome, not the refused cancel.
            refused = exc
        deadline = time_module.monotonic() + (3.0 if refused is None else 1.0)
        while time_module.monotonic() < deadline:
            try:
                current = self.order_by_id(order_id)
            except Exception:
                if refused is not None:
                    raise refused
                raise
            status = str(current.get("orderStatus", "")).upper()
            if status not in OPEN_ORDER_STATUSES:
                return status
            time_module.sleep(0.2)
        if refused is not None:
            raise refused
        raise BrokerError(f"protective order {order_id} did not cancel in time")

    @serialized_execution
    def filled_stop_order(self, order_id: str) -> dict[str, Any] | None:
        """The order if Dhan has completely filled it, else None. Never cancels or places anything.

        With the account snapshot running, Dhan is asked only once the order feed or the snapshot
        already shows the fill, so a resting stop costs no request."""
        if self._entry_snapshot_thread is not None:
            with self._order_condition:
                known = self._order_updates.get(str(order_id))
            seen = [known] + [row for row in (self._orders_snapshot or {}).get("orders", [])
                              if str(row.get("orderId")) == str(order_id)]
            if not any(str((row or {}).get("orderStatus", "")).upper() == "TRADED" for row in seen):
                return None
        order = self.order_by_id(order_id)
        if (str(order.get("orderStatus", "")).upper() != "TRADED"
                or _integer(order, "filledQty", "tradedQty") <= 0
                or _number(order, "averageTradedPrice", "averagePrice") <= 0):
            return None
        return order

    def _emergency_flatten_partial(self, security_id: str, quantity: int,
                                   correlation_id: str,
                                   product_type: str = "INTRADAY") -> None:
        row = self._position_row(security_id, product_type)
        net = _integer(row or {}, "netQty")
        quantity = min(quantity, max(0, net))
        if quantity <= 0:
            return
        payload = self._order_payload(
            correlation_id=correlation_id, transaction="SELL",
            security_id=security_id, quantity=quantity,
            product_type=product_type)
        self._place_and_wait(payload)

    def _undo_unprotected_entry(self, security_id: str, quantity: int, correlation_id: str,
                                product_type: str) -> tuple[str | None, str | None]:
        """Sell lots whose protective stop could not be placed.

        Returns (stop order ID, None) once Dhan confirms the sell: the entry never happened.
        Otherwise returns a pending mark: the lots must stay tracked, and the next exit looks the
        sell up and sells only what is left."""
        reference = (correlation_id + "F")[:30]
        stop_id = None
        try:
            self._emergency_flatten_partial(security_id, quantity, reference, product_type=product_type)
        except Exception:
            pass                                             # the order book decides below
        sold = 0
        try:
            order = self.order_by_correlation(reference) or {}
            if str(order.get("orderStatus", "")).upper() in FINAL_ORDER_STATUSES:
                sold = _integer(order, "filledQty", "tradedQty")
        except Exception:
            pass
        try:
            # The stop's own outcome was unknown: one left behind would open a short.
            stray = self.order_by_correlation((correlation_id + "S")[:30]) or {}
            if str(stray.get("orderStatus", "")).upper() in OPEN_ORDER_STATUSES:
                stop_id = str(stray.get("orderId") or "") or None
            if stop_id and sold == quantity and self._cancel_order(stop_id) in FINAL_ORDER_STATUSES:
                stop_id = None
        except Exception:
            pass
        if sold == quantity:
            return stop_id, None
        return stop_id, (f"Exit {reference} outcome requires reconciliation before replacement "
                         "protection or another sell")

    @serialized_execution
    def settle_unsold(self, position: Position) -> bool:
        """Clear a pending mark once Dhan confirms that its orders sold nothing and the stop is intact."""
        if not position.execution_pending:
            return True
        _, sold, _ = self._settle_pending_sells(position)    # raises while a sell may be in flight
        if sold:
            return False
        if position.protective_order_id:
            stop = self.order_by_id(position.protective_order_id)
            if (str(stop.get("orderStatus", "")).upper() not in {"PENDING", "CONFIRM"}
                    or _integer(stop, "filledQty", "tradedQty") > 0):
                return False
        owned = position.remaining_quantity if position.remaining_quantity is not None else position.quantity
        row = self._position_row(position.security_id, position.product_type)
        if _integer(row or {}, "netQty") < owned:
            return False
        position.execution_pending = None
        return True

    @serialized_execution
    def add(self, instrument: Instrument, *, lots: int, reference_price: float,
            correlation_id: str, product_type: str = "INTRADAY") -> Fill:
        """Add long lots to an existing position without the flat-position entry guard."""
        if lots < 1 or reference_price <= 0 or not math.isfinite(reference_price):
            raise BrokerError("A positive lot count and fresh option price are required")
        self._exchange_by_security[instrument.security_id] = instrument.exchange_segment
        quantity = lots * instrument.lot_size
        try:
            funds = (self.entry_snapshot()["funds"] if self._entry_snapshot_thread is not None
                     else self.rest.fund_limits())
            available = float(funds.get('availabelBalance', funds.get('availableBalance')))
            required = float(reference_price) * quantity
        except Exception as exc:
            raise BrokerError('Funds unavailable; add-lots order was not sent') from exc
        if not math.isfinite(available) or available < required:
            raise BrokerError(f'Insufficient funds: estimated premium Rs.{required:.2f}; '
                              f'available Rs.{available:.2f}.')
        payload = self._order_payload(
            correlation_id=correlation_id, transaction="BUY",
            security_id=instrument.security_id, quantity=quantity,
            product_type=product_type)
        self._reserve_entry_budget(instrument, quantity, reference_price, product_type, correlation_id)
        try:
            fill = self._place_and_wait(payload)
        except BrokerError:
            existing = self.order_by_correlation(payload["correlationId"])
            self._reject_entry_budget(correlation_id, existing)
            if existing is not None and str(existing.get("orderStatus", "")).upper() in OPEN_ORDER_STATUSES:
                order_id = str(existing.get("orderId", ""))
                if order_id:
                    self._cancel_order(order_id)
                existing = self.order_by_correlation(payload["correlationId"])
            filled = _integer(existing or {}, "filledQty", "tradedQty")
            if filled > 0:
                self._emergency_flatten_partial(instrument.security_id, filled,
                                                correlation_id + "F", product_type)
            raise
        self._settle_entry_budget(correlation_id)
        self.invalidate_entry_snapshot()
        return fill

    @serialized_execution
    def enter(self, instrument: Instrument, signal: Any, *, lots: int,
              target_points: float = 10.0, risk: RiskManager | None = None,
              correlation_id: str, product_type: str = "INTRADAY",
              strategy_id: str = "EXISTING",
              stop_price: float | None = None,
              target_price: float | None = None,
              with_protective_stop: bool = True) -> Position:
        self._exchange_by_security[instrument.security_id] = instrument.exchange_segment
        self.assert_flat(instrument.security_id, product_type)
        quantity = lots * instrument.lot_size
        # Long-option premium estimate; check a fresh balance before sending a BUY.
        snapshot = None
        try:
            if self._entry_snapshot_thread is not None:
                snapshot = self.entry_snapshot()
                funds = snapshot["funds"]
            else:
                funds = self.rest.fund_limits()
            available = float(funds.get('availabelBalance', funds.get('availableBalance')))
            required = float(signal.trigger_price) * quantity
            if not math.isfinite(available) or not math.isfinite(required) or required <= 0:
                raise ValueError('invalid funds or premium estimate')
        except Exception as exc:
            raise BrokerError('Funds unavailable; entry paused until funds can be verified') from exc
        if available < required:
            if (time_module.monotonic() - getattr(self, "_last_sell_fill_at", float("-inf"))
                    < FUNDS_SETTLE_SECONDS):
                if snapshot is not None:
                    # Retry only on a newer balance read, not once per tick on this one.
                    self._entry_snapshot_not_before = max(
                        getattr(self, "_entry_snapshot_not_before", 0.0),
                        self._snapshot_started(snapshot))
                raise FundsSettling(
                    f'Funds still settling after an exit: estimated premium Rs.{required:.2f}; '
                    f'available Rs.{available:.2f}; no order sent, retrying on the next balance')
            # No order was sent. The worker skips this signal and retries from the next
            # minute; it does not pause (see TradeControls.pause_for_funds).
            raise BrokerError(f'Insufficient funds: estimated premium Rs.{required:.2f}; '
                              f'available Rs.{available:.2f}. Entry skipped; retrying next minute.')
        limit = getattr(signal, 'limit_price', None)
        if limit is not None:
            if not math.isfinite(float(limit)) or float(limit) < instrument.tick_size:
                raise BrokerError('Invalid entry limit price')
            limit = round_to_tick(float(limit), instrument.tick_size, 'down')
        entry_payload = self._order_payload(
            correlation_id=correlation_id, transaction="BUY",
            security_id=instrument.security_id, quantity=quantity,
            order_type='LIMIT' if limit is not None else 'MARKET',
            price=limit if limit is not None else 0,
            product_type=product_type)
        # Quick Scalp and N2 / Sensex ST skip the broker /margincalculator estimate
        # and reservation, which can fail or lag (see skips_margin_calculator).
        # The premium-vs-balance check above still applies.
        if not skips_margin_calculator(strategy_id):
            self._reserve_entry_budget(instrument, quantity, signal.trigger_price, product_type, correlation_id)
        try:
            submit_started = time_module.perf_counter_ns()
            entry_fill = self._place_and_wait(entry_payload)
        except BrokerError:
            existing = self.order_by_correlation(entry_payload["correlationId"])
            self._reject_entry_budget(correlation_id, existing)
            if existing is not None and str(existing.get("orderStatus", "")).upper() in OPEN_ORDER_STATUSES:
                order_id = str(existing.get("orderId", ""))
                if order_id:
                    self._cancel_order(order_id)
                existing = self.order_by_correlation(entry_payload["correlationId"])
            filled = _integer(existing or {}, "filledQty", "tradedQty")
            if filled > 0:
                self._emergency_flatten_partial(
                    instrument.security_id, filled, correlation_id + "F",
                    product_type=product_type)
            raise
        self._settle_entry_budget(correlation_id)
        self.invalidate_entry_snapshot()
        self.last_entry_latency = {
            "submit_to_fill_ms": (time_module.perf_counter_ns() - submit_started) / 1_000_000,
            "correlation_id": correlation_id,
        }

        if stop_price is not None:
            stop = stop_price
            if strategy_id == "EXISTING" and risk is not None:
                stop = max(stop, risk.hard_stop_price(entry_fill.average_price, entry_fill.quantity, instrument.tick_size))
            # Fixed premium-distance stops follow the confirmed fill, not the signal quote.
            if strategy_id.endswith(("_VWMA", "_MA_CROSSOVER", "_INDEX_CONSENSUS", "_ST_ARM")):
                stop += entry_fill.average_price - signal.trigger_price
            stop = max(instrument.tick_size, round_to_tick(stop, instrument.tick_size, "down"))
            if stop >= entry_fill.average_price:
                stop = max(instrument.tick_size, round_to_tick(entry_fill.average_price - instrument.tick_size, instrument.tick_size, "down"))
        elif risk is not None:
            stop = risk.hard_stop_price(entry_fill.average_price, entry_fill.quantity, instrument.tick_size)
        else:
            stop = entry_fill.average_price - 10.0

        if not with_protective_stop:
            stop = 0.0

        if target_price is not None:
            target = target_price
        else:
            target = round_to_tick(entry_fill.average_price + target_points, instrument.tick_size, "up")

        if stop >= entry_fill.average_price:
            self._emergency_flatten_partial(instrument.security_id, entry_fill.quantity,
                                            correlation_id + "F", product_type=product_type)
            raise BrokerError("Indicator stop is not below the actual fill; position flattened")
        protective_id: str | None = None
        unsold: str | None = None
        if with_protective_stop:
            try:
                protective_id = self._place_protective_stop(
                    instrument, entry_fill.quantity, stop, correlation_id + "S",
                    product_type=product_type)
            except Exception:
                protective_id, unsold = self._undo_unprotected_entry(
                    instrument.security_id, entry_fill.quantity, correlation_id, product_type)
                if unsold is None:
                    raise

        return Position(
            execution_pending=unsold,
            trade_id=correlation_id, side=signal.side,
            security_id=instrument.security_id, symbol=instrument.symbol,
            strike=float(instrument.strike or 0), quantity=entry_fill.quantity,
            lots=lots, entry_price=entry_fill.average_price,
            target_price=target, hard_stop_price=stop,
            tick_size=instrument.tick_size, opened_at=entry_fill.timestamp,
            broker_order_id=entry_fill.order_id,
            protective_order_id=protective_id, last_price=entry_fill.average_price,
            strategy_id=strategy_id, product_type=product_type,
            remaining_quantity=entry_fill.quantity)

    def _protective_reason(self, position: Position) -> str:
        if not position.protective_order_id:
            return "Broker Exit"
        try:
            order = self.order_by_id(position.protective_order_id)
        except (BrokerError, DhanApiError):
            return "Broker Exit"
        if str(order.get("orderStatus", "")).upper() == "TRADED":
            return self._stop_exit_reason(position)
        return "Broker Exit"

    @staticmethod
    def _stop_exit_reason(position: Position) -> str:
        """Distinguish the original fixed SL from an actually ratcheted stop."""
        plan = position.exit_plan or {}
        if plan.get("fixed_sl_overrides_vwap"):
            return "Fixed SL Hit"
        original = plan.get("original_stop_price")
        try:
            ratcheted = (original is not None
                         and position.hard_stop_price > float(original) + position.tick_size / 2)
        except (TypeError, ValueError):
            ratcheted = False
        if not ratcheted and original is None:
            ratcheted = bool(position.in_profit_zone)
        return "Trailing SL Hit" if ratcheted else "Fixed SL Hit"


    @serialized_execution
    def ensure_protected(self, position: Position) -> None:
        """Adopt an existing pending SLM or re-arm one after an interrupted exit."""
        self._position_exchange(position)
        if position.execution_pending:
            raise PositionSyncPending(position.execution_pending)
        row = self._position_row(position.security_id, position.product_type)
        net = _integer(row or {}, "netQty")
        if net <= 0:
            return
        if position.protective_order_id:
            try:
                current = self.order_by_id(position.protective_order_id)
                status = str(current.get("orderStatus", "")).upper()
                if status in OPEN_ORDER_STATUSES or status == "TRADED":
                    return
            except (BrokerError, DhanApiError):
                pass

        available_correlation: str | None = None
        for suffix in ("S", "R1", "R2", "R3", "R4", "R5"):
            candidate = (position.trade_id + suffix)[:30]
            existing = self.order_by_correlation(candidate)
            if existing is None:
                available_correlation = candidate
                break
            status = str(existing.get("orderStatus", "")).upper()
            if status in OPEN_ORDER_STATUSES:
                position.protective_order_id = str(existing.get("orderId", ""))
                if position.protective_order_id:
                    return
            if status == "TRADED":
                position.protective_order_id = str(existing.get("orderId", "")) or None
                return
        if available_correlation is None:
            self._emergency_flatten_partial(
                position.security_id, min(position.quantity, net),
                (position.trade_id + "F9")[:30], product_type=position.product_type)
            raise BrokerError("could not allocate an idempotent replacement stop ID; position flattened")
        instrument = Instrument(
            position.security_id, self._position_exchange(position), "OPTIDX", position.symbol,
            position.strike, position.side, lot_size=1, tick_size=position.tick_size)
        try:
            position.protective_order_id = self._place_protective_stop(
                instrument, min(position.remaining_quantity, net), position.hard_stop_price,
                available_correlation, product_type=position.product_type)
        except PositionSyncPending:
            raise
        except Exception as exc:
            self._emergency_flatten_partial(
                position.security_id, min(position.quantity, net),
                (position.trade_id + "F8")[:30], product_type=position.product_type)
            raise BrokerError("replacement protective stop failed; position flattened") from exc

    def recover_position(self, instrument: Instrument, entry_correlation: str,
                          *, target_points: float = 10.0, risk: RiskManager | None = None,
                          product_type: str = "INTRADAY", strategy_id: str = "EXISTING",
                          with_protective_stop: bool = True,
                          stop_price: float | None = None,
                          target_price: float | None = None) -> tuple[bool, Position | None]:
        """Recover a filled entry created immediately before a process failure."""
        self._exchange_by_security[instrument.security_id] = instrument.exchange_segment
        order = self.order_by_correlation(entry_correlation)
        if order is None:
            return False, None
        status = str(order.get("orderStatus", "")).upper()
        filled = _integer(order, "filledQty", "tradedQty")
        if status in OPEN_ORDER_STATUSES:
            order_id = str(order.get("orderId", ""))
            if order_id:
                self._cancel_order(order_id)
            order = self.order_by_correlation(entry_correlation) or order
            filled = _integer(order, "filledQty", "tradedQty")
            if filled:
                self._emergency_flatten_partial(
                    instrument.security_id, filled, entry_correlation + "F",
                    product_type=product_type)
                raise BrokerError("recovered a partial entry and flattened it")
            return False, None
        if status != "TRADED" or filled <= 0:
            return False, None
        row = self._position_row(instrument.security_id, product_type)
        net = _integer(row or {}, "netQty")
        if net <= 0:
            return True, None
        quantity = min(filled, net)
        average = _number(order, "averageTradedPrice", "avgTradedPrice")
        if average <= 0:
            average = _number(row or {}, "buyAvg")
        if average <= 0:
            raise BrokerError("cannot recover the entry average price")

        if stop_price is not None:
            stop = stop_price
        elif risk is not None:
            stop = risk.hard_stop_price(average, quantity, instrument.tick_size)
        else:
            stop = average - 10.0

        if not with_protective_stop:
            stop = 0.0

        if target_price is not None:
            target = target_price
        else:
            target = round_to_tick(average + target_points, instrument.tick_size, "up")

        protective = self.order_by_correlation((entry_correlation + "S")[:30])
        position = Position(
            trade_id=entry_correlation, side=instrument.side or "CALL",
            security_id=instrument.security_id, symbol=instrument.symbol,
            strike=float(instrument.strike or 0), quantity=quantity,
            lots=max(1, quantity // instrument.lot_size), entry_price=average,
            target_price=target, hard_stop_price=stop,
            tick_size=instrument.tick_size, opened_at=_timestamp(order),
            broker_order_id=str(order.get("orderId", "")) or None,
            protective_order_id=(str(protective.get("orderId"))
                                 if isinstance(protective, dict) and protective.get("orderId")
                                 else None),
            last_price=average, strategy_id=strategy_id, product_type=product_type,
            remaining_quantity=quantity)
        if with_protective_stop:
            self.ensure_protected(position)
        return True, position

    def _closed_fill(self, position: Position, reason: str | None = None) -> TradeResult:
        final_reason = reason or self._protective_reason(position)
        qty = position.remaining_quantity if position.remaining_quantity is not None else position.quantity
        stop_order = self.order_by_id(position.protective_order_id) if position.protective_order_id else {}
        exit_price = _number(stop_order, "averageTradedPrice", "avgTradedPrice")
        if (str(stop_order.get("orderStatus", "")).upper() != "TRADED"
                or _integer(stop_order, "filledQty", "tradedQty") != qty or exit_price <= 0):
            raise PositionSyncPending("no confirmed protective fill for the remaining quantity; reconciliation required")
        fill = Fill(position.protective_order_id or "BROKER", position.trade_id,
                    position.security_id, qty, exit_price,
                    datetime.now(IST), strategy_id=position.strategy_id,
                    product_type=position.product_type)
        return TradeResult(fill, final_reason,
                           (exit_price - position.entry_price) * qty,
                           is_partial=False, strategy_id=position.strategy_id)

    @serialized_execution
    def partial_close(self, position: Position, quantity: int, reason: str,
                      reference_price: float, correlation_id: str) -> TradeResult:
        self._position_exchange(position)
        if position.execution_pending:
            raise PositionSyncPending(position.execution_pending)
        """Exit a partial quantity of a position using the exact same product type."""
        row = self._position_row(position.security_id, position.product_type)
        net = _integer(row or {}, "netQty")
        owned = position.remaining_quantity if position.remaining_quantity is not None else position.quantity
        if net < owned:
            raise BrokerError("account net quantity is below this strategy's remaining position")
        qty_to_sell = min(quantity, owned)
        if qty_to_sell <= 0 or qty_to_sell >= owned:
            raise BrokerError("partial exit quantity must be positive and below remaining quantity")

        # Release only the quantity being sold; retain the existing protective order.
        if position.protective_order_id:
            stop = self.order_by_id(position.protective_order_id)
            if (str(stop.get("orderStatus", "")).upper() not in {"PENDING", "CONFIRM"}
                    or _integer(stop, "filledQty", "tradedQty") > 0):
                raise PositionSyncPending("protective stop is executing or unavailable; reconciliation required")
            try:
                self.update_protective_stop(position, quantity=owned - qty_to_sell)
            except Exception:
                position.execution_pending = "SL resize outcome unknown; reconcile before partial exit"
                raise

        payload = self._order_payload(
            correlation_id=correlation_id, transaction="SELL",
            security_id=position.security_id, quantity=qty_to_sell,
            product_type=position.product_type)
        position.execution_pending = f"Partial exit {correlation_id} requires broker reconciliation"
        try:
            fill = self._place_and_wait(payload)
        except Exception:
            failed = self.order_by_correlation(payload["correlationId"])
            if failed and str(failed.get("orderStatus", "")).upper() in OPEN_ORDER_STATUSES:
                self._cancel_order(str(failed["orderId"]))
                failed = self.order_by_id(str(failed["orderId"]))
            if (failed is None or str(failed.get("orderStatus", "")).upper() not in FINAL_ORDER_STATUSES
                    or _integer(failed, "filledQty", "tradedQty") > 0):
                raise PositionSyncPending("partial exit outcome requires reconciliation; do not retry")
            if position.protective_order_id:
                stop = self.order_by_id(position.protective_order_id)
                if _integer(stop, "filledQty", "tradedQty") > 0:
                    raise PositionSyncPending("protective stop filled during partial exit; reconciliation required")
                position.execution_pending = None
                try:
                    self.update_protective_stop(position, quantity=owned)
                except Exception:
                    position.execution_pending = "Partial exit rejected; full SL restoration requires reconciliation"
                    raise
            position.execution_pending = None
            raise
        position.execution_pending = None
        current_rem = position.remaining_quantity if position.remaining_quantity is not None else position.quantity
        position.remaining_quantity = max(0, current_rem - fill.quantity)
        position.partial_exit_filled = True
        return TradeResult(fill, reason,
                           (fill.average_price - position.entry_price) * fill.quantity,
                           is_partial=True, strategy_id=position.strategy_id)

    @serialized_execution
    def close(self, position: Position, reason: str, reference_price: float,
              correlation_id: str) -> TradeResult:
        self._position_exchange(position)
        current_rem = position.remaining_quantity if position.remaining_quantity is not None else position.quantity
        # A pending mark no longer refuses the exit: ask Dhan what the earlier orders did and
        # sell only what is left. It still refuses while an earlier sell may be in flight.
        earlier, settled, proceeds = self._settle_pending_sells(position)
        if not settled:
            row = self._position_row(position.security_id, position.product_type)
            if _integer(row or {}, "netQty") <= 0:
                return self._closed_fill(position, reason)
        if position.protective_order_id:
            protective_status = self._cancel_order(position.protective_order_id)
            stop = self.order_by_id(position.protective_order_id)
            stop_filled = _integer(stop, "filledQty", "tradedQty")
            if protective_status == "TRADED" and not settled and stop_filled in (0, current_rem):
                result = self._closed_fill(position, self._stop_exit_reason(position))
                position.execution_pending = None
                return result
            if stop_filled:
                # The stop covered only some of the lots (the rest were re-entered): keep its fill.
                price = _number(stop, "averageTradedPrice", "avgTradedPrice")
                if price <= 0:
                    raise PositionSyncPending("protective stop fill has no confirmed price; reconciliation required")
                settled += stop_filled
                proceeds += stop_filled * price
        if settled > current_rem:
            raise PositionSyncPending("confirmed exits exceed the tracked quantity; reconcile in Dhan")
        quantity = current_rem - settled

        def combined(fill: Fill | None) -> TradeResult:
            average = (proceeds + (fill.quantity * fill.average_price if fill else 0.0)) / current_rem
            whole = Fill(fill.order_id if fill else correlation_id, correlation_id, position.security_id,
                         current_rem, average, fill.timestamp if fill else datetime.now(IST),
                         strategy_id=position.strategy_id, product_type=position.product_type)
            position.remaining_quantity = 0
            position.execution_pending = None
            return TradeResult(whole, reason, (average - position.entry_price) * current_rem,
                               is_partial=False, strategy_id=position.strategy_id)

        if quantity == 0:
            return combined(None)
        row = self._position_row(position.security_id, position.product_type)
        net = _integer(row or {}, "netQty")
        if net <= 0 and not settled:
            return self._closed_fill(position, reason)
        if net < quantity:
            raise BrokerError("account net quantity is below this strategy's remaining position")
        payload = self._order_payload(
            correlation_id=correlation_id, transaction="SELL",
            security_id=position.security_id, quantity=quantity,
            product_type=position.product_type)
        try:
            fill = self._place_and_wait(payload)
        except Exception as exc:
            # Name every unsettled sell, so that the next attempt can look each one up.
            unknown = (f"Exit {'+'.join([*earlier, payload['correlationId']])} outcome requires "
                       "reconciliation before replacement protection or another sell")
            try:
                failed = self.order_by_correlation(payload["correlationId"])
                if (failed is not None
                        and str(failed.get("orderStatus", "")).upper() in OPEN_ORDER_STATUSES):
                    order_id = str(failed.get("orderId", ""))
                    if order_id:
                        self._cancel_order(order_id)
                        failed = self.order_by_id(order_id)
            except Exception:
                position.execution_pending = unknown
                raise PositionSyncPending(unknown) from exc
            if (failed is None or str(failed.get("orderStatus", "")).upper() not in FINAL_ORDER_STATUSES
                    or _integer(failed, "filledQty", "tradedQty") > 0):
                position.execution_pending = unknown
                raise PositionSyncPending(unknown) from exc
            if settled:
                raise                    # keep the filled orders' references; the next attempt sells the rest
            remaining_row = self._position_row(position.security_id, position.product_type)
            remaining = _integer(remaining_row or {}, "netQty")
            if remaining > 0 and position.protective_order_id:
                instrument = Instrument(
                    position.security_id, self._position_exchange(position), "OPTIDX", position.symbol,
                    position.strike, position.side, lot_size=1,
                    tick_size=position.tick_size)
                position.protective_order_id = self._place_protective_stop(
                    instrument, min(current_rem, remaining),
                    position.hard_stop_price, (correlation_id + "R")[:30],
                    product_type=position.product_type)
            position.execution_pending = None    # nothing sold, and the stop covers every lot again
            raise
        if settled:
            return combined(fill)
        position.remaining_quantity = 0
        position.execution_pending = None
        return TradeResult(fill, reason,
                           (fill.average_price - position.entry_price) * fill.quantity,
                           is_partial=False, strategy_id=position.strategy_id)

    def _settle_pending_sells(self, position: Position) -> tuple[list[str], int, float]:
        """(sell references, filled quantity, proceeds) of the sells behind a pending mark.

        Raises while a sell may still be in flight, so an exit can never sell twice."""
        mark = position.execution_pending
        if not mark or mark.startswith(NO_SELL_MARKS):
            return [], 0, 0.0            # only an SL change was unconfirmed; close() cancels that SL
        match = SELL_MARK.match(mark)
        if match is None:
            raise PositionSyncPending(mark)
        references, filled, proceeds = match.group(1).split("+"), 0, 0.0
        for reference in references:
            order = self.order_by_correlation(reference)
            if order is None:
                # Dhan can list a new order late: believe "no such order" only after a while.
                first = self._missing_sells.setdefault(reference, time_module.monotonic())
                if time_module.monotonic() - first < MISSING_ORDER_SECONDS:
                    raise PositionSyncPending(mark)
                continue
            self._missing_sells.pop(reference, None)
            if str(order.get("orderStatus", "")).upper() in OPEN_ORDER_STATUSES:
                order_id = str(order.get("orderId", ""))
                self._cancel_order(order_id)
                order = self.order_by_id(order_id)
            if str(order.get("orderStatus", "")).upper() not in FINAL_ORDER_STATUSES:
                raise PositionSyncPending(mark)
            quantity = _integer(order, "filledQty", "tradedQty")
            price = _number(order, "averageTradedPrice", "avgTradedPrice")
            if quantity and price <= 0:
                raise PositionSyncPending(mark)
            filled += quantity
            proceeds += quantity * price
        return references, filled, proceeds

    @serialized_execution
    def reset_close(self, position: Position, correlation_id: str,
                    intents: list[dict[str, Any]], before_submit: Callable[[], None] | None = None,
                    booked_pnl: float | None = None,
                    reentries: list[dict[str, Any]] | None = None) -> TradeResult:
        """Explicit operator recovery: settle known exits before selling the balance.

        ``reentries`` are the confirmed partial re-entries of this trade (correlation_id and
        quantity). ``position.quantity`` does not include the lots they bought back."""
        self._position_exchange(position)
        owned = position.remaining_quantity
        reentries = reentries or []
        rebought = sum(int(row["quantity"]) for row in reentries)
        known: dict[str, dict[str, Any]] = {}
        protective_refs = {(position.trade_id + suffix)[:30]
                           for suffix in ("S", "R1", "R2", "R3", "R4", "R5", "F", "F8", "F9")}
        reentry_stop_refs = {(str(row["correlation_id"]) + "S")[:30] for row in reentries}
        leg = (position.exit_plan or {}).get("partial_reentry") if reentries else None
        leg_stop = str((leg or {}).get("protective_order_id") or "")
        booked = {str(row["broker_order_id"]) for row in intents
                  if row.get("status") == "FILLED" and row.get("broker_order_id")}
        for order in self.rest.orders():
            correlation = str(order.get("correlationId", ""))
            if correlation in protective_refs or correlation in reentry_stop_refs:
                order_id = str(order["orderId"])
                known[order_id] = order
                # An earlier re-entry's stop was booked when it filled; only the current one is open.
                if correlation in reentry_stop_refs and order_id != leg_stop:
                    booked.add(order_id)
        if leg_stop:
            known[leg_stop] = self.order_by_id(leg_stop)
        for intent in intents:
            order = self.order_by_correlation(intent["correlation_id"][:30])
            if order is None:
                if intent.get("status") in {"SUBMITTED", "UNKNOWN", "RECONCILIATION_REQUIRED"}:
                    raise PositionSyncPending("An earlier exit has no confirmed broker outcome; reset remains paused")
                continue
            order_id = str(order.get("orderId", ""))
            if not order_id:
                raise PositionSyncPending("An exit order has no broker ID")
            known[order_id] = order
        if position.protective_order_id:
            known[position.protective_order_id] = self.order_by_id(position.protective_order_id)
        previously_booked = position.quantity + rebought - owned
        if reentries:
            # The blended entry changed after the earlier sells, so their proceeds come from the
            # orders themselves. Check before any stop is cancelled: a refusal must change nothing.
            booked_pnl = None
            if sum(_integer(order, "filledQty", "tradedQty") for order_id, order in known.items()
                   if order_id in booked) != previously_booked:
                raise PositionSyncPending("Booked partial fills do not match this re-entered position; "
                                          "nothing was changed, use the normal exit")
        proceeds = 0.0
        filled = 0
        booked_filled, booked_proceeds = 0, 0.0
        for order_id, order in known.items():
            if str(order.get("orderStatus", "")).upper() in OPEN_ORDER_STATUSES:
                self._cancel_order(order_id)
                order = self.order_by_id(order_id)
            if str(order.get("orderStatus", "")).upper() not in FINAL_ORDER_STATUSES:
                raise PositionSyncPending(f"Order {order_id} is not terminal; reset stopped")
            qty = _integer(order, "filledQty", "tradedQty")
            price = _number(order, "averageTradedPrice", "avgTradedPrice")
            if qty and price <= 0:
                raise PositionSyncPending(f"Order {order_id} has no confirmed fill price")
            filled += qty
            proceeds += qty * price
            if order_id in booked:
                booked_filled += qty
                booked_proceeds += qty * price
        if booked_pnl is None:
            if booked_filled != previously_booked:
                raise PositionSyncPending("Booked partial fills need reconciliation before reset")
        else:
            booked_proceeds = previously_booked * position.entry_price + booked_pnl
        filled -= previously_booked
        proceeds -= booked_proceeds
        if filled < 0:
            raise PositionSyncPending("Broker exit history is incomplete; reset stopped")
        if filled > owned:
            raise PositionSyncPending("Confirmed exits exceed tracked quantity; manual broker reconciliation required")
        remaining = owned - filled
        if remaining:
            net = _integer(self._position_row(position.security_id, position.product_type) or {}, "netQty")
            if net < remaining:
                raise PositionSyncPending("Broker quantity is below the confirmed remaining quantity; reset stopped")
            payload = self._order_payload(correlation_id=correlation_id, transaction="SELL",
                                          security_id=position.security_id, quantity=remaining,
                                          product_type=position.product_type)
            if before_submit:
                before_submit()
            position.execution_pending = f"Reset exit {correlation_id} requires reconciliation"
            fill = self._place_and_wait(payload)
            proceeds += fill.quantity * fill.average_price
            filled += fill.quantity
        if filled != owned or owned <= 0:
            raise PositionSyncPending("Reset has not confirmed the complete exit")
        position.execution_pending = None
        result_fill = Fill(correlation_id, correlation_id, position.security_id, owned,
                           proceeds / owned, datetime.now(IST), strategy_id=position.strategy_id,
                           product_type=position.product_type)
        return TradeResult(result_fill, "Manual Exit & Reset", proceeds - owned * position.entry_price,
                           strategy_id=position.strategy_id)

    @serialized_execution
    def verify_strategy_reset(self, references: set[str]) -> None:
        """Cancel attributable leftover orders; never touch manual or other strategy orders."""
        correlations = references | {(ref + suffix)[:30] for ref in references
                                     for suffix in ("S", "R1", "R2", "R3", "R4", "R5", "F", "F8", "F9")}
        contracts = set()
        for order in self.rest.orders():
            order_id = str(order.get("orderId", ""))
            if order_id not in references and str(order.get("correlationId", "")) not in correlations:
                continue
            if str(order.get("orderStatus", "")).upper() in OPEN_ORDER_STATUSES:
                status = self._cancel_order(order_id)
                if status not in FINAL_ORDER_STATUSES:
                    raise PositionSyncPending(f"Order {order_id} cancellation is unconfirmed")
            if order.get("securityId") and order.get("productType"):
                contracts.add((str(order["securityId"]), str(order["productType"])))
        for security_id, product_type in contracts:
            self.assert_flat(security_id, product_type)

    @serialized_execution
    def reconcile(self, position: Position) -> TradeResult | None:
        if self._entry_snapshot_thread is not None:
            return self._reconcile_cached(position)
        if position.execution_pending:
            raise PositionSyncPending(position.execution_pending)
        if position.protective_order_id:
            stop = self.order_by_id(position.protective_order_id)
            if str(stop.get("orderStatus", "")).upper() == "TRADED":
                return self._closed_fill(position)
        row = self._position_row(position.security_id, position.product_type)
        if row is not None and _integer(row, "netQty") > 0:
            if position.protective_order_id:
                self.ensure_protected(position)
            return None
        raise PositionSyncPending(
            f"Position {position.trade_id}: broker quantity is zero but no confirmed protective exit fill; reconciliation pending")

    def _manual_exit(self, position, remaining, orders):
        """The result of selling this whole position by hand in Dhan, or None if that is not certain.

        Certain means: the contract is flat, no other strategy holds it, and the hand-placed sells
        since the entry add up to exactly this position, with no hand-placed buys."""
        others = [p for p in (self.tracked_positions() if self.tracked_positions else [])
                  if p is not None and p is not position and p.trade_id != position.trade_id
                  and p.security_id == position.security_id
                  and p.product_type.upper() == position.product_type.upper()]
        if others or remaining <= 0:
            return None
        manual = [order for order in orders
                  if str(order.get('securityId')) == position.security_id
                  and str(order.get('productType', '')).upper() == position.product_type.upper()
                  and str(order.get('correlationId') or '').upper() in ('', 'NA', 'NONE', 'NULL')
                  and _integer(order, 'filledQty', 'tradedQty') > 0
                  and _timestamp(order) >= position.opened_at]
        if not manual or any(str(order.get('transactionType', '')).upper() != 'SELL'
                             or str(order.get('orderStatus', '')).upper() not in FINAL_ORDER_STATUSES
                             or _number(order, 'averageTradedPrice', 'averagePrice') <= 0
                             for order in manual):
            return None
        if sum(_integer(order, 'filledQty', 'tradedQty') for order in manual) != remaining:
            return None
        # A stop left behind would open a short when it triggers.
        leg = (position.exit_plan or {}).get('partial_reentry') or {}
        for order_id in filter(None, (position.protective_order_id, leg.get('protective_order_id'))):
            self._cancel_order(order_id)
            if _integer(self.order_by_id(order_id), 'filledQty', 'tradedQty') > 0:
                return None
        price = sum(_integer(order, 'filledQty', 'tradedQty')
                    * _number(order, 'averageTradedPrice', 'averagePrice') for order in manual) / remaining
        last = max(manual, key=_timestamp)
        fill = Fill(str(last['orderId']), position.trade_id, position.security_id, remaining, price,
                    _timestamp(last), strategy_id=position.strategy_id, product_type=position.product_type)
        return TradeResult(fill, 'Manual exit in Dhan', (price - position.entry_price) * remaining,
                           is_partial=False, strategy_id=position.strategy_id)

    @serialized_execution
    def manual_reconcile(self, position: Position, intents: list[dict[str, Any]],
                         reentries: list[dict[str, Any]], *, apply: bool = False) -> dict[str, Any]:
        """Operator check of a stuck position against fresh Dhan data. Never buys or sells.

        Returns action "book_exit" (with the TradeResult), "clear_mark" or "in_sync". Anything that
        does not match exactly raises and changes nothing. ``apply`` cancels stops left behind by an
        exit and clears the pending marks; without it nothing is changed."""
        remaining = position.remaining_quantity if position.remaining_quantity is not None else position.quantity
        def same(security_id: Any, product: Any) -> bool:
            return (str(security_id) == position.security_id
                    and str(product or "").upper() == position.product_type.upper())
        others = sum(int(p.remaining_quantity if p.remaining_quantity is not None else p.quantity)
                     for p in (self.tracked_positions() if self.tracked_positions else [])
                     if p is not None and p.trade_id != position.trade_id
                     and same(p.security_id, p.product_type))
        orders = [row for row in self.rest.orders() if same(row.get("securityId"), row.get("productType"))]
        held = sum(_integer(row, "netQty") for row in self.rest.positions()
                   if same(row.get("securityId"), row.get("productType"))) - others
        suffixes = ("S", "R1", "R2", "R3", "R4", "R5", "F", "F8", "F9")
        stop_refs = {(position.trade_id + suffix)[:30] for suffix in suffixes}
        leg_refs = {(str(row["correlation_id"]) + "S")[:30] for row in reentries}
        exit_refs = {str(row["correlation_id"])[:30] for row in intents}
        leg_stop = str(((position.exit_plan or {}).get("partial_reentry") or {}).get("protective_order_id") or "")
        stop_ids = {str(value) for value in (position.protective_order_id, leg_stop) if value}
        booked = {str(row["broker_order_id"]) for row in intents
                  if row.get("status") == "FILLED" and row.get("broker_order_id")}
        listed, fills, open_stops = set(), [], []
        for order in orders:
            order_id, reference = str(order.get("orderId")), str(order.get("correlationId") or "")
            listed.add(reference)
            by_hand = reference.upper() in ("", "NA", "NONE", "NULL")
            is_stop = order_id in stop_ids or reference in stop_refs or reference in leg_refs
            if not (is_stop or reference in exit_refs or by_hand):
                continue                                     # another trade's order
            is_open = str(order.get("orderStatus", "")).upper() not in FINAL_ORDER_STATUSES
            filled = _integer(order, "filledQty", "tradedQty")
            if is_open and is_stop and not filled:
                open_stops.append(order)
                continue
            if is_open:
                raise PositionSyncPending(f"Order {order_id} is still open in Dhan; wait for it or cancel it there, then try again")
            if not filled or order_id in booked or (reference in leg_refs and order_id != leg_stop):
                continue                                     # nothing filled, or already in the P/L
            if by_hand and not is_stop and _timestamp(order) < position.opened_at:
                continue
            if str(order.get("transactionType", "")).upper() != "SELL":
                raise PositionSyncPending("There is a hand-placed BUY of this contract in Dhan, so its fills cannot be told apart")
            if _number(order, "averageTradedPrice", "averagePrice") <= 0:
                raise PositionSyncPending(f"Order {order_id} has no fill price yet; try again in a few seconds")
            fills.append(order)
        for intent in intents:
            # Dhan can list a new order late: a recent sell that is not listed may still appear.
            if (intent.get("status") in {"SUBMITTED", "UNKNOWN", "RECONCILIATION_REQUIRED"}
                    and str(intent["correlation_id"])[:30] not in listed
                    and (datetime.now(IST) - datetime.fromisoformat(str(intent["created_at"]))).total_seconds()
                    < MISSING_ORDER_SECONDS):
                raise PositionSyncPending("A sell sent moments ago is not listed in Dhan yet; try again in 10 seconds")
        sold = sum(_integer(order, "filledQty", "tradedQty") for order in fills)
        facts = {"bot_quantity": remaining, "dhan_quantity": held, "sold_quantity": sold}
        if held == 0 and sold == remaining > 0:
            if others:
                raise PositionSyncPending("Another strategy holds the same contract, so these sells cannot be assigned safely")
            if apply:
                for order in open_stops:                     # left behind, it would open a short
                    order_id = str(order["orderId"])
                    self._cancel_order(order_id)
                    after = self.order_by_id(order_id)
                    if (str(after.get("orderStatus", "")).upper() not in FINAL_ORDER_STATUSES
                            or _integer(after, "filledQty", "tradedQty") > 0):
                        raise PositionSyncPending(f"Stop {order_id} could not be cancelled cleanly; check it in Dhan now")
                position.execution_pending = None
            price = sum(_integer(order, "filledQty", "tradedQty")
                        * _number(order, "averageTradedPrice", "averagePrice") for order in fills) / sold
            last = max(fills, key=_timestamp)
            fill = Fill(str(last["orderId"]), position.trade_id, position.security_id, sold, price,
                        _timestamp(last), strategy_id=position.strategy_id, product_type=position.product_type)
            return dict(facts, action="book_exit", exit_price=price, open_stops=len(open_stops),
                        result=TradeResult(fill, "Reconciled with Dhan", (price - position.entry_price) * sold,
                                           is_partial=False, strategy_id=position.strategy_id))
        if held == remaining and sold == 0:
            covered = sum(_integer(order, "quantity") for order in open_stops)
            plan = position.exit_plan or {}
            stuck = bool(position.execution_pending or plan.get("pending"))
            if apply:
                position.execution_pending = None
                if plan.get("pending"):
                    plan["pending"] = None                   # the exit plan's own sell: none was filled
            return dict(facts, action="clear_mark" if stuck else "in_sync", stop_quantity=covered)
        raise PositionSyncPending(
            f"Not settled: the bot has {remaining}, Dhan has {held}, and {sold} sold is not booked yet. "
            "Try Exit position. If that fails, sell this position's remaining quantity in Dhan, "
            "then press Reconcile again")

    def _reconcile_cached(self, position):
        try:
            snapshot = self.account_snapshot()
        except BrokerError as exc:
            if self.snapshot_refreshing():
                raise SnapshotRefreshing(str(exc)) from exc
            raise
        orders = {str(order.get('orderId')): order for order in snapshot['orders']}
        with self._order_condition:
            orders.update(self._order_updates)
        remaining = position.remaining_quantity if position.remaining_quantity is not None else position.quantity
        stop = orders.get(str(position.protective_order_id)) if position.protective_order_id else None
        def confirmed(order, reason):
            if not order or str(order.get('orderStatus', '')).upper() != 'TRADED':
                return None
            quantity = _integer(order, 'filledQty', 'tradedQty')
            price = _number(order, 'averageTradedPrice', 'averagePrice')
            if quantity != remaining or price <= 0:
                return None
            fill = Fill(str(order['orderId']), str(order.get('correlationId') or position.trade_id),
                        position.security_id, quantity, price, _timestamp(order),
                        strategy_id=position.strategy_id, product_type=position.product_type)
            return TradeResult(fill, reason, (price - position.entry_price) * quantity,
                               is_partial=False, strategy_id=position.strategy_id)
        result = confirmed(stop, self._stop_exit_reason(position))
        if result is not None:
            return result
        net = sum(_integer(row, 'netQty') for row in snapshot['positions']
                  if str(row.get('securityId')) == position.security_id
                  and str(row.get('productType', '')).upper() == position.product_type.upper())
        if net >= remaining and not position.execution_pending:
            if position.protective_order_id and (stop is None or str(stop.get('orderStatus', '')).upper() not in OPEN_ORDER_STATUSES):
                raise PositionSyncPending('Protective order status needs reconciliation; no replacement BUY permitted')
            return None
        store = getattr(self.rest, 'store', None)
        if net == 0 and store is not None:
            for intent in store.exit_intents_for_trade(position.trade_id):
                if intent.get('role') != 'EXIT':
                    continue
                order = orders.get(str(intent.get('broker_order_id')))
                if order is None:
                    order = next((row for row in orders.values() if str(row.get('correlationId')) == intent['correlation_id'][:30]), None)
                result = confirmed(order, 'Recovered confirmed strategy exit')
                if result is not None:
                    return result
        if net == 0:
            result = self._manual_exit(position, remaining, snapshot['orders'])   # REST rows carry the correlation
            if result is not None:
                return result
        raise PositionSyncPending(
            f'Position {position.trade_id}: broker/local quantity {net}/{remaining}; '
            'awaiting confirmed attributable fills, replacement entries blocked')
