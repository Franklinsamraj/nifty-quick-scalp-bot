"""Screener exit settings (target / stop / breakeven / partial / re-entry / open cap) and the simulator."""
import pytest
from fastapi.testclient import TestClient

from quick_scalp_live import screener as S
from quick_scalp_live import screener_st as T
from quick_scalp_live.dashboard import DashboardServer
from quick_scalp_live.screener_sim import run
from quick_scalp_live.store import StateStore
from test_screener_st import DAY, at, m, make_screener, pick, trending_book

LADDER = [{"strike": float(k), "CE": {"security_id": f"C{k}", "lot": 500, "display": f"X {k} CE"},
           "PE": {"security_id": f"P{k}", "lot": 500, "display": f"X {k} PE"}} for k in range(990, 1070, 10)]
SIDS = [r[s]["security_id"] for r in LADDER for s in ("CE", "PE")]


def book_with_path(path):
    """Two sessions of a rising stock (every timeframe green all day); the 1020 CE follows ``path``
    from 09:30: a list of (high, low) per minute, each bar opening at the previous bar's close."""
    book = trending_book(SIDS)
    start, rows, prev = m(DAY, 9, 30), [], 50.0
    for i, (hi, lo) in enumerate(path):
        close = (hi + lo) / 2
        rows.append((start + i, prev, hi, lo, close))
        prev = close
    flat = [(start + len(path) + i, prev, prev + 0.05, prev - 0.05, prev) for i in range(360)]
    book.of("FNO:C1020").merge(rows + flat)
    book.of("FNO:C1020").merge([(start, 50.0, path[0][0], path[0][1], (path[0][0] + path[0][1]) / 2)])
    return book


def one_day(cfg, path, picked=lambda s, a: {"CE"}, symbols=("X",)):
    book = book_with_path(path)
    trackers = [T.StockSt(sym, "EQ:1", LADDER, 500, T.ExitConfig.from_dict(cfg)) for sym in symbols]
    picks = {sym: {"CE": m(DAY, 9, 20)} for sym in symbols}
    _, trades, skipped = T.replay_day(DAY, trackers, book, picks=picks, picked_now=picked, keep_frames=False)
    return sorted(trades, key=lambda t: t["entry_at"]), skipped


RISE = [(51, 49.5), (52, 50.5), (53, 51.5), (54, 52.5), (55.5, 53.5), (56, 54)]


def test_target_as_percent_of_capital_books_every_lot():
    trades, _ = one_day({"target_kind": "pct", "target": 10}, RISE)
    t = trades[0]
    assert t["entry"] == 50.0 and t["target_px"] == 55.0 and t["capital"] == 50.0 * 500
    assert t["fills"] == [{"at": "09:35", "px": 55.0, "lots": 1, "reason": "target 55.00"}]
    assert t["exit"] == 55.0 and t["reason"] == "target 55.00" and t["exit_at"].startswith("2026-11-20T09:35")
    assert t["high"] == 55.5 and t["max_pts"] == 5.5             # the high after entry is logged


def test_partial_booking_then_the_rest_trails_to_the_close():
    trades, _ = one_day({"lots": 2, "target_kind": "pts", "target": 5, "partial_pct": 50}, RISE)
    t = trades[0]
    assert [f["lots"] for f in t["fills"]] == [1, 1] and t["fills"][0]["px"] == 55.0
    assert t["fills"][1]["reason"] == "15:20 square-off" and t["lots"] == 2 and t["capital"] == 50.0 * 500 * 2
    assert t["exit"] == round((55.0 + t["fills"][1]["px"]) / 2, 2)


