"""Kite execution adapter using the existing long-option execution lifecycle.

Instrument discovery and execution use Kite; strategy market data stays on Dhan.
The internal schema is normalized for the shared stop/recovery implementation.
"""
import csv
from datetime import date
import hashlib
import io

import requests

from .broker import BrokerError, DhanLiveBroker
from .execution_compare import KiteClient
from .marketdata import DhanApiError


STATUS = {"COMPLETE": "TRADED", "CANCELLED": "CANCELLED", "REJECTED": "REJECTED",
          "OPEN": "PENDING", "TRIGGER PENDING": "PENDING"}
PRODUCT = {"INTRADAY": "MIS", "MARGIN": "NRML"}


def tag(correlation):
    # Stable within Kite's 20-character limit; preserve identity across restarts.
    return "qs" + hashlib.sha256(correlation.encode()).hexdigest()[:18]


class KiteExecutionClient:
    def __init__(self, key, token, client_id, store):
        self.kite = KiteClient(key, token)
        self.client_id, self.store = client_id, store
        self.mapping = store.load_runtime_settings("broker_instruments", strategy_id="ZERODHA") or {}
        self.references = store.load_runtime_settings("broker_references", strategy_id="ZERODHA") or {}
        self.masters = {}

    def register(self, instrument):
        if instrument.expiry is None or instrument.side not in {"CALL", "PUT"}:
            raise BrokerError("Zerodha needs an exact option expiry, strike and side")
        exchange = {"NSE_FNO": "NFO", "BSE_FNO": "BFO"}.get(instrument.exchange_segment)
        if exchange is None:
            raise BrokerError("Unsupported option exchange")
        cache_key = (date.today(), exchange)
        if cache_key not in self.masters:
            response = self.kite.session.get("https://api.kite.trade/instruments/" + exchange, timeout=15)
            response.raise_for_status()
            self.masters[cache_key] = list(csv.DictReader(io.StringIO(response.text)))
        rows = [row for row in self.masters[cache_key]
                if row.get("name") == ("SENSEX" if exchange == "BFO" else "NIFTY")
                and row.get("expiry") == instrument.expiry.isoformat()
                and row.get("instrument_type") == ("CE" if instrument.side == "CALL" else "PE")
                and float(row.get("strike", 0)) == instrument.strike]
        if len(rows) != 1:
            raise BrokerError("No unique matching option in Kite instrument master")
        row = rows[0]
        if int(row["lot_size"]) != instrument.lot_size or abs(float(row["tick_size"]) - instrument.tick_size) > 1e-8:
            raise BrokerError("Dhan/Kite option lot size or tick size differs")
        value = {"exchange": exchange, "symbol": row["tradingsymbol"]}
        prior = self.mapping.get(instrument.security_id)
        if prior and prior != value:
            raise BrokerError("Saved Zerodha contract mapping conflicts; reconciliation required")
        self.mapping[instrument.security_id] = value
        self.store.save_runtime_settings("broker_instruments", self.mapping, strategy_id="ZERODHA")

    def _security(self, exchange, symbol):
        return next((key for key, value in self.mapping.items()
                     if value["exchange"] == exchange and value["symbol"] == symbol), None)

    def normalize(self, row):
        status = STATUS.get(row.get("status"), "TRANSIT")
        return {"orderId": str(row["order_id"]), "correlationId": self.references.get(row.get("tag"), row.get("tag", "")),
                "orderStatus": status, "filledQty": int(row.get("filled_quantity", 0)),
                "averageTradedPrice": float(row.get("average_price", 0) or 0),
                "quantity": int(row.get("quantity", 0)), "price": row.get("price", 0),
                "triggerPrice": row.get("trigger_price", 0),
                "securityId": self._security(row.get("exchange"), row.get("tradingsymbol")),
                "productType": "INTRADAY" if row.get("product") == "MIS" else "MARGIN",
                "transactionType": row.get("transaction_type"),
                "exchangeTime": row.get("exchange_update_timestamp") or row.get("order_timestamp"),
                "omsErrorDescription": row.get("status_message")}

    def request(self, method, path, *, payload=None, retry_safe=True, allow_404=False):
        try:
            return self._request(method, path, payload or {})
        except (requests.RequestException, RuntimeError, KeyError, ValueError) as error:
            raise DhanApiError("Zerodha execution request failed: " + type(error).__name__) from None

    def _request(self, method, path, payload):
        if method == "GET" and path.startswith("/orders/external/"):
            from urllib.parse import unquote
            expected = tag(unquote(path.rsplit("/", 1)[1]))
            rows = [row for row in self.kite.request("GET", "/orders") if row.get("tag") == expected]
            if len(rows) > 1:
                raise BrokerError("Multiple Kite orders share a correlation; reconcile manually")
            return self.normalize(rows[0]) if rows else None
        if method == "GET" and path == "/orders":
            return self.orders()
        if method == "GET" and path.startswith("/orders/"):
            rows = self.kite.request("GET", path)
            return self.normalize(rows[-1])
        if method == "POST" and path == "/orders":
            contract = self.mapping.get(str(payload["securityId"]))
            if contract is None:
                raise BrokerError("Kite contract mapping unavailable")
            order_type = {"MARKET": "MARKET", "STOP_LOSS": "SL", "LIMIT": "LIMIT"}.get(payload["orderType"])
            if order_type is None or payload["productType"] not in PRODUCT:
                raise BrokerError("Unsupported Kite order type/product")
            data = {"exchange": contract["exchange"], "tradingsymbol": contract["symbol"],
                    "transaction_type": payload["transactionType"], "quantity": payload["quantity"],
                    "product": PRODUCT[payload["productType"]], "order_type": order_type,
                    "validity": payload["validity"], "price": payload["price"],
                    "trigger_price": payload["triggerPrice"], "tag": tag(payload["correlationId"])}
            if order_type == "MARKET":
                data["market_protection"] = -1
            self.references[data["tag"]] = payload["correlationId"]
            self.store.save_runtime_settings("broker_references", self.references, strategy_id="ZERODHA")
            result = self.kite.request("POST", "/orders/regular", data=data)
            return {"orderId": result["order_id"], "orderStatus": "TRANSIT"}
        if method in {"PUT", "DELETE"} and path.startswith("/orders/"):
            data = None if method == "DELETE" else {
                "quantity": payload["quantity"], "price": payload["price"],
                "trigger_price": payload["triggerPrice"], "order_type": "SL", "validity": "DAY"}
            return self.kite.request(method, "/orders/regular/" + path.rsplit("/", 1)[1], data=data)
        raise BrokerError("Unsupported Kite adapter operation")

    def positions(self):
        rows = self.kite.request("GET", "/portfolio/positions")["net"]
        return [{"securityId": security, "netQty": row["quantity"],
                 "productType": "INTRADAY" if row["product"] == "MIS" else "MARGIN",
                 "buyAvg": float(row.get("average_price", 0) or 0),
                 "realizedProfit": float(row.get("realised", 0) or 0),
                 "unrealizedProfit": float(row.get("unrealised", 0) or 0)}
                for row in rows if (security := self._security(row["exchange"], row["tradingsymbol"]))]

    def fund_limits(self):
        value = self.kite.request("GET", "/user/margins/equity")
        return {"availabelBalance": value["available"]["live_balance"]}

    def orders(self):
        return [self.normalize(row) for row in self.kite.request("GET", "/orders")]


class ZerodhaLiveBroker(DhanLiveBroker):
    """Same guarded position lifecycle; Kite owns all execution endpoints."""
    def __init__(self, client, **kwargs):
        super().__init__(client, **kwargs)
        self.client = client

    def preflight(self):
        profile = self.client.kite.request("GET", "/user/profile")
        if str(profile.get("user_id", "")).upper() != self.client.client_id.upper():
            raise BrokerError("Kite session belongs to a different client")
        if not {"NFO", "BFO"}.intersection(profile.get("exchanges", [])):
            raise BrokerError("Kite derivatives segment is unavailable")
        return {"broker": "zerodha", "client_id": profile["user_id"]}

    def enter(self, instrument, signal, **kwargs):
        self.client.register(instrument)
        position = super().enter(instrument, signal, **kwargs)
        position.execution_broker = "zerodha"
        return position

    def recover_position(self, instrument, *args, **kwargs):
        self.client.register(instrument)
        traded, position = super().recover_position(instrument, *args, **kwargs)
        if position is not None:
            position.execution_broker = "zerodha"
        return traded, position
