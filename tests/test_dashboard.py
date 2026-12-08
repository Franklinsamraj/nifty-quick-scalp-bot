from datetime import date

from fastapi.testclient import TestClient

from quick_scalp_live.dashboard import DashboardServer
from quick_scalp_live.store import StateStore


def test_dashboard_auth_status_and_control_header():
    calls = []

    def status():
        return {"ok": True, "phase": "MONITORING",
                "timestamp": "2026-09-07T10:00:00+05:30",
                "expiry": date(2026, 9, 10).isoformat()}

    def control(action, payload):
        calls.append((action, payload))
        return {"ok": True, "message": "accepted"}

    server = DashboardServer(
        "127.0.0.1", 8787, "operator", "a-long-dashboard-password",
        status, control)
    client = TestClient(server.app)

    assert client.get("/healthz").status_code == 200
    assert client.get("/").status_code == 401
    assert client.get("/", auth=("operator", "a-long-dashboard-password")).status_code == 200
    assert client.get("/api/status", auth=("operator", "a-long-dashboard-password")).json()[
        "phase"] == "MONITORING"
    assert client.post("/api/pause", auth=(
        "operator", "a-long-dashboard-password")).status_code == 403

    response = client.post(
        "/api/pause", auth=("operator", "a-long-dashboard-password"),
        headers={"X-Requested-With": "quick-scalp-dashboard"})
    assert response.status_code == 200
    assert calls == [("pause", {})]

    response = client.post("/risk/exit-and-reset", auth=("operator", "a-long-dashboard-password"),
                           headers={"X-Requested-With": "quick-scalp-dashboard"},
                           json={"strategy_id": "ALL"})
    assert response.status_code == 200
    assert calls[-1] == ("exit_and_reset", {"strategy_id": "ALL"})
    assert client.post("/risk/exit-and-reset", auth=("operator", "a-long-dashboard-password"),
                       json={"strategy_id": "ALL"}).status_code == 403

    token = "new-dhan-access-token-value-1234567890"
    response = client.put(
        "/api/credentials/access-token",
        auth=("operator", "a-long-dashboard-password"),
        headers={"X-Requested-With": "quick-scalp-dashboard"},
        json={"access_token": token})
    assert response.status_code == 200
    assert calls[-1] == ("update_access_token", {"access_token": token})


    response = client.post(
        "/api/operations/reset-dhan-connections",
        auth=("operator", "a-long-dashboard-password"),
        headers={"X-Requested-With": "quick-scalp-dashboard"})
    assert response.status_code == 200
    assert calls[-1] == ("reset_dhan_connections", {})

    response = client.post(
        "/api/operations/restart-service",
        auth=("operator", "a-long-dashboard-password"),
        headers={"X-Requested-With": "quick-scalp-dashboard"})
    assert response.status_code == 200
    assert calls[-1] == ("restart_service", {})

    for route, action in (("emergency-halt", "emergency_halt"),
                          ("resume-monitoring", "resume_monitoring")):
        response = client.post(
            "/api/operations/" + route,
            auth=("operator", "a-long-dashboard-password"),
            headers={"X-Requested-With": "quick-scalp-dashboard"})
        assert response.status_code == 200
        assert calls[-1] == (action, {})
    response = client.post(
        "/api/operations/clear-bot-state",
        auth=("operator", "a-long-dashboard-password"),
        headers={"X-Requested-With": "quick-scalp-dashboard"},
        json={"confirmation": "CLEAR BOT STATE"})
    assert response.status_code == 200
    assert calls[-1] == ("clear_bot_state", {"confirmation": "CLEAR BOT STATE"})
    assert client.post(
        "/api/operations/emergency-halt",
        auth=("operator", "a-long-dashboard-password")).status_code == 403
    dashboard = client.get(
        "/", auth=("operator", "a-long-dashboard-password")).text
    assert 'id="overall-live-funds"' in dashboard
    assert "function overallLiveFunds(status)" in dashboard


def test_performance_endpoint_uses_read_only_store_analytics(tmp_path):
    store = StateStore(tmp_path / "performance.sqlite3")
    server = DashboardServer("127.0.0.1", 8787, "operator",
                             "a-long-dashboard-password", lambda: {},
                             lambda *_: {"ok": True}, store=store)
    client = TestClient(server.app)
    response = client.get("/api/performance?start=2026-11-01&end=2026-11-30",
                          auth=("operator", "a-long-dashboard-password"))
    assert response.status_code == 200
    assert response.json()["metrics"]["trade_count"] == 0
    assert response.json()["costs"]["status"] == "UNAVAILABLE"
    assert client.get("/api/performance?start=bad-date",
                      auth=("operator", "a-long-dashboard-password")).status_code == 422


