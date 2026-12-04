import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from quick_scalp_live import funnel
from quick_scalp_live.dashboard import DashboardServer
from quick_scalp_live.store import StateStore

IST = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 11, 19, 10, 0, 3, tzinfo=IST)


def intent(cid, at, sid="NIFTY_INDEX_CONSENSUS", side="CALL", status="FILLED", reason=None, mode="live"):
    return dict(correlation_id=cid, created_at=at.isoformat(), strategy_id=sid, execution_mode=mode,
                status=status, outcome_reason=reason, payload_json=json.dumps({"side": side}))


def event(name, at, sid="NIFTY_INDEX_CONSENSUS", **payload):
    return dict(timestamp=at.isoformat(), event=name, strategy_id=sid, payload_json=json.dumps(payload))


def trade(tid, at, pnl, status="CLOSED", sid="NIFTY_INDEX_CONSENSUS"):
    return dict(trade_id=tid, strategy_id=sid, status=status, profit_loss=pnl,
                entry_time=at.isoformat(), exit_time=(at + timedelta(minutes=5)).isoformat())


def test_stages_and_funnel_counts():
    s = timedelta(seconds=1)
    intents = [
        # retry: refused at +3 s, filled at +6 s -> one signal, a green leg
        intent("A0", T0, reason="Broker margin estimate is refreshing; no BUY submitted", status="FAILED"),
        intent("A1", T0 + 3 * s),
        # a red leg, a minute later on the other side
        intent("B", T0 + 60 * s, side="PUT"),
        # an open leg
        intent("C", T0 + 300 * s),
        # refused, never filled
        intent("D", T0 + 600 * s, status="FAILED",
               reason="Insufficient funds: estimated premium Rs.22260.00; available Rs.19227.18."),
        # broker rejected
        intent("E", T0 + 900 * s, status="FAILED",
               reason="RMS:34226111835206:You have insufficient funds. Please add Rs.309.57 to trade."),
    ]
    events = [
        event("ENTRY_BLOCKED_POLICY", T0 + 1200 * s, side="PUT", reason="ENTRY_SAFETY_SNAPSHOT_STALE"),
        # duplicate of intent D: dropped
        event("LIVE_ENTRY_FAILED", T0 + 600 * s + 0.01 * s, side="CALL", error="Insufficient funds: ..."),
    ]
    trades = [trade("A1", T0 + 4 * s, 500.0), trade("B", T0 + 61 * s, -200.0),
              trade("C", T0 + 301 * s, None, status="OPEN")]
    out = funnel.compute(intents, events, trades, execution_mode="live")
    t = out["totals"]
    assert (t["signals"], t["legs"], t["green"], t["red"], t["open"]) == (6, 3, 1, 1, 1)
    assert (t["blocked"], t["refused"], t["unfilled"]) == (1, 1, 1)
    assert t["legs_pnl"] == 300.0
    assert [f["count"] for f in out["funnel"]] == [6, 5, 4, 3, 2, 1]
    assert out["tiles"]["retried"] == {"signals": 1, "filled": 1}
    assert out["rescued"] == [{"label": "Margin estimate refreshing", "count": 1}]
    # first attempt -> entry: 4 s, 1 s, 1 s
    assert out["tiles"]["fill_seconds"]["median"] == 1.0
    labels = {(l["stage"], l["label"]) for l in out["leaks"]}
    assert labels == {("refused", "Not enough funds (bot check)"), ("unfilled", "Broker: insufficient funds"),
                      ("blocked", "Safety snapshot stale")}
    desk = out["desks"][0]
    assert desk["signals"] == 6 and desk["legs"] == 3 and desk["pnl"] == 300.0


def test_grouping_window_and_new_signal_after_fill():
    s = timedelta(seconds=1)
    intents = [intent("A", T0), intent("B", T0 + 5 * s),  # filled, then a new attempt -> 2 signals
               intent("C", T0 + 100 * s, status="FAILED", reason="Broker margin estimate is refreshing; no BUY submitted"),
               intent("D", T0 + 100 * s + funnel.GROUP_SECONDS * s + s, status="FAILED",
                      reason="Broker margin estimate is refreshing; no BUY submitted")]
    trades = [trade("A", T0, 10.0), trade("B", T0 + 5 * s, 10.0)]
    out = funnel.compute(intents, [], trades)
    assert out["totals"]["signals"] == 4
    assert out["totals"]["refused"] == 2


