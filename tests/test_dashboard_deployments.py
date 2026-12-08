from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
import pytest

from quick_scalp_live.dashboard import DashboardServer
from quick_scalp_live.deployments import MAX_ACTIVE, param_specs
from quick_scalp_live.marketdata import DhanApiError
from quick_scalp_live.models import Candle, Instrument
from quick_scalp_live.runner import TradingBot

AUTH = ("operator", "a-long-dashboard-password")
HEADERS = {"X-Requested-With": "quick-scalp-dashboard"}


def server(candles=None, status=None):
    calls = []

    def control(action, payload):
        calls.append((action, payload))
        return {"ok": True, "message": "accepted"}

    app = DashboardServer("127.0.0.1", 8787, AUTH[0], AUTH[1],
                          status or (lambda: {"ok": True, "deployments": []}), control,
                          candles_provider=candles)
    return TestClient(app.app), calls


def test_new_pages_and_chart_library_require_auth_and_are_served_locally():
    client, _ = server()
    for path in ("/updated", "/strategy", "/trades", "/assets/lightweight-charts.js",
                 "/assets/nav.js", "/api/trades"):
        assert client.get(path).status_code == 401
    updated = client.get("/updated", auth=AUTH)
    assert updated.status_code == 200 and "<title>Dashboard</title>" in updated.text
    assert 'data-view="live"' in updated.text                 # Live / Paper views
    for page in ("/updated", "/strategy", "/trades", "/simulation", "/admin", "/"):
        assert '<script src="/assets/nav.js"></script>' in client.get(page, auth=AUTH).text, page
    nav = client.get("/assets/nav.js", auth=AUTH)
    assert nav.status_code == 200 and "Trade log" in nav.text and "Simulator" in nav.text
    # Same-origin script only: the CSP forbids CDNs, so the page must not use one.
    assert '<script src="/assets/lightweight-charts.js">' in updated.text
    assert "cdn.jsdelivr" not in updated.text and "unpkg" not in updated.text
    assert "TradingView" in updated.text                      # licence attribution
    assert "<title>Strategy Deployments</title>" in client.get("/strategy", auth=AUTH).text
    assert "<title>Trade Log</title>" in client.get("/trades", auth=AUTH).text
    library = client.get("/assets/lightweight-charts.js", auth=AUTH)
    assert library.status_code == 200
    assert library.headers["content-type"].startswith("application/javascript")
    assert "createChart" in library.text and "Apache License 2.0" in library.text
    csp = library.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "cdn" not in csp


def test_main_dashboard_links_to_the_new_pages():
    client, _ = server()
    html = client.get("/", auth=AUTH).text
    assert 'href="/updated"' in html and 'href="/strategy"' in html


def test_deployment_routes_forward_to_the_control_action():
    client, calls = server()
    assert client.post("/api/deployments", auth=AUTH, json={"type": "N2"}).status_code == 403
    created = client.post("/api/deployments", auth=AUTH, headers=HEADERS,
                          json={"type": "QS_NIFTY", "name": "A", "params": {"entry_lots": 2}})
    assert created.status_code == 200
    assert calls[-1] == ("deployment_control", {
        "type": "QS_NIFTY", "name": "A", "params": {"entry_lots": 2}, "command": "create"})

    assert client.put("/api/deployments/NIFTY_QS1_EXISTING", auth=AUTH, headers=HEADERS,
                      json={"params": {"sl_points": 5}}).status_code == 200
    assert calls[-1] == ("deployment_control", {
        "params": {"sl_points": 5}, "command": "update", "id": "NIFTY_QS1_EXISTING"})

    for command in ("start", "pause", "exit", "retire"):
        response = client.post(f"/api/deployments/NIFTY_QS1_EXISTING/{command}", auth=AUTH, headers=HEADERS)
        assert response.status_code == 200
        assert calls[-1] == ("deployment_control", {"command": command, "id": "NIFTY_QS1_EXISTING"})
    edited = client.post("/api/deployments/NIFTY_N23_INDEX_CONSENSUS/position", auth=AUTH, headers=HEADERS,
                         json={"target_price": 90})
    assert edited.status_code == 200
    assert calls[-1] == ("deployment_control", {
        "target_price": 90, "command": "position", "id": "NIFTY_N23_INDEX_CONSENSUS"})
    trailed = client.post("/api/deployments/NIFTY_N23_INDEX_CONSENSUS/trail", auth=AUTH, headers=HEADERS,
                          json={"mode": "HELD_ST_3M", "lots": 1})
    assert trailed.status_code == 200
    assert calls[-1] == ("deployment_control", {
        "mode": "HELD_ST_3M", "lots": 1, "command": "trail", "id": "NIFTY_N23_INDEX_CONSENSUS"})
    assert client.post("/api/deployments/NIFTY_QS1_EXISTING/destroy",
                       auth=AUTH, headers=HEADERS).status_code == 404
    assert client.post("/api/deployments/NIFTY_QS1_EXISTING/start", auth=AUTH).status_code == 403


