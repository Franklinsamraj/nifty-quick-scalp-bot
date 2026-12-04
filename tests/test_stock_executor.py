"""The Zerodha stock executor: it copies the stocks paper book to Kite (simulated here; nothing is sent)."""
from datetime import datetime, timedelta

import pytest

from quick_scalp_live import stock_executor as X

IST = X.IST
DAY = datetime(2026, 11, 25, tzinfo=IST).date()
CSV = ("instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,"
       "instrument_type,segment,exchange\n"
       "1,1,AAA,AAA,0,,0,0.05,1,EQ,NSE,NSE\n2,2,BBB,BBB,0,,0,0.05,1,EQ,NSE,NSE\n"
       "3,3,NIFTY 50,NIFTY,0,,0,0.05,1,EQ,INDICES,NSE\n")


class FakeKite:
    """Kite's order book in memory: LIMIT / MARKET orders rest until filled by the test (or auto-filled)."""

    def __init__(self):
        self.orders, self.n, self.calls = {}, 0, []
        self.auto_fill = True
        self.lose_response = False
        self.refuse = None
        self.session = True

    def raw(self, path):
        assert path == "/instruments/NSE"
        return CSV

    def request(self, method, path, data=None):
        self.calls.append((method, path, dict(data or {})))
        if path == "/user/profile":
            if not self.session:
                raise X.KiteError("Incorrect api_key or access_token", 403)
            return {"user_id": "AB1234"}
        if method == "POST" and path == "/orders/regular":
            if self.refuse:
                msg, self.refuse = self.refuse, None
                raise X.KiteError(msg, 400)
            self.n += 1
            oid = str(1000 + self.n)
            self.orders[oid] = {"order_id": oid, "tag": data["tag"], "quantity": data["quantity"],
                                "status": "TRIGGER PENDING" if data["order_type"] == "SL" else "OPEN",
                                "filled_quantity": 0, "average_price": 0, "tradingsymbol": data["tradingsymbol"],
                                "transaction_type": data["transaction_type"], "order_type": data["order_type"],
                                "price": data.get("price"), "trigger_price": data.get("trigger_price"),
                                "status_message": None}
            if self.auto_fill and data["order_type"] in ("LIMIT", "MARKET"):
                px = data.get("price") or self.market_px
                self.fill(oid, data["quantity"], px)
            if self.lose_response:
                self.lose_response = False
                raise ConnectionError("read timed out")
            return {"order_id": oid}
        if method == "DELETE":
            oid = path.rsplit("/", 1)[1]
            if self.orders[oid]["status"] != "COMPLETE":
                self.orders[oid]["status"] = "CANCELLED"
            return {"order_id": oid}
        if path == "/orders":
            return [dict(o) for o in self.orders.values()]
        if path == "/portfolio/positions":
            net = {}
            for o in self.orders.values():
                q = o["filled_quantity"] * (1 if o["transaction_type"] == "BUY" else -1)
                net[o["tradingsymbol"]] = net.get(o["tradingsymbol"], 0) + q
            return {"net": [{"tradingsymbol": k, "exchange": "NSE", "product": "MIS", "quantity": v} for k, v in net.items()]}
        raise AssertionError(f"unexpected {method} {path}")

    market_px = 100.0

    def fill(self, oid, qty, px):
        o = self.orders[oid]
        o["filled_quantity"], o["average_price"] = qty, px
        if qty >= o["quantity"]:
            o["status"] = "COMPLETE"

    def placed(self, order_type=None):
        return [d for m, p, d in self.calls if m == "POST" and p == "/orders/regular"
                and (order_type is None or d["order_type"] == order_type)]

    def find(self, order_type, status=None):
        return [o for o in self.orders.values() if o["order_type"] == order_type and (status is None or o["status"] == status)]


