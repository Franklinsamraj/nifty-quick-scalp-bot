"""NSE's F&O ban list: no new option position in a banned stock; the stock itself still trades."""
from datetime import date
from types import SimpleNamespace

import pytest

from quick_scalp_live import screener as S
from quick_scalp_live import screener_st as T
from test_screener_st import DAY, at, m, make_screener
from test_screener_stock import LADDER, STOCK, book

TODAY = date(2026, 11, 26)
SAMPLE = "Securities in Ban For Trade Date 26-NOV-2026:\n1,APLAPOLLO\n2,MANAPPURAM\n"


def test_parse_ban():
    assert S.parse_ban(SAMPLE, TODAY) == {"APLAPOLLO", "MANAPPURAM"}
    assert S.parse_ban("Securities in Ban For Trade Date 26-NOV-2026: NIL\n", TODAY) == set()
    with pytest.raises(ValueError):
        S.parse_ban(SAMPLE, date(2026, 11, 27))                 # yesterday's list is not today's
    with pytest.raises(ValueError):
        S.parse_ban("<html>blocked</html>", TODAY)


def _replay(cfg, banned):
    c = T.ExitConfig.from_dict(dict(cfg, reenter="first"))
    _, trades, _ = T.replay_day(DAY, [T.StockSt("X", "EQ:1", LADDER, 500, c)], book(+1),
                                picks={"X": {"CE": m(DAY, 9, 20)}}, picked_now=lambda s, a: {"CE"}, keep_frames=False,
                                banned=banned)
    return trades


def test_ban_blocks_the_options_book_only():
    assert len(_replay({"max_open": 2}, None)) == 1
    assert _replay({"max_open": 2}, {"X"}) == []
    assert len(_replay({"max_open": 2}, {"OTHER"})) == 1
    assert len(_replay(STOCK, {"X"})) == 1                      # trading the stock itself is allowed


def test_ban_shows_as_the_gate_and_an_open_option_still_exits():
    c = T.ExitConfig.from_dict({"max_open": 2, "reenter": "first"})
    tracker = T.StockSt("X", "EQ:1", LADDER, 500, c)
    b = book(+1)
    state, _ = tracker.step(m(DAY, 9, 30), b, lambda k: b.fill_price(k, m(DAY, 9, 30)), None, {"CE": m(DAY, 9, 20)},
                            {"CE"}, banned=True)
    assert state["gate"] == T.FNO_BAN_GATE and state["ban"] is True and tracker.position is None
    tracker.step(m(DAY, 9, 30), b, lambda k: b.fill_price(k, m(DAY, 9, 30)), None, {"CE": m(DAY, 9, 20)}, {"CE"})
    assert tracker.position is not None
    exits = []
    for k in range(31, 367):                                    # banned from now on: the open trade still closes (15:20)
        at_ = m(DAY, 9, 15) + k
        _, evs = tracker.step(at_, b, lambda key, a=at_: b.fill_price(key, a), None, {"CE": m(DAY, 9, 20)}, {"CE"}, banned=True)
        exits += [e for e in evs if e["type"] == "exit"]
    assert exits


def test_store_and_prepare_fetch(tmp_path):
    store = S.ScreenerStore(tmp_path / "screener.sqlite3")
    store.save_ban(TODAY, ["B", "A", "A"])
    assert store.ban_list(TODAY) == {"A", "B"} and store.ban_list(date(2026, 11, 27)) == set()
    store.save_ban(TODAY, [])
    assert store.ban_list(TODAY) == set()
    scr, *_ = make_screener(tmp_path, at(TODAY, 8, 20))
    (tmp_path / S.BAN_FILE).write_text("# extra\nidea  # manual\n\n", encoding="utf-8")
    scr.http = SimpleNamespace(get=lambda url, **kw: SimpleNamespace(status_code=200, text=SAMPLE))
    banned, source = scr.fetch_ban(TODAY)
    assert banned == {"APLAPOLLO", "MANAPPURAM", "IDEA"} and source == "NSE F&O ban list"
    scr.http = SimpleNamespace(get=lambda url, **kw: SimpleNamespace(status_code=403, text=""))
    banned, source = scr.fetch_ban(TODAY)
    assert banned == {"IDEA"} and "unavailable" in source and "manual list only" in source


def test_read_screener_marks_banned_rows(tmp_path):
    store = S.ScreenerStore(tmp_path / "screener.sqlite3")
    store.save_scan(DAY, at(DAY, 9, 20, 35), [{"symbol": s, "score": 50, "change_pct": 1.0, "sector": "IT", "direction": None,
                                                "agree": 2, "pick": False} for s in ("A", "B", "C")])
    store.save_ban(DAY, ["B"])
    out = S.read_screener(tmp_path / "screener.sqlite3")
    assert out["ban"] == ["B"]
    assert {r["symbol"]: r["ban"] for r in out["rows"]} == {"A": False, "B": True, "C": False}
    assert {f["symbol"]: f["ban"] for f in out["flow"]}["B"] is True