def test_control_errors_surface_with_their_status_and_message():
    app = DashboardServer("127.0.0.1", 8787, AUTH[0], AUTH[1], lambda: {},
                          lambda action, payload: {"ok": False, "status_code": 422, "error": "Lots must be 1-100"})
    response = TestClient(app.app).post("/api/deployments", auth=AUTH, headers=HEADERS, json={"type": "N2"})
    assert response.status_code == 422 and "Lots must be 1-100" in response.json()["detail"]


def test_deployment_list_comes_from_status_and_carries_the_form_schema():
    rows = [{"strategy_id": "NIFTY_QS1_EXISTING", "deployment": {"id": "NIFTY_QS1_EXISTING"}}]
    client, calls = server(status=lambda: {"ok": True, "deployments": rows})
    body = client.get("/api/deployments", auth=AUTH).json()
    assert body["deployments"] == rows and body["max_active"] == MAX_ACTIVE
    assert set(body["types"]) == {"QS_NIFTY", "QS_SENSEX", "N2", "ST_SENSEX", "ST3_NIFTY"} == set(body["params"])
    assert calls == []                                       # reads never touch the trading queue
    keys = {p["key"] for p in param_specs()["N2"]}
    assert {"entry_lots", "target_points", "sl_points", "exit_rule", "funds_percent"} <= keys
    for specs in param_specs().values():                     # every field is self-describing
        for spec in specs:
            assert spec["kind"] in {"int", "number", "select", "ladder", "bool"} and "default" in spec


def test_candles_endpoint_maps_provider_results_to_http():
    results = {
        "ok": {"ok": True, "security_id": "13", "tf": 1, "candles": [{"time": 1}]},
        "pending": {"ok": False, "pending": True, "status_code": 202, "error": "refreshing"},
        "missing": {"ok": False, "status_code": 404, "error": "Instrument is not subscribed yet"},
        "bad": {"ok": False, "status_code": 422, "error": "tf must be 1, 3 or 5"},
    }
    seen = []

    def provider(security_id, tf):
        seen.append((security_id, tf))
        return results[{"13": "ok", "p": "pending", "m": "missing"}.get(security_id, "bad")]

    client, calls = server(candles=provider)
    assert client.get("/api/candles?security_id=13&tf=3").status_code == 401
    assert client.get("/api/candles", params={"security_id": "13", "tf": 3}, auth=AUTH).json()["ok"] is True
    assert seen[-1] == ("13", 3)
    assert client.get("/api/candles", params={"security_id": "p"}, auth=AUTH).status_code == 202
    assert client.get("/api/candles", params={"security_id": "m"}, auth=AUTH).status_code == 404
    assert client.get("/api/candles", params={"security_id": "x", "tf": 9}, auth=AUTH).status_code == 422
    assert calls == []
    no_provider, _ = server()
    assert no_provider.get("/api/candles", params={"security_id": "13"}, auth=AUTH).status_code == 503
    assert no_provider.get("/api/candles", params={"security_id": "13"}).status_code == 401


# ---- TradingBot.candles(): the real provider -------------------------------

IST = ZoneInfo("Asia/Kolkata")
OPEN = datetime.now(IST).replace(hour=9, minute=15, second=0, microsecond=0)
INDEX = Instrument("13", "IDX_I", "INDEX", "NIFTY")


def bars(count):
    return [Candle("13", OPEN + timedelta(minutes=i), 100 + i, 101 + i, 99 + i, 100.5 + i, 10)
            for i in range(count)]