class Rig:
    def __init__(self, tmp_path, mode="live", confirm=True, **settings):
        self.now = datetime(2026, 11, 25, 10, 0, 5, tzinfo=IST)
        self.mono = 0.0
        self.kite = FakeKite()
        self.store = X.ExecStore(tmp_path / X.DB_FILE)
        self.store.save_settings(X.ExecSettings.from_dict(dict({"mode": mode}, **settings)))
        self.trades = []
        env = {"STOCK_LIVE_CONFIRM": X.LIVE_CONFIRM} if confirm else {}
        self.ex = X.StockExecutor(self.store, lambda day: [dict(t) for t in self.trades],
                                  live_broker_factory=lambda: X.KiteEquityBroker(self.kite, self.store),
                                  clock=lambda: self.now, environ=env, monotonic=lambda: self.mono)

    def resume(self):
        self.store.command("resume")
        self.tick()

    def tick(self, seconds=1):
        self.now += timedelta(seconds=seconds)
        self.mono += seconds
        self.ex.tick()

    def paper(self, symbol="AAA", entry=100.0, stop=99.0, sign=1, at=None, qty=500, **extra):
        t = {"symbol": symbol, "entry_at": (at or self.now.replace(second=0)).isoformat(), "entry": entry,
             "stop_px": stop, "sign": sign, "lots": qty, "qty": qty, "fills": [], "exit_at": None,
             "_price": entry, "instrument": "stock"}
        t.update(extra)
        self.trades.append(t)
        return t

    def pos(self, symbol="AAA"):
        return next(p for p in self.store.positions(DAY).values() if p["symbol"] == symbol)


def test_settings_defaults_and_validation():
    s = X.ExecSettings()
    assert s.mode == "off" and s.test_qty == 1 and s.square_off == "15:15"
    for bad in ({"mode": "paper"}, {"leverage": 6}, {"risk_pct": 3}, {"square_off": "15:25"}, {"test_qty": -1},
                {"max_open": 0}, {"nope": 1}):
        with pytest.raises(ValueError):
            X.ExecSettings.from_dict(bad)


def test_starts_paused_and_records_the_entries_it_did_not_take(tmp_path):
    r = Rig(tmp_path)
    r.paper()
    r.tick()
    p = r.pos()
    assert p["state"] == "SKIPPED" and p["closed_why"] == "new entries paused" and not r.kite.placed()
    assert r.store.get("status")["paused"] is True


def test_live_needs_the_server_side_confirmation(tmp_path):
    r = Rig(tmp_path, confirm=False)
    r.resume()
    r.paper()
    r.tick()
    assert not r.kite.calls and "STOCK_LIVE_CONFIRM" in r.store.get("status")["note"]


def test_a_long_trade_end_to_end_with_the_exchange_stop(tmp_path):
    r = Rig(tmp_path)
    r.resume()
    r.paper(entry=100.0, stop=99.02)
    r.tick()
    entry = r.kite.placed("LIMIT")[0]
    assert entry["transaction_type"] == "BUY" and entry["quantity"] == 1 and entry["product"] == "MIS"
    assert entry["exchange"] == "NSE" and entry["price"] == 100.3 and len(entry["tag"]) <= 20      # 0.3% past, on a tick
    r.tick()                                                   # filled -> the stop goes in
    p = r.pos()
    assert p["state"] == "OPEN" and p["entry_avg"] == 100.3
    stop = r.kite.placed("SL")[0]
    assert stop["transaction_type"] == "SELL" and stop["trigger_price"] == 99.0 and stop["price"] == 98.5
    r.kite.fill(r.kite.find("SL")[0]["order_id"], 1, 98.9)     # the exchange stop triggers
    r.tick()
    p = r.pos()
    assert p["state"] == "CLOSED" and p["closed_why"] == "exchange stop" and p["realized"] == pytest.approx(-1.4)
    r.trades[0].update(exit_at=r.now.isoformat(), exit=98.9, reason="stop 99.02")
    r.tick()                                                   # the paper exit after it changes nothing
    assert len(r.kite.placed()) == 2


def test_a_short_trade_sells_first_and_its_stop_buys_above(tmp_path):
    r = Rig(tmp_path)
    r.resume()
    r.paper(entry=200.0, stop=201.0, sign=-1)
    r.tick(); r.tick()
    entry, stop = r.kite.placed("LIMIT")[0], r.kite.placed("SL")[0]
    assert entry["transaction_type"] == "SELL" and entry["price"] == 199.4
    assert stop["transaction_type"] == "BUY" and stop["trigger_price"] == 201.0 and stop["price"] == 202.05