def test_dashboard_multi_strategy_and_risk_endpoints():
    calls = []

    def status():
        return {
            "ok": True,
            "phase": "MONITORING",
            "existing_strategy": {
                "strategy_id": "EXISTING",
                "product_type": "INTRADAY",
                "enabled": True,
                "phase": "MONITORING",
                "realized_pnl": 500.0,
            },
            "ma_crossover_strategy": {
                "strategy_id": "NIFTY_MA_CROSSOVER",
                "product_type": "MARGIN",
                "enabled": True,
                "phase": "CALL_ARMED",
                "state": "CALL_ARMED",
                "realized_pnl": 750.0,
            },
            "global_risk": {
                "combined_realized_pnl": 1250.0,
            }
        }

    def conditions(now):
        return {
            "state": "CALL_ARMED",
            "armed_side": "CALL",
            "orb_completed": True,
            "call_3m_pass": True,
        }

    def control(action, payload):
        calls.append((action, payload))
        return {"ok": True, "message": f"{action} done"}

    server = DashboardServer(
        "127.0.0.1", 8787, "operator", "a-long-dashboard-password",
        status, control, conditions_provider=conditions)
    client = TestClient(server.app)
    auth = ("operator", "a-long-dashboard-password")
    headers = {"X-Requested-With": "quick-scalp-dashboard"}

    # 1. /strategies
    r_strat = client.get("/strategies", auth=auth)
    assert r_strat.status_code == 200
    data = r_strat.json()
    assert len(data["strategies"]) == 7
    assert data["strategies"][0]["strategy_id"] == "EXISTING"
    assert data["strategies"][1]["strategy_id"] == "NIFTY_MA_CROSSOVER"
    assert all(row["strategy_id"] != "NIFTY_15MIN_IB" for row in data["strategies"])
    assert data["strategies"][2]["strategy_id"] == "SENSEX_EXISTING"
    assert data["strategies"][3]["strategy_id"] == "SENSEX_MA_CROSSOVER"

    # Test S3 trail-sma9
    r_ma_sma9 = client.post("/strategies/ma-crossover/trail-sma9", auth=auth, headers=headers)
    assert r_ma_sma9.status_code == 200
    assert ("ma_trail_sma9", {}) in calls

    # 2. /strategies/vwma/status
    r_vwm = client.get("/strategies/vwma/status", auth=auth)
    assert r_vwm.status_code == 200
    assert r_vwm.json() == {}

    # 3. /strategies/vwma/conditions
    r_cond = client.get("/strategies/vwma/conditions", auth=auth)
    assert r_cond.status_code == 200
    assert r_cond.json()["conditions"]["armed_side"] == "CALL"

    # 4. /strategies/vwma/start
    r_vstart = client.post("/strategies/vwma/start", auth=auth, headers=headers)
    assert r_vstart.status_code == 200
    assert ("vwma_start", {}) in calls

    # 5. /risk/emergency-exit-all
    r_exit_all = client.post("/risk/emergency-exit-all", auth=auth, headers=headers)
    assert r_exit_all.status_code == 200
    assert ("emergency_exit_all", {}) in calls

    r_exit_paper = client.post("/risk/exit-paper-positions", auth=auth, headers=headers)
    assert r_exit_paper.status_code == 200
    assert ("exit_paper_positions", {}) in calls

    r_one_exit = client.post(
        "/positions/exit", auth=auth, headers=headers,
        json={"strategy_id": "NIFTY_VWMA", "trade_id": "trade-123"})
    assert r_one_exit.status_code == 200
    assert calls[-1] == ("exit_live_position", {
        "strategy_id": "NIFTY_VWMA", "trade_id": "trade-123"})
    assert client.post(
        "/positions/exit", auth=auth,
        json={"strategy_id": "NIFTY_VWMA", "trade_id": "trade-123"}).status_code == 403

    for sent, expected in (({}, False), ({"apply": True}, True), ({"apply": "yes"}, False)):
        assert client.post("/positions/reconcile", auth=auth, headers=headers, json={
            "strategy_id": "NIFTY_INDEX_CONSENSUS", "trade_id": "t-1", **sent}).status_code == 200
        assert calls[-1] == ("reconcile_position", {
            "strategy_id": "NIFTY_INDEX_CONSENSUS", "trade_id": "t-1", "apply": expected})
    assert client.post("/positions/reconcile", auth=auth, json={
        "strategy_id": "NIFTY_INDEX_CONSENSUS", "trade_id": "t-1"}).status_code == 403

    r_clear_stale = client.post(
        "/positions/clear-stale", auth=auth, headers=headers,
        json={"strategy_id": "NIFTY_INDEX_CONSENSUS", "trade_id": "stale-123",
              "confirmation": "CLEAR STALE ORDER"})
    assert r_clear_stale.status_code == 200
    assert calls[-1] == ("clear_stale_position", {
        "strategy_id": "NIFTY_INDEX_CONSENSUS", "trade_id": "stale-123",
        "confirmation": "CLEAR STALE ORDER"})

    r_profit = client.put(
        "/positions/pnl-target", auth=auth, headers=headers,
        json={"strategy_id": "NIFTY_VWMA", "threshold": 2000})
    assert r_profit.status_code == 200
    assert calls[-1] == ("position_pnl_target", {
        "strategy_id": "NIFTY_VWMA", "threshold": 2000})

    policy = {
        "allow_parallel_strategy_positions": False,
        "allow_opposite_strategy_positions": True,
    }
    r_policy = client.put(
        "/risk/entry-policy", auth=auth, headers=headers, json=policy)
    assert r_policy.status_code == 200
    assert ("cross_strategy_settings", policy) in calls

    # 6. /strategies/vwma/settings
    settings_payload = {
        "enable_orb_filter": True,
        "points_sl": 12.0,
        "points_target": 15.0,
        "entry_lots": 3,
        "enable_partial_exit": True,
        "partial_exit_lots": 1,
        "partial_target_points": 8.0,
        "after_partial_sl_action": "COST",
        "remaining_exit_condition": "TRAILING_3M_VWMA",
        "trailing_sl_condition": "3M_VWMA_RATCHET",
    }
    r_settings = client.put(
        "/strategies/vwma/settings", auth=auth, headers=headers, json=settings_payload)
    assert r_settings.status_code == 200
    assert ("vwma_settings", settings_payload) in calls

    # 7. /strategies/vwma/settings/reset
    r_reset = client.post(
        "/strategies/vwma/settings/reset", auth=auth, headers=headers)
    assert r_reset.status_code == 200
    assert ("vwma_settings_reset", {}) in calls

    # 8. Active Position Controls
    # S2 Partial Exit
    r_pe = client.post("/strategies/vwma/partial-exit", auth=auth, headers=headers)
    assert r_pe.status_code == 200
    assert ("vwma_partial_exit", {}) in calls

    # S2 Trail to Cost
    r_tc2 = client.post("/strategies/vwma/trail-cost", auth=auth, headers=headers)
    assert r_tc2.status_code == 200
    assert ("vwma_trail_cost", {}) in calls

    # S2 Modify Position
    r_mp2 = client.post("/strategies/vwma/modify-position", auth=auth, headers=headers, json={"stop_price": 55.0, "target_price": 75.0})
    assert r_mp2.status_code == 200
    assert ("vwma_modify_position", {"stop_price": 55.0, "target_price": 75.0}) in calls

    # S1 Trail to Cost
    r_tc1 = client.post("/strategies/existing/trail-cost", auth=auth, headers=headers)
    assert r_tc1.status_code == 200
    assert ("existing_trail_cost", {}) in calls

    # S1 Modify Position
    r_mp1 = client.post("/strategies/existing/modify-position", auth=auth, headers=headers, json={"stop_price": 80.0, "target_price": 100.0})
    assert r_mp1.status_code == 200
    assert ("existing_modify_position", {"stop_price": 80.0, "target_price": 100.0}) in calls