class FakeRest:
    def __init__(self, result):
        self._history_service, self.result, self.calls = object(), result, 0

    def cached_intraday(self, instrument, start, end, **kwargs):
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return list(self.result)


def bot_with(rest, running=None):
    bot = object.__new__(TradingBot)
    bot._subscribed_instruments = {"13": INDEX}
    bot.rest = rest
    bot.builder = type("B", (), {"running": lambda self, sid: running})()
    return bot


def test_bot_candles_shifts_times_to_ist_and_appends_the_forming_bar():
    forming = Candle("13", OPEN + timedelta(minutes=6), 106, 108, 105, 107, 3)
    result = bot_with(FakeRest(bars(6)), forming).candles("13", 1)
    rows = result["candles"]
    assert result["ok"] and len(rows) == 7 and result["symbol"] == "NIFTY"
    assert rows[0]["time"] == int(OPEN.timestamp()) + 19800    # 09:15 IST shown as 09:15 on a UTC axis
    assert rows[-1]["close"] == 107                            # live partial bar included
    assert [r["time"] for r in rows] == sorted(r["time"] for r in rows)


def test_bot_candles_aggregates_and_validates_and_reports_refreshing():
    assert [r["time"] for r in bot_with(FakeRest(bars(6))).candles("13", 3)["candles"]] == [
        int(OPEN.timestamp()) + 19800, int(OPEN.timestamp()) + 19800 + 180]
    assert bot_with(FakeRest(bars(2))).candles("13", 4)["status_code"] == 422
    assert bot_with(FakeRest(bars(2))).candles("999", 1)["status_code"] == 404
    pending = bot_with(FakeRest(DhanApiError("Finalized candles are refreshing in background"))).candles("13", 1)
    assert pending["status_code"] == 202 and pending["pending"] is True
    no_history = bot_with(FakeRest(bars(1)))
    no_history.rest._history_service = None                   # would otherwise do HTTP on a web thread
    assert no_history.candles("13", 1)["status_code"] == 503


def test_bot_candles_cache_protects_the_history_service_from_polling():
    rest = FakeRest(bars(5))
    bot = bot_with(rest)
    first, second = bot.candles("13", 1), bot.candles("13", 1)
    assert first is second and rest.calls == 1


def test_candles_endpoint_passes_supertrend_parameters_only_when_both_are_given():
    seen = []

    def provider(security_id, tf, st=None):
        seen.append((security_id, tf, st))
        return {"ok": True, "security_id": security_id, "tf": tf, "candles": []}

    client, _ = server(candles=provider)
    client.get("/api/candles", params={"security_id": "13", "tf": 3, "st_period": 21, "st_mult": 1}, auth=AUTH)
    client.get("/api/candles", params={"security_id": "13", "tf": 1, "st_period": 21}, auth=AUTH)
    assert seen == [("13", 3, (21, 1.0)), ("13", 1, None)]


class WarmupRest(FakeRest):
    """Answers with yesterday's bars plus today's, like the 7-day history read."""
    def __init__(self, today, warmup):
        super().__init__(warmup + today)
        self.starts = []

    def cached_intraday(self, instrument, start, end, **kwargs):
        self.starts.append(start)
        return super().cached_intraday(instrument, start, end, **kwargs)


def test_bot_candles_supertrend_uses_the_warmup_and_returns_only_today():
    from quick_scalp_live.indicators import calculate_supertrend
    import math
    yesterday = OPEN - timedelta(days=1)
    warmup = [Candle("13", yesterday + timedelta(minutes=i), 100 + 3 * math.sin(i / 4), 102 + 3 * math.sin(i / 4),
                     98 + 3 * math.sin(i / 4), 100 + 3 * math.sin(i / 5), 10) for i in range(60)]
    today = [Candle("13", OPEN + timedelta(minutes=i), 100 + i % 7, 103 + i % 7, 97 + i % 7, 101 + i % 5, 10)
             for i in range(8)]
    rest = WarmupRest(today, warmup)
    result = bot_with(rest).candles("13", 1, st=(21, 1))
    assert rest.starts[0] <= OPEN - timedelta(days=7)                  # same warm-up window as the strategies
    assert len(result["candles"]) == 8                                   # only today's bars are drawn
    assert len(result["supertrend"]) == 8                                # but today's ST already exists at 09:15
    expected = calculate_supertrend(warmup + today, 21, 1.0)
    assert result["st"]["value"] == pytest.approx(round(expected.supertrend, 2))
    assert result["st"]["trend"] == expected.trend
    assert bot_with(FakeRest(bars(3))).candles("13", 1, st=(1, 1))["status_code"] == 422


