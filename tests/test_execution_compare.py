from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from quick_scalp_live.execution_compare import Comparison, Journal, report_rows, validate_contract


CONTRACT = {"dhan_security_id": "1", "dhan_exchange": "NSE_FNO",
            "kite_symbol": "TESTCE", "kite_exchange": "NFO", "lot_size": 65, "tick_size": .05}


def test_invalid_exchange_mapping():
    with pytest.raises(ValueError):
        validate_contract({**CONTRACT, "kite_exchange": "BFO"})


def test_partial_ioc_and_adverse_slippage(tmp_path):
    dhan, kite = Mock(client_id="client"), Mock()
    dhan.request.side_effect = [{"orderId": "123"}, {"orderStatus": "CANCELLED", "filledQty": 10, "averageTradedPrice": 101}]
    journal = Journal(tmp_path / "events.db")
    comparison = Comparison(dhan, kite, journal)
    result = comparison.order("pair", "dhan", CONTRACT, "BUY", 65,
                              {"ask": 100, "bid": 99}, 1, "unique")
    assert result["filled"] == 10
    assert result["slippage_points"] == 1
    payload = dhan.request.call_args_list[0].kwargs
    assert payload["retry_safe"] is False
    assert payload["payload"]["validity"] == "IOC"
    assert journal.events("pair")[-1]["event"] == "result"


def test_timeout_does_not_resubmit(tmp_path):
    dhan, kite = Mock(client_id="client"), Mock()
    kite.request.side_effect = TimeoutError()
    comparison = Comparison(dhan, kite, Journal(tmp_path / "events.db"))
    result = comparison.order("pair", "kite", CONTRACT, "BUY", 65,
                              {"ask": 100, "bid": 99}, 1, "unique")
    assert result["status"] == "UNCERTAIN"
    assert kite.request.call_count == 1


def test_recovery_observes_existing_order_without_post(tmp_path):
    dhan, kite = Mock(), Mock()
    journal = Journal(tmp_path / "events.db")
    journal.write("pair", "kite", "intent", {"tag": "unique", "side": "SELL", "quote": {"bid": 99}})
    kite.request.side_effect = [[{"tag": "unique", "order_id": "123"}],
                                [{"status": "COMPLETE", "filled_quantity": 65, "average_price": 98}]]
    Comparison(dhan, kite, journal).recover("pair")
    assert all(call.args[0] == "GET" for call in kite.request.call_args_list)
    assert journal.events("pair")[-1]["data"]["slippage_points"] == 1


def test_stale_quote_rejected(tmp_path):
    dhan = Mock()
    dhan.request.return_value = {"data": {"NSE_FNO": {"1": {"last_trade_time": "01/01/2020 09:15:00",
        "depth": {"buy": [{"price": 99, "quantity": 65}], "sell": [{"price": 100, "quantity": 65}]}, "last_price": 100}}}}
    with pytest.raises(ValueError, match="stale"):
        Comparison(dhan, Mock(), Journal(tmp_path / "events.db")).quote(CONTRACT)


def test_quotes_only_use_dhan_with_personal_kite(tmp_path):
    from zoneinfo import ZoneInfo
    dhan, kite = Mock(), Mock()
    stamp = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%d/%m/%Y %H:%M:%S")
    dhan.request.return_value = {"data": {"NSE_FNO": {"1": {"last_trade_time": stamp,
        "depth": {"buy": [{"price": 99, "quantity": 65}], "sell": [{"price": 100, "quantity": 65}]}, "last_price": 100}}}}
    result = Comparison(dhan, kite, Journal(tmp_path / "events.db")).quote(CONTRACT)
    assert result["source"] == "dhan"
    assert result["bid"] == 99
    assert result["ask"] == 100
    kite.request.assert_not_called()
    assert dhan.request.call_args.kwargs["payload"] == {"NSE_FNO": [1]}


def test_zerodha_data_selection_does_not_request_dhan_data(tmp_path):
    from zoneinfo import ZoneInfo
    dhan, kite = Mock(), Mock()
    stamp = datetime.now(ZoneInfo("Asia/Kolkata")).isoformat()
    kite.request.return_value = {"NFO:TESTCE": {"timestamp": stamp,
        "depth": {"buy": [{"price": 99, "quantity": 65}], "sell": [{"price": 100, "quantity": 65}]}, "last_price": 100}}
    quote = Comparison(dhan, kite, Journal(tmp_path / "events.db"), data_source="zerodha").quote(CONTRACT)
    assert quote["source"] == "zerodha"
    assert quote["timestamp_kind"] == "quote_timestamp"
    dhan.request.assert_not_called()
    assert kite.request.call_args.args == ("GET", "/quote")


def test_report_deduplicates_recovery_and_preserves_ack(tmp_path):
    journal = Journal(tmp_path / "events.db")
    journal.write("pair", "kite", "ack", {"tag": "tag", "ack_ms": 12, "sent_at": "utc"})
    for price in (100, 101):
        journal.write("pair", "kite", "result", {"tag": "tag", "average": price})
    rows = report_rows(journal.events())
    assert len(rows) == 1
    assert rows[0]["average"] == 101
    assert rows[0]["ack_ms"] == 12
