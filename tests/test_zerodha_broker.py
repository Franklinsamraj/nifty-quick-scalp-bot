from unittest.mock import Mock

from quick_scalp_live.zerodha_broker import KiteExecutionClient, tag


def client():
    store = Mock()
    store.load_runtime_settings.return_value = {}
    value = KiteExecutionClient("key", "token", "client", store)
    value.kite = Mock()
    value.mapping = {"123": {"exchange": "NFO", "symbol": "TESTCE"}}
    return value


def test_market_order_mapping_and_persistent_correlation():
    value = client()
    value.kite.request.return_value = {"order_id": "456"}
    payload = {"securityId": "123", "orderType": "MARKET", "productType": "INTRADAY",
               "transactionType": "BUY", "quantity": 65, "validity": "DAY", "price": 0,
               "triggerPrice": 0, "correlationId": "QS-long-correlation"}
    assert value.request("POST", "/orders", payload=payload)["orderId"] == "456"
    data = value.kite.request.call_args.kwargs["data"]
    assert data["product"] == "MIS"
    assert data["market_protection"] == -1
    assert len(data["tag"]) == 20
    assert value.references[data["tag"]] == payload["correlationId"]


def test_correlation_recovery_uses_get_only():
    value = client()
    value.references[tag("QS-entry")] = "QS-entry"
    value.kite.request.return_value = [{"order_id": "456", "tag": tag("QS-entry"),
        "status": "COMPLETE", "filled_quantity": 65, "average_price": 100,
        "exchange": "NFO", "tradingsymbol": "TESTCE", "product": "MIS"}]
    result = value.request("GET", "/orders/external/QS-entry")
    assert result["orderStatus"] == "TRADED"
    assert result["securityId"] == "123"
    assert result["correlationId"] == "QS-entry"
    assert value.kite.request.call_args.args == ("GET", "/orders")


def test_pending_stop_maps_to_existing_protection_lifecycle():
    value = client()
    result = value.normalize({"order_id": "456", "status": "TRIGGER PENDING",
        "exchange": "NFO", "tradingsymbol": "TESTCE", "product": "NRML"})
    assert result["orderStatus"] == "PENDING"
    assert result["productType"] == "MARGIN"


def test_positions_supply_shared_risk_and_recovery_fields():
    value = client()
    value.kite.request.return_value = {"net": [{
        "exchange": "NFO", "tradingsymbol": "TESTCE", "product": "MIS",
        "quantity": 65, "average_price": 101.25,
        "realised": 250.0, "unrealised": -75.0}]}
    assert value.positions() == [{
        "securityId": "123", "netQty": 65, "productType": "INTRADAY",
        "buyAvg": 101.25, "realizedProfit": 250.0,
        "unrealizedProfit": -75.0}]