def test_bot_candles_supertrend_falls_back_to_plain_candles_while_warming_up():
    class Partial(FakeRest):
        def cached_intraday(self, instrument, start, end, **kwargs):
            if start < OPEN:
                raise DhanApiError("Finalized candles are refreshing in background")
            return super().cached_intraday(instrument, start, end, **kwargs)
    result = bot_with(Partial(bars(5))).candles("13", 1, st=(21, 1))
    assert result["ok"] and len(result["candles"]) == 5 and result["st_pending"] is True


def test_bot_candles_15m_timeframe_and_multi_timeframe_supertrend():
    """The strike popup: a 15m chart, and ST(21,1) on 1/3/5/15m from one history read."""
    from quick_scalp_live.indicators import calculate_supertrend
    from quick_scalp_live.marketdata import aggregate_1m_to_3m, aggregate_1m_to_15m
    import math
    yesterday = OPEN - timedelta(days=1)
    warmup = [Candle("13", yesterday + timedelta(minutes=i), 100 + 3 * math.sin(i / 4), 102 + 3 * math.sin(i / 4),
                     98 + 3 * math.sin(i / 4), 100 + 3 * math.sin(i / 5), 10) for i in range(375)]
    today = [Candle("13", OPEN + timedelta(minutes=i), 100 + i % 7, 103 + i % 7, 97 + i % 7, 101 + i % 5, 10)
             for i in range(31)]
    rest = WarmupRest(today, warmup)
    bot = bot_with(rest)
    plain = bot_with(FakeRest(today)).candles("13", 15)
    assert [r["time"] for r in plain["candles"]] == [int(OPEN.timestamp()) + 19800 + 900 * i for i in range(2)]
    result = bot.candles("13", 3, st=(21, 1), st_tfs=(15, 1, 3, 5, 3))
    assert rest.calls == 1                                                 # one read for every timeframe
    multi = result["st_multi"]
    assert sorted(multi, key=int) == ["1", "3", "5", "15"]
    for tf, group in ((1, warmup + today), (3, aggregate_1m_to_3m(warmup + today)),
                      (15, aggregate_1m_to_15m(warmup + today))):
        expected = calculate_supertrend(group, 21, 1.0)
        assert multi[str(tf)]["value"] == pytest.approx(round(expected.supertrend, 2))
        assert multi[str(tf)]["trend"] == expected.trend
    fifteen = multi["15"]["series"]
    assert fifteen[0]["time"] < int(OPEN.timestamp()) + 19800              # yesterday's last value carries to 09:15
    assert [pt["time"] for pt in fifteen[1:]] == [int(OPEN.timestamp()) + 19800 + 900 * i for i in range(2)]
    assert multi["3"]["value"] == result["st"]["value"]                    # same as the chart's own line
    assert bot.candles("13", 3, st=(21, 1), st_tfs=(15, 1, 3, 5)) is result  # cached per timeframe set
    assert bot.candles("13", 3, st=(21, 1), st_tfs=(2,))["status_code"] == 422
    assert bot.candles("13", 10)["status_code"] == 422


def test_candles_endpoint_passes_supertrend_timeframes():
    seen = []

    def provider(security_id, tf, st=None, st_tfs=()):
        seen.append((tf, st, st_tfs))
        return {"ok": True, "security_id": security_id, "tf": tf, "candles": []}

    client, _ = server(candles=provider)
    params = {"security_id": "13", "tf": 15, "st_period": 21, "st_mult": 1}
    assert client.get("/api/candles", params=dict(params, st_tfs="1,3,5,15"), auth=AUTH).status_code == 200
    assert client.get("/api/candles", params=params, auth=AUTH).status_code == 200
    assert client.get("/api/candles", params=dict(params, st_tfs="1,x"), auth=AUTH).status_code == 422
    assert seen == [(15, (21, 1.0), (1, 3, 5, 15)), (15, (21, 1.0), ())]


