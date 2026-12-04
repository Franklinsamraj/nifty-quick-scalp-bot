"""Screener Supertrend strategy (paper): 15m/5m/3m stock alignment, then the ATM CE/PE 1m pair."""
import json
import random
import struct
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from quick_scalp_live import screener as S
from quick_scalp_live import screener_st as T
from quick_scalp_live.dashboard import DashboardServer
from quick_scalp_live.indicators import supertrend_series
from quick_scalp_live.models import Candle
from quick_scalp_live.store import StateStore
from test_screener import IST, FakeMarket, Resp

DAY = date(2026, 11, 20)
PREV = date(2026, 11, 19)


def at(day, h, m, s=0):
    return datetime(day.year, day.month, day.day, h, m, s, tzinfo=IST)


def m(day, h, mi):
    return T.mkey(at(day, h, mi))


# ---------------------------------------------------------------- indicator and bars
def test_st_series_matches_the_shared_indicator():
    rng = random.Random(7)
    price, candles = 100.0, []
    for i in range(300):
        price += rng.uniform(-1, 1.05)
        hi, lo = price + rng.uniform(0, 1), price - rng.uniform(0, 1)
        candles.append(Candle("X", at(DAY, 9, 15) + timedelta(minutes=i), price, hi, lo, price + rng.uniform(-0.5, 0.5), 1))
    expected = supertrend_series(candles, 21, 1.0)
    values, trends = T.st_series([c.high for c in candles], [c.low for c in candles], [c.close for c in candles])
    assert trends == [t for _, t in expected]
    assert all((a is None and b is None) or abs(a - b) < 1e-9 for a, (b, _) in zip(values, expected))


def test_aggregate_keeps_complete_groups_aligned_to_the_open():
    bars = T.Bars()
    start = m(DAY, 9, 15)
    for i in range(30):
        if i != 7:                                   # 09:22 missing: the 09:20-09:25 5m group drops
            bars.append(start + i, 10 + i, 11 + i, 9 + i, 10.5 + i)
    starts, highs, lows, closes = T.aggregate(bars, 5)
    assert [T.hhmm(s) for s in starts] == ["09:15", "09:25", "09:30", "09:35", "09:40"]
    assert highs[0] == 15 and lows[0] == 9 and closes[0] == 14.5
    assert [T.hhmm(s) for s in T.aggregate(bars, 15)[0]] == ["09:30"]
    bars.merge([(start + 7, 1, 2, 0.5, 1.5)])        # history fills the gap and wins over live bars
    assert len(T.aggregate(bars, 5)[0]) == 6 and bars.c[7] == 1.5
    assert not bars.append(start + 3, 0, 0, 0, 0)     # a late live bar never rewrites the past


# ---------------------------------------------------------------- the tracker, on a fake book
LADDER = [{"strike": float(k), "CE": {"security_id": f"C{k}", "lot": 500, "display": f"X {k} CE"},
           "PE": {"security_id": f"P{k}", "lot": 500, "display": f"X {k} PE"}} for k in (990, 1000, 1010)]


class Book:
    """Readings keyed by (key, tf): trend, close and value of the latest bar."""

    def __init__(self):
        self.r = {}
        self.bars = {}

    def set(self, key, tf, trend, at_m, close=1000.0, value=995.0, start=None):
        start = start if start is not None else at_m - tf
        self.r[(key, tf)] = T.Reading(start, start + tf, close, value, trend)

    def reading(self, key, tf, at_m):
        return self.r.get((key, tf))


