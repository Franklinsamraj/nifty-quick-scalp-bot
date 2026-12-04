"""Sectors from NSE's index lists, sector strength today, the sector-focus entry gate and the day's smart-money flow."""
import json
from types import SimpleNamespace

import pytest

from quick_scalp_live import screener as S
from quick_scalp_live import screener_st as T
from test_screener_st import DAY, at, m, make_screener
from test_screener_stock import LADDER, book

N500 = ("Company Name,Industry,Symbol,Series,ISIN Code\n"
        "HDFC Bank Ltd.,Financial Services,HDFCBANK,EQ,X\nBajaj Finance Ltd.,Financial Services,BAJFINANCE,EQ,X\n"
        "Tata Motors Ltd.,Automobile and Auto Components,TATAMOTORS,EQ,X\nInfosys Ltd.,Information Technology,INFY,EQ,X\n")
BANK = "Company Name,Industry,Symbol,Series,ISIN Code\nHDFC Bank Ltd.,Financial Services,HDFCBANK,EQ,X\n"


def test_parse_sectors_short_names_and_banks():
    assert S.parse_sectors(N500, [BANK]) == {"HDFCBANK": "Banks", "BAJFINANCE": "Financials", "TATAMOTORS": "Auto", "INFY": "IT"}


def test_sector_ranks_need_three_stocks():
    rows = [("A", 1.0, "IT"), ("B", 2.0, "IT"), ("C", 0.0, "IT"), ("D", -1.0, "Banks"), ("E", -2.0, "Banks"),
            ("F", 0.5, "Banks"), ("G", 5.0, "Media"), ("H", None, "IT")]
    r = S.sector_ranks(rows)
    assert r["IT"] == {"n": 3, "chg": 1.0, "up": 2, "down": 0, "rank_up": 1, "rank_down": 2}
    assert r["Banks"]["rank_up"] == 2 and r["Banks"]["rank_down"] == 1 and r["Banks"]["chg"] == -0.83
    assert r["Media"]["rank_up"] is None                       # one stock: listed, not ranked


def test_sector_gate():
    info = {"sector": "IT", "rank_up": 2, "rank_down": 5}
    assert T.sector_gate(0, "CE", None) is None
    assert T.sector_gate(2, "CE", info) is None
    assert T.sector_gate(1, "CE", info) == "sector IT is #2 strongest today, a CE needs the 1 strongest"
    assert T.sector_gate(3, "PE", info) == "sector IT is #5 weakest today, a PE needs the 3 weakest"
    assert T.sector_gate(1, "CE", {"sector": "Media", "rank_up": None, "rank_down": None}) == "sector Media: too few stocks to rank"
    assert T.sector_gate(1, "CE", None) == "sector: not known"
    assert T.ExitConfig().sector_top == 0
    with pytest.raises(ValueError):
        T.ExitConfig.from_dict({"sector_top": 6})


def test_entries_wait_for_the_sector():
    def trades(top, rank_at):
        c = T.ExitConfig.from_dict({"max_open": 2, "reenter": "first", "sector_top": top})
        _, out, _ = T.replay_day(DAY, [T.StockSt("X", "EQ:1", LADDER, 500, c)], book(+1),
                                 picks={"X": {"CE": m(DAY, 9, 20)}}, picked_now=lambda s, a: {"CE"}, keep_frames=False,
                                 sector=lambda s, a: {"sector": "IT", "rank_up": rank_at(a), "rank_down": 9})
        return out
    assert trades(0, lambda a: 9)[0]["entry_at"].endswith("09:30:00+05:30")
    assert trades(2, lambda a: 1 if a >= m(DAY, 10, 30) else 4)[0]["entry_at"].endswith("10:30:00+05:30")
    assert trades(1, lambda a: 2) == []


def _scan(store, when, rows):
    store.save_scan(when.date(), when, [dict(r, direction=None, agree=2, pick=False) for r in rows])


