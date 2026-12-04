"""The pick card's chart: a picked stock's bars, its 3m / 5m / 15m Supertrend and both books' trades."""
import pytest
from fastapi.testclient import TestClient

from quick_scalp_live import screener as S
from quick_scalp_live import screener_st as T
from quick_scalp_live.dashboard import DashboardServer
from quick_scalp_live.store import StateStore
from test_screener_st import DAY, at, m, make_screener, pick


@pytest.fixture
def rebuilt(tmp_path):
    scr, *_ = make_screener(tmp_path, at(DAY, 16, 0))
    scr.store.save_universe(DAY, [{"symbol": "AAA", "rank": 1}, {"symbol": "BBB", "rank": 2}])
    pick(scr.store, "AAA", "CE", at(DAY, 10, 5, 35))
    scr.rebuild(DAY)
    return tmp_path, scr


def test_chart_of_a_picked_stock(rebuilt):
    tmp_path, scr = rebuilt
    out = S.read_chart(tmp_path / "screener.sqlite3", "aaa", day=DAY.isoformat())
    assert out["ok"] and out["available"] and out["symbol"] == "AAA"
    opens = m(DAY, 9, 15)
    assert out["bars"] and all(opens <= b[0] < opens + 375 for b in out["bars"])       # the session only
    assert set(out["st"]) == {"3", "5", "15"}
    # the same Supertrend the engine reads, from the warm-up bars on
    book = T.TrendBook()
    metas, bars = scr.store.sim_data(DAY, {"AAA"})
    book.of(metas["AAA"]["eq_key"]).merge(bars[metas["AAA"]["eq_key"]])
    start, value, trend = out["st"]["5"][-1]
    r = book.reading(metas["AAA"]["eq_key"], 5, start + 5)
    assert r.start == start and round(r.value, 2) == value and r.trend == trend
    trades = scr.store.st_trades(DAY)
    assert [t["entry_at"] for t in out["trades"]["option"]] == [t["entry_at"] for t in trades]
    assert len(out["trades"]["stock"]) == len(scr.store.st_trades(DAY, "stock"))
    sid = str(trades[0]["security_id"])
    assert out["options"][sid]["bars"] and out["options"][sid]["side"] == trades[0]["side"]
    assert out["picks"][0]["direction"] == "CE"


def test_chart_replay_cuts_at_the_minute(rebuilt):
    tmp_path, scr = rebuilt
    first = scr.store.st_trades(DAY)[0]
    exit_hm = first["exit_at"][11:16]
    entry_hm = first["entry_at"][11:16]
    out = S.read_chart(tmp_path / "screener.sqlite3", "AAA", day=DAY.isoformat(), at=entry_hm)
    bound = T.mkey(at(DAY, int(entry_hm[:2]), int(entry_hm[3:]))) + 1
    assert out["bars"][-1][0] < bound
    t = out["trades"]["option"][0]
    assert t["entry_at"] == first["entry_at"] and not t.get("exit_at") and "pnl" not in t and exit_hm > entry_hm


def test_chart_without_bars_and_bad_input(rebuilt, tmp_path):
    path, _ = rebuilt
    out = S.read_chart(path / "screener.sqlite3", "ZZZ", day=DAY.isoformat())
    assert out["ok"] and not out["available"] and "picked stocks" in out["reason"]
    assert not S.read_chart(tmp_path / "missing.sqlite3", "AAA")["available"]
    for bad in ("A;DROP", "", "X" * 40):
        with pytest.raises(ValueError):
            S.read_chart(path / "screener.sqlite3", bad)
    with pytest.raises(ValueError):
        S.read_chart(path / "screener.sqlite3", "AAA", at="9:5")


def test_chart_endpoint(rebuilt):
    tmp_path, _ = rebuilt
    server = DashboardServer("127.0.0.1", 0, "op", "pw", lambda: {}, lambda a, p: {"ok": True},
                             store=StateStore(tmp_path / "quick_scalp_live.sqlite3"))
    client = TestClient(server.app)
    r = client.get(f"/api/screener/chart?symbol=AAA&day={DAY.isoformat()}", auth=("op", "pw"))
    assert r.status_code == 200 and r.json()["available"]
    assert client.get("/api/screener/chart?symbol=A%3BB", auth=("op", "pw")).status_code == 422
    assert client.get("/api/screener/chart?symbol=AAA").status_code == 401
