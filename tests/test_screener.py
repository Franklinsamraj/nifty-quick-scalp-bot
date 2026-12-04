import json
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from quick_scalp_live import screener as S
from quick_scalp_live.dashboard import DashboardServer
from quick_scalp_live.store import StateStore

IST = ZoneInfo("Asia/Kolkata")
DAY = date(2026, 11, 19)


def at(h, m, s=0):
    return datetime(2026, 11, 19, h, m, s, tzinfo=IST)


# ---------------------------------------------------------------- pure helpers
def test_pick_expiry_rolls_inside_three_days():
    nov, dec = date(2026, 11, 23), date(2026, 12, 29)
    assert S.pick_expiry([nov, dec], DAY) == nov                 # 4 days away
    assert S.pick_expiry([nov, dec], date(2026, 11, 20)) == dec  # 3 days away: roll
    assert S.pick_expiry([nov], date(2026, 11, 23)) is None      # never expiry day


@pytest.mark.parametrize("pc,oc,label,positive", [
    (1.0, 3.0, "long build-up", True), (1.0, -3.0, "short covering", True),
    (-1.0, 3.0, "short build-up", False), (-1.0, -3.0, "long unwinding", False),
    (0.05, 3.0, "neutral", None), (1.0, 0.2, "neutral", None)])
def test_classify_oi(pc, oc, label, positive):
    got, value = S.classify_oi(pc, oc)
    assert got == label
    if positive is None:
        assert value == 0
    else:
        assert (value > 0) is positive
    if label in ("long build-up", "short build-up"):
        assert abs(value) == 1.0        # build-ups count double a covering or unwinding


def test_combine_score_direction_and_agreement():
    comps = {"oi": 1, "rvol": 1, "flow": 0.8, "structure": 1, "rs": 0.5, "book": -0.2}
    score, direction, agree = S.combine(comps)
    assert score == round(100 * (0.25 + 0.2 + 0.16 + 0.15 + 0.05 - 0.02)) and direction == "CE" and agree == 5
    assert S.combine({k: 0 for k in S.WEIGHTS}) == (0, None, 0)
    assert S.combine({"oi": -1, "rvol": -1, "flow": -1, "structure": -1, "rs": 0, "book": 0})[1] == "PE"


def test_volume_curve_and_expected_volume():
    candles = []
    for d in range(3):
        day = datetime(2026, 11, 10 + d, 9, 15, tzinfo=IST)
        candles += [(day + timedelta(minutes=15 * b), 100.0) for b in range(25)]
    curve = S.volume_curve(candles)
    assert curve[0] == 100 and curve[-1] == 2500
    assert S.expected_volume(curve, at(9, 22, 30)) == pytest.approx(50)   # half of the first bucket
    assert S.expected_volume(curve, at(9, 45)) == pytest.approx(200)
    assert S.expected_volume(curve, at(9, 10)) is None and S.expected_volume([], at(10, 0)) is None


def test_parse_events_keeps_todays_price_moving_events():
    rows = [{"symbol": "AAA", "date": "19-Nov-2026", "purpose": "Financial Results"},
            {"symbol": "BBB", "date": "19-Nov-2026", "purpose": "Other business matters"},
            {"symbol": "CCC", "date": "20-Nov-2026", "purpose": "Financial Results"},
            {"symbol": "DDD", "date": "bad", "purpose": "Buyback"}]
    assert S.parse_events(rows, DAY) == {"AAA": "Financial Results"}
    assert S.parse_events({"error": 1}, DAY) == {}


# ---------------------------------------------------------------- a fake Dhan + NSE
COLS = ["INSTRUMENT", "UNDERLYING_SYMBOL", "UNDERLYING_SECURITY_ID", "SECURITY_ID", "SM_EXPIRY_DATE", "LOT_SIZE",
        "DISPLAY_NAME", "STRIKE_PRICE", "OPTION_TYPE"]