def test_stop_in_rupees_per_lot_and_breakeven():
    dip = [(50.5, 49.0), (49.5, 47.5), (48.5, 47.0)]
    trades, _ = one_day({"stop_kind": "rs", "stop": 1000}, dip)            # 1,000 / 500 units = 2 pts
    assert trades[0]["stop_px"] == 48.0 and trades[0]["fills"][0]["px"] == 48.0
    assert trades[0]["reason"] == "stop 48.00" and trades[0]["pnl"] < -1000
    up_then_down = [(51, 49.5), (53.2, 50.5), (52, 50.2), (50.5, 48.8)]
    trades, _ = one_day({"be_kind": "pts", "be": 3}, up_then_down)
    assert trades[0]["reason"] == "breakeven stop" and trades[0]["fills"][0]["px"] == 50.0


def test_re_entry_after_a_target_while_still_a_pick():
    trades, _ = one_day({"target_kind": "pct", "target": 10, "reenter": "picked"}, RISE)
    assert len(trades) >= 2
    assert "re-entry after the target: still a CE pick" in trades[1]["signal"]
    assert trades[1]["entry_at"] == trades[0]["exit_at"]                  # straight away, at the current ATM
    # no longer in the pick list: no immediate re-entry
    trades, _ = one_day({"target_kind": "pct", "target": 10, "reenter": "picked"}, RISE, picked=lambda s, a: set())
    assert not any("re-entry after the target" in (t.get("signal") or "") for t in trades)


def test_open_position_cap_skips_later_signals():
    trades, skipped = one_day({"max_open": 1}, RISE, symbols=("A", "B"))
    assert len({t["symbol"] for t in trades}) == 1
    assert skipped and skipped[0]["at"] == "09:30" and skipped[0]["why"] == "1 position open (max 1)"
    assert len({(x["symbol"], x["at"]) for x in skipped}) == len(skipped)
    assert not any(b["at"] == "09:31" for b in skipped)            # the same signal next minute is not counted again
    trades, skipped = one_day({"max_open": 2}, RISE, symbols=("A", "B"))
    assert {t["symbol"] for t in trades} == {"A", "B"} and not skipped
    assert T.summary(trades, skipped)["skipped"] == 0


def test_exit_settings_are_validated():
    for bad in ({"lots": 0}, {"target_kind": "pct", "target": 0}, {"stop_kind": "pct", "stop": 100},
                {"reenter": "always"}, {"partial_pct": 0}, {"max_open": 0}, {"tp": 5}, {"target_kind": "x", "target": 1}):
        with pytest.raises(ValueError):
            T.ExitConfig.from_dict(bad)
    assert T.ExitConfig.from_dict({}).to_dict()["max_open"] == 2
    assert T.ExitConfig.from_dict({"target_kind": "rs", "target": 1000}).points("target", 40.0, 500) == 2.0


def test_simulator_reruns_a_rebuilt_day_and_the_api(tmp_path):
    scr, clock, mono, feed = make_screener(tmp_path, at(DAY, 16, 0))
    scr.store.save_universe(DAY, [{"symbol": "AAA", "rank": 1}, {"symbol": "BBB", "rank": 2}])
    pick(scr.store, "AAA", "CE", at(DAY, 10, 5, 35))
    rebuilt = scr.rebuild(DAY)
    metas, bars = scr.store.sim_data(DAY)
    assert set(metas) == {"AAA"} and "EQ:1" in bars and "EQ:2" not in bars   # candidates only (BBB never near a pick)
    db = tmp_path / "screener.sqlite3"
    out = run(db, DAY, [{}, {"target_kind": "pct", "target": 1}])
    plain, tight = out["results"]
    assert plain["summary"]["trades"] == rebuilt["trades"] == 1
    assert tight["trades"][0]["reason"] == f"target {tight['trades'][0]['target_px']:.2f}"
    server = DashboardServer("127.0.0.1", 0, "op", "pw", lambda: {}, lambda a, p: {"ok": True},
                             store=StateStore(tmp_path / "quick_scalp_live.sqlite3"))
    client = TestClient(server.app)
    hdr = {"X-Requested-With": "quick-scalp-dashboard"}
    body = {"day": "2026-11-20", "configs": [{}, {"stop_kind": "pts", "stop": 0.5}]}
    assert client.post("/api/screener/simulate", json=body, auth=("op", "pw")).status_code == 403
    res = client.post("/api/screener/simulate", json=body, auth=("op", "pw"), headers=hdr)
    assert res.status_code == 200 and len(res.json()["results"]) == 2, res.text
    bad = client.post("/api/screener/simulate", json={"day": "2026-11-20", "configs": [{"lots": 0}]},
                      auth=("op", "pw"), headers=hdr)
    assert bad.status_code == 422
    saved = client.put("/api/screener/st-config", json={"config": {"target_kind": "pct", "target": 10, "max_open": 3}},
                       auth=("op", "pw"), headers=hdr)
    assert saved.status_code == 200
    assert S.load_st_config(tmp_path / S.ST_CONFIG_FILE).max_open == 3
    assert client.get("/api/screener/st-config", auth=("op", "pw")).json()["config"]["target"] == 10.0


