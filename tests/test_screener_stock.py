"""The screener strategy traded in the stock itself: intraday long on a CE signal, short on a PE signal."""
import pytest

from quick_scalp_live import screener_st as T
from test_screener_st import DAY, PREV, m

LADDER = [{"strike": float(k), "CE": {"security_id": f"C{k}", "lot": 500, "display": f"X {k} CE"},
           "PE": {"security_id": f"P{k}", "lot": 500, "display": f"X {k} PE"}} for k in range(940, 1080, 10)]
SIDS = [r[s]["security_id"] for r in LADDER for s in ("CE", "PE")]


def book(direction=1, eq="EQ:1"):
    """Two sessions of a steady move: up (CE green, PE red) or down (the reverse)."""
    b = T.TrendBook()
    i = 0
    for d in (PREV, DAY):
        for k in range(375):
            minute = m(d, 9, 15) + k
            c = 1000 + direction * 0.05 * i
            b.of(eq).append(minute, c - 0.05 * direction, c + 0.2, c - 0.2, c)
            for sid in SIDS:
                up = sid.startswith("C") == (direction > 0)
                o = 50 + 0.02 * i if up else 50 - 0.02 * i
                b.of(f"FNO:{sid}").append(minute, o, o + 0.05, o - 0.05, o)
            i += 1
    return b


def run(cfg, b, side="CE", symbols=("X",)):
    trackers = [T.StockSt(s, "EQ:1", LADDER, 500, T.ExitConfig.from_dict(cfg)) for s in symbols]
    picks = {s: {side: m(DAY, 9, 20)} for s in symbols}
    _, trades, skipped = T.replay_day(DAY, trackers, b, picks=picks, picked_now=lambda s, a: {side}, keep_frames=False)
    return sorted(trades, key=lambda t: (t["entry_at"], t["symbol"])), skipped


STOCK = {"instrument": "stock", "size_mode": "risk", "risk_pct": 1, "capital": 200000, "max_open": 0,
         "stop_tf": "5", "reward_r": 2, "leverage": 5, "partial_pct": 100}