def test_dashboard_mode_controls_and_today_trades():
    calls = []

    def status():
        return {
            "ok": True,
            "existing_strategy": {"strategy_id": "EXISTING", "mode": "paper"},
            "vwma_strategy": {"strategy_id": "NIFTY_VWMA", "mode": "live"},
            "recent": {
                "trades": [
                    {"trade_id": "T1", "strategy_id": "EXISTING", "mode": "paper", "trading_date": date.today().isoformat()},
                    {"trade_id": "T2", "strategy_id": "EXISTING", "mode": "live", "trading_date": "2020-01-01"},
                    {"trade_id": "T3", "strategy_id": "NIFTY_VWMA", "mode": "live", "trading_date": date.today().isoformat()},
                ]
            }
        }

    def control(action, payload):
        calls.append((action, payload))
        return {"ok": True, "message": f"{action} done"}

    server = DashboardServer("127.0.0.1", 8787, "operator", "a-long-dashboard-password", status, control)
    client = TestClient(server.app)
    auth = ("operator", "a-long-dashboard-password")
    headers = {"X-Requested-With": "quick-scalp-dashboard"}

    # Mode endpoints
    r1 = client.post("/strategies/existing/mode", auth=auth, headers=headers, json={"mode": "live"})
    assert r1.status_code == 200
    assert ("existing_set_mode", {"mode": "live"}) in calls

    r2 = client.post("/strategies/vwma/mode", auth=auth, headers=headers, json={"mode": "paper"})
    assert r2.status_code == 200
    assert ("vwma_set_mode", {"mode": "paper"}) in calls

    # Invalid mode validation
    r_bad = client.post("/strategies/existing/mode", auth=auth, headers=headers, json={"mode": "invalid"})
    assert r_bad.status_code == 422

    # Today's trades endpoints
    r_ex_trades = client.get("/strategies/existing/trades/today", auth=auth)
    assert r_ex_trades.status_code == 200
    assert len(r_ex_trades.json()["trades"]) == 1
    assert r_ex_trades.json()["trades"][0]["trade_id"] == "T1"

    r_vw_trades = client.get("/strategies/vwma/trades/today", auth=auth)
    assert r_vw_trades.status_code == 200
    assert len(r_vw_trades.json()["trades"]) == 1
    assert r_vw_trades.json()["trades"][0]["trade_id"] == "T3"