def test_capital_pool_decides_how_many_trades_run():
    # each entry deploys 50 x 500 = 25,000: a 40,000 pool holds one, 60,000 holds two
    trades, skipped = one_day({"max_open": 0, "capital": 40000}, RISE, symbols=("A", "B"))
    assert len({t["symbol"] for t in trades}) == 1
    assert skipped[0]["why"] == "needs ₹25,000, ₹15,000 free"
    trades, skipped = one_day({"max_open": 0, "capital": 60000}, RISE, symbols=("A", "B"))
    assert {t["symbol"] for t in trades} == {"A", "B"} and not skipped
    s = T.summary(trades, skipped, 60000)
    assert s["pool"] == 60000 and s["pool_end"] == round(60000 + s["pnl"]) and s["pool_lowest_free"] == 10000
    with pytest.raises(ValueError):
        T.ExitConfig.from_dict({"max_open": 0, "capital": 0})        # no limit at all


def test_aligned_re_entry_needs_the_stock_still_in_the_pick_list():
    cfg = {"target_kind": "pct", "target": 10, "reenter": "aligned"}
    trades, _ = one_day(cfg, RISE, picked=lambda s, a: set())          # dropped out of the pick list
    assert len(trades) == 1 and trades[0]["reason"] == "target 55.00"
    trades, _ = one_day(cfg, RISE, picked=lambda s, a: {"CE"})          # still a pick: the entry rules decide
    assert len(trades) >= 2 and "re-entry after the target" not in (trades[1].get("signal") or "")


def test_pick_criteria_re_derive_the_picks_from_saved_scans(tmp_path):
    store = S.ScreenerStore(tmp_path / "s.sqlite3")
    def row(sym, comps, spread=0.5, lots=50, side="CE", event=None):
        return {"symbol": sym, "components": comps, "event": event,
                "contract": {"side": side, "spread_pct": spread, "lots_traded": lots}}
    strong = {"oi": 0.9, "rvol": 0.8, "flow": 0.7, "structure": 0.9, "rs": 0.2, "book": 0.1}     # score 74
    mild = {"oi": 0.5, "rvol": 0.5, "flow": 0.5, "structure": 0.5, "rs": 0.4, "book": 0.2}       # score 46
    store.save_scan(DAY, at(DAY, 10, 0, 35), [row("AAA", strong), row("BBB", mild), row("CCC", strong, spread=2.5)])
    store.save_scan(DAY, at(DAY, 10, 1, 35), [row("AAA", mild), row("BBB", mild), row("CCC", strong, spread=2.5)])
    first, now = store.pick_timeline(DAY, S.PickCriteria())
    assert first == {"AAA": {"CE": m(DAY, 10, 0)}}                       # 74 passes, 46 does not, CCC too wide
    assert now("AAA", m(DAY, 10, 1)) == {"CE"} and now("AAA", m(DAY, 10, 2)) == set()   # dropped out at 10:01
    loose = S.PickCriteria.from_dict({"pick_score": 40, "max_spread_pct": 3})
    first, _ = store.pick_timeline(DAY, loose)
    assert set(first) == {"AAA", "BBB", "CCC"}
    heavy_oi = S.PickCriteria.from_dict({"pick_score": 40, "weights": {"oi": 1, "rvol": 0, "flow": 0, "structure": 0,
                                                                       "rs": 0, "book": 0}, "agree_min": 1})
    assert set(store.pick_timeline(DAY, heavy_oi)[0]) == {"AAA", "BBB"}  # 90 and 50 on futures OI alone
    for bad in ({"pick_score": 0}, {"agree_min": 7}, {"weights": {"x": 1}}, {"max_spread_pct": 0}, {"bogus": 1}):
        with pytest.raises(ValueError):
            S.PickCriteria.from_dict(bad)
    assert S.PickCriteria.from_dict({}).to_dict()["pick_score"] == S.PICK_SCORE