def test_clone_and_ladder_commands_forward_their_body():
    client, calls = server()
    headers = {"X-Requested-With": "quick-scalp-dashboard"}
    ladder = [{"trigger": "points", "value": 10, "qty": "lots", "amount": 1}]
    assert client.post("/api/deployments/NIFTY_N21_INDEX_CONSENSUS/ladder", auth=AUTH, headers=headers,
                       json={"exit_ladder": ladder, "target_percent": 30}).status_code == 200
    assert client.post("/api/deployments/NIFTY_N21_INDEX_CONSENSUS/clone", auth=AUTH, headers=headers,
                       json={"mode": "live", "confirm": "LIVE"}).status_code == 200
    assert client.post("/api/deployments/NIFTY_N21_INDEX_CONSENSUS/start", auth=AUTH,
                       headers=headers).status_code == 200
    assert calls[0] == ("deployment_control", {"exit_ladder": ladder, "target_percent": 30,
                                               "command": "ladder", "id": "NIFTY_N21_INDEX_CONSENSUS"})
    assert calls[1][1]["confirm"] == "LIVE" and calls[1][1]["command"] == "clone"
    assert calls[2][1] == {"command": "start", "id": "NIFTY_N21_INDEX_CONSENSUS"}


def test_name_preview_move_reference_and_builtin_park_endpoints(tmp_path):
    from quick_scalp_live.store import StateStore
    calls = []

    def control(action, payload):
        calls.append((action, payload))
        return {"ok": True, "message": "accepted"}

    app = DashboardServer("127.0.0.1", 8787, AUTH[0], AUTH[1], lambda: {"ok": True}, control,
                          store=StateStore(tmp_path / "s.sqlite3"))
    client = TestClient(app.app)
    params = {"entry_lots": 2, "exit_ladder": [{"trigger": "points", "value": 10, "qty": "lots", "amount": 2}],
              "exit_rule": "INDEX_ST_3M"}
    assert client.post("/api/deployments/name-preview", json={"type": "N2", "params": params}).status_code == 401
    named = client.post("/api/deployments/name-preview", json={"type": "N2", "params": params}, auth=AUTH)
    assert named.json()["name"] == "Nifty ST · 2L · T +10 all · trail 3m · no SL"
    assert client.post("/api/deployments/name-preview", json={"type": "X"}, auth=AUTH).status_code == 422
    ruled = {"entry_lots": 1, "target_points": 9, "sl_rule": "TARGET", "sl_multiple": 3}
    preview = client.post("/api/deployments/name-preview", json={"type": "N2", "params": ruled}, auth=AUTH).json()
    assert preview["name"].endswith("SL 27 (3×T)") and preview["note"] is None
    ruled["sl_rule"] = "MEDIAN_MOVE"                          # no trades yet: the form says why
    preview = client.post("/api/deployments/name-preview", json={"type": "N2", "params": ruled}, auth=AUTH).json()
    assert "at least 20" in preview["note"]
    allow = "/api/deployments/NIFTY_N21_INDEX_CONSENSUS/allow-entries"
    assert client.post(allow, json={"count": 2}, auth=AUTH).status_code == 403
    assert client.post(allow, json={"count": 2}, auth=AUTH, headers=HEADERS).status_code == 200
    assert calls[-1] == ("deployment_control", {"count": 2, "command": "allow-entries",
                                                "id": "NIFTY_N21_INDEX_CONSENSUS"})
    ref = client.get("/api/move-reference?index=NIFTY&family=ST", auth=AUTH).json()
    assert ref["ok"] and ref["legs"] == 0 and [b["key"] for b in ref["buckets"]] == ["0", "1", "2-3", "4+"]
    assert client.get("/api/move-reference?execution_mode=x", auth=AUTH).status_code == 422
    # Parking needs the control header (like every other control) and goes to the trading thread.
    assert client.post("/api/builtins/EXISTING/unpark", auth=AUTH).status_code == 403
    assert client.post("/api/builtins/EXISTING/unpark", auth=AUTH, headers=HEADERS).status_code == 200
    assert calls[-1] == ("builtin_park", {"strategy_id": "EXISTING", "parked": False})
    assert client.post("/api/builtins/EXISTING/nope", auth=AUTH, headers=HEADERS).status_code == 404
