from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import time as time_module
from typing import Any, Callable, Protocol
from urllib.parse import quote
from zoneinfo import ZoneInfo

from .marketdata import DhanApiError, DhanRestClient
from .models import EntrySignal, Fill, Instrument, Position, TradeResult
from .strategy import RiskManager


IST = ZoneInfo("Asia/Kolkata")
FINAL_ORDER_STATUSES = {"TRADED", "REJECTED", "CANCELLED", "EXPIRED"}
OPEN_ORDER_STATUSES = {"TRANSIT", "PENDING", "PART_TRADED", "CONFIRM", "TRIGGERED"}


class BrokerError(RuntimeError):
    pass


class PositionSyncPending(BrokerError):
    """Entry was not submitted; broker and tracked positions must converge."""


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


class DhanLiveBroker:
    """Ordinary INTRADAY orders with a separate broker-side protective SLM."""

    def __init__(self, rest: DhanRestClient, *, fill_timeout: float = 12,
                 option_stop_limit_buffer_ticks: int = 2):
        self.rest = rest
        self.fill_timeout = fill_timeout
        self.option_stop_limit_buffer_ticks = option_stop_limit_buffer_ticks
        self.tracked_positions: Callable[[], list[Position]] | None = None
        self._exchange_by_security: dict[str, str] = {}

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
            try:
                latest = self.order_by_id(order_id)
            except (BrokerError, DhanApiError):
                pass
            if str(latest.get("orderStatus", "")).upper() in FINAL_ORDER_STATUSES:
                return latest
            time_module.sleep(0.25)
        return latest

    def _position_row(self, security_id: str, product_type: str = "INTRADAY") -> dict[str, Any] | None:
        return next((row for row in self.rest.positions()
                     if str(row.get("securityId")) == security_id
                     and str(row.get("productType", "")).upper() == product_type.upper()), None)

    def assert_flat(self, security_id: str, product_type: str = "INTRADAY") -> None:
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
        return self._exchange_by_security.setdefault(position.security_id, segment)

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
        try:
            order = self.order_by_id(order_id)
        except Exception:
            # The request may have succeeded before a transient read failure.
            # Cancel the known order before returning failure to the caller.
            try:
                self.rest.request("DELETE", f"/orders/{quote(order_id, safe='')}",
                                  retry_safe=False)
            except Exception:
                pass
            raise
        status = str(order.get("orderStatus", response.get("orderStatus", ""))).upper()
        if status not in OPEN_ORDER_STATUSES:
            detail = order.get("omsErrorDescription") or status
            raise BrokerError(f"protective stop was not accepted: {detail}")
        return order_id

    def update_protective_stop(self, position: Position, *, quantity: int | None = None) -> None:
        """Synchronize the pending SL-L with a ratcheted stop and remaining quantity."""
        if not position.protective_order_id:
            self.ensure_protected(position)
        if not position.protective_order_id:
            raise BrokerError("protective order is unavailable")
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
            "legName": "",
            "quantity": qty,
            "price": max(position.tick_size, limit_price),
            "disclosedQuantity": 0,
            "triggerPrice": round_to_tick(position.hard_stop_price, position.tick_size, "down"),
            "validity": "DAY",
        }
        self.rest.request("PUT", f"/orders/{quote(position.protective_order_id, safe='')}",
                          payload=payload, retry_safe=False)

    def _cancel_order(self, order_id: str) -> str:
        current = self.order_by_id(order_id)
        status = str(current.get("orderStatus", "")).upper()
        if status not in OPEN_ORDER_STATUSES:
            return status
        self.rest.request("DELETE", f"/orders/{quote(order_id, safe='')}",
                          retry_safe=False)
        deadline = time_module.monotonic() + 3.0
        while time_module.monotonic() < deadline:
            current = self.order_by_id(order_id)
            status = str(current.get("orderStatus", "")).upper()
            if status not in OPEN_ORDER_STATUSES:
                return status
            time_module.sleep(0.2)
        raise BrokerError(f"protective order {order_id} did not cancel in time")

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
        entry_payload = self._order_payload(
            correlation_id=correlation_id, transaction="BUY",
            security_id=instrument.security_id, quantity=quantity,
            product_type=product_type)
        try:
            entry_fill = self._place_and_wait(entry_payload)
        except BrokerError:
            existing = self.order_by_correlation(entry_payload["correlationId"])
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

        if stop_price is not None:
            stop = stop_price
            if strategy_id == "EXISTING" and risk is not None:
                stop = max(stop, risk.hard_stop_price(entry_fill.average_price, entry_fill.quantity, instrument.tick_size))
            if strategy_id.endswith(("_VWMA", "_MA_CROSSOVER")):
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
        if with_protective_stop:
            try:
                protective_id = self._place_protective_stop(
                    instrument, entry_fill.quantity, stop, correlation_id + "S",
                    product_type=product_type)
            except Exception:
                self._emergency_flatten_partial(
                    instrument.security_id, entry_fill.quantity, correlation_id + "F",
                    product_type=product_type)
                raise

        return Position(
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
            if position.strategy_id == "NIFTY_VWMA":
                return "VWMA Stop Loss Hit"
            return "Trailing SL Hit"
        return "Broker Exit"


    def ensure_protected(self, position: Position) -> None:
        """Adopt an existing pending SLM or re-arm one after an interrupted exit."""
        self._position_exchange(position)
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
                instrument, min(position.quantity, net), position.hard_stop_price,
                available_correlation, product_type=position.product_type)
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
        row = self._position_row(position.security_id, position.product_type)
        exit_price = 0.0
        final_reason = reason or self._protective_reason(position)
        if position.protective_order_id:
            try:
                stop_order = self.order_by_id(position.protective_order_id)
                exit_price = _number(stop_order, "averageTradedPrice", "avgTradedPrice")
            except (BrokerError, DhanApiError):
                pass
        if exit_price <= 0:
            exit_price = _number(row or {}, "sellAvg")
        if exit_price <= 0:
            exit_price = position.last_price or position.hard_stop_price
        qty = position.remaining_quantity if position.remaining_quantity is not None else position.quantity
        fill = Fill(position.protective_order_id or "BROKER", position.trade_id,
                    position.security_id, qty, exit_price,
                    datetime.now(IST), strategy_id=position.strategy_id,
                    product_type=position.product_type)
        return TradeResult(fill, final_reason,
                           (exit_price - position.entry_price) * qty,
                           is_partial=False, strategy_id=position.strategy_id)

    def partial_close(self, position: Position, quantity: int, reason: str,
                      reference_price: float, correlation_id: str) -> TradeResult:
        self._position_exchange(position)
        """Exit a partial quantity of a position using the exact same product type."""
        row = self._position_row(position.security_id, position.product_type)
        net = _integer(row or {}, "netQty")
        owned = position.remaining_quantity if position.remaining_quantity is not None else position.quantity
        if net < owned:
            raise BrokerError("account net quantity is below this strategy's remaining position")
        qty_to_sell = min(quantity, owned)
        if qty_to_sell <= 0:
            raise BrokerError(f"no open position to partially exit for {position.security_id}")

        payload = self._order_payload(
            correlation_id=correlation_id, transaction="SELL",
            security_id=position.security_id, quantity=qty_to_sell,
            product_type=position.product_type)
        fill = self._place_and_wait(payload)
        current_rem = position.remaining_quantity if position.remaining_quantity is not None else position.quantity
        position.remaining_quantity = max(0, current_rem - fill.quantity)
        position.partial_exit_filled = True
        if position.remaining_quantity > 0 and position.protective_order_id:
            try:
                self.update_protective_stop(position, quantity=position.remaining_quantity)
            except Exception as exc:
                # A full-sized stale stop could over-sell after this partial exit.
                # Flatten the remaining bot quantity and surface the failure.
                self._emergency_flatten_partial(
                    position.security_id, position.remaining_quantity,
                    correlation_id + "F", product_type=position.product_type)
                raise BrokerError("protective stop could not be resized; remaining position flattened") from exc
        return TradeResult(fill, reason,
                           (fill.average_price - position.entry_price) * fill.quantity,
                           is_partial=True, strategy_id=position.strategy_id)

    def close(self, position: Position, reason: str, reference_price: float,
              correlation_id: str) -> TradeResult:
        self._position_exchange(position)
        row = self._position_row(position.security_id, position.product_type)
        net = _integer(row or {}, "netQty")
        if net <= 0:
            return self._closed_fill(position, reason)
        if position.protective_order_id:
            protective_status = self._cancel_order(position.protective_order_id)
            if protective_status == "TRADED":
                stop_reason = "VWMA Stop Loss Hit" if position.strategy_id == "NIFTY_VWMA" else "Trailing SL Hit"
                return self._closed_fill(position, stop_reason)
        row = self._position_row(position.security_id, position.product_type)
        net = _integer(row or {}, "netQty")
        if net <= 0:
            return self._closed_fill(position, reason)
        current_rem = position.remaining_quantity if position.remaining_quantity is not None else position.quantity
        if net < current_rem:
            raise BrokerError("account net quantity is below this strategy's remaining position")
        quantity = min(current_rem, net)
        payload = self._order_payload(
            correlation_id=correlation_id, transaction="SELL",
            security_id=position.security_id, quantity=quantity,
            product_type=position.product_type)
        try:
            fill = self._place_and_wait(payload)
        except BrokerError:
            failed = self.order_by_correlation(payload["correlationId"])
            if (failed is not None
                    and str(failed.get("orderStatus", "")).upper() in OPEN_ORDER_STATUSES):
                order_id = str(failed.get("orderId", ""))
                if order_id:
                    self._cancel_order(order_id)
            remaining_row = self._position_row(position.security_id, position.product_type)
            remaining = _integer(remaining_row or {}, "netQty")
            if remaining > 0 and position.protective_order_id:
                instrument = Instrument(
                    position.security_id, "NSE_FNO", "OPTIDX", position.symbol,
                    position.strike, position.side, lot_size=1,
                    tick_size=position.tick_size)
                position.protective_order_id = self._place_protective_stop(
                    instrument, min(position.quantity, remaining),
                    position.hard_stop_price, correlation_id + "R",
                    product_type=position.product_type)
            raise
        position.remaining_quantity = 0
        return TradeResult(fill, reason,
                           (fill.average_price - position.entry_price) * fill.quantity,
                           is_partial=False, strategy_id=position.strategy_id)

    def reconcile(self, position: Position) -> TradeResult | None:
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
