"""Persistent broker request events, including uncertain network outcomes."""
from uuid import uuid4


class AuditedOrderClient:
    def __init__(self, client, store):
        self.client, self.store = client, store
        self.observed = {}

    def __getattr__(self, name):
        return getattr(self.client, name)

    def request(self, method, path, **kwargs):
        if not path.startswith("/orders"):
            return self.client.request(method, path, **kwargs)
        payload = kwargs.get("payload") or {}
        request_id = uuid4().hex
        # Explicit allowlist excludes credentials and HTTP headers.
        fields = {k: payload[k] for k in ("correlationId", "orderId", "securityId",
                  "transactionType", "quantity", "price", "triggerPrice", "productType", "orderType") if k in payload}
        mutating = method.upper() in {"POST", "PUT", "DELETE"}
        corr = str(fields.get("correlationId", ""))
        strategy = ("NIFTY_INDEX_CONSENSUS" if corr.startswith('NIC') else
                    "SENSEX_INDEX_CONSENSUS" if corr.startswith('SIC') else
                    "NIFTY_ST_ARM" if corr.startswith('NSA') else
                    "NIFTY_VWMA" if corr.startswith("VWM") else
                    "NIFTY_MA_CROSSOVER" if corr.startswith("MAC") else
                    "EXISTING" if corr.startswith("QS") else "GLOBAL")
        audit_id = "API-" + request_id
        if mutating:
            self.store.record_intent(audit_id, method.upper(), {
                **fields, "execution_mode": "live", "correlation_id": corr,
                "security_id": fields.get("securityId"), "side": fields.get("transactionType"),
                "path": path}, strategy_id=strategy, execution_mode="live")
            self.store.event("INFO", "BROKER_REQUEST_STARTED", request_id=request_id,
                             strategy_id=strategy,
                             method=method, path=path, execution_mode="live", **fields)
        try:
            result = self.client.request(method, path, **kwargs)
        except Exception as exc:
            if mutating:
                self.store.update_order_intent(audit_id, "UNKNOWN", reason=str(exc))
                self.store.event("ERROR", "BROKER_REQUEST_UNKNOWN", request_id=request_id,
                                 strategy_id=strategy,
                                 method=method, path=path, reason=str(exc), **fields)
            raise
        raw = result.get("data", result) if isinstance(result, dict) else result
        if isinstance(raw, list):
            raw = raw[0] if raw else {}
        if isinstance(raw, dict):
            outcome = {k: raw[k] for k in ("orderId", "correlationId", "orderStatus",
                       "filledQty", "tradedQty", "averageTradedPrice", "omsErrorCode", "omsErrorDescription") if k in raw}
            fields.update(outcome)
        order_id = fields.get("orderId")
        changed = bool(order_id and fields != self.observed.get(order_id))
        if mutating or changed:
            self.store.event("INFO", "BROKER_ORDER_OBSERVED", request_id=request_id,
                             strategy_id=strategy,
                             method=method, path=path, execution_mode="live", **fields)
        if order_id:
            self.observed[order_id] = fields
            # Unchanged polls (e.g. _wait_order loops) must not hit SQLite.
            if mutating or changed:
                self.store.update_broker_orders(str(order_id), fields.get("orderStatus", "UNKNOWN"),
                                               fields.get("omsErrorDescription"))
        if mutating:
            self.store.update_order_intent(audit_id, fields.get("orderStatus", "ACKNOWLEDGED"),
                broker_order_id=fields.get("orderId"), reason=fields.get("omsErrorDescription"))
        return result