def test_long_on_a_ce_signal_sized_by_risk_to_the_5m_supertrend():
    b = book(+1)
    trades, _ = run(dict(STOCK, risk_pct=0.1), b)        # small enough that the margin fits
    t = trades[0]
    entry_min = m(DAY, 9, 30)
    st5 = b.reading("EQ:1", 5, entry_min).value
    dist = t["entry"] - st5
    assert t["instrument"] == "stock" and t["sign"] == 1 and t["entry"] == b.fill_price("EQ:1", entry_min)
    assert t["stop_px"] == round(st5, 2) and dist > 0
    assert t["qty"] == int(200000 * 0.001 // dist) and "cut to" not in t["signal"]
    assert t["target_px"] == round(t["entry"] + 2 * dist, 2)
    assert t["capital"] == round(t["entry"] * t["qty"] / 5, 2) and t["exposure"] == round(t["entry"] * t["qty"], 2)
    assert t["entry_info"]["risk_rs"] == pytest.approx(dist * t["qty"], abs=0.01) and t["entry_info"]["risk_rs"] <= 200
    assert t["reason"].startswith("target") and t["r_multiple"] == pytest.approx(2, abs=0.05) and t["pnl"] > 0
    assert t["charges"] == round(T.equity_intraday_costs(t["entry"], t["exit"], t["qty"], 1), 2)


def test_short_on_a_pe_signal_gains_as_the_stock_falls():
    trades, _ = run(STOCK, book(-1), side="PE")
    t = trades[0]
    assert t["sign"] == -1 and t["stop_px"] > t["entry"] and t["target_px"] < t["entry"]
    assert t["pts"] > 0 and t["pnl"] > 0 and t["max_pts"] >= t["pts"]
    assert t["display"] == "X SHORT"


def test_stop_on_the_supertrend_loses_about_one_r():
    b = book(+1)
    start, last = m(DAY, 9, 30), b.of("EQ:1").bar(m(DAY, 9, 29))[3]     # a steady slide after the entry
    b.of("EQ:1").merge([(start + k, last - 0.1 * k, last - 0.1 * k + 0.05, last - 0.1 * (k + 1), last - 0.1 * (k + 1))
                        for k in range(60)])
    trades, _ = run(dict(STOCK, reward_r=0, risk_pct=0.1), b)
    t = trades[0]
    assert t["reason"].startswith("stop") and t["pnl"] < 0 and -1.6 < t["r_multiple"] <= -0.9


def test_fixed_rupees_per_trade_and_the_margin_cut():
    b = book(+1)
    trades, _ = run(dict(STOCK, size_mode="fixed", per_trade_capital=150000, leverage=1, capital=100000), b)
    t = trades[0]
    assert t["qty"] == int(100000 // t["entry"])                 # cut from 150,000 to what 100,000 can hold
    assert "cut to" in t["signal"]
    trades, skipped = run(dict(STOCK, size_mode="fixed", per_trade_capital=150000, leverage=1, capital=100000), b,
                          symbols=("A", "B"))
    assert skipped and skipped[0]["why"].startswith("needs ")      # B waits until A frees the capital
    assert trades[0]["symbol"] != trades[1]["symbol"] and trades[1]["entry_at"] >= trades[0]["exit_at"]


def test_first_alignment_only_takes_one_trade_a_stock():
    b = book(+1)
    many, _ = run(dict(STOCK, reward_r=0.5, reenter="signal"), b)
    one, _ = run(dict(STOCK, reward_r=0.5, reenter="first"), b)
    assert len(many) > 1 and len(one) == 1


def test_stock_settings_are_validated_and_option_units_dropped():
    with pytest.raises(ValueError):
        T.ExitConfig.from_dict({"instrument": "stock", "size_mode": "risk", "risk_pct": 1, "max_open": 2})   # no capital
    with pytest.raises(ValueError):
        T.ExitConfig.from_dict(dict(STOCK, leverage=6))
    with pytest.raises(ValueError):
        T.ExitConfig.from_dict(dict(STOCK, stop_tf="15"))
    with pytest.raises(ValueError):
        T.ExitConfig.from_dict(dict(STOCK, size_mode="fixed", per_trade_capital=0))
    cfg = T.ExitConfig.from_dict(dict(STOCK, target_kind="pct", target=10, stop_kind="pct", stop=20))
    assert cfg.target_kind == cfg.stop_kind == "off"


def test_equity_intraday_charges():
    # long 100 shares 1,000 -> 1,010: brokerage 20 + 20, STT on the 101,000 sell, stamp on the buy
    c = T.equity_intraday_costs(1000, 1010, 100, 1)
    assert c == pytest.approx(40 + 25.25 + 3 + 201000 * 0.0000297 + 0.201 + 0.18 * (40 + 201000 * 0.0000297 + 0.201), abs=0.01)
    assert T.equity_intraday_costs(1010, 1000, 100, -1) == pytest.approx(c, abs=0.01)   # the same two orders, short


def test_an_open_stock_trade_survives_a_restart():
    trades, _ = run(dict(STOCK, reward_r=0, trail=False), book(+1))
    open_trade = dict(trades[0], exit_at=None, open_lots=trades[0]["qty"], fills=[])
    tracker = T.StockSt("X", "EQ:1", LADDER, 500)
    tracker.restore(open_trade)
    p = tracker.position
    assert p.kind == "stock" and p.sign == 1 and p.leverage == 5 and p.margin == pytest.approx(trades[0]["capital"], abs=0.01)


# ---------------------------------------------------------------- two paper books side by side
from fastapi.testclient import TestClient  # noqa: E402

from quick_scalp_live import screener as S  # noqa: E402
from quick_scalp_live.dashboard import DashboardServer  # noqa: E402
from quick_scalp_live.store import StateStore  # noqa: E402
from test_screener_st import at, make_screener, pick  # noqa: E402


def test_live_step_runs_the_options_and_the_stock_books_side_by_side(tmp_path):
    scr, clock, mono, feed = make_screener(tmp_path, at(DAY, 8, 40))
    pick(scr.store, "AAA", "CE", at(DAY, 9, 40, 35))
    scr.tick()
    clock["now"] = at(DAY, 15, 40)
    while scr.warm_queue:
        mono["t"] += 2
        scr.tick()
    scr.ltp.update({"FNO:1120": 5.9, "FNO:1121": 7.1, "FNO:2120": 5.9, "FNO:2121": 7.1, "EQ:1": 99.05, "EQ:2": 99.05})
    scr.st_step(at(DAY, 9, 45, 3), at(DAY, 9, 45))
    option = scr.store.open_st_trades(DAY)
    stock = scr.store.open_st_trades(DAY, "stock")
    assert len(option) == 1 and option[0]["instrument"] == "option"
    assert len(stock) == 1 and stock[0]["instrument"] == "stock" and stock[0]["sign"] == 1
    assert stock[0]["entry"] == 99.05 and stock[0]["leverage"] == 4.0 and stock[0]["stop_px"] < 99.05
    data = S.read_screener(tmp_path / "screener.sqlite3")
    assert len(data["st"]["trades"]) == 1 and data["st"]["trades"][0]["instrument"] == "option"
    assert data["st"]["stock"]["summary"]["open"] == 1 and data["st"]["stock"]["trades"][0]["mark"] is not None
    assert data["status"]["st"]["stock"]["config"]["instrument"] == "stock"
    again, *_ = make_screener(tmp_path, at(DAY, 10, 0))               # a restart restores both books
    again.tick()
    assert again.trackers["AAA"].position.kind == "option"
    assert again.stock_trackers["AAA"].position.kind == "stock"


def test_rebuild_fills_both_books(tmp_path):
    scr, *_ = make_screener(tmp_path, at(DAY, 16, 0))
    scr.store.save_universe(DAY, [{"symbol": "AAA", "rank": 1}, {"symbol": "BBB", "rank": 2}])
    pick(scr.store, "AAA", "CE", at(DAY, 10, 5, 35))
    result = scr.rebuild(DAY)
    assert result["trades"] == 1 and result["stock"]["trades"] >= 1
    data = S.read_screener(tmp_path / "screener.sqlite3", day="2026-11-20")
    assert data["st"]["trades"][0]["instrument"] == "option"
    assert all(t["instrument"] == "stock" for t in data["st"]["stock"]["trades"])


def test_each_book_keeps_its_own_settings(tmp_path):
    server = DashboardServer("127.0.0.1", 0, "op", "pw", lambda: {}, lambda a, p: {"ok": True},
                             store=StateStore(tmp_path / "quick_scalp_live.sqlite3"))
    client = TestClient(server.app)
    hdr, auth = {"X-Requested-With": "quick-scalp-dashboard"}, ("op", "pw")
    stock = client.get("/api/screener/st-config?book=stock", auth=auth).json()["config"]
    assert stock["instrument"] == "stock" and stock["stop_tf"] == "3" and stock["leverage"] == 4.0   # the defaults
    r = client.put("/api/screener/st-config?book=stock", json={"config": dict(stock, risk_pct=0.5, leverage=5)},
                   auth=auth, headers=hdr)
    assert r.status_code == 200 and r.json()["config"]["risk_pct"] == 0.5
    r = client.put("/api/screener/st-config", json={"config": {"lots": 2, "max_open": 3, "instrument": "stock"}},
                   auth=auth, headers=hdr)
    assert r.status_code == 200 and r.json()["config"]["instrument"] == "option"       # the options book stays options
    assert client.get("/api/screener/st-config?book=stock", auth=auth).json()["config"]["leverage"] == 5.0
    assert client.get("/api/screener/st-config", auth=auth).json()["config"]["lots"] == 2
    assert client.get("/api/screener/st-config?book=futures", auth=auth).status_code == 422


def test_backfill_replays_a_past_day_of_the_stock_book_from_saved_bars(tmp_path):
    scr, *_ = make_screener(tmp_path, at(DAY, 16, 0))
    scr.store.save_universe(DAY, [{"symbol": "AAA", "rank": 1}, {"symbol": "BBB", "rank": 2}])
    pick(scr.store, "AAA", "CE", at(DAY, 10, 5, 35))
    scr.rebuild(DAY)
    options_before = scr.store.st_trades(DAY)
    with scr.store._db() as db:                         # a day from before the stock book existed
        db.execute("DELETE FROM st_stock_trades")
    out = S.backfill_stock_book(scr.store, DAY, S.load_st_config(tmp_path / "none.json", "stock"))
    assert out["trades"] >= 1 and out["picks"] == 1 and out["missing"] == []
    data = S.read_screener(tmp_path / "screener.sqlite3", day="2026-11-20")
    assert data["st"]["stock"]["source"] == "simulated"
    assert all(t["instrument"] == "stock" for t in data["st"]["stock"]["trades"])
    assert scr.store.st_trades(DAY) == options_before   # the options book is untouched
    again = S.backfill_stock_book(scr.store, DAY, S.load_st_config(tmp_path / "none.json", "stock"))
    assert again["trades"] == out["trades"] and len(scr.store.st_trades(DAY, "stock")) == len(data["st"]["stock"]["trades"])


def test_fixed_margin_per_trade_uses_the_leverage():
    # deploy Rs10,000 a trade at 4x: a Rs40,000 position
    trades, _ = run(dict(STOCK, size_mode="fixed", per_trade_capital=10000, leverage=4), book(+1))
    t = trades[0]
    assert t["qty"] == int(10000 * 4 // t["entry"])
    assert t["capital"] == pytest.approx(t["qty"] * t["entry"] / 4, abs=0.01) and t["capital"] <= 10000


def test_a_share_of_the_free_capital_per_trade():
    # 25% of Rs2,00,000 = Rs50,000 margin for the first trade, 25% of what is left for the next
    trades, _ = run(dict(STOCK, size_mode="pct", alloc_pct=25, leverage=4, reward_r=0, trail=False), book(+1),
                    symbols=("A", "B"))
    first, second = trades[0], trades[1]
    assert first["qty"] == int(50000 * 4 // first["entry"])
    free_after = 200000 - first["capital"]
    assert second["qty"] == int(free_after * 0.25 * 4 // second["entry"])
    with pytest.raises(ValueError):
        T.ExitConfig.from_dict(dict(STOCK, size_mode="pct", alloc_pct=0))


def test_percent_sizing_with_nothing_free_is_a_capital_skip():
    _, skipped = run(dict(STOCK, size_mode="pct", alloc_pct=100, leverage=1, reward_r=0, trail=False), book(+1),
                     symbols=("A", "B"))
    assert skipped and skipped[0]["why"].startswith("needs ")


def test_exit_on_the_5m_supertrend_reversal_with_no_target():
    b = book(+1)
    start, last = m(DAY, 10, 30), b.of("EQ:1").bar(m(DAY, 10, 29))[3]
    b.of("EQ:1").merge([(start + k, last - 0.3 * k, last - 0.3 * k + 0.1, last - 0.3 * (k + 1), last - 0.3 * (k + 1))
                        for k in range(40)])
    trades, _ = run(dict(STOCK, size_mode="fixed", per_trade_capital=10000, reward_r=0, trail=True, trail_tf="5",
                         stop_tf="5"), b)
    t = trades[0]
    assert t["target_px"] is None and "5m close" in t["reason"] and "below Supertrend" in t["reason"]


def test_stock_pages_and_the_dashboard_summary(tmp_path):
    scr, *_ = make_screener(tmp_path, at(DAY, 16, 0))
    scr.store.save_universe(DAY, [{"symbol": "AAA", "rank": 1}, {"symbol": "BBB", "rank": 2}])
    pick(scr.store, "AAA", "CE", at(DAY, 10, 5, 35))
    scr.rebuild(DAY)
    out = S.stock_books_summary(tmp_path / "screener.sqlite3", DAY)
    assert out["picks"] == 1 and out["option"]["trades"] == 1 and out["stock"]["trades"] >= 1
    assert out["option"]["net"] == round(sum(t["pnl"] for t in scr.store.st_trades(DAY)), 2)
    assert S.stock_books_summary(tmp_path / "missing.sqlite3", DAY)["option"]["trades"] == 0
    server = DashboardServer("127.0.0.1", 0, "op", "pw", lambda: {}, lambda a, p: {"ok": True},
                             store=StateStore(tmp_path / "quick_scalp_live.sqlite3"))
    client = TestClient(server.app)
    for path in ("/stock-options", "/equity", "/screener"):
        page = client.get(path, auth=("op", "pw"))
        assert page.status_code == 200 and 'id="pageTitle"' in page.text
    body = client.get("/api/stock-books", auth=("op", "pw")).json()
    assert body["ok"] and set(body) >= {"option", "stock", "executor", "picks"}
    assert body["executor"]["available"] is False