def test_levels_as_a_percent_of_total_capital():
    cfg = T.ExitConfig.from_dict({"capital": 200000, "max_open": 0, "target_kind": "pool", "target": 1,
                                  "stop_kind": "pool", "stop": 0.5, "lots": 2})
    # 1% of 2,00,000 = 2,000 over 2 lots x 500 units = 2 points; the stop 1,000 = 1 point
    assert cfg.points("target", 50.0, 500) == 2.0 and cfg.points("stop", 50.0, 500) == 1.0
    trades, _ = one_day({"capital": 200000, "max_open": 0, "target_kind": "pool", "target": 1}, RISE)
    assert trades[0]["target_px"] == 54.0 and trades[0]["reason"] == "target 54.00"   # 1 lot: 2,000 / 500 = 4 pts
    with pytest.raises(ValueError):
        T.ExitConfig.from_dict({"max_open": 2, "target_kind": "pool", "target": 1})   # needs the pool set


def test_strike_selection_in_and_out_of_the_money():
    tr = T.StockSt("X", "EQ:1", LADDER, 500, T.ExitConfig.from_dict({"strike_offset": 1}))
    rung = next(r for r in LADDER if r["strike"] == 1020.0)
    chosen = tr.strike_rows(rung)
    assert (chosen["CE"][0], chosen["PE"][0]) == (1010.0, 1030.0)           # one ITM: CE lower, PE higher
    otm = tr.strike_rows(rung, -1)
    assert (otm["CE"][0], otm["PE"][0]) == (1030.0, 1010.0)
    assert len(tr.sim_rows(rung)) == 10                                     # 1 OTM .. 3 ITM, both sides
    assert "CE" not in tr.strike_rows(LADDER[1], 3)                         # past the ladder's low end
    trades, _ = one_day({"strike_offset": 2, "target_kind": "pct", "target": 10}, RISE)
    assert trades[0]["strike"] == 1000.0 and trades[0]["security_id"] == "C1000"   # 2 ITM below the 1020 ATM
    with pytest.raises(ValueError):
        T.ExitConfig.from_dict({"strike_offset": 4})


def test_fixed_5m_and_3m_trails():
    from test_screener_st import Book, aligned
    tr, book = T.StockSt("X", "EQ:1", LADDER, 500, T.ExitConfig.from_dict({"trail_tf": "3"})), Book()
    prices = {"FNO:C1000": 20.0, "FNO:P1000": 18.0}             # the fake readings put the ATM at 1000
    now = m(DAY, 10, 0)
    aligned(book, now)
    tr.step(now, book, prices.get)
    assert tr.position is not None
    later = m(DAY, 10, 15)
    aligned(book, later)
    book.set("EQ:1", 3, "DOWN", later, close=999.0, value=1000.5, start=later - 3)   # 3m reverses, 15m still with it
    state, events = tr.step(later, book, prices.get)
    assert events and events[0]["reason"].endswith("· 3m trail")                      # a fixed 3m trail exits
    for bad in ({"trail_tf": "15"}, {"trail_tf": "1"}):
        with pytest.raises(ValueError):
            T.ExitConfig.from_dict(bad)
    assert T.ExitConfig.from_dict({}).trail_tf == "adaptive"


