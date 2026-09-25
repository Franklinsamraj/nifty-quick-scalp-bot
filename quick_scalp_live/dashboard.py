from __future__ import annotations

import base64
from collections.abc import Callable
from datetime import datetime
import secrets
import threading
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
import uvicorn

IST = ZoneInfo("Asia/Kolkata")
Control = Callable[[str, dict[str, Any]], dict[str, Any]]


class DashboardServer:
    """Responsive control dashboard and REST API for trading strategies."""

    def __init__(self, host: str, port: int, username: str, password: str,
                 status_provider: Callable[[], dict[str, Any]], control: Control,
                 conditions_provider: Callable[[datetime], Any] | None = None,
                 store: Any | None = None):
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.status_provider = status_provider
        self.control = control
        self.conditions_provider = conditions_provider
        self.store = store
        self.app = FastAPI(
            title="NIFTY Quick Scalp Control", docs_url=None,
            redoc_url=None, openapi_url=None)
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._routes()

    def _authorize(self, request: Request) -> None:
        if not self.username and not self.password:
            return
        supplied = request.headers.get("Authorization", "")
        expected = "Basic " + base64.b64encode(
            f"{self.username}:{self.password}".encode()).decode()
        if not secrets.compare_digest(
                supplied.encode("utf-8"), expected.encode("ascii")):
            raise HTTPException(
                status_code=401, detail="authentication required",
                headers={"WWW-Authenticate": 'Basic realm="NIFTY bot"'})

    @staticmethod
    def _require_control_header(request: Request) -> None:
        if request.headers.get("X-Requested-With") != "quick-scalp-dashboard":
            raise HTTPException(status_code=403, detail="missing control header")

    def _command(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        result = self.control(action, payload)
        if not result.get("ok", False):
            raise HTTPException(
                status_code=int(result.get("status_code", 409)),
                detail=str(result.get("error", "command rejected")))
        return result

    def _routes(self) -> None:
        auth = Depends(self._authorize)

        @self.app.post("/strategies/sensex/{strategy}/{action}", dependencies=[auth])
        async def sensex_control(strategy: str, action: str, request: Request) -> JSONResponse:
            self._require_control_header(request)
            if strategy not in {"s1", "s2", "s3"} or action not in {
                "mode", "pause", "resume", "exit", "settings", "trade_controls",
                "trail_supertrend", "trail", "partial_exit", "modify_position",
                "unlock", "defaults", "reset",
            }:
                raise HTTPException(status_code=404, detail="Unknown Sensex control")
            try:
                value = await request.json()
            except Exception:
                value = {}
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            return JSONResponse(self._command("sensex_control", {
                **value, "strategy": strategy, "action": action,
            }))

        @self.app.middleware("http")
        async def security_headers(request: Request, call_next):
            response = await call_next(request)
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                "script-src 'self' 'unsafe-inline'; connect-src 'self'; "
                "img-src 'self' data:; frame-ancestors 'none'")
            return response

        @self.app.get("/healthz")
        def health() -> dict[str, Any]:
            status = self.status_provider()
            return {"ok": status.get("ok", False),
                    "phase": status.get("phase"),
                    "timestamp": status.get("timestamp")}

        @self.app.get("/", response_class=HTMLResponse, dependencies=[auth])
        def index() -> HTMLResponse:
            return HTMLResponse(DASHBOARD_HTML)

        # Legacy API Endpoints (Preserved for backwards compatibility)
        @self.app.get("/api/status", dependencies=[auth])
        def status() -> JSONResponse:
            return JSONResponse(self.status_provider())

        @self.app.put("/api/credentials/access-token", dependencies=[auth])
        async def update_access_token(request: Request) -> JSONResponse:
            self._require_control_header(request)
            value = await request.json()
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            token = value.get("access_token")
            if not isinstance(token, str) or not token.strip():
                raise HTTPException(status_code=422, detail="Access token is required")
            return JSONResponse(self._command(
                "update_access_token", {"access_token": token.strip()}))

        @self.app.post("/api/operations/reset-dhan-connections", dependencies=[auth])
        def reset_dhan_connections(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("reset_dhan_connections", {}))

        @self.app.post("/api/operations/restart-service", dependencies=[auth])
        def restart_service(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("restart_service", {}))

        @self.app.put("/api/settings", dependencies=[auth])
        async def settings(request: Request) -> JSONResponse:
            self._require_control_header(request)
            value = await request.json()
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            return JSONResponse(self._command("settings", value))

        @self.app.post("/api/pause", dependencies=[auth])
        def pause(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("pause", {}))

        @self.app.post("/api/resume", dependencies=[auth])
        def resume(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("resume", {}))

        @self.app.post("/api/kill", dependencies=[auth])
        def kill(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("kill", {}))

        @self.app.post("/api/settings/reset", dependencies=[auth])
        def reset(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("reset", {}))

        # New Multi-Strategy Endpoints
        @self.app.get("/strategies", dependencies=[auth])
        def list_strategies() -> JSONResponse:
            data = self.status_provider()
            keys = ("existing_strategy", "vwma_strategy", "ma_crossover_strategy",
                    "sensex_existing_strategy", "sensex_vwma_strategy", "sensex_ma_crossover_strategy")
            strategies = [{"strategy_id": {"existing_strategy": "EXISTING", "vwma_strategy": "NIFTY_VWMA",
                           "ma_crossover_strategy": "NIFTY_MA_CROSSOVER", "sensex_existing_strategy": "SENSEX_EXISTING",
                           "sensex_vwma_strategy": "SENSEX_VWMA", "sensex_ma_crossover_strategy": "SENSEX_MA_CROSSOVER"}[key],
                           **data.get(key, {})} for key in keys]
            return JSONResponse({"ok": True, "strategies": strategies, "global_risk": data.get("global_risk")})

        @self.app.get("/strategies/existing/status", dependencies=[auth])
        def existing_status() -> JSONResponse:
            data = self.status_provider()
            return JSONResponse(data.get("existing_strategy", {}))

        @self.app.get("/strategies/vwma/status", dependencies=[auth])
        def vwma_status() -> JSONResponse:
            data = self.status_provider()
            return JSONResponse(data.get("vwma_strategy", {}))

        @self.app.get("/strategies/ma-crossover/status", dependencies=[auth])
        def ma_crossover_status() -> JSONResponse:
            return JSONResponse(self.status_provider().get("ma_crossover_strategy", {}))

        @self.app.post("/strategies/ma-crossover/start", dependencies=[auth])
        def ma_start(request: Request) -> JSONResponse:
            self._require_control_header(request); return JSONResponse(self._command("ma_start", {}))
        @self.app.post("/strategies/ma-crossover/stop", dependencies=[auth])
        def ma_stop(request: Request) -> JSONResponse:
            self._require_control_header(request); return JSONResponse(self._command("ma_stop", {}))
        @self.app.post("/strategies/ma-crossover/exit", dependencies=[auth])
        def ma_exit(request: Request) -> JSONResponse:
            self._require_control_header(request); return JSONResponse(self._command("ma_exit", {}))
        @self.app.post("/strategies/ma-crossover/partial-exit", dependencies=[auth])
        async def ma_partial_exit(request: Request) -> JSONResponse:
            self._require_control_header(request)
            try: val = await request.json()
            except Exception: val = {}
            return JSONResponse(self._command("ma_partial_exit", val))
        @self.app.post("/strategies/ma-crossover/modify-position", dependencies=[auth])
        async def ma_modify_position(request: Request) -> JSONResponse:
            self._require_control_header(request)
            try: val = await request.json()
            except Exception: raise HTTPException(status_code=400, detail="Invalid JSON body")
            return JSONResponse(self._command("ma_modify_position", val))
        @self.app.post("/strategies/ma-crossover/trail-cost", dependencies=[auth])
        def ma_trail_cost(request: Request) -> JSONResponse:
            self._require_control_header(request); return JSONResponse(self._command("ma_trail_cost", {}))
        @self.app.post("/strategies/ma-crossover/trail-ema9", dependencies=[auth])
        def ma_trail_ema9(request: Request) -> JSONResponse:
            self._require_control_header(request); return JSONResponse(self._command("ma_trail_ema9", {}))
        @self.app.post("/strategies/ma-crossover/trail-sma9", dependencies=[auth])
        def ma_trail_sma9(request: Request) -> JSONResponse:
            self._require_control_header(request); return JSONResponse(self._command("ma_trail_sma9", {}))
        @self.app.post("/strategies/ma-crossover/trail-sma20", dependencies=[auth])
        def ma_trail_sma20(request: Request) -> JSONResponse:
            self._require_control_header(request); return JSONResponse(self._command("ma_trail_sma20", {}))
        @self.app.post("/strategies/ma-crossover/trail-supertrend", dependencies=[auth])
        async def ma_trail_supertrend(request: Request) -> JSONResponse:
            self._require_control_header(request); return JSONResponse(self._command("ma_trail_supertrend", await request.json()))
        @self.app.post("/strategies/ma-crossover/mode", dependencies=[auth])
        async def ma_mode(request: Request) -> JSONResponse:
            self._require_control_header(request); return JSONResponse(self._command("ma_set_mode", await request.json()))
        @self.app.put("/strategies/ma-crossover/settings", dependencies=[auth])
        async def ma_settings(request: Request) -> JSONResponse:
            self._require_control_header(request); return JSONResponse(self._command("ma_settings", await request.json()))
        @self.app.post("/strategies/ma-crossover/unlock", dependencies=[auth])
        def ma_unlock(request: Request) -> JSONResponse:
            self._require_control_header(request); return JSONResponse(self._command("ma_unlock", {}))

        @self.app.get("/strategies/vwma/conditions", dependencies=[auth])
        def vwma_conditions() -> JSONResponse:
            if self.conditions_provider is None:
                raise HTTPException(status_code=501, detail="conditions provider not registered")
            snapshot = self.conditions_provider(datetime.now(IST))
            as_dict = snapshot.__dict__ if hasattr(snapshot, "__dict__") else snapshot
            return JSONResponse({"ok": True, "conditions": as_dict})

        @self.app.get("/strategies/existing/trades/today", dependencies=[auth])
        def existing_trades_today() -> JSONResponse:
            today_str = str(datetime.now(IST).date())
            if self.store is not None:
                recent = self.store.status(strategy_id="EXISTING", trading_date=datetime.now(IST).date())
                return JSONResponse({"ok": True, "trades": recent.get("trades", [])})
            status_data = self.status_provider() or {}
            trades = [
                t for t in status_data.get("recent", {}).get("trades", [])
                if t.get("strategy_id") == "EXISTING" and str(t.get("trading_date", "")).startswith(today_str)
            ]
            return JSONResponse({"ok": True, "trades": trades})

        @self.app.get("/strategies/vwma/trades/today", dependencies=[auth])
        def vwma_trades_today() -> JSONResponse:
            today_str = str(datetime.now(IST).date())
            if self.store is not None:
                recent = self.store.status(strategy_id="NIFTY_VWMA", trading_date=datetime.now(IST).date())
                return JSONResponse({"ok": True, "trades": recent.get("trades", [])})
            status_data = self.status_provider() or {}
            trades = [
                t for t in status_data.get("recent", {}).get("trades", [])
                if t.get("strategy_id") == "NIFTY_VWMA" and str(t.get("trading_date", "")).startswith(today_str)
            ]
            return JSONResponse({"ok": True, "trades": trades})

        @self.app.get("/orders/audit/today", dependencies=[auth])
        def order_audit_today() -> JSONResponse:
            if self.store is None:
                return JSONResponse({"ok": True, "orders": []})
            return JSONResponse({"ok": True, "orders": self.store.order_audit(datetime.now(IST).date())})

        @self.app.post("/strategies/existing/mode", dependencies=[auth])
        async def existing_set_mode(request: Request) -> JSONResponse:
            self._require_control_header(request)
            try:
                value = await request.json()
            except Exception:
                raise HTTPException(status_code=400, detail="Invalid JSON body")
            if not isinstance(value, dict) or "mode" not in value:
                raise HTTPException(status_code=400, detail="JSON object with 'mode' field required")
            mode = str(value.get("mode", "")).strip().lower()
            if mode not in ("paper", "live"):
                raise HTTPException(status_code=422, detail="Mode must be 'paper' or 'live'")
            return JSONResponse(self._command("existing_set_mode", {"mode": mode}))

        @self.app.post("/strategies/vwma/mode", dependencies=[auth])
        async def vwma_set_mode(request: Request) -> JSONResponse:
            self._require_control_header(request)
            try:
                value = await request.json()
            except Exception:
                raise HTTPException(status_code=400, detail="Invalid JSON body")
            if not isinstance(value, dict) or "mode" not in value:
                raise HTTPException(status_code=400, detail="JSON object with 'mode' field required")
            mode = str(value.get("mode", "")).strip().lower()
            if mode not in ("paper", "live"):
                raise HTTPException(status_code=422, detail="Mode must be 'paper' or 'live'")
            return JSONResponse(self._command("vwma_set_mode", {"mode": mode}))

        # Strategy Controls
        @self.app.post("/strategies/existing/start", dependencies=[auth])
        def existing_start(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("existing_start", {}))

        @self.app.post("/strategies/existing/stop", dependencies=[auth])
        def existing_stop(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("existing_stop", {}))

        @self.app.post("/strategies/existing/exit", dependencies=[auth])
        def existing_exit(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("existing_exit", {}))

        @self.app.post("/strategies/existing/partial-exit", dependencies=[auth])
        async def existing_partial_exit(request: Request) -> JSONResponse:
            self._require_control_header(request)
            try: val = await request.json()
            except Exception: val = {}
            return JSONResponse(self._command("existing_partial_exit", val))

        @self.app.post("/strategies/existing/trail-cost", dependencies=[auth])
        def existing_trail_cost(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("existing_trail_cost", {}))

        @self.app.post("/strategies/existing/trail-vwap", dependencies=[auth])
        def existing_trail_vwap(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("existing_trail_vwap", {}))

        @self.app.post("/strategies/existing/trail-supertrend", dependencies=[auth])
        async def existing_trail_supertrend(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("existing_trail_supertrend", await request.json()))

        @self.app.post("/strategies/existing/modify-position", dependencies=[auth])
        async def existing_modify_position(request: Request) -> JSONResponse:
            self._require_control_header(request)
            try:
                value = await request.json()
            except Exception:
                raise HTTPException(status_code=400, detail="Invalid JSON body")
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            return JSONResponse(self._command("existing_modify_position", value))

        @self.app.post("/strategies/existing/unlock", dependencies=[auth])
        def existing_unlock(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("existing_unlock", {}))

        @self.app.post("/strategies/existing/defaults", dependencies=[auth])
        async def existing_defaults(request: Request) -> JSONResponse:
            self._require_control_header(request)
            value = await request.json()
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            return JSONResponse(self._command("existing_defaults", value))

        @self.app.post("/strategies/vwma/start", dependencies=[auth])
        def vwma_start(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("vwma_start", {}))

        @self.app.post("/strategies/vwma/stop", dependencies=[auth])
        def vwma_stop(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("vwma_stop", {}))

        @self.app.post("/strategies/vwma/exit", dependencies=[auth])
        def vwma_exit(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("vwma_exit", {}))

        @self.app.post("/strategies/vwma/partial-exit", dependencies=[auth])
        async def vwma_partial_exit(request: Request) -> JSONResponse:
            self._require_control_header(request)
            try: val = await request.json()
            except Exception: val = {}
            return JSONResponse(self._command("vwma_partial_exit", val))

        @self.app.post("/strategies/vwma/trail-cost", dependencies=[auth])
        def vwma_trail_cost(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("vwma_trail_cost", {}))

        @self.app.post("/strategies/vwma/trail-1m-vwma", dependencies=[auth])
        def vwma_trail_1m_vwma(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("vwma_trail_1m_vwma", {}))

        @self.app.post("/strategies/vwma/trail-3m-vwma", dependencies=[auth])
        def vwma_trail_3m_vwma(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("vwma_trail_3m_vwma", {}))

        @self.app.post("/strategies/vwma/trail-supertrend", dependencies=[auth])
        async def vwma_trail_supertrend(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("vwma_trail_supertrend", await request.json()))

        @self.app.post("/strategies/vwma/modify-position", dependencies=[auth])
        async def vwma_modify_position(request: Request) -> JSONResponse:
            self._require_control_header(request)
            try:
                value = await request.json()
            except Exception:
                raise HTTPException(status_code=400, detail="Invalid JSON body")
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            return JSONResponse(self._command("vwma_modify_position", value))

        @self.app.post("/strategies/vwma/unlock", dependencies=[auth])
        def vwma_unlock(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("vwma_unlock", {}))

        @self.app.post("/strategies/{strategy_key}/position-trailing", dependencies=[auth])
        async def position_trailing(strategy_key: str, request: Request) -> JSONResponse:
            self._require_control_header(request)
            if strategy_key not in {"existing", "vwma", "ma-crossover"}:
                raise HTTPException(status_code=404, detail="Unknown strategy")
            value = await request.json()
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            return JSONResponse(self._command("position_trailing", {**value, "strategy": strategy_key}))

        @self.app.put("/strategies/{strategy_key}/trade-controls", dependencies=[auth])
        async def trade_controls(strategy_key: str, request: Request) -> JSONResponse:
            self._require_control_header(request)
            try:
                value = await request.json()
            except Exception:
                raise HTTPException(status_code=400, detail="Invalid JSON body")
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            result = self._command("trade_controls", {**value, "strategy": strategy_key})
            return JSONResponse(result, status_code=result.get("status_code", 200))

        @self.app.put("/strategies/vwma/settings", dependencies=[auth])
        async def vwma_update_settings(request: Request) -> JSONResponse:
            self._require_control_header(request)
            value = await request.json()
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            return JSONResponse(self._command("vwma_settings", value))

        @self.app.post("/strategies/vwma/settings/reset", dependencies=[auth])
        def vwma_reset_settings(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("vwma_settings_reset", {}))

        @self.app.post("/strategies/vwma/defaults", dependencies=[auth])
        async def vwma_defaults(request: Request) -> JSONResponse:
            self._require_control_header(request)
            value = await request.json()
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            return JSONResponse(self._command("vwma_defaults", value))

        # Risk Controls
        @self.app.put("/risk/entry-policy", dependencies=[auth])
        async def cross_strategy_settings(request: Request) -> JSONResponse:
            self._require_control_header(request)
            value = await request.json()
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            return JSONResponse(self._command("cross_strategy_settings", value))

        @self.app.post("/risk/emergency-exit-all", dependencies=[auth])
        def emergency_exit_all(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("emergency_exit_all", {}))

        @self.app.post("/risk/global-lock", dependencies=[auth])
        def global_lock(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("global_lock", {}))

        @self.app.put("/risk/pnl-lock", dependencies=[auth])
        async def pnl_lock(request: Request) -> JSONResponse:
            self._require_control_header(request)
            value = await request.json()
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            return JSONResponse(self._command("set_global_pnl_lock", value))

        @self.app.put("/positions/pnl-lock", dependencies=[auth])
        async def position_pnl_lock(request: Request) -> JSONResponse:
            self._require_control_header(request)
            value = await request.json()
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            return JSONResponse(self._command("position_pnl_lock", value))

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        config = uvicorn.Config(
            self.app, host=self.host, port=self.port,
            log_level="warning", access_log=False)
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self._server.run, name="control-dashboard", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)


from pathlib import Path

DASHBOARD_HTML = Path(__file__).with_name("dashboard.html").read_text(encoding="utf-8")