def test_store_lookup_with_a_fallback_map(tmp_path):
    store = S.ScreenerStore(tmp_path / "screener.sqlite3")
    rows = [{"symbol": s, "score": sc, "change_pct": c, "sector": sec} for s, sc, c, sec in
            (("A", 50, 1.5, "IT"), ("B", 10, 1.0, "IT"), ("C", 5, 0.5, "IT"), ("D", -40, -1.0, None), ("E", -5, -0.5, None),
             ("F", 0, -0.2, None))]
    _scan(store, at(DAY, 9, 20, 35), rows)
    look = store.sector_lookup(DAY, {"D": "Banks", "E": "Banks", "F": "Banks"})
    assert look("A", m(DAY, 9, 21)) == {"sector": "IT", "rank_up": 1, "rank_down": 2, "chg": 1.0}
    assert look("D", m(DAY, 9, 21))["rank_down"] == 1
    assert look("A", m(DAY, 9, 20)) is None
    assert store.sector_lookup(DAY)("D", m(DAY, 9, 21)) is None        # no sector known for D


def test_read_screener_flow_and_sectors(tmp_path):
    store = S.ScreenerStore(tmp_path / "screener.sqlite3")
    for k, (a_score, d_score) in enumerate(((50, -60), (70, -20), (60, -45))):
        _scan(store, at(DAY, 9, 20 + k, 35), [
            {"symbol": "A", "score": a_score, "change_pct": 1.5, "sector": "IT", "notes": {"oi_label": "long build-up", "rvol": 2.1}},
            {"symbol": "B", "score": 5, "change_pct": 1.0, "sector": "IT"}, {"symbol": "C", "score": 2, "change_pct": 0.5, "sector": "IT"},
            {"symbol": "D", "score": d_score, "change_pct": -1.0}])
    (tmp_path / S.SECTORS_FILE).write_text(json.dumps({"sectors": {"D": "Banks"}}), encoding="utf-8")
    out = S.read_screener(tmp_path / "screener.sqlite3")
    flow = {f["symbol"]: f for f in out["flow"]}
    assert [f["symbol"] for f in out["flow"]][:2] == ["A", "D"]
    assert flow["A"] == {"symbol": "A", "sector": "IT", "avg": 60.0, "scans": 3, "bull": 3, "bear": 0, "now": 60, "chg": 1.5,
                         "oi_label": "long build-up", "oi_chg": None, "rvol": 2.1, "pick": False, "ban": False}
    assert flow["D"]["sector"] == "Banks" and flow["D"]["bear"] == 2 and flow["D"]["avg"] == -41.7
    it = next(s for s in out["sectors"] if s["name"] == "IT")
    assert it["rank_up"] == 1 and it["chg"] == 1.0 and it["leaders"][0] == "A" and it["flow"] == 22.3
    replay = S.read_screener(tmp_path / "screener.sqlite3", day=DAY.isoformat(), at="09:20")
    assert {f["symbol"]: f["scans"] for f in replay["flow"]}["A"] == 1


def test_fetch_sectors_saves_and_falls_back_to_the_cache(tmp_path):
    scr, *_ = make_screener(tmp_path, at(DAY, 8, 40))
    pages = {"n500": N500 + "".join(f"Co {i},Capital Goods,S{i},EQ,X\n" for i in range(300)), "bank": BANK, "psubank": BANK}
    scr.http = SimpleNamespace(get=lambda url, **kw: SimpleNamespace(
        status_code=200, text=next(v for k, v in pages.items() if S.SECTOR_URLS[k] == url)))
    sectors, source = scr.fetch_sectors()
    assert sectors["HDFCBANK"] == "Banks" and sectors["S1"] == "Capital Goods" and source == "NSE index lists"
    scr.http = SimpleNamespace(get=lambda url, **kw: SimpleNamespace(status_code=503, text=""))
    again, source = scr.fetch_sectors()
    assert again == sectors and "cached map" in source
