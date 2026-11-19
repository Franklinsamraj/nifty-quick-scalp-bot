from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from quick_scalp_live import rulebook
from quick_scalp_live.dashboard import DashboardServer
from quick_scalp_live.store import StateStore

IST = ZoneInfo("Asia/Kolkata")
MON = datetime(2026, 11, 16, tzinfo=IST)   # Monday; NIFTY 17 NOV expires Tuesday


def leg(tid, day, hm_in, minutes, pnl, sid="NIFTY_INDEX_CONSENSUS", symbol="NIFTY 24 NOV 25200 CALL",
        mode="live", entry=100.0, high=None, qty=65):
    start = day.replace(hour=hm_in[0], minute=hm_in[1])
    return dict(trade_id=tid, trading_date=day.date().isoformat(), strategy_id=sid, symbol=symbol, status="CLOSED",
                execution_mode=mode, profit_loss=pnl, entry_time=start.isoformat(),
                exit_time=(start + timedelta(minutes=minutes)).isoformat(), entry_price=entry,
                highest_price=high, quantity=qty)


def run(rows, **raw):
    return rulebook.compute(rows, rulebook.parse_rules({k: str(v) for k, v in raw.items()}))


ROWS = [
    leg("a", MON, (9, 20), 10, 500.0),
    leg("b", MON, (9, 40), 10, -300.0),
    leg("c", MON, (10, 0), 10, -400.0),
    leg("d", MON, (10, 20), 10, -500.0),
    leg("e", MON, (13, 45), 10, 900.0),
    leg("f", MON + timedelta(days=1), (9, 30), 10, -200.0, symbol="NIFTY 17 NOV 25200 PUT"),   # expiry day
    leg("g", MON + timedelta(days=1), (14, 30), 10, 100.0, sid="SENSEX_ST13_INDEX_CONSENSUS",
        symbol="SENSEX 20 NOV 81900 CALL"),
]


def test_as_traded_is_unchanged():
    out = run(ROWS)
    assert out["active"] is False and out["change"] == 0
    assert out["traded"] == out["rulebook"]
    assert out["count"]["legs"] == 7 and out["count"]["skipped"] == 0 and out["count"]["days"] == 2
    assert out["curve"][-1] == {"date": "2026-11-17", "traded": 100.0, "rule": 100.0}


def test_time_weekday_desk_and_expiry_filters():
    assert run(ROWS, stop_from="13:30")["rulebook"]["pnl"] == -900.0            # drops e and g
    assert run(ROWS, start_after="09:35")["rulebook"]["legs"] == 5              # drops a and f
    assert run(ROWS, skip_weekdays="1")["rulebook"]["legs"] == 5                # Tuesday
    assert run(ROWS, desks="SENSEX_ST13_INDEX_CONSENSUS")["rulebook"]["legs"] == 1
    assert rulebook.compute(ROWS, rulebook.parse_rules({"desks": ""}))["rulebook"]["legs"] == 0
    out = run(ROWS, skip_expiry=1)
    assert out["rulebook"]["legs"] == 6 and out["count"]["skipped"] == 1        # only f expires that day


def test_day_rules_in_exit_order():
    # max 2 legs: a, b on Monday; f, g on Tuesday
    assert run(ROWS, max_legs=2)["rulebook"]["pnl"] == 500 - 300 - 200 + 100
    # day stop at -200 booked: a(+500) b(-300) c(-400) -> -200 after c exits 10:10, so d and e are skipped;
    # Tuesday: f books -200, so g (14:30) is skipped too
    out = run(ROWS, day_stop=200)
    assert out["rulebook"]["legs"] == 4 and out["rulebook"]["pnl"] == 500 - 300 - 400 - 200
    # day target 400: after a (+500, exits 09:30) no more Monday entries
    assert run(ROWS, day_target=400)["rulebook"]["pnl"] == 500 - 200 + 100
    # tilt after 2 losses in a row: b, c lose -> d and e skipped
    assert run(ROWS, tilt=2)["rulebook"]["legs"] == 5
    # cool-down 15 min after a loss: c enters 10:00, 10 min after b's 09:50 exit -> skipped; d at 10:20 is 30 min after
    # b; c skipped means d is kept
    out = run(ROWS, cooldown=15)
    kept = out["rulebook"]["legs"]
    assert kept == 6


def test_open_leg_at_a_stop_is_kept_as_it_closed():
    rows = [leg("x", MON, (9, 20), 60, -1000.0), leg("y", MON, (9, 30), 5, -100.0), leg("z", MON, (10, 30), 5, 50.0)]
    out = run(rows, day_stop=500)
    # y entered while x was still open (booked 0) -> kept; z entered after x closed at -1000 -> skipped
    assert out["rulebook"]["legs"] == 2 and out["rulebook"]["pnl"] == -1100.0


