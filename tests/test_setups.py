from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from quick_scalp_live import setups
from quick_scalp_live.dashboard import DashboardServer
from quick_scalp_live.store import StateStore

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 11, 19, 16, 0, tzinfo=IST)


def leg(i, sid, days_ago, points, qty=65, mode="live", symbol="NIFTY 24 NOV 25200 CALL", status="CLOSED"):
    at = (NOW - timedelta(days=days_ago)).replace(hour=10, minute=0) + timedelta(minutes=i)
    return dict(trade_id=f"{sid}-{i}", trading_date=at.date().isoformat(), strategy_id=sid, symbol=symbol,
                execution_mode=mode, status=status, entry_time=at.isoformat(),
                exit_time=(at + timedelta(minutes=5)).isoformat(), entry_price=100.0, exit_price=100.0 + points,
                profit_loss=points * qty)


def by_id(out):
    return {s["strategy_id"]: s for s in out["setups"]}


def test_verdicts_points_and_tiles():
    rows = ([leg(i, "GOOD", 30 - i // 2, 6 if i % 4 else -4) for i in range(24)]
            + [leg(i, "BAD", 40 - i // 2, -5 if i % 3 else 3) for i in range(24)]
            + [leg(i, "MIXED", 20, 1 if i % 2 else -0.8, qty=65 if i % 2 else 200) for i in range(24)]
            + [leg(i, "NEW", 1, 10) for i in range(5)])
    out = setups.compute(rows, {}, now=NOW)
    s = by_id(out)
    assert s["GOOD"]["verdict"] == "KEEP" and s["BAD"]["verdict"] == "DROP"
    # points per leg > 0 (+0.1) but rupee profit factor < 1 (bigger size on losers) -> WATCH
    assert s["MIXED"]["per_leg"] == 0.1 and s["MIXED"]["verdict"] == "WATCH"
    assert s["NEW"]["verdict"] is None and s["NEW"]["pf"] == "inf"
    good = s["GOOD"]
    assert good["legs"] == 24 and good["points"] == 18 * 6 - 6 * 4 and good["win_pct"] == 75.0
    assert good["pf"] == round(18 * 6 / (6 * 4), 2)
    assert good["dip_points"] == 4.0
    assert good["sessions"] == 12 and good["books"]["live"]["legs"] == 24
    assert len(good["last10"]) == 10 and good["spark"][-1] == good["pnl"]
    assert out["counts"]["keep"] == 1 and out["counts"]["total"] == 4


def test_form_trend():
    rising = [leg(i, "UP", 40 - i, -2 if i < 30 else 8) for i in range(40)]
    falling = [leg(i, "DOWN", 40 - i, 6 if i < 30 else -6) for i in range(40)]
    flat = [leg(i, "FLAT", 40 - i, 1 if i % 2 else -1) for i in range(40)]
    s = by_id(setups.compute(rising + falling + flat, {}, now=NOW))
    assert s["UP"]["form"]["trend"] == "improving" and s["UP"]["form"]["recent_legs"] == 10
    assert s["DOWN"]["form"]["trend"] == "fading"
    assert s["FLAT"]["form"]["trend"] == "steady"
    assert setups.compute([leg(0, "X", 1, 5)], {}, now=NOW)["setups"][0]["form"] is None


def test_running_archive_meta_and_index():
    rows = ([leg(i, "OLD", 60, 2) for i in range(3)] + [leg(i, "RECENT", 2, 2) for i in range(3)]
            + [leg(i, "SENSEX_ST1_INDEX_CONSENSUS", 2, 3, symbol="SENSEX 20 NOV 81900 PUT") for i in range(2)]
            + [leg(9, "RECENT", 0, 0, status="OPEN")])
    meta = {"RECENT": {"name": "Recent one"}, "OLD": {"name": "Old one"},
            "IDLE_DEP": {"name": "Fresh deployment", "deployment": True, "running": True, "mode": "paper"},
            "GONE": {"name": "Retired", "retired": True}}
    out = setups.compute(rows, meta, now=NOW)
    s = by_id(out)
    assert s["RECENT"]["running"] and not s["RECENT"]["archived"] and s["RECENT"]["name"] == "Recent one"
    assert s["OLD"]["archived"]
    assert s["IDLE_DEP"]["running"] and s["IDLE_DEP"]["legs"] == 0 and s["IDLE_DEP"]["verdict"] is None
    assert "GONE" not in s
    assert out["open_skipped"] == 1
    sensex = by_id(setups.compute(rows, meta, index="SENSEX", now=NOW))
    assert set(sensex) == {"SENSEX_ST1_INDEX_CONSENSUS"}


def test_setups_endpoint(tmp_path):
    store = StateStore(tmp_path / "s.sqlite3")
    now = datetime.now(IST).replace(hour=10, minute=0, second=0, microsecond=0)
    with store._connect() as db:
        for i in range(3):
            at = now + timedelta(minutes=i * 10)
            db.execute("INSERT INTO trades (trade_id,trading_date,execution_mode,side,security_id,symbol,strike,lots,quantity,"
                       "entry_time,entry_price,target_price,hard_stop_price,tick_size,exit_time,exit_price,exit_reason,"
                       "profit_loss,status,strategy_id,product_type,remaining_quantity) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (f"T{i}", now.date().isoformat(), "live", "CALL", "1", "NIFTY 24 NOV 25200 CALL", 25200, 1, 65,
                        at.isoformat(), 100.0, 0, 0, 0.05, (at + timedelta(minutes=5)).isoformat(), 104.0, "x",
                        260.0, "CLOSED", "NIFTY_N25_INDEX_CONSENSUS", "INTRADAY", 0))
    status = {"existing_strategy": {"strategy_id": "EXISTING", "mode": "live", "strategy_name": "Nifty Quick Scalp",
                                    "trade_controls": {"entry_lots": 2}},
              "deployments": [{"strategy_id": "NIFTY_N25_INDEX_CONSENSUS", "mode": "live", "retired": False,
                               "trade_controls": {"exit_rule": "INDEX_ST_3M"},
                               "deployment": {"name": "N2 ladder", "label": "Nifty Supertrend (N2)"}}]}
    server = DashboardServer("127.0.0.1", 0, "op", "pw", lambda: status, lambda a, p: {"ok": True}, store=store)
    client = TestClient(server.app)
    body = client.get("/api/setups?execution_mode=live", auth=("op", "pw")).json()
    s = by_id(body)
    assert body["ok"] and s["NIFTY_N25_INDEX_CONSENSUS"]["name"] == "N2 ladder"
    assert s["NIFTY_N25_INDEX_CONSENSUS"]["points"] == 12.0 and s["NIFTY_N25_INDEX_CONSENSUS"]["running"]
    assert s["NIFTY_N25_INDEX_CONSENSUS"]["controls"] == {"exit_rule": "INDEX_ST_3M"}
    assert "EXISTING" not in s   # a built-in with no legs is not "running" until it trades
    assert client.get("/api/setups?execution_mode=x", auth=("op", "pw")).status_code == 422
    assert client.get("/api/setups?days=0", auth=("op", "pw")).status_code == 422
    assert client.get("/setups", auth=("op", "pw")).status_code == 200
    assert client.get("/api/setups").status_code == 401
