"""Which stocks the entry rules run on: the smart-money picks, the top N by score, or every scored stock."""
import pytest

from quick_scalp_live import screener as S
from quick_scalp_live import screener_st as T
from quick_scalp_live.screener_sim import run as sim_run
from test_screener_st import DAY, at, m, make_screener
from test_screener_stock import LADDER, book


def test_rank_scan_orders_by_strength_either_way():
    ranks = S.rank_scan([("A", 30), ("B", -70), ("C", 0), ("D", 45), ("E", None)])
    assert ranks == {"B": (1, "PE"), "D": (2, "CE"), "A": (3, "CE")}


def test_rank_timeline_first_minutes_and_membership():
    scans = [(m(DAY, 9, 20), {"A": (1, "CE"), "B": (2, "PE"), "C": (3, "CE")}),
             (m(DAY, 9, 21), {"B": (1, "PE"), "C": (2, "CE"), "A": (3, "CE")})]
    first, now = S.rank_timeline(scans, 1)
    assert first == {"A": {"CE": m(DAY, 9, 20)}, "B": {"PE": m(DAY, 9, 21)}}
    assert now("A", m(DAY, 9, 21)) == {"CE"} and now("A", m(DAY, 9, 22)) == set()
    assert now("B", m(DAY, 9, 22)) == {"PE"} and now("Z", m(DAY, 9, 22)) == set()
    first2, _ = S.rank_timeline(scans, 2)
    assert first2["C"] == {"CE": m(DAY, 9, 21)}
    every, _ = S.rank_timeline(scans, None)
    assert set(every) == {"A", "B", "C"}


def test_setting_is_validated():
    cfg = T.ExitConfig()
    assert cfg.universe == "picks" and cfg.top_n == 3
    assert T.ExitConfig.from_dict({"universe": "top", "top_n": 5}).top_n == 5
    for bad in ({"universe": "best"}, {"universe": "top", "top_n": 0}, {"universe": "top", "top_n": 51}):
        with pytest.raises(ValueError):
            T.ExitConfig.from_dict(bad)
    assert T.ExitConfig.from_dict({"universe": "all", "top_n": 0}).universe == "all"     # n unused


def _trades(cfg, rank):
    """X rises all day; the scans rank it ``rank`` with a bullish lean, from 09:20."""
    scans = [(m(DAY, 9, 20) + k, {"X": (rank, "CE")}) for k in range(300)]
    c = T.ExitConfig.from_dict(dict(cfg, max_open=2, reenter="first"))
    picks, now = S.universe_for(c, {}, lambda s, a: set(), scans)
    trackers = [T.StockSt("X", "EQ:1", LADDER, 500, c)]
    _, trades, skipped = T.replay_day(DAY, trackers, book(+1), picks=picks, picked_now=now, keep_frames=False)
    return trades


def test_an_unpicked_stock_trades_when_ranked():
    assert _trades({}, 1) == []                                        # picks only: X is no pick
    assert len(_trades({"universe": "top", "top_n": 1}, 1)) == 1
    assert _trades({"universe": "top", "top_n": 1}, 2) == []           # ranked 2nd, top 1 wanted
    assert len(_trades({"universe": "top", "top_n": 3}, 2)) == 1
    assert len(_trades({"universe": "all"}, 40)) == 1
    t = _trades({"universe": "top", "top_n": 1, "instrument": "stock", "size_mode": "risk", "risk_pct": 0.1,
                 "capital": 200000, "stop_tf": "5"}, 1)[0]
    assert t["instrument"] == "stock" and t["sign"] == 1


def test_a_bearish_lean_is_a_pe_only():
    scans = [(m(DAY, 9, 20) + k, {"X": (1, "PE")}) for k in range(300)]
    c = T.ExitConfig.from_dict({"universe": "top", "top_n": 1, "max_open": 2})
    picks, now = S.universe_for(c, {}, None, scans)
    _, trades, skipped = T.replay_day(DAY, [T.StockSt("X", "EQ:1", LADDER, 500, c)], book(+1), picks=picks,
                                      picked_now=now, keep_frames=False)
    assert trades == []                                                # a rising stock, a bearish score


def _scan(store, when, scores):
    store.save_scan(when.date(), when, [{"symbol": s, "score": sc, "direction": None, "agree": 2, "pick": False}
                                        for s, sc in scores.items()])


def test_store_ranks_each_scan(tmp_path):
    store = S.ScreenerStore(tmp_path / "screener.sqlite3")
    _scan(store, at(DAY, 9, 20, 35), {"A": 20, "B": -50, "C": 0})
    _scan(store, at(DAY, 9, 21, 35), {"A": 60, "B": -50})
    assert store.rank_scans(DAY) == [(m(DAY, 9, 20), {"B": (1, "PE"), "A": (2, "CE")}),
                                     (m(DAY, 9, 21), {"A": (1, "CE"), "B": (2, "PE")})]


def test_live_loop_trades_the_top_ranked_without_a_pick(tmp_path):
    scr, clock, mono, feed = make_screener(tmp_path, at(DAY, 8, 40))
    _scan(scr.store, at(DAY, 9, 40, 35), {"AAA": 30, "BBB": 10})        # no pick: score 30, not even a candidate
    scr.tick()
    clock["now"] = at(DAY, 15, 40)
    while scr.warm_queue:
        mono["t"] += 2
        scr.tick()
    scr.ltp.update({"FNO:1120": 5.9, "FNO:1121": 7.1, "FNO:2120": 5.9, "FNO:2121": 7.1, "EQ:1": 99.05, "EQ:2": 99.05})
    (tmp_path / S.ST_CONFIG_FILE).write_text('{"max_open": 2, "universe": "top", "top_n": 1}', encoding="utf-8")
    scr.st_step(at(DAY, 9, 45, 3), at(DAY, 9, 45))
    option = scr.store.open_st_trades(DAY)
    assert [t["symbol"] for t in option] == ["AAA"] and option[0]["side"] == "CE"
    assert scr.store.open_st_trades(DAY, "stock") == []               # the stock book still wants picks


def test_simulator_runs_a_ranked_universe(tmp_path):
    scr, *_ = make_screener(tmp_path, at(DAY, 16, 0))
    scr.store.save_universe(DAY, [{"symbol": "AAA", "rank": 1}, {"symbol": "BBB", "rank": 2}])
    _scan(scr.store, at(DAY, 10, 5, 35), {"AAA": 30, "BBB": 5})
    scr.rebuild(DAY)                                                   # saves the ranked stocks' bars
    out = sim_run(tmp_path / "screener.sqlite3", DAY, [{"max_open": 2}, {"max_open": 2, "universe": "top", "top_n": 1}])
    picks_only, top1 = out["results"]
    assert picks_only["trades"] == [] and top1["trades"] and {t["symbol"] for t in top1["trades"]} == {"AAA"}
    assert top1["universe"] == {"stocks": 1, "with_bars": 1}