def aligned(book, at_m, trend="UP", ce="UP", pe="DOWN", close=1001.0):
    for tf in (15, 5, 3, 1):
        # the latest bar that should have closed by at_m, aligned to 09:15
        off = T.session_offset(at_m)
        start = T.day_open(at_m) + (off // tf) * tf - tf
        book.set("EQ:1", tf, trend, at_m, close=close, start=start)
    book.set("FNO:C1000", 1, ce, at_m, close=20.0)
    book.set("FNO:P1000", 1, pe, at_m, close=18.0)


def test_entry_needs_15m_5m_3m_aligned_and_the_option_pair():
    tr, book = T.StockSt("X", "EQ:1", LADDER, 500), Book()
    prices = {"FNO:C1000": 20.5, "FNO:P1000": 17.9}
    now = m(DAY, 9, 29)
    aligned(book, now)
    state, events = tr.step(now, book, prices.get)
    assert state["gate"] == "15m: today's first bar has not closed" and not events
    now = m(DAY, 9, 45)
    aligned(book, now)
    book.set("EQ:1", 5, "DOWN", now, start=now - 5)
    state, _ = tr.step(now, book, prices.get)
    assert state["gate"] == "not aligned: 15m green · 5m red · 3m green" and state["dir"] is None
    aligned(book, now, pe="UP")
    assert tr.step(now, book, prices.get)[0]["gate"] == "PE 1m green"
    aligned(book, now)
    book.set("FNO:P1000", 1, "DOWN", now, start=now - 5)               # no PE trade for 5 minutes
    assert tr.step(now, book, prices.get)[0]["gate"].startswith("PE 1m: no trade since")
    aligned(book, now)
    assert tr.step(now, book, prices.get, event="Financial Results")[0]["gate"] == "event: Financial Results"
    state, events = tr.step(now, book, prices.get)
    assert state["signal"] and state["atm"] == 1000.0 and events[0]["type"] == "entry"
    assert (events[0]["side"], events[0]["entry"], events[0]["strike"]) == ("CE", 20.5, 1000.0)
    assert state["pos"]["side"] == "CE" and tr.position.entry_at == now


def test_3m_reversal_exits_and_the_other_side_can_enter_at_once():
    tr, book = T.StockSt("X", "EQ:1", LADDER, 500), Book()
    prices = {"FNO:C1000": 20.0, "FNO:P1000": 18.0}
    now = m(DAY, 10, 0)
    aligned(book, now)
    tr.step(now, book, prices.get)
    assert tr.position.side == "CE"
    later = m(DAY, 10, 12)
    aligned(book, later)                                               # still aligned: hold
    prices["FNO:C1000"] = 26.0
    state, events = tr.step(later, book, prices.get)
    assert not events and state["pos"]["pts"] == 6.0
    flip = m(DAY, 10, 30)
    aligned(book, flip, trend="DOWN", ce="DOWN", pe="UP", close=995.5)  # every timeframe red now
    prices.update({"FNO:C1000": 15.0, "FNO:P1000": 24.0})
    state, events = tr.step(flip, book, prices.get)
    exit_ev, entry_ev = events
    assert exit_ev["type"] == "exit" and exit_ev["exit"] == 15.0 and exit_ev["pts"] == -5.0
    assert exit_ev["reason"] == "X 3m close 995.50 below Supertrend 995.00 (21,1) · 15m against the trade"
    assert exit_ev["pnl"] == round(-5.0 * 500 - exit_ev["charges"], 2) and exit_ev["charges"] > 40
    assert entry_ev["type"] == "entry" and entry_ev["side"] == "PE" and tr.position.side == "PE"


def test_adaptive_trail_holds_on_a_3m_reversal_while_the_15m_agrees():
    tr, book = T.StockSt("X", "EQ:1", LADDER, 500), Book()
    prices = {"FNO:C1000": 20.0, "FNO:P1000": 18.0}
    now = m(DAY, 10, 0)
    aligned(book, now)
    tr.step(now, book, prices.get)
    later = m(DAY, 10, 15)
    aligned(book, later)
    book.set("EQ:1", 3, "DOWN", later, close=999.0, value=1000.5, start=later - 3)   # 3m against, 15m and 5m still up
    state, events = tr.step(later, book, prices.get)
    assert not events and state["pos"]["exit_tf"] == 5
    book.set("EQ:1", 5, "DOWN", later, close=998.0, value=1001.0, start=later - 5)   # now the 5m reverses too
    state, events = tr.step(later, book, prices.get)
    assert events[0]["type"] == "exit"
    assert events[0]["reason"] == "X 5m close 998.00 below Supertrend 1001.00 (21,1) · 15m with the trade"
    # the 15m turning against the trade tightens to 3m, and an already-reversed 3m exits at once
    tr2, book2 = T.StockSt("X", "EQ:1", LADDER, 500), Book()
    aligned(book2, now)
    tr2.step(now, book2, prices.get)
    aligned(book2, later)
    book2.set("EQ:1", 15, "DOWN", later, start=later - 15)
    book2.set("EQ:1", 3, "DOWN", later, close=999.0, value=1000.5, start=later - 3)
    state, events = tr2.step(later, book2, prices.get)
    assert events[0]["type"] == "exit" and "3m close" in events[0]["reason"] and "against" in events[0]["reason"]


def test_no_entries_after_15_00_and_square_off_at_15_20():
    tr, book = T.StockSt("X", "EQ:1", LADDER, 500), Book()
    prices = {"FNO:C1000": 20.0, "FNO:P1000": 18.0}
    now = m(DAY, 14, 59)
    aligned(book, now)
    tr.step(now, book, prices.get)
    assert tr.position
    for t in (m(DAY, 15, 0), m(DAY, 15, 19)):
        aligned(book, t)
        state, events = tr.step(t, book, prices.get)
        assert not events and state["gate"] is None                       # held, no exit yet
    t = m(DAY, 15, 20)
    aligned(book, t)
    state, events = tr.step(t, book, prices.get)
    assert events[0]["reason"] == "15:20 square-off" and tr.position is None
    assert state["gate"] == "no new entries after 15:00"


def test_atm_follows_the_stock_with_a_buffer():
    tr = T.StockSt("X", "EQ:1", LADDER, 500)
    assert tr.pick_atm(1001)["strike"] == 1000
    assert tr.pick_atm(1005.5)["strike"] == 1000       # just past the midpoint: keep
    assert tr.pick_atm(1007.5)["strike"] == 1010       # clearly nearer 1010
    assert tr.pick_atm(None)["strike"] == 1010


# ---------------------------------------------------------------- a whole day on real bars
def trending_book(sids):
    """Two sessions of a steady rise: stock up, every CE up, every PE down."""
    book = T.TrendBook()
    i = 0
    for d in (PREV, DAY):
        for k in range(375):
            minute = m(d, 9, 15) + k
            c = 1000 + 0.05 * i
            book.of("EQ:1").append(minute, c - 0.05, c + 0.2, c - 0.2, c)
            for sid in sids:
                o = 50 + 0.02 * i if sid.startswith("C") else 50 - 0.02 * i
                book.of(f"FNO:{sid}").append(minute, o, o + 0.05, o - 0.05, o)
            i += 1
    return book


def test_replay_day_enters_after_the_first_15m_bar_and_squares_off():
    ladder = [{"strike": float(k), "CE": {"security_id": f"C{k}", "lot": 500, "display": f"X {k} CE"},
               "PE": {"security_id": f"P{k}", "lot": 500, "display": f"X {k} PE"}} for k in range(990, 1070, 10)]
    book = trending_book([r[s]["security_id"] for r in ladder for s in ("CE", "PE")])
    tracker = T.StockSt("X", "EQ:1", ladder, 500)
    used = T.atm_strikes_used(tracker, book, DAY)
    assert [r["strike"] for r in used] == [1020.0, 1030.0, 1040.0]
    frames, trades, _ = T.replay_day(DAY, [tracker], book)
    assert len(frames) == 375 and T.hhmm(frames[0][0]) == "09:16"
    first = next(states[0] for at_m, states in frames if states[0]["signal"])
    assert first["at"] == "09:30" and first["dir"] == "CE" and first["atm"] == 1020.0
    assert len(trades) == 1
    trade = trades[0]
    assert trade["entry_at"].startswith("2026-11-20T09:30") and trade["reason"] == "15:20 square-off"
    assert trade["entry"] == book.fill_price("FNO:C1020", m(DAY, 9, 30)) and trade["pts"] > 0
    assert "15m·5m·3m green" in trade["signal"]
    assert T.summary(trades)["wins"] == 1


# ---------------------------------------------------------------- store, replay read and API
def state(sym, at_txt, pos=None, signal=False):
    return {"symbol": sym, "at": at_txt, "t": {"15": "UP"}, "signal": signal, "gate": None, "pos": pos}


def test_replay_read_as_of_a_minute(tmp_path):
    store = S.ScreenerStore(tmp_path / "screener.sqlite3")
    store.save_scan(DAY, at(DAY, 10, 0, 35), [{"symbol": "AAA", "score": 70, "direction": "CE", "agree": 5, "pick": True}])
    store.save_scan(DAY, at(DAY, 10, 1, 35), [{"symbol": "AAA", "score": 20, "direction": None, "agree": 2, "pick": False}])
    entry = {"type": "entry", "symbol": "AAA", "side": "CE", "strike": 100.0, "security_id": "C", "display": "AAA 100 CE",
             "lot": 500, "entry_at": at(DAY, 10, 0).isoformat(), "entry": 5.0, "signal": "aligned"}
    store.save_st(DAY, at(DAY, 10, 0, 3).isoformat(), [state("AAA", "10:00", {"mark": 5.0}, True)], [entry])
    store.save_st(DAY, at(DAY, 10, 1, 3).isoformat(), [state("AAA", "10:01", {"mark": 5.6})], [])
    exit_ev = dict(entry, type="exit", exit_at=at(DAY, 10, 2).isoformat(), exit=6.0, reason="3m", pts=1.0, charges=45.0, pnl=455.0)
    store.save_st(DAY, at(DAY, 10, 2, 3).isoformat(), [state("AAA", "10:02")], [exit_ev])
    store.replace_st_day(PREV, [(at(PREV, 9, 31, 3).isoformat(), [state("AAA", "09:31")])], [], "history")
    path = tmp_path / "screener.sqlite3"
    live = S.read_screener(path)
    assert live["days"] == ["2026-11-20", "2026-11-19"] and live["live"] and live["at"] == "10:02"
    assert live["timeline"] == ["10:00", "10:01", "10:02"]
    assert live["rows"][0]["score"] == 20 and live["st"]["summary"]["trades"] == 1
    then = S.read_screener(path, day="2026-11-20", at="10:01")
    assert not then["live"] and then["scan_at"].startswith("2026-11-20T10:01:35")
    trade = then["st"]["trades"][0]
    assert "exit" not in trade and trade["mark"] == 5.6 and then["st"]["summary"]["open"] == 1
    assert then["st"]["trades"][0]["signal"] == "aligned"
    early = S.read_screener(path, day="2026-11-20", at="10:00")
    assert early["rows"][0]["score"] == 70 and len(early["picks"]) == 1 and early["st"]["rows"][0]["signal"]
    assert S.read_screener(path, day="2026-11-20", at="09:59")["st"]["trades"] == []
    prev = S.read_screener(path, day="2026-11-19")
    assert prev["rows"] == [] and prev["st"]["rows"][0]["source"] == "history" and prev["timeline"] == ["09:31"]
    assert store.open_st_trades(DAY) == []
    with pytest.raises(ValueError):
        S.read_screener(path, at="25:00")
    server = DashboardServer("127.0.0.1", 0, "op", "pw", lambda: {}, lambda a, p: {"ok": True},
                             store=StateStore(tmp_path / "quick_scalp_live.sqlite3"))
    client = TestClient(server.app)
    body = client.get("/api/screener?day=2026-11-20&at=10:01", auth=("op", "pw")).json()
    assert body["at"] == "10:01" and body["st"]["summary"]["open"] == 1
    assert client.get("/api/screener?at=9am", auth=("op", "pw")).status_code == 422


# ---------------------------------------------------------------- the live service wiring
class FakeFeed:
    def __init__(self):
        self.instruments, self.started, self.connected_at, self.connected, self.error = [], 0, None, True, None

    def replace(self, instruments):
        self.instruments = list(instruments)

    def start(self):
        self.started += 1

    def reconnect(self):
        pass


class Market(FakeMarket):
    """test_screener's quotes, plus 1m history: a steady two-session rise for every instrument."""

    def __init__(self, now):
        super().__init__()
        self.now, self.history = now, []

    def request(self, method, url, headers=None, json=None, timeout=None):
        path = url.rsplit("/v2", 1)[-1]
        if path == "/charts/intraday" and json.get("interval") == "1":
            self.history.append(json)
            sid = json["securityId"]
            stamps, o, h, l, c = [], [], [], [], []
            i = 0
            for d in (PREV, DAY):
                for k in range(375):
                    stamps.append((at(d, 9, 15) + timedelta(minutes=k)).timestamp())
                    if json["exchangeSegment"] == "NSE_EQ":
                        px = 95 + 0.01 * i
                    else:
                        px = 5 + 0.002 * i if sid[-1] == "0" else 8 - 0.002 * i
                    o.append(px - 0.01); h.append(px + 0.03); l.append(px - 0.03); c.append(px)
                    i += 1
            return Resp({"timestamp": stamps, "open": o, "high": h, "low": l, "close": c, "volume": [1] * len(c)})
        return super().request(method, url, headers=headers, json=json, timeout=timeout)


def make_screener(tmp_path, now):
    (tmp_path / "dhan_access_token").write_text("T" * 30, encoding="utf-8")
    settings = SimpleNamespace(client_id="1101", api_base_url="https://api.dhan.co/v2",
                               state_database=tmp_path / "quick_scalp_live.sqlite3", access_token="")
    clock, mono = {"now": now}, {"t": 0.0}
    feed = FakeFeed()
    scr = S.Screener(settings, S.ScreenerStore(tmp_path / "screener.sqlite3"), http=Market(now), sleep=lambda s: None,
                     clock=lambda: clock["now"], feed_factory=lambda on_tick: feed, monotonic=lambda: mono["t"])
    return scr, clock, mono, feed


def test_ticks_build_bars_and_the_joining_minute_is_dropped(tmp_path):
    scr, clock, mono, feed = make_screener(tmp_path, at(DAY, 10, 0, 20))
    feed.connected_at, scr.feed = at(DAY, 10, 0, 20), feed
    for stamp, px in ((at(DAY, 10, 0, 30), 100.0), (at(DAY, 10, 1, 5), 101.0), (at(DAY, 10, 1, 50), 100.5),
                      (at(DAY, 10, 2, 1), 102.0)):
        scr.ticks.append(("EQ:1", stamp, px))
    scr._drain_ticks()
    bars = scr.book.bars["EQ:1"]
    assert [T.hhmm(t) for t in bars.t] == ["10:01"] and (bars.o[0], bars.h[0], bars.c[0]) == (101.0, 101.0, 100.5)
    assert scr.ltp["EQ:1"] == 102.0


def test_prepare_queues_warm_up_and_paces_history_calls(tmp_path):
    scr, clock, mono, feed = make_screener(tmp_path, at(DAY, 8, 40))
    scr.tick()                                                   # prepare
    assert set(scr.trackers) == {"AAA", "BBB"} and feed.started == 1
    assert len(feed.instruments) == 2 + 2 * 5 * 2                # each stock and its whole ladder
    assert scr.warm_queue[:2] == [("EQ", "1"), ("EQ", "2")] and len(scr.warm_queue) == 2 + 2 * 2   # + the ATM pairs
    intraday = lambda: len(scr.http.history)
    before = intraday()
    scr.tick(); scr.tick()                                       # one warm-up call per WARM_GAP
    assert intraday() == before + 1
    mono["t"] += 2
    scr.tick()
    assert intraday() == before + 2 and {"EQ:1", "EQ:2"} <= scr.warmed
    # in the session, never at the bot's +3/+6 s seconds or at the scan second
    assert not S.Screener.history_slot(at(DAY, 10, 0, 4)) and not S.Screener.history_slot(at(DAY, 10, 0, 35))
    assert S.Screener.history_slot(at(DAY, 10, 0, 15)) and S.Screener.history_slot(at(DAY, 8, 50, 4))


def pick(store, sym, direction, when):
    store.save_scan(when.date(), when, [{"symbol": sym, "score": 70 if direction == "CE" else -70,
                                         "direction": direction, "agree": 5, "pick": True}])


def test_live_step_saves_states_and_restores_an_open_trade(tmp_path):
    scr, clock, mono, feed = make_screener(tmp_path, at(DAY, 8, 40))
    pick(scr.store, "AAA", "CE", at(DAY, 9, 40, 35))      # only AAA is a smart-money pick
    scr.tick()
    clock["now"] = at(DAY, 15, 40)          # warm up after the close, so history covers the whole made-up day
    while scr.warm_queue:
        mono["t"] += 2
        scr.tick()
    assert len(scr.book.bars["EQ:1"]) == 750 and len(scr.book.bars["FNO:1120"]) <= T.OPTION_WARMUP_BARS + 375
    # then check 09:45 with live prices
    scr.ltp.update({"FNO:1120": 5.9, "FNO:1121": 7.1, "FNO:2120": 5.9, "FNO:2121": 7.1})  # the Dec ladder (Nov is inside the roll)
    states = scr.st_step(at(DAY, 9, 45, 3), at(DAY, 9, 45))
    aaa = next(s for s in states if s["symbol"] == "AAA")
    assert aaa["dir"] == "CE" and aaa["atm"] == 100.0 and aaa["signal"], aaa
    assert "CE pick 09:40" in scr.store.open_st_trades(DAY)[0]["signal"]
    bbb = next(s for s in states if s["symbol"] == "BBB")        # aligned too, but never picked
    assert scr.trackers["BBB"].position is None and bbb["gate"] == "no smart-money pick yet"
    data = S.read_screener(tmp_path / "screener.sqlite3")
    assert data["status"]["st"]["market"] == "open" and data["st"]["summary"]["open"] == 1
    assert data["st"]["trades"][0]["entry"] in (5.9, 7.1)
    # a restart picks the open paper trades back up
    again, *_ = make_screener(tmp_path, at(DAY, 10, 0))
    again.tick()
    assert again.trackers["AAA"].position and again.trackers["AAA"].position.side == "CE"
    assert again.warm_queue[0][0] == "FNO"


def test_step_waits_while_no_stock_is_trading(tmp_path):
    scr, clock, mono, feed = make_screener(tmp_path, at(DAY, 8, 40))
    scr.tick()
    assert scr.st_step(at(DAY, 9, 45, 3), at(DAY, 9, 45)) == []
    assert S.read_screener(tmp_path / "screener.sqlite3")["status"]["st"]["market"] == "waiting"


def test_rebuild_a_past_day_from_history(tmp_path):
    scr, clock, mono, feed = make_screener(tmp_path, at(DAY, 16, 0))
    scr.store.save_universe(DAY, [{"symbol": "AAA", "rank": 1}, {"symbol": "BBB", "rank": 2}])
    pick(scr.store, "AAA", "CE", at(DAY, 10, 5, 35))
    pick(scr.store, "BBB", "PE", at(DAY, 10, 5, 35))      # against the rising stock: never trades
    result = scr.rebuild(DAY)
    assert result["stocks"] == 2 and result["universe_from"] == "2026-11-20" and result["trades"] == 1
    trade = S.read_screener(tmp_path / "screener.sqlite3", day="2026-11-20")["st"]["trades"][0]
    assert trade["symbol"] == "AAA" and trade["entry_at"].startswith("2026-11-20T10:06")   # the minute after the pick
    late = S.read_screener(tmp_path / "screener.sqlite3", day="2026-11-20", at="11:00")["st"]["rows"]
    assert next(r for r in late if r["symbol"] == "BBB")["gate"] == "Supertrend says CE, the pick was PE"
    data = S.read_screener(tmp_path / "screener.sqlite3", day="2026-11-20")
    assert len(data["timeline"]) == 375 and data["timeline"][0] == "09:16"
    assert all(t["reason"] == "15:20 square-off" for t in data["st"]["trades"])
    assert data["st"]["source"] == "history"
    asked = scr.http.history
    assert {j["instrument"] for j in asked} == {"EQUITY", "OPTSTK"}
    assert all(j["toDate"] == "2026-11-20 15:30:00" for j in asked)
    with pytest.raises(RuntimeError):
        S.Screener(scr.settings, S.ScreenerStore(tmp_path / "empty.sqlite3"), http=Market(DAY)).rebuild(DAY)


def test_rebuild_keeps_candidates_for_the_simulator(tmp_path):
    scr, clock, mono, feed = make_screener(tmp_path, at(DAY, 16, 0))
    scr.store.save_universe(DAY, [{"symbol": "AAA", "rank": 1}, {"symbol": "BBB", "rank": 2}])
    pick(scr.store, "AAA", "CE", at(DAY, 10, 5, 35))
    scr.rebuild(DAY)
    options = [j["securityId"] for j in scr.http.history if j["instrument"] == "OPTSTK"]
    assert {sid[0] for sid in options} == {"1"}                           # BBB never came near a pick
    scr.store.save_scan(DAY, at(DAY, 11, 0, 35), [{"symbol": "BBB", "score": -45, "direction": None, "agree": 3,
                                                   "pick": False}])        # a near-pick: a simulator candidate
    scr.http.history.clear()
    scr.rebuild(DAY)
    assert {j["securityId"][0] for j in scr.http.history if j["instrument"] == "OPTSTK"} == {"1", "2"}
    assert set(scr.store.sim_data(DAY)[0]) == {"AAA", "BBB"}
    rows = S.read_screener(tmp_path / "screener.sqlite3", day="2026-11-20", at="11:00")["st"]["rows"]
    assert next(r for r in rows if r["symbol"] == "BBB")["gate"] == "no smart-money pick yet"


def test_ticker_packets_carry_the_segment():
    epoch = int(at(DAY, 10, 0, 5).timestamp())
    eq = struct.pack("<BHBI", 2, 16, 1, 1333) + struct.pack("<fI", 1610.5, epoch)
    fno = struct.pack("<BHBI", 2, 16, 2, 1333) + struct.pack("<fI", 12.25, epoch)
    other = struct.pack("<BHBI", 6, 16, 2, 5) + b"\0" * 8
    ticks = S.parse_ticker_packets(eq + other + fno)
    assert [(k, p) for k, _, p in ticks] == [("EQ:1333", 1610.5), ("FNO:1333", 12.25)]
    assert ticks[0][1] == at(DAY, 10, 0, 5)


def test_capital_for_one_lot_and_peak_capital_at_once():
    tr, book = T.StockSt("X", "EQ:1", LADDER, 500), Book()
    now = m(DAY, 10, 0)
    aligned(book, now)
    state, events = tr.step(now, book, {"FNO:C1000": 20.5, "FNO:P1000": 17.9}.get)
    assert events[0]["capital"] == 20.5 * 500 and state["capital"] == round(20.5 * 500) and state["lot"] == 500
    trades = [dict(entry_at="2026-11-20T10:00", exit_at="2026-11-20T10:30", entry=20.0, lot=500, pnl=1),
              dict(entry_at="2026-11-20T10:10", exit_at="2026-11-20T10:20", entry=10.0, lot=300, pnl=-1),
              dict(entry_at="2026-11-20T10:30", exit_at="2026-11-20T11:00", entry=40.0, lot=250, pnl=1)]
    s = T.summary(trades)
    # 10:10-10:20 both open: 10,000 + 3,000; at 10:30 the first exits before the third enters
    assert (s["capital_avg"], s["capital_max"], s["capital_peak"]) == (7667, 10000, 13000)
