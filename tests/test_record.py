from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from quick_scalp_live.record import compute, exit_reason_group, index_of
from quick_scalp_live.store import StateStore

IST = ZoneInfo("Asia/Kolkata")
D1 = datetime(2026, 11, 17, 9, 30, tzinfo=IST)
D2 = datetime(2026, 11, 18, 10, 15, tzinfo=IST)


def row(n, day, minutes, side, entry, exit_price, qty, pnl, *, hold=10, reason="Retrace Exit",
        index_in=None, index_out=None, highest=None, symbol="NIFTY 23 NOV 25150 CALL", status="CLOSED"):
    entered = day + timedelta(minutes=minutes)
    return dict(trade_id=f"T{n}", trading_date=entered.date().isoformat(), strategy_id="NIFTY_INDEX_CONSENSUS",
                side=side, symbol=symbol, quantity=qty, entry_time=entered.isoformat(),
                exit_time=(entered + timedelta(minutes=hold)).isoformat() if status == "CLOSED" else None,
                entry_price=entry, exit_price=exit_price, profit_loss=pnl if status == "CLOSED" else None,
                status=status, exit_reason=reason, entry_index_price=index_in, exit_index_price=index_out,
                highest_price=highest)


ROWS = [
    row(1, D1, 0, "CALL", 180.0, 190.0, 65, 650.0, index_in=25000, index_out=25020, highest=200.0),
    row(2, D1, 30, "PUT", 120.0, 110.0, 65, -650.0, reason="Nifty 3m close 25177.45 above Supertrend 25152.95 (21,1)",
        index_in=25020, index_out=25040),
    row(3, D1, 90, "CALL", 210.0, 200.0, 130, -1300.0, reason="Nifty 3m close 25212.65 below Supertrend 25240.46 (21,1)"),
    row(4, D2, 0, "PUT", 40.0, 60.0, 65, 1300.0, hold=45, highest=70.0, symbol="SENSEX 19 NOV 81800 PUT"),
    row(5, D2, 60, "CALL", 160.0, 0, 65, 0, status="OPEN"),
]


def test_result_and_session():
    out = compute(ROWS, now=D2 + timedelta(hours=5))
    r = out["result"]
    assert (r["trades"], r["wins"], r["losses"], r["booked"], r["open_legs"]) == (4, 2, 2, 0.0, 1)
    assert r["win_rate"] == 50.0 and r["profit_factor"] == 1.0 and r["expectancy"] == 0.0
    assert (r["avg_win"], r["avg_loss"], r["best"], r["worst"]) == (975.0, -975.0, 1300.0, -1300.0)
    assert r["avg_hold_minutes"] == pytest.approx((10 * 3 + 45) / 4, abs=0.1)
    assert (r["longest_win_run"], r["longest_loss_run"]) == (1, 2)
    s = out["session"]
    assert s["running_days"] == 2 and s["traded_days"] == 2 and s["first_day"] == "2026-11-17"
    assert out["sides"]["ce"]["trades"] == 2 and out["sides"]["pe"]["net"] == 650.0


def test_equity_drawdown_days_and_capital():
    out = compute(ROWS, now=D2 + timedelta(hours=5))
    assert [p["value"] for p in out["equity"]] == [650.0, 0.0, -1300.0, 0.0]
    hl = out["high_low"]
    assert (hl["peak_equity"], hl["trough_equity"], hl["max_drawdown"]) == (650.0, -1300.0, 1950.0)
    assert (hl["best_day"], hl["worst_day"], hl["green_days"], hl["red_days"]) == (1300.0, -1300.0, 1, 1)
    assert (hl["best_intraday_high"], hl["worst_intraday_low"]) == (1300.0, -1300.0)
    day1 = [d for d in out["days"] if d["date"] == "2026-11-17"][0]
    assert (day1["pnl"], day1["high"], day1["low"], day1["gave_back"]) == (-1300.0, 650.0, -1300.0, 1950.0)
    assert out["days"][0]["date"] == "2026-11-18"                          # newest first
    cap = out["capital"]
    # never two trades open at once except trade 5 (still open) after trade 4 closed
    assert cap["peak_deployed"] == 210.0 * 130 and cap["turnover"] == 180*65 + 120*65 + 210*130 + 40*65 + 160*65


def test_how_far_each_trade_ran_uses_the_recorded_high():
    ran = compute(ROWS)["ran"]
    assert (ran["covered"], ran["of"]) == (2, 4)
    assert ran["available"] == (200 - 180) * 65 + (70 - 40) * 65
    assert ran["given_back"] == ran["available"] - (650 + 1300)
    assert [t["label"] for t in ran["trades"]] == ["CE1", "PE1"]