def test_mode_and_strategy_filters_and_event_mode_inference():
    s = timedelta(seconds=1)
    intents = [intent("P", T0, sid="NIFTY_QS1_EXISTING", mode="paper"), intent("L", T0, sid="EXISTING")]
    events = [event("ENTRY_BLOCKED_POLICY", T0 + 200 * s, sid="NIFTY_QS1_EXISTING", side="PUT",
                    reason="FEED_RECOVERY_OR_STALE_DATA"),
              event("PREMIUM_STRIKE_ENTRY_SKIPPED", T0, sid="SENSEX_ST12_INDEX_CONSENSUS", side="PUT")]
    trades = [trade("P", T0, 5.0, sid="NIFTY_QS1_EXISTING"), trade("L", T0, 5.0, sid="EXISTING")]
    paper = funnel.compute(intents, events, trades, execution_mode="paper")
    assert paper["totals"]["signals"] == 2 and paper["totals"]["blocked"] == 1
    live = funnel.compute(intents, events, trades, execution_mode="live",
                          current_modes={"SENSEX_ST12_INDEX_CONSENSUS": "live"})
    assert live["totals"]["signals"] == 2
    assert {d["strategy_id"] for d in live["desks"]} == {"EXISTING", "SENSEX_ST12_INDEX_CONSENSUS"}
    only = funnel.compute(intents, events, trades, execution_mode="live", strategy_id="EXISTING")
    assert only["totals"]["signals"] == 1
    assert {s["strategy_id"] for s in only["strategies"]} == {"EXISTING", "SENSEX_ST12_INDEX_CONSENSUS"}


def test_leak_labels():
    assert funnel.leak_label("ENTRY_SAFETY_SNAPSHOT_STALE") == "Safety snapshot stale"
    assert funnel.leak_label("Broker margin estimate unavailable: Dhan POST /margincalculator returned 400") == \
        "Margin estimate unavailable"
    assert funnel.leak_label("security 64473 (MARGIN) has 130 Dhan quantity versus 0 tracked bot quantity") == \
        "Broker quantity mismatch"
    assert funnel.leak_label("SOME_NEW_CODE") == "Some new code"
    assert funnel.leak_label("Order 12345 failed at Rs.100.5") == "Order # failed at #"
    assert funnel.leak_label("") == "No reason recorded"


def test_sent_failures_count_as_unfilled():
    out = funnel.compute([intent("X", T0, status="FAILED", reason="order did not fill completely (0/65): TRADE CONFIRMED")],
                         [], [])
    assert out["totals"]["unfilled"] == 1 and out["leaks"][0]["label"] == "Partial fill"


def test_funnel_endpoint(tmp_path):
    store = StateStore(tmp_path / "s.sqlite3")
    today = datetime.now(IST).replace(microsecond=0)
    with store._connect() as db:
        db.execute("INSERT INTO order_intents (correlation_id,created_at,role,payload_json,strategy_id,execution_mode,status,outcome_reason)"
                   " VALUES (?,?,?,?,?,?,?,?)", ("Z1", today.isoformat(), "ENTRY", '{"side":"CALL"}', "EXISTING", "live",
                                                 "FAILED", "Broker margin estimate is refreshing; no BUY submitted"))
        db.execute("INSERT INTO order_intents (correlation_id,created_at,role,payload_json,strategy_id,execution_mode,status,outcome_reason)"
                   " VALUES (?,?,?,?,?,?,?,?)", ("OLD", (today - timedelta(days=30)).isoformat(), "ENTRY", '{"side":"CALL"}',
                                                 "EXISTING", "live", "FAILED", "x"))
        db.execute("INSERT INTO events (timestamp,level,event,payload_json,strategy_id) VALUES (?,?,?,?,?)",
                   (today.isoformat(), "INFO", "ENTRY_BLOCKED_POLICY", '{"side":"PUT","reason":"ENTRY_SAFETY_SNAPSHOT_STALE"}', "EXISTING"))
    server = DashboardServer("127.0.0.1", 0, "op", "pw", lambda: {"existing_strategy": {"strategy_id": "EXISTING", "mode": "live"}},
                             lambda a, p: {"ok": True}, store=store)
    client = TestClient(server.app)
    res = client.get("/api/funnel?execution_mode=live", auth=("op", "pw"))
    body = res.json()
    assert res.status_code == 200 and body["ok"]
    assert body["totals"]["signals"] == 2 and body["totals"]["refused"] == 1 and body["totals"]["blocked"] == 1
    assert body["range"]["first_day"] == (today - timedelta(days=30)).date().isoformat()
    assert client.get("/api/funnel?start=2026-11-20&end=2026-11-01", auth=("op", "pw")).status_code == 422
    assert client.get("/api/funnel?start=bad", auth=("op", "pw")).status_code == 422
    assert client.get("/funnel", auth=("op", "pw")).status_code == 200
    assert client.get("/api/funnel").status_code == 401