def test_every_fno_stock_and_quotes_in_batches(tmp_path, monkeypatch):
    from datetime import date as _date
    futures = {s: [{"security_id": f"F{i}", "expiry": _date(2026, 12, 29), "lot": 100, "underlying": s}]
               for i, s in enumerate("ABCDEFG")}
    quotes = {f"F{i}": {"oi": 1000 + i, "last_price": 100, "volume": 10} for i in range(7)}
    assert len(S.rank_universe(futures, quotes, DAY)) == 7                # no top-N cut any more
    scr, *_ = make_screener(tmp_path, at(DAY, 10, 0))
    monkeypatch.setattr(S, "QUOTE_LIMIT", 3)
    calls = []
    real = scr.quote
    monkeypatch.setattr(scr, "quote", lambda chunk: calls.append(chunk) or real(chunk))
    out = scr.quote_many({"IDX_I": ["13"], "NSE_EQ": ["1", "2"], "NSE_FNO": ["9000", "9010", "1120", "2121"]})
    assert [sum(len(v) for v in c.values()) for c in calls] == [3, 3, 1]  # at most the limit per request
    assert set(out["NSE_FNO"]) == {"9000", "9010", "1120", "2121"} and set(out["NSE_EQ"]) == {"1", "2"}


def test_capital_needed_to_go_live_counts_losses_but_not_profit():
    trades = [
        {"entry_at": "2026-11-20T09:30:00", "exit_at": "2026-11-20T10:00:00", "capital": 25000, "pnl": -3000},
        {"entry_at": "2026-11-20T10:00:00", "exit_at": "2026-11-20T11:00:00", "capital": 30000, "pnl": 8000},
        {"entry_at": "2026-11-20T10:30:00", "exit_at": None, "capital": 20000},
    ]
    # 10:00: the first exit frees 25,000 and books -3,000; then 30,000 opens (33,000 needed);
    # 10:30: 20,000 more opens -> 50,000 tied up + 3,000 lost = 53,000. The 11:00 profit is not counted on.
    assert T.capital_needed(trades) == 53000
    assert T.peak_capital(trades) == 50000
    s = T.summary(trades)
    assert s["capital_needed"] == 53000 and s["capital_min"] == 20000 and s["capital_max"] == 30000


def test_every_signal_reruns_without_the_capital_pool():
    from quick_scalp_live.screener_sim import every_signal
    cfg = T.ExitConfig.from_dict({"max_open": 0, "capital": 40000})
    trades, skipped = one_day(cfg.to_dict(), RISE, symbols=("A", "B"))
    assert len({t["symbol"] for t in trades}) == 1 and skipped
    book = book_with_path(RISE)
    metas = {sym: {"symbol": sym, "eq_key": "EQ:1", "ladder": LADDER, "lot": 500} for sym in ("A", "B")}
    picks = {sym: {"CE": m(DAY, 9, 20)} for sym in ("A", "B")}
    out = every_signal(DAY, cfg, skipped, metas, book, picks, lambda s, a: {"CE"})
    assert out["available"] and out["skipped_for_capital"] == len(skipped) == 2 and out["skipped"] == 0
    assert out["capital_peak"] == 50000 and out["capital_needed"] >= 50000
    assert every_signal(DAY, T.ExitConfig.from_dict({"max_open": 0, "capital": 60000}), [], metas, book, picks,
                        lambda s, a: {"CE"}) is None
    pooled = T.ExitConfig.from_dict({"max_open": 0, "capital": 40000, "stop_kind": "pool", "stop": 1})
    assert every_signal(DAY, pooled, skipped, metas, book, picks, lambda s, a: {"CE"})["available"] is True   # sized from the same capital