def test_exit_reasons_hours_and_edge():
    out = compute(ROWS)
    reasons = {r["reason"]: r["trades"] for r in out["exit_reasons"]}
    assert reasons == {"Retrace Exit": 2, "Nifty 3m close above Supertrend": 1, "Nifty 3m close below Supertrend": 1}
    assert [h["hour"] for h in out["by_hour"]] == [9, 10, 11]
    bands = {b["band"]: b for b in out["edge"]["bands"]}
    assert set(bands) == {"₹0-50", "₹100-150", "₹150-200", "₹200-300"}
    assert bands["₹150-200"]["capture"] == 0.5            # 10 premium pts / 20 index pts in favour
    assert bands["₹100-150"]["capture"] == 0.5            # PE: -10 pts / -20 pts (index rose against it)
    assert bands["₹150-200"]["prem_per_point"] == 0.5 and bands["₹150-200"]["index_covered"] == 1
    lev = out["edge"]["leverage"]
    assert lev["trades"] == 2
    assert lev["multiplier"] == pytest.approx(((10/180*100) + (10/120*100)) / 2 / ((20/25000*100) + (20/25020*100)) * 2, rel=0.01)
    symbols = {s["symbol"]: s for s in out["edge"]["symbols"]}
    assert symbols["SENSEX"]["net"] == 1300.0 and symbols["NIFTY"]["trades"] == 3


@pytest.mark.parametrize("reason,group", [
    ("Retrace Exit", "Retrace Exit"),
    ("Ladder T1 Target", "Ladder T1 Target"),
    ("Fixed Target Hit; P/L +747.50", "Fixed Target Hit; P/L"),
    ("Sensex 5m close 82059.24 above Supertrend 81890.43 (21,1)", "Sensex 5m close above Supertrend"),
    ("", "Unrecorded"),
])
def test_exit_reason_groups(reason, group):
    assert exit_reason_group(reason) == group


def test_index_of_symbol():
    assert (index_of("NIFTY 23 NOV 25150 CALL"), index_of("SENSEX-81800-PE"), index_of("BANKNIFTY X")) == ("NIFTY", "SENSEX", "BANKNIFTY")


def test_empty_record_is_valid():
    out = compute([])
    assert out["result"]["trades"] == 0 and out["equity"] == [] and out["capital"]["peak_deployed"] == 0


def test_record_endpoint_reads_the_trade_log(tmp_path):
    from fastapi.testclient import TestClient
    from quick_scalp_live.dashboard import DashboardServer
    store = StateStore(tmp_path / "state.sqlite3")
    server = DashboardServer("127.0.0.1", 0, "op", "pw", lambda: {}, lambda *a: {}, store=store)
    client = TestClient(server.app)
    body = client.get("/api/record?execution_mode=live", auth=("op", "pw")).json()
    assert body["ok"] and body["result"]["trades"] == 0 and body["strategies"] == []
    assert client.get("/api/record?execution_mode=nope", auth=("op", "pw")).status_code == 422
    assert client.get("/record", auth=("op", "pw")).status_code == 200


def test_periods_streak_and_costs():
    out = compute(ROWS, now=D2 + timedelta(hours=5))          # Wed 18 Nov 2026
    p = out["periods"]
    assert p["today"]["date"] == "2026-11-18" and p["today"]["net"] == 1300.0 and p["today"]["trades"] == 1
    assert p["today"]["high"] == 1300.0 and p["today"]["kept_pct"] == 100.0
    assert p["this_week"]["net"] == 0.0 and p["this_week"]["trades"] == 4
    assert [d["date"] for d in p["this_week"]["days"]][:3] == ["2026-11-16", "2026-11-17", "2026-11-18"]
    assert p["this_week"]["days"][1]["net"] == -1300.0 and p["last_week"]["trades"] == 0
    assert p["this_month"]["trades"] == 4 and p["last_month"]["trades"] == 0
    assert p["streak"] == {"kind": "W", "count": 1}
    assert p["worst_trade"] == {"pnl": -1300.0, "symbol": "NIFTY 23 NOV 25150 CALL", "date": "2026-11-17"}
    assert p["best_day"] == {"pnl": 1300.0, "date": "2026-11-18"}
    assert p["high_water"]["value"] == 650.0 and p["lowest"]["value"] == -1300.0
    assert [d["date"] for d in p["last30"]] == ["2026-11-17", "2026-11-18"]
    assert 0 < p["costs_per_trade"] < 200 and p["net_after_costs"] == round(0 - p["costs"], 2)
    assert out["avg_day"] == 0.0