def test_paper_partial_then_exit_cancels_the_stop_before_each_exit(tmp_path):
    r = Rig(tmp_path, test_qty=10)
    r.resume()
    t = r.paper(qty=500)
    r.tick(); r.tick()
    assert r.pos()["open_qty"] == 10
    t["fills"] = [{"at": "10:30", "px": 102.0, "lots": 250, "reason": "target 102.00"}]   # half booked on paper
    r.tick()                                                   # stop cancel requested
    r.tick()                                                   # stop gone -> partial exit sent and filled
    r.tick()                                                   # remaining 5 get a new stop
    p = r.pos()
    assert p["open_qty"] == 5 and p["state"] == "OPEN"
    sells = r.kite.placed("LIMIT")[1:]
    assert sells[0]["quantity"] == 5 and sells[0]["transaction_type"] == "SELL" and sells[0]["price"] == 101.45
    stops = r.kite.placed("SL")
    assert len(stops) == 2 and stops[1]["quantity"] == 5
    assert r.kite.find("SL", "CANCELLED") and len(r.kite.find("SL", "TRIGGER PENDING")) == 1
    t.update(exit_at=r.now.isoformat(), exit=101.0, reason="5m close below Supertrend",
             fills=t["fills"] + [{"at": "11:00", "px": 101.0, "lots": 250, "reason": "trail"}])
    r.tick(); r.tick(); r.tick()                               # cancel the stop, send the exit, see it fill
    p = r.pos()
    assert p["state"] == "CLOSED" and p["open_qty"] == 0
    assert not r.kite.find("SL", "TRIGGER PENDING")              # never a stop left behind
    assert p["realized"] == pytest.approx(5 * (101.45 - 100.3) + 5 * (100.45 - 100.3), abs=0.01)


def test_an_entry_that_does_not_fill_is_cancelled_and_skipped(tmp_path):
    r = Rig(tmp_path)
    r.kite.auto_fill = False
    r.resume()
    r.paper()
    r.tick()
    r.tick(seconds=11)
    r.tick()
    assert r.pos()["state"] == "SKIPPED" and r.pos()["closed_why"] == "entry cancelled"
    assert r.kite.find("LIMIT", "CANCELLED") and not r.kite.placed("SL")


def test_an_old_paper_entry_is_never_chased(tmp_path):
    r = Rig(tmp_path)
    r.resume()
    r.paper(at=r.now - timedelta(minutes=5))
    r.tick()
    assert not r.store.positions(DAY) and not r.kite.placed()


def test_exit_reprices_then_goes_market(tmp_path):
    r = Rig(tmp_path)
    r.resume()
    t = r.paper()
    r.tick(); r.tick()
    r.kite.auto_fill = False
    t.update(exit_at=r.now.isoformat(), exit=101.0, reason="trail", fills=[{"px": 101.0, "lots": 500, "reason": "trail"}])
    r.tick(); r.tick()                                         # stop cancelled, LIMIT exit 0.5% under, on a tick
    assert r.kite.placed("LIMIT")[-1]["price"] == 100.45
    r.tick(seconds=9); r.tick()                                # not filled: re-priced at 1%
    assert r.kite.placed("LIMIT")[-1]["price"] == 99.95
    r.tick(seconds=9)
    r.kite.auto_fill = True
    r.tick()                                                   # then MARKET
    market = r.kite.placed("MARKET")
    assert len(market) == 1 and market[0]["market_protection"] == -1
    r.tick()
    assert r.pos()["state"] == "CLOSED"


def test_an_uncertain_placement_is_found_by_its_tag(tmp_path):
    r = Rig(tmp_path)
    r.resume()
    r.kite.lose_response = True                                # the order is made but the answer is lost
    r.paper()
    r.tick()
    assert r.pos()["state"] == "ENTRY_PENDING" and r.pos()["entry"]["id"] is None
    r.tick()
    assert r.pos()["state"] == "OPEN" and len(r.kite.placed("LIMIT")) == 1     # adopted, never sent twice
    audit = [o for (o,) in X.sqlite3.connect(r.store.path).execute("SELECT outcome FROM audit")]
    assert "UNCERTAIN" in audit


def test_a_refused_entry_is_skipped_with_kites_reason(tmp_path):
    r = Rig(tmp_path)
    r.resume()
    r.kite.refuse = "Insufficient funds"
    r.paper()
    r.tick()
    assert r.pos()["state"] == "SKIPPED" and "Insufficient funds" in r.pos()["closed_why"]


def test_square_off_closes_everything_at_market(tmp_path):
    r = Rig(tmp_path)
    r.resume()
    r.paper()
    r.tick(); r.tick()
    r.now = r.now.replace(hour=15, minute=15, second=0)
    r.tick(); r.tick(); r.tick()
    assert r.kite.placed("MARKET") and r.pos()["state"] == "CLOSED" and "square-off" in r.pos()["closed_why"]
    r.paper(at=r.now.replace(second=0))                       # after entry_until: no new entries
    r.tick()
    assert r.store.positions(DAY)[f"AAA|{r.now.replace(second=0).isoformat()}"]["closed_why"].startswith("after")