def instrument_csv():
    lines = [",".join(COLS)]
    for n, (sym, eq) in enumerate((("AAA", "1"), ("BBB", "2"))):
        for exp, tag in (("2026-11-23", "NOV"), ("2026-12-29", "DEC")):
            fid = f"{9000 + n * 10 + (0 if tag == 'NOV' else 1)}"
            lines.append(f"FUTSTK,{sym},{eq},{fid},{exp},500.0,{sym} {tag} FUT,-0.01,XX")
            for k, strike in enumerate(range(90, 115, 5)):
                for side in ("CE", "PE"):
                    oid = f"{(1 if sym == 'AAA' else 2)}{0 if tag == 'NOV' else 1}{k}{0 if side == 'CE' else 1}"
                    lines.append(f"OPTSTK,{sym},{eq},{oid},{exp},500.0,{sym} {tag} {strike} {side},{strike}.00000,{side}")
    lines.append("FUTSTK,011NSETEST,9,99,2026-11-23,50.0,TEST,-0.01,XX")
    return "\n".join(lines)


class Resp:
    def __init__(self, body, status=200, text=None):
        self.status_code, self._body, self.text = status, body, text if text is not None else json.dumps(body)
        self.headers = {"content-type": "text/csv" if text is not None else "application/json"}

    def json(self):
        return self._body


class FakeMarket:
    """Quotes for AAA (bullish once 'moved') and BBB (flat)."""

    def __init__(self):
        self.moved, self.calls, self.events_ok = False, [], True

    def stamp(self):
        return self.now.strftime("%d/%m/%Y %H:%M:%S")

    def q(self, ltp, close, oi=0, volume=0, vwap=None, high=None, low=None, open_=None, bid=None, ask=None, bq=0, sq=0):
        return {"last_price": ltp, "ohlc": {"open": open_ or close, "close": close, "high": high or ltp, "low": low or ltp},
                "oi": oi, "volume": volume, "average_price": vwap or ltp, "buy_quantity": bq, "sell_quantity": sq,
                "last_trade_time": self.stamp(),
                "depth": {"buy": [{"price": bid or 0, "quantity": 10}], "sell": [{"price": ask or 0, "quantity": 10}]}}

    def quotes(self, payload):
        out = {"NSE_FNO": {}, "NSE_EQ": {}, "IDX_I": {}}
        m = self.moved
        for sid in payload.get("NSE_FNO", []):
            sid = str(sid)
            if sid.startswith("90"):          # futures: AAA 9000/9001, BBB 9010/9011
                aaa = sid in ("9000", "9001")
                out["NSE_FNO"][sid] = self.q(104 if aaa and m else 100, 100, oi=1100 if aaa and m else 1000,
                                             volume=5000 if aaa else 2000, bq=900 if aaa and m else 500, sq=500)
            else:                             # options
                aaa, side = sid[0] == "1", "CE" if sid[-1] == "0" else "PE"
                oi = 1000 + (300 if aaa and m and side == "PE" else 0) + (50 if aaa and m and side == "CE" else 0)
                vol = (9000 if side == "CE" else 3000) if aaa and m else 2000
                out["NSE_FNO"][sid] = self.q(5, 5, oi=oi, volume=vol, bid=4.98, ask=5.02)
        for sid in payload.get("NSE_EQ", []):
            aaa = str(sid) == "1"
            if aaa and m:
                out["NSE_EQ"][str(sid)] = self.q(104, 100, volume=60000, vwap=102.5, high=104.2, low=99.5, open_=100)
            else:
                out["NSE_EQ"][str(sid)] = self.q(100, 100, volume=20000, vwap=100, high=100.5, low=99.5, open_=100)
        if payload.get("IDX_I"):
            out["IDX_I"]["13"] = self.q(24000, 24000, open_=24000)
        return {"data": out, "status": "success"}

    def request(self, method, url, headers=None, json=None, timeout=None):
        self.calls.append((method, url.rsplit("/v2", 1)[-1]))
        assert headers["access-token"] == "T" * 30
        if url.endswith("/instrument/NSE_FNO"):
            return Resp(None, text=instrument_csv())
        if url.endswith("/marketfeed/quote"):
            return Resp(self.quotes(json))
        if url.endswith("/charts/intraday"):
            start = datetime(2026, 11, 10, 9, 15, tzinfo=IST)
            stamps, vols = [], []
            for d in range(5):
                for b in range(25):
                    stamps.append((start + timedelta(days=d, minutes=15 * b)).timestamp()); vols.append(800.0)
            return Resp({"timestamp": stamps, "volume": vols, "open": [], "high": [], "low": [], "close": []})
        raise AssertionError(url)

    def get(self, url, params=None, headers=None, timeout=None):
        assert "nseindia" in url and "access-token" not in (headers or {})
        if not self.events_ok:
            return Resp(None, status=403, text="denied")
        return Resp([{"symbol": "BBB", "date": "19-Nov-2026", "purpose": "Financial Results"}])