def test_trades_record_entry_and_exit_detail():
    ladder = [{"strike": r["strike"], **{s: dict(r[s], expiry="2026-11-26") for s in ("CE", "PE")}} for r in LADDER]
    book = book_with_path(RISE)
    tracker = T.StockSt("X", "EQ:1", ladder, 500, T.ExitConfig.from_dict({"max_open": 2, "target_kind": "pct", "target": 5}))
    _, trades, _ = T.replay_day(DAY, [tracker], book, picks={"X": {"CE": m(DAY, 9, 20)}},
                                picked_now=lambda s, a: {"CE"}, keep_frames=False)
    t = trades[0]
    ei, xi = t["entry_info"], t["exit_info"]
    assert ei["spot"] and ei["iv"] > 0 and 0 < ei["delta"] < 1 and ei["dte"] > 0
    assert {"st15", "st5", "st3", "st15_gap_pct"} <= set(ei)
    assert xi["spot"] and xi["iv"] > 0 and xi["held_min"] >= 1 and "iv_change" in xi
    assert t["low"] <= t["entry"] and t["min_pts"] == round(t["low"] - t["entry"], 2) and t["low_at"]
    assert t["spot_low"] <= ei["spot"] <= t["spot_high"] and t["expiry"] == "2026-11-26"
    # an open trade written before a restart keeps its detail
    again = T.StockSt("X", "EQ:1", ladder, 500)
    again.restore(dict(t, exit_at=None, open_lots=1))
    assert again.position.entry_info == ei and again.position.low == t["low"] and again.position.expiry == "2026-11-26"


def test_sim_meta_keeps_the_option_expiry():
    from datetime import date
    ladder = [{"strike": 100.0, "CE": {"security_id": "1", "lot": 50, "display": "X", "expiry": date(2026, 11, 26)},
               "PE": {"security_id": "2", "lot": 50, "display": "Y", "expiry": date(2026, 11, 26)}}]
    meta = S.sim_meta("X", "EQ:9", 50, ladder)
    assert meta["ladder"][0]["CE"]["expiry"] == "2026-11-26"


def test_fo_lots_as_a_percent_of_the_free_fo_capital():
    # one lot = 50 x 500 = Rs25,000. 25% of Rs2,00,000 buys 2 lots; then 25% of the Rs1,50,000 left buys 1
    cfg = {"max_open": 0, "capital": 200000, "fo_sizing": "pct", "fo_alloc_pct": 25}
    trades, skipped = one_day(cfg, RISE, symbols=("A", "B"))
    by = {t["symbol"]: t for t in trades}
    assert by["A"]["lots"] == 2 and by["A"]["capital"] == 50000
    assert by["B"]["lots"] == 1 and not skipped
    # 10% of Rs2,00,000 is Rs20,000: not one lot, a capital skip
    trades, skipped = one_day(dict(cfg, fo_alloc_pct=10), RISE)
    assert not trades and skipped[0]["why"].startswith("needs ₹25,000 for 1 lot")
    with pytest.raises(ValueError):
        T.ExitConfig.from_dict(dict(cfg, fo_sizing="shares"))
    with pytest.raises(ValueError):
        T.ExitConfig.from_dict({"max_open": 2, "fo_sizing": "pct", "fo_alloc_pct": 25})   # no F&O capital


def test_fo_percent_sizing_scales_pool_levels_by_the_lots_taken():
    # a stop of 1% of the Rs2,00,000 pool = Rs2,000, spread over the 2 lots x 500 units actually bought
    cfg = {"max_open": 0, "capital": 200000, "fo_sizing": "pct", "fo_alloc_pct": 25, "stop_kind": "pool", "stop": 1}
    trades, _ = one_day(cfg, RISE)
    t = trades[0]
    assert t["lots"] == 2 and t["stop_px"] == round(t["entry"] - 2000 / 1000, 2)