def test_daily_loss_limit_closes_and_locks_the_day(tmp_path):
    r = Rig(tmp_path, test_qty=100, daily_loss_limit=500)
    r.resume()
    t = r.paper()
    r.tick(); r.tick()
    t["_price"] = 94.0                                          # 100 shares x -6.3 = -630 floating
    r.tick(); r.tick(); r.tick()
    st = r.store.get("status")
    assert st["locked"] and st["paused"] and r.pos()["state"] == "CLOSED"
    r.store.command("resume")
    r.tick()
    assert r.store.get("status")["paused"] is True               # resume refused for the rest of the day


def test_a_position_mismatch_pauses_entries(tmp_path):
    r = Rig(tmp_path)
    r.resume()
    r.paper()
    r.tick(); r.tick()
    r.kite.orders["9999"] = {"order_id": "9999", "tag": "manual", "quantity": 3, "status": "COMPLETE",
                             "filled_quantity": 3, "average_price": 100, "tradingsymbol": "AAA",
                             "transaction_type": "BUY", "order_type": "MARKET", "status_message": None}
    r.tick(seconds=61)
    st = r.store.get("status")
    assert st["paused"] and st["attention"] == ["AAA: Zerodha 4, executor 1"]


def test_sizing_by_risk_exposure_and_margin(tmp_path):
    r = Rig(tmp_path, test_qty=0, capital=100000, risk_pct=0.5, leverage=4, max_exposure=300000)
    r.resume()
    r.paper(entry=100.0, stop=99.0)                             # 500 risk / 1.0 = 500 shares, 50,000 of stock
    r.tick()
    assert r.kite.placed("LIMIT")[0]["quantity"] == 500
    r.paper(symbol="BBB", entry=100.0, stop=99.9)               # 5,000 shares wanted; capped at 300,000 / 100
    r.tick()
    assert r.kite.placed("LIMIT")[1]["quantity"] == 3000
    r.paper(symbol="AAA", entry=100.0, stop=99.95, at=r.now.replace(second=30))
    r.tick()
    # margin used: 3,500 shares x 100.30 / 4 = 87,762.50; free 12,237.50 x 4 / 100 = 489 shares
    assert r.kite.placed("LIMIT")[2]["quantity"] == 489


def test_a_restart_keeps_managing_open_positions(tmp_path):
    r = Rig(tmp_path)
    r.resume()
    t = r.paper()
    r.tick(); r.tick()
    again = X.StockExecutor(r.store, lambda day: [dict(x) for x in r.trades],
                            live_broker_factory=lambda: X.KiteEquityBroker(r.kite, r.store),
                            clock=lambda: r.now, environ={"STOCK_LIVE_CONFIRM": X.LIVE_CONFIRM},
                            monotonic=lambda: r.mono)
    r.ex = again
    t.update(exit_at=r.now.isoformat(), exit=101.0, reason="trail", fills=[{"px": 101.0, "lots": 500, "reason": "trail"}])
    r.tick(); r.tick(); r.tick()
    assert r.pos()["state"] == "CLOSED" and r.store.get("status")["paused"] is True


def test_flatten_from_the_dashboard(tmp_path):
    r = Rig(tmp_path)
    r.resume()
    r.paper()
    r.tick(); r.tick()
    r.store.command("flatten")
    r.tick(); r.tick(); r.tick()
    assert r.pos()["state"] == "CLOSED" and r.store.get("status")["paused"] is True


def test_dry_run_sends_nothing(tmp_path):
    r = Rig(tmp_path, mode="dry_run", confirm=False)
    r.resume()
    t = r.paper()
    r.tick(); r.tick()
    assert r.pos()["state"] == "OPEN" and r.pos()["mode"] == "dry_run"
    t.update(exit_at=r.now.isoformat(), exit=102.0, reason="target", fills=[{"px": 102.0, "lots": 500, "reason": "target"}])
    r.tick(); r.tick(); r.tick()
    assert r.pos()["state"] == "CLOSED" and r.pos()["realized"] == pytest.approx(2.0)
    assert not r.kite.calls
    assert r.store.get("status")["realized"] == {"live": 0.0, "dry_run": 2.0}


def test_switching_off_still_finishes_open_positions(tmp_path):
    r = Rig(tmp_path, mode="dry_run", confirm=False)
    r.resume()
    t = r.paper()
    r.tick(); r.tick()
    r.store.save_settings(X.ExecSettings.from_dict({"mode": "off"}))
    t.update(exit_at=r.now.isoformat(), exit=101.0, reason="trail", fills=[{"px": 101.0, "lots": 500, "reason": "trail"}])
    r.tick(); r.tick(); r.tick()
    assert r.pos()["state"] == "CLOSED"


