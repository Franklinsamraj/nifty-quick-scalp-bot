"""Entry confirmation from the stock's future: the futures OI reading at the latest scan must back the trade."""
import pytest

from quick_scalp_live import screener as S
from quick_scalp_live import screener_st as T
from test_screener_st import DAY, at, m, make_screener, pick
from test_screener_stock import LADDER, STOCK, book


def test_the_gate():
    assert T.futures_gate("off", "CE", None) is None
    assert T.futures_gate("agree", "CE", None) == "futures: no OI reading yet"
    assert T.futures_gate("agree", "CE", {"oi": None, "label": None}) == "futures: no OI reading yet"
    assert T.futures_gate("agree", "CE", {"oi": 0.4, "label": "short covering"}) is None
    assert T.futures_gate("agree", "PE", {"oi": -0.2, "label": "long unwinding"}) is None
    assert "does not back a CE" in T.futures_gate("agree", "CE", {"oi": -0.3, "label": "short build-up"})
    assert "does not back a PE" in T.futures_gate("agree", "PE", {"oi": 0.0, "label": "neutral"})
    assert T.futures_gate("buildup", "CE", {"oi": 0.9, "label": "long build-up"}) is None
    assert T.futures_gate("buildup", "CE", {"oi": 0.3, "label": "short covering"}) == \
        "futures: short covering, a CE needs long build-up"
    assert T.futures_gate("buildup", "PE", {"oi": -0.9, "label": "short build-up"}) is None


def test_setting_is_validated_and_off_by_default():
    assert T.ExitConfig().fut_confirm == "off"
    assert T.ExitConfig.from_dict({"fut_confirm": "buildup"}).fut_confirm == "buildup"
    with pytest.raises(ValueError):
        T.ExitConfig.from_dict({"fut_confirm": "price"})


def _replay(cfg, futures):
    b = book(+1)
    trackers = [T.StockSt("X", "EQ:1", LADDER, 500, T.ExitConfig.from_dict(cfg))]
    _, trades, skipped = T.replay_day(DAY, trackers, b, picks={"X": {"CE": m(DAY, 9, 20)}},
                                      picked_now=lambda s, a: {"CE"}, keep_frames=False, futures=futures)
    return sorted(trades, key=lambda t: t["entry_at"])


@pytest.mark.parametrize("base", [{"max_open": 2}, STOCK])
def test_entries_wait_for_the_future_in_both_books(base):
    plain = _replay(dict(base, reenter="first"), None)
    assert plain and plain[0]["entry_at"].endswith("09:30:00+05:30")
    # OI against the trade until 10:00, then with it
    against = lambda s, a: {"oi": -0.4 if a < m(DAY, 10, 0) else 0.5, "label": "long build-up" if a >= m(DAY, 10, 0) else "short build-up"}
    off = _replay(dict(base, reenter="first", fut_confirm="off"), against)
    agree = _replay(dict(base, reenter="first", fut_confirm="agree"), against)
    assert off[0]["entry_at"] == plain[0]["entry_at"]                  # off: the future is not read
    assert agree[0]["entry_at"].endswith("10:00:00+05:30")             # waits for the OI to turn
    never = _replay(dict(base, reenter="first", fut_confirm="buildup"), lambda s, a: {"oi": 0.3, "label": "short covering"})
    assert never == []


def test_store_lookup_reads_the_latest_scan_before_the_minute(tmp_path):
    store = S.ScreenerStore(tmp_path / "screener.sqlite3")
    for hh, mm, oi, label in ((9, 20, -0.3, "short build-up"), (9, 40, 0.6, "long build-up")):
        store.save_scan(DAY, at(DAY, hh, mm, 35), [{"symbol": "AAA", "score": 10, "direction": None, "agree": 2, "pick": False,
                                                     "components": {"oi": oi}, "notes": {"oi_label": label}}])
    look = store.futures_lookup(DAY)
    assert look("AAA", m(DAY, 9, 20)) is None                        # the 09:20 scan lands at 09:20:35
    assert look("AAA", m(DAY, 9, 21)) == {"oi": -0.3, "label": "short build-up"}
    assert look("AAA", m(DAY, 10, 0)) == {"oi": 0.6, "label": "long build-up"}
    assert look("BBB", m(DAY, 10, 0)) is None
    assert store.futures_lookup(DAY, {"BBB"})("AAA", m(DAY, 10, 0)) is None


def test_live_loop_passes_the_latest_scan(tmp_path):
    scr, clock, mono, feed = make_screener(tmp_path, at(DAY, 8, 40))
    pick(scr.store, "AAA", "CE", at(DAY, 9, 40, 35))
    scr.tick()
    clock["now"] = at(DAY, 15, 40)
    while scr.warm_queue:
        mono["t"] += 2
        scr.tick()
    (tmp_path / S.ST_CONFIG_FILE).write_text('{"max_open": 2, "fut_confirm": "agree"}', encoding="utf-8")
    scr.ltp.update({"FNO:1120": 5.9, "FNO:1121": 7.1, "FNO:2120": 5.9, "FNO:2121": 7.1, "EQ:1": 99.05, "EQ:2": 99.05})
    scr.fut_now = {"AAA": {"oi": -0.5, "label": "short build-up"}}
    scr.st_step(at(DAY, 9, 45, 3), at(DAY, 9, 45))
    assert scr.store.open_st_trades(DAY) == []                       # the future is against a CE
    assert scr.store.open_st_trades(DAY, "stock")                    # the stock book keeps its own (off) setting
    scr.fut_now = {"AAA": {"oi": 0.5, "label": "long build-up"}}
    scr.st_step(at(DAY, 9, 46, 3), at(DAY, 9, 46))
    assert len(scr.store.open_st_trades(DAY)) == 1
