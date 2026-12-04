from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from quick_scalp_live import clock
from quick_scalp_live.dashboard import DashboardServer
from quick_scalp_live.models import Position
from quick_scalp_live.store import StateStore

IST = ZoneInfo("Asia/Kolkata")
MON = datetime(2026, 11, 16, tzinfo=IST)  # a Monday


def leg(tid, day, hm_in, hm_out, pnl, symbol="NIFTY 23 NOV 25200 CALL", sid="NIFTY_INDEX_CONSENSUS", status="CLOSED"):
    entry = day.replace(hour=hm_in[0], minute=hm_in[1])
    exit_ = day.replace(hour=hm_out[0], minute=hm_out[1]) if hm_out else None
    return dict(trade_id=tid, trading_date=day.date().isoformat(), strategy_id=sid, symbol=symbol, status=status,
                profit_loss=pnl, entry_time=entry.isoformat(), exit_time=exit_.isoformat() if exit_ else None)


def test_slots_cover_the_session():
    assert len(clock.SLOTS) == 13
    assert clock.SLOTS[0] == (555, 585) and clock.SLOTS[-1] == (915, 930)


def test_compute_slots_best_worst_split_and_curve():
    tue = MON + timedelta(days=1)
    rows = [
        leg("a", MON, (9, 20), (9, 50), 1000.0),
        leg("b", tue, (9, 40), (10, 5), -200.0),
        leg("c", MON, (12, 20), (12, 30), -700.0),
        leg("d", MON, (14, 50), (15, 20), -900.0, symbol="SENSEX 19 NOV 81900 PUT", sid="SENSEX_ST13_INDEX_CONSENSUS"),
        leg("e", MON, (8, 59), (9, 16), 50.0),                       # before the open: not on the dial
        leg("f", MON, (10, 0), None, 0.0, status="OPEN"),            # open: not counted
    ]
    out = clock.compute(rows)
    assert out["count"] == {"legs": 5, "days": 2, "open_skipped": 1, "outside": {"legs": 1, "net": 50.0}}
    first = out["slots"][0]
    assert (first["start"], first["end"], first["net"], first["legs"], first["green"]) == ("09:15", "09:45", 800.0, 2, 1)
    assert (first["days"], first["green_days"]) == (2, 1)
    assert out["best"]["start"] == "09:15" and out["worst"]["start"] == "14:45"
    assert out["total"] == -750.0
    # stop entering at 09:30 keeps a (and e, entered before the open): 1050
    assert out["stop_curve"][0] == {"at": "09:30", "net": 1050.0, "legs": 2}
    assert out["stop_curve"][-1]["at"] == "15:30" and out["stop_curve"][-1]["net"] == -750.0
    assert out["stop_best"]["net"] == 1050.0 and out["stop_best"]["vs_total"] == 1800.0
    assert out["split"]["before"]["legs"] + out["split"]["after"]["legs"] == 4
    assert out["heat"][0]["weekday"] == "Mon" and out["heat"][0]["slots"][0] == {"net": 1000.0, "legs": 1}
    assert out["heat"][1]["slots"][0] == {"net": -200.0, "legs": 1}
    # by exit time: a (09:50) and b (10:05) both exit in the 09:45 slot; e exits 09:16
    by_exit = clock.compute(rows, by="exit")
    assert by_exit["slots"][1]["net"] == 800.0 and by_exit["slots"][1]["legs"] == 2 and by_exit["by"] == "exit"
    assert by_exit["slots"][0]["net"] == 50.0
    assert by_exit["count"]["outside"]["legs"] == 0   # e exits 09:16, inside
    sensex = clock.compute(rows, index="SENSEX")
    assert sensex["count"]["legs"] == 1 and sensex["total"] == -900.0
    one = clock.compute(rows, strategy_id="NIFTY_INDEX_CONSENSUS")
    assert one["count"]["legs"] == 4
    assert {s["strategy_id"] for s in one["strategies"]} == {"NIFTY_INDEX_CONSENSUS", "SENSEX_ST13_INDEX_CONSENSUS"}


def test_overnight_and_empty():
    rows = [dict(leg("x", MON, (15, 0), None, 300.0), exit_time=(MON + timedelta(days=1)).replace(hour=9, minute=20).isoformat())]
    out = clock.compute(rows)
    assert out["overnight"] == {"legs": 1, "net": 300.0}
    empty = clock.compute([])
    assert empty["count"]["legs"] == 0 and empty["best"] is None and empty["stop_best"] is None and empty["split"] is None


def test_clock_endpoint(tmp_path):
    store = StateStore(tmp_path / "s.sqlite3")
    now = datetime.now(IST).replace(hour=10, minute=0, second=0, microsecond=0)
    store.record_entry(Position("T1", "CALL", "1", "NIFTY 23 NOV 25200 CALL", 25200, 65, 1, 100.0, 110.0, 95.0, 0.05,
                                now, strategy_id="EXISTING"), "live")
    with store._connect() as db:
        db.execute("UPDATE trades SET status='CLOSED', exit_time=?, exit_price=104, profit_loss=260 WHERE trade_id='T1'",
                   ((now + timedelta(minutes=5)).isoformat(),))
    server = DashboardServer("127.0.0.1", 0, "op", "pw", lambda: {}, lambda a, p: {"ok": True}, store=store)
    client = TestClient(server.app)
    res = client.get("/api/clock?execution_mode=live&days=30", auth=("op", "pw"))
    body = res.json()
    assert res.status_code == 200 and body["ok"] and len(body["slots"]) == 13
    assert body["filters"]["execution_mode"] == "live" and body["filters"]["days"] == "30"
    assert client.get("/api/clock?execution_mode=bogus", auth=("op", "pw")).status_code == 422
    assert client.get("/api/clock?days=-3", auth=("op", "pw")).status_code == 422
    assert client.get("/api/clock?index=BANK", auth=("op", "pw")).status_code == 422
    assert client.get("/api/clock?days=all&index=sensex", auth=("op", "pw")).json()["filters"]["index"] == "SENSEX"
    assert client.get("/clock", auth=("op", "pw")).status_code == 200
    assert client.get("/api/clock").status_code == 401