def test_dashboard_unlock_and_defaults_endpoints():
    calls = []

    def status():
        return {"ok": True, "phase": "MONITORING"}

    def control(action, payload):
        calls.append((action, payload))
        return {"ok": True, "message": f"{action} processed"}

    server = DashboardServer("127.0.0.1", 8787, "operator", "a-long-dashboard-password", status, control)
    client = TestClient(server.app)
    auth = ("operator", "a-long-dashboard-password")
    headers = {"X-Requested-With": "quick-scalp-dashboard"}

    # 1. Existing unlock
    r_unl = client.post("/strategies/existing/unlock", auth=auth, headers=headers)
    assert r_unl.status_code == 200
    assert calls[-1] == ("existing_unlock", {})

    # 2. Existing defaults
    s1_defs = {"lots": 2, "max_loss_per_trade": 1500.0, "target_points": 12.0, "trailing_sl_points": 8.0, "max_trades_per_strike": 3}
    r_s1_def = client.post("/strategies/existing/defaults", auth=auth, headers=headers, json=s1_defs)
    assert r_s1_def.status_code == 200
    assert calls[-1] == ("existing_defaults", s1_defs)

    # 3. VWMA defaults
    s2_defs = {"entry_lots": 3, "points_sl": 12.5, "points_target": 18.0}
    r_s2_def = client.post("/strategies/vwma/defaults", auth=auth, headers=headers, json=s2_defs)
    assert r_s2_def.status_code == 200
    assert calls[-1] == ("vwma_defaults", s2_defs)



def test_position_trailing_routes_preserve_strategy_and_require_control_header():
    calls = []
    client = TestClient(DashboardServer("127.0.0.1", 8787, "", "", lambda: {},
                        lambda action, payload: calls.append((action, payload)) or {"ok": True}).app)
    path = "/strategies/ma-crossover/position-trailing"
    body = {"mode": "SMA14_3M", "lots": 1, "strategy": "existing"}
    assert client.post(path, json=body).status_code == 403
    response = client.post(path, json=body, headers={"X-Requested-With": "quick-scalp-dashboard"})
    assert response.status_code == 200
    assert calls[-1] == ("position_trailing", {**body, "strategy": "ma-crossover"})
    response = client.post("/strategies/sensex/s3/trail", json={"mode": "ST_REVERSAL_1M", "lots": 1},
                           headers={"X-Requested-With": "quick-scalp-dashboard"})
    assert response.status_code == 200
    assert calls[-1] == ("sensex_control", {"strategy": "s3", "action": "trail", "mode": "ST_REVERSAL_1M", "lots": 1})