@pytest.fixture
def setup(tmp_path):
    (tmp_path / "dhan_access_token").write_text("T" * 30, encoding="utf-8")
    settings = SimpleNamespace(client_id="1101", api_base_url="https://api.dhan.co/v2",
                               state_database=tmp_path / "quick_scalp_live.sqlite3", access_token="")
    market = FakeMarket()
    clock = {"now": at(8, 40)}
    market.now = clock["now"]
    store = S.ScreenerStore(tmp_path / "screener.sqlite3")
    scr = S.Screener(settings, store, http=market, sleep=lambda s: None, clock=lambda: clock["now"])

    def move(t):
        clock["now"] = t
        market.now = t
    return scr, market, move, tmp_path


def test_prepare_then_scans_produce_a_pick(setup):
    scr, market, move, tmp = setup
    scr.tick()                                                   # 08:40 prepare
    assert scr.prepared_for == DAY and set(scr.stocks) == {"AAA", "BBB"}
    aaa = scr.stocks["AAA"]
    assert aaa.expiry == date(2026, 11, 23) and len(aaa.ladder) == 5 and len(aaa.curve) == 25
    assert scr.events == {"BBB": "Financial Results"}
    assert sum(1 for c in market.calls if c[1] == "/charts/intraday") == 2   # history only before 09:10

    move(at(9, 16, 40)); scr.tick()                              # quiet window: no scan
    assert not any(c[1] == "/marketfeed/quote" and market.now.minute == 16 for c in market.calls[-1:])
    quotes_before = sum(1 for c in market.calls if c[1] == "/marketfeed/quote")
    move(at(9, 17, 35)); scr.tick()                              # first scan sets references
    move(at(9, 17, 50)); scr.tick()                              # same minute: no second scan
    assert sum(1 for c in market.calls if c[1] == "/marketfeed/quote") == quotes_before + 1
    move(at(9, 30, 35)); scr.tick()                              # sets the opening range
    market.moved = True
    move(at(10, 0, 35)); scr.tick()
    data = S.read_screener(tmp / "screener.sqlite3")
    rows = {r["symbol"]: r for r in data["rows"]}
    a, b = rows["AAA"], rows["BBB"]
    assert a["score"] >= 60 and a["direction"] == "CE" and a["agree"] >= 4 and a["pick"], a
    assert a["notes"]["oi_label"] == "long build-up" and a["contract"]["side"] == "CE"
    assert a["contract"]["spread_pct"] < 1 and a["contract"]["lot_cost"] == round(5.02 * 500)
    assert b["gate"] == "event: Financial Results" and not b["pick"]
    assert [(p["symbol"], p["direction"]) for p in data["picks"]] == [("AAA", "CE")]
    assert data["status"]["scan"]["market"] == "open" and data["status"]["prepare"]["universe"] == 2
    move(at(10, 1, 35)); scr.tick()                              # a pick is logged once a day
    assert len(S.read_screener(tmp / "screener.sqlite3")["picks"]) == 1
    hist = S.read_screener(tmp / "screener.sqlite3", symbol="AAA")["history"]
    assert len(hist) == 4 and hist[-1]["score"] >= 60