def test_kite_session_failure_blocks_entries(tmp_path):
    r = Rig(tmp_path)
    r.kite.session = False
    r.resume()
    r.paper()
    r.tick()
    assert r.pos()["closed_why"] == "Kite session failed" and r.store.get("status")["kite_session"] is False


def test_read_status_for_the_dashboard(tmp_path):
    r = Rig(tmp_path)
    r.paper()
    r.tick()
    out = X.read_status(r.store.path)
    assert out["available"] and out["settings"]["mode"] == "live" and out["positions"][0]["state"] == "SKIPPED"
    assert any(e["kind"] == "EXECUTOR_START" for e in out["events"])
    assert X.read_status(tmp_path / "missing.sqlite3")["available"] is False


def test_dashboard_endpoints(tmp_path):
    from fastapi.testclient import TestClient
    from quick_scalp_live.dashboard import DashboardServer
    from quick_scalp_live.store import StateStore
    server = DashboardServer("127.0.0.1", 0, "op", "pw", lambda: {}, lambda a, p: {"ok": True},
                             store=StateStore(tmp_path / "quick_scalp_live.sqlite3"))
    client, auth = TestClient(server.app), ("op", "pw")
    hdr = {"X-Requested-With": "quick-scalp-dashboard"}
    assert client.get("/api/stock-exec", auth=auth).json()["available"] is False
    r = client.put("/api/stock-exec/settings", json={"settings": {"mode": "dry_run", "capital": 50000}}, auth=auth, headers=hdr)
    assert r.status_code == 200 and r.json()["settings"]["capital"] == 50000
    r = client.put("/api/stock-exec/settings", json={"settings": {"mode": "live"}}, auth=auth, headers=hdr)
    assert r.status_code == 422 and "LIVE" in r.json()["error"]
    r = client.put("/api/stock-exec/settings", json={"settings": {"mode": "live"}, "confirm": "LIVE"}, auth=auth, headers=hdr)
    assert r.status_code == 200
    assert client.put("/api/stock-exec/settings", json={"settings": {"leverage": 9}}, auth=auth, headers=hdr).status_code == 422
    assert client.post("/api/stock-exec/command", json={"command": "flatten"}, auth=auth).status_code == 403   # header
    assert client.post("/api/stock-exec/command", json={"command": "flatten"}, auth=auth, headers=hdr).status_code == 200
    assert client.post("/api/stock-exec/command", json={"command": "buy"}, auth=auth, headers=hdr).status_code == 422
    store = X.ExecStore(tmp_path / X.DB_FILE)
    assert store.settings().mode == "live" and store.settings().capital == 50000
    assert [c for _, c in store.pending_commands()] == ["flatten"]
    body = client.get("/api/stock-exec", auth=auth).json()
    assert body["available"] and body["settings"]["mode"] == "live"


def test_fixed_margin_per_trade_sizing(tmp_path):
    # deploy Rs10,000 of margin a trade at 4x: Rs40,000 of stock
    r = Rig(tmp_path, test_qty=0, size_mode="fixed", per_trade_margin=10000, leverage=4)
    r.resume()
    r.paper(entry=200.0, stop=199.0)
    r.tick()
    assert r.kite.placed("LIMIT")[0]["quantity"] == 200


def test_percent_of_available_capital_sizing(tmp_path):
    # 25% of the free Rs1,00,000 at 4x = Rs1,00,000 of stock; then 25% of what is still free
    r = Rig(tmp_path, test_qty=0, size_mode="pct", alloc_pct=25, leverage=4, capital=100000, max_exposure=500000)
    r.resume()
    r.paper(entry=100.0, stop=99.0)
    r.tick()
    first = r.kite.placed("LIMIT")[0]["quantity"]
    assert first == 1000
    r.paper(symbol="BBB", entry=100.0, stop=99.0)
    r.tick()
    used = first * 100.3 / 4                                    # filled at the 0.3% limit
    assert r.kite.placed("LIMIT")[1]["quantity"] == int((100000 - used) * 0.25 * 4 // 100.0)


def test_test_shares_override_every_sizing(tmp_path):
    r = Rig(tmp_path, test_qty=1, size_mode="pct", alloc_pct=50)
    r.resume()
    r.paper()
    r.tick()
    assert r.kite.placed("LIMIT")[0]["quantity"] == 1
    with pytest.raises(ValueError):
        X.ExecSettings.from_dict({"size_mode": "lots"})
    with pytest.raises(ValueError):
        X.ExecSettings.from_dict({"size_mode": "fixed", "per_trade_margin": 500000, "capital": 100000})