def test_leg_cap_uses_recorded_high():
    rows = [leg("p", MON, (9, 20), 10, 200.0, entry=100.0, high=120.0, qty=65),    # peak 1300
            leg("q", MON, (9, 40), 10, -50.0, entry=100.0, high=None)]
    out = run(rows, leg_cap=1000)
    assert out["rulebook"]["pnl"] == 950.0 and out["count"]["capped"] == 1 and out["count"]["no_peak"] == 1


def test_books_are_separate_and_alone_replay():
    rows = [leg("l1", MON, (9, 20), 5, -600.0), leg("p1", MON, (9, 30), 5, 300.0, mode="paper"),
            leg("l2", MON, (9, 40), 5, 700.0), leg("s1", MON, (9, 45), 5, 50.0, sid="SENSEX_ST13_INDEX_CONSENSUS")]
    whole = run(rows, day_stop=500)
    # the live day stop (-600 after l1) blocks l2 and s1 but not the paper leg
    assert whole["rulebook"]["legs"] == 2
    alone = rulebook.compute(rows, rulebook.parse_rules({"day_stop": "500"}), replay="alone")
    by = {(s["strategy_id"], s["mode"]): s for s in alone["settings"]}
    assert by[("SENSEX_ST13_INDEX_CONSENSUS", "live")]["kept"] == 1          # alone, Sensex has its own day
    assert by[("NIFTY_INDEX_CONSENSUS", "live")]["kept"] == 1
    assert by[("NIFTY_INDEX_CONSENSUS", "paper")]["kept"] == 1
    assert all(s["enough"] is False for s in alone["settings"])              # under 20 legs: no verdict


def test_verdict_with_enough_legs():
    rows = []
    for d in range(10):
        day = MON + timedelta(days=d)
        rows.append(leg(f"m{d}", day, (9, 20), 5, 300.0))
        rows.append(leg(f"n{d}", day, (14, 30), 5, -500.0 if d % 3 else 100.0))
        rows.append(leg(f"o{d}", day, (14, 45), 5, -100.0))
    out = run(rows, stop_from="14:00")
    assert out["verdict"]["enough"] and out["verdict"]["day_test"] >= 90 and out["verdict"]["halves"] == ["✓", "✓"]
    assert out["change"] > 0


@pytest.mark.parametrize("raw", [{"stop_from": "25:00"}, {"max_legs": "-1"}, {"day_stop": "abc"},
                                 {"skip_weekdays": "9"}, {"start_after": "14:00", "stop_from": "10:00"}])
def test_bad_rules(raw):
    with pytest.raises(ValueError):
        rulebook.parse_rules(raw)


def test_rulebook_endpoint(tmp_path):
    store = StateStore(tmp_path / "s.sqlite3")
    now = datetime.now(IST).replace(hour=10, minute=0, second=0, microsecond=0)
    with store._connect() as db:
        for i, (hm, pnl) in enumerate(((9, 300.0), (13, -200.0))):
            at = now.replace(hour=hm, minute=30)
            db.execute("INSERT INTO trades (trade_id,trading_date,execution_mode,side,security_id,symbol,strike,lots,quantity,"
                       "entry_time,entry_price,target_price,hard_stop_price,tick_size,exit_time,exit_price,exit_reason,"
                       "profit_loss,status,strategy_id,product_type,remaining_quantity) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (f"T{i}", now.date().isoformat(), "live", "CALL", "1", "NIFTY 24 NOV 25200 CALL", 25200, 1, 65,
                        at.isoformat(), 100.0, 0, 0, 0.05, (at + timedelta(minutes=5)).isoformat(), 104.0, "x",
                        pnl, "CLOSED", "EXISTING", "INTRADAY", 0))
    server = DashboardServer("127.0.0.1", 0, "op", "pw", lambda: {}, lambda a, p: {"ok": True}, store=store)
    client = TestClient(server.app)
    body = client.get("/api/rulebook?execution_mode=live&stop_from=12:00", auth=("op", "pw")).json()
    assert body["ok"] and body["traded"]["pnl"] == 100.0 and body["rulebook"]["pnl"] == 300.0
    assert body["rules"]["stop_from"] == 720
    assert client.get("/api/rulebook?stop_from=99:99", auth=("op", "pw")).status_code == 422
    assert client.get("/api/rulebook?execution_mode=x", auth=("op", "pw")).status_code == 422
    assert client.get("/rulebook", auth=("op", "pw")).status_code == 200
    assert client.get("/api/rulebook").status_code == 401