def test_restart_keeps_references_and_mid_session_prepare_skips_history(setup):
    scr, market, move, tmp = setup
    scr.tick(); move(at(9, 17, 35)); scr.tick()
    # a restart at 11:00: references come back from the OI log; no history calls in session
    store = S.ScreenerStore(tmp / "screener.sqlite3")
    clock = {"now": at(11, 0)}
    again = S.Screener(scr.settings, store, http=market, sleep=lambda s: None, clock=lambda: clock["now"])
    calls_before = sum(1 for c in market.calls if c[1] == "/charts/intraday")
    market.now = clock["now"]
    again.tick()
    assert sum(1 for c in market.calls if c[1] == "/charts/intraday") == calls_before
    assert again.stocks["AAA"].oi_ref == 1000 and again.stocks["AAA"].curve == []


def test_holiday_and_failed_calendar(setup):
    scr, market, move, tmp = setup
    market.events_ok = False
    (tmp / "screener_events.txt").write_text("# manual list\nAAA board meeting\n", encoding="utf-8")
    scr.tick()
    assert scr.events == {"AAA": "board meeting"}
    status = S.read_screener(tmp / "screener.sqlite3")["status"]["prepare"]
    assert "manual list only" in status["events_source"]
    # stale quotes: market closed, nothing scored
    move(at(10, 0, 35)); market.now = at(9, 0)
    assert scr.scan(at(10, 0, 35)) == []
    assert S.read_screener(tmp / "screener.sqlite3")["status"]["scan"]["market"] == "closed"


def test_evaluate_gates():
    st = S.StockState(symbol="X", rank=1, fut={"security_id": "F", "lot": 100}, eq_id="E", expiry=date(2026, 11, 23),
                      ladder=[{"strike": 100.0, "CE": {"security_id": "C", "lot": 100, "display": "X 100 CE"},
                               "PE": {"security_id": "P", "lot": 100, "display": "X 100 PE"}}])
    now = at(10, 0)
    stamp = now.strftime("%d/%m/%Y %H:%M:%S")
    eq = {"last_price": 100, "ohlc": {"open": 100, "close": 100, "high": 100, "low": 100}, "volume": 0, "average_price": 100}
    opt = {"oi": 10, "volume": 100, "last_price": 5, "depth": {"buy": [{"price": 4}], "sell": [{"price": 6}]}}
    quotes = {"NSE_FNO": {"F": {"last_price": 100, "ohlc": {"close": 100}, "oi": 1000, "buy_quantity": 1, "sell_quantity": 1,
                                "last_trade_time": stamp}, "C": opt, "P": opt}, "NSE_EQ": {"E": eq}}
    r = S.evaluate(st, quotes, None, now, None)
    assert r["score"] == 0 and r["gate"].startswith("score +0")
    assert S.evaluate(st, quotes, None, now, "Financial Results")["gate"] == "event: Financial Results"
    assert S.evaluate(st, {"NSE_FNO": {}, "NSE_EQ": {}}, None, now, None)["error"] == "no quote"


def test_screener_api(tmp_path):
    store = StateStore(tmp_path / "quick_scalp_live.sqlite3")
    server = DashboardServer("127.0.0.1", 0, "op", "pw", lambda: {}, lambda a, p: {"ok": True}, store=store)
    client = TestClient(server.app)
    body = client.get("/api/screener", auth=("op", "pw")).json()
    assert body["ok"] and body["available"] is False
    sstore = S.ScreenerStore(tmp_path / "screener.sqlite3")
    sstore.set_status("scan", {"ok": True, "market": "open"})
    sstore.save_scan(DAY, at(10, 0), [{"symbol": "AAA", "score": 70, "direction": "CE", "agree": 5, "pick": True},
                                      {"symbol": "BBB", "score": -10, "direction": None, "agree": 1, "pick": False}])
    body = client.get("/api/screener", auth=("op", "pw")).json()
    assert body["available"] and [r["symbol"] for r in body["rows"]] == ["AAA", "BBB"] and len(body["picks"]) == 1
    assert body["status"]["scan"]["market"] == "open" and body["rules"]["pick_score"] == 60
    assert len(client.get("/api/screener?symbol=aaa", auth=("op", "pw")).json()["history"]) == 1
    assert client.get("/screener", auth=("op", "pw")).status_code == 200
    assert client.get("/api/screener").status_code == 401
