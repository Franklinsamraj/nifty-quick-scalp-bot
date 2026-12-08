from __future__ import annotations

import base64
from collections.abc import Callable
from datetime import date, datetime
import secrets
import threading
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
import uvicorn

IST = ZoneInfo("Asia/Kolkata")
Control = Callable[[str, dict[str, Any]], dict[str, Any]]


class DashboardServer:
    """Responsive control dashboard and REST API for trading strategies."""

    def __init__(self, host: str, port: int, username: str, password: str,
                 status_provider: Callable[[], dict[str, Any]], control: Control,
                 conditions_provider: Callable[[datetime], Any] | None = None,
                 store: Any | None = None,
                 simulation_settings_provider: Callable | None = None,
                 candles_provider: Callable[[str, int], dict[str, Any]] | None = None,
                 autopsy_provider: Callable[[str], dict[str, Any]] | None = None):
        self.candles_provider = candles_provider
        self.autopsy_provider = autopsy_provider
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.status_provider = status_provider
        self.control = control
        self.conditions_provider = conditions_provider
        self.store = store
        import threading
        self._screener_sim_lock = threading.Lock()      # one screener exit simulation at a time
        from .simulation import SimulationService
        self.simulation = SimulationService(simulation_settings_provider)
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

    def _today_dte(self, sensex: bool) -> int | None:
        """Days to expiry of the option series the bot trades today, from the status snapshot."""
        try:
            status = self.status_provider()
            expiry = (status.get('sensex_existing_strategy') or {}).get('expiry') if sensex else status.get('expiry')
            days = (date.fromisoformat(expiry) - date.fromisoformat(status['trading_date'])).days
            return days if days >= 0 else None
        except (KeyError, TypeError, ValueError, AttributeError):
            return None

    def _command(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        result = self.control(action, payload)
        if not result.get("ok", False):
            raise HTTPException(
                status_code=int(result.get("status_code", 409)),
                detail=str(result.get("error", "command rejected")))
        return result

    def _routes(self) -> None:
        auth = Depends(self._authorize)

        @self.app.get('/simulation', response_class=HTMLResponse, dependencies=[auth])
        def simulation_page():
            return HTMLResponse(Path(__file__).with_name('simulation.html').read_text(encoding='utf-8'))

        @self.app.get('/api/simulation/{item}', dependencies=[auth])
        def simulation_read(item: str):
            if item == 'status':
                return self.simulation.snapshot()
            if item not in {'data', 'result'}:
                raise HTTPException(404, 'Unknown simulation resource')
            if self.simulation.snapshot()['status'] == 'running':
                raise HTTPException(409, 'Simulation job is still running')
            value = self.simulation.bundle if item == 'data' else self.simulation.result
            if value is None:
                raise HTTPException(404, 'No simulation data available')
            return JSONResponse(value)

        @self.app.post('/api/simulation/{action}', dependencies=[auth])
        async def simulation_action(action: str, request: Request):
            self._require_control_header(request)
            if action not in {'load', 'upload', 'run'}:
                raise HTTPException(404, 'Unknown simulation action')
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 32 * 1024 * 1024:
                    raise HTTPException(413, 'Simulation file exceeds 32 MB')
            try:
                import json
                payload = json.loads(body)
                if not isinstance(payload, dict):
                    raise ValueError('JSON object required')
                return self.simulation.start(action, payload)
            except (ValueError, TypeError) as exc:
                raise HTTPException(400, str(exc)) from exc

        @self.app.put("/strategies/execution-broker", dependencies=[auth])
        async def select_execution_broker(request: Request) -> JSONResponse:
            self._require_control_header(request)
            value = await request.json()
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            return JSONResponse(self._command("select_execution_broker", value))

        @self.app.api_route('/strategies/index-consensus/{action}', methods=['POST', 'PUT'], dependencies=[auth])
        async def index_consensus_control(action: str, request: Request) -> JSONResponse:
            self._require_control_header(request)
            if action not in {'mode', 'start', 'stop', 'settings', 'trade-controls', 'modify-position', 'position-trailing', 'exit'}:
                raise HTTPException(status_code=404, detail='Unknown IB control')
            value = await request.json()
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail='JSON object required')
            return JSONResponse(self._command('index_consensus_control', {**value, 'action': action}))

        @self.app.api_route('/strategies/nifty-st-arm/{action}', methods=['POST', 'PUT'], dependencies=[auth])
        async def nifty_st_arm_control(action: str, request: Request) -> JSONResponse:
            self._require_control_header(request)
            if action not in {'mode', 'start', 'stop', 'enter', 'settings', 'trade-controls',
                              'modify-position', 'position-trailing', 'exit'}:
                raise HTTPException(status_code=404, detail='Unknown Nifty ST Arm control')
            value = await request.json()
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail='JSON object required')
            return JSONResponse(self._command(
                'nifty_st_arm_control', {**value, 'action': action}))

        @self.app.post("/strategies/sensex/{strategy}/{action}", dependencies=[auth])
        async def sensex_control(strategy: str, action: str, request: Request) -> JSONResponse:
            self._require_control_header(request)
            if strategy not in {"s1", "s3", "s7"} or action not in {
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

        @self.app.get("/strategies/supertrend/status", dependencies=[auth])
        def supertrend_status() -> JSONResponse:
            return JSONResponse(self.status_provider().get("supertrend_strategy", {}))

        @self.app.api_route("/strategies/supertrend/{action}", methods=["POST", "PUT"], dependencies=[auth])
        async def supertrend_control(action: str, request: Request) -> JSONResponse:
            self._require_control_header(request)
            if action not in {"mode", "start", "stop", "exit", "settings", "trade-controls",
                              "position-trailing", "modify-position"}:
                raise HTTPException(status_code=404, detail="Unknown Supertrend control")
            try:
                value = await request.json()
            except Exception:
                raise HTTPException(status_code=400, detail="Invalid JSON body")
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            return JSONResponse(self._command("supertrend_control", {**value, "action": action}))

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

        # ---- Updated Dashboard, Strategy deployments and chart data (all additive)
        def page(name: str) -> HTMLResponse:
            from pathlib import Path
            return HTMLResponse(Path(__file__).with_name(name).read_text(encoding='utf-8'))

        @self.app.get('/updated', response_class=HTMLResponse, dependencies=[auth])
        def updated_page():
            return page('updated_dashboard.html')

        @self.app.get('/strategy', response_class=HTMLResponse, dependencies=[auth])
        def strategy_page():
            return page('strategy.html')

        @self.app.get('/trades', response_class=HTMLResponse, dependencies=[auth])
        def trades_page():
            return page('trades.html')

        @self.app.get('/record', response_class=HTMLResponse, dependencies=[auth])
        def record_page():
            return page('record.html')

        @self.app.get('/overview', response_class=HTMLResponse, dependencies=[auth])
        def overview_page():
            return page('overview.html')

        @self.app.get('/assets/nav.js', dependencies=[auth])
        def nav_script():
            from pathlib import Path
            source = Path(__file__).with_name('static') / 'nav.js'
            return Response(source.read_bytes(), media_type='application/javascript',
                            headers={'Cache-Control': 'no-cache'})

        @self.app.get('/api/trades', dependencies=[auth])
        def trade_log(start: str | None = None, end: str | None = None,
                      execution_mode: str | None = None, strategy_id: str | None = None,
                      limit: int = 2000) -> JSONResponse:
            if self.store is None:
                return JSONResponse({"ok": False, "error": "Trade store unavailable"}, status_code=503)
            try:
                return JSONResponse({"ok": True, "trades": self.store.trade_log(
                    start=start, end=end, execution_mode=execution_mode,
                    strategy_id=strategy_id, limit=limit)})
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)

        @self.app.get('/api/record', dependencies=[auth])
        def record(execution_mode: str = 'live', strategy_id: str | None = None,
                   start: str | None = None, end: str | None = None) -> JSONResponse:
            """The record: results across days for one strategy, or the whole mode."""
            from .record import compute
            if self.store is None:
                return JSONResponse({"ok": False, "error": "Trade store unavailable"}, status_code=503)
            try:
                rows = self.store.trade_log(start=start, end=end, execution_mode=execution_mode,
                                            strategy_id=strategy_id or None, limit=5000)
                result = compute(rows)
                result.update(strategies=self.store.trade_strategies(execution_mode),
                              filters={"execution_mode": execution_mode, "strategy_id": strategy_id,
                                       "start": start, "end": end},
                              truncated=len(rows) >= 5000)
                return JSONResponse(result)
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)

        # The stock books' own pages: the same page, fixed to one book (it reads the path).
        @self.app.get('/stock-options', response_class=HTMLResponse, dependencies=[auth])
        def stock_options_page():
            return page('screener.html')

        @self.app.get('/equity', response_class=HTMLResponse, dependencies=[auth])
        def equity_page():
            return page('screener.html')

        @self.app.get('/api/stock-books', dependencies=[auth])
        def stock_books() -> JSONResponse:
            """Main-dashboard monitoring: today's options and equity paper books and the Zerodha executor."""
            from pathlib import Path
            from .screener import stock_books_summary
            from .stock_executor import DB_FILE, read_status
            if self.store is None:
                return JSONResponse({"ok": False, "error": "Store unavailable"}, status_code=503)
            root = Path(self.store.path).parent
            ex = read_status(root / DB_FILE, limit=5)
            st = ex.get("status") or {}
            live = [p for p in ex.get("positions") or [] if p.get("mode") == "live"]
            return JSONResponse({"ok": True, **stock_books_summary(root / "screener.sqlite3"),
                                 "executor": {"available": ex.get("available", False),
                                              "mode": st.get("mode") or (ex.get("settings") or {}).get("mode"),
                                              "at": st.get("at"), "paused": st.get("paused"), "locked": st.get("locked"),
                                              "kite_session": st.get("kite_session"), "open": st.get("open"),
                                              "realized": st.get("realized") or {}, "attention": st.get("attention") or [],
                                              "note": st.get("note"), "live_trades": len(live),
                                              "test_qty": (ex.get("settings") or {}).get("test_qty")}})

        @self.app.get('/screener', response_class=HTMLResponse, dependencies=[auth])
        def screener_page():
            return page('screener.html')

        @self.app.get('/api/screener', dependencies=[auth])
        def screener(symbol: str | None = None, day: str | None = None, at: str | None = None) -> JSONResponse:
            """Stock-options screener: a day's scan, picks and Supertrend paper state (display only).

            No ``day``/``at`` is the live view; ``day=YYYY-MM-DD&at=HH:MM`` replays that minute.
            The screener runs as its own service and writes runtime/screener.sqlite3; this
            only reads it, on the web thread, never the trading thread.
            """
            from pathlib import Path
            from .screener import read_screener
            if self.store is None:
                return JSONResponse({"ok": False, "error": "Store unavailable"}, status_code=503)
            try:
                return JSONResponse(read_screener(Path(self.store.path).parent / 'screener.sqlite3',
                                                  symbol=(symbol or '').upper() or None, day=day or None, at=at or None))
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)
            except Exception as exc:  # a half-written or locked file must not break the page
                return JSONResponse({"ok": False, "error": f"Screener data unavailable: {exc}"}, status_code=503)

        @self.app.get('/api/screener/chart', dependencies=[auth])
        def screener_chart(symbol: str, day: str | None = None, at: str | None = None) -> JSONResponse:
            """A picked stock's chart for its pick card: 1m bars, the 3m / 5m / 15m Supertrend and
            both paper books' trades (read-only, from runtime/screener.sqlite3, web thread)."""
            from pathlib import Path
            from .screener import read_chart
            if self.store is None:
                return JSONResponse({"ok": False, "error": "Store unavailable"}, status_code=503)
            try:
                return JSONResponse(read_chart(Path(self.store.path).parent / 'screener.sqlite3', symbol,
                                               day=day or None, at=at or None))
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)
            except Exception as exc:  # a half-written or locked file must not break the page
                return JSONResponse({"ok": False, "error": f"Chart data unavailable: {exc}"}, status_code=503)

        @self.app.post('/api/screener/simulate', dependencies=[auth])
        def screener_simulate(request: Request, body: dict[str, Any] = Body(...)) -> JSONResponse:
            """Screener exit simulator: re-run a saved day's picks with exit settings (paper, read-only).

            Runs ``quick_scalp_live.screener_sim`` as a separate low-priority process, one at a
            time, so a simulation never holds this (trading) process's interpreter.
            """
            self._require_control_header(request)
            import json
            import os
            import subprocess
            import sys
            from datetime import date as _date
            from pathlib import Path
            from .screener_st import ExitConfig
            from .screener_sim import MAX_CONFIGS
            if self.store is None:
                return JSONResponse({"ok": False, "error": "Store unavailable"}, status_code=503)
            try:
                day = _date.fromisoformat(str(body.get("day") or ""))
                configs = body.get("configs") or [{}]
                if not isinstance(configs, list) or not 1 <= len(configs) <= MAX_CONFIGS:
                    raise ValueError(f"send 1 to {MAX_CONFIGS} settings")
                configs = [ExitConfig.from_dict(c).to_dict() for c in configs]
                from .screener import PickCriteria
                criteria = body.get("criteria")
                criteria = PickCriteria.from_dict(criteria).to_dict() if criteria is not None else None
            except (ValueError, TypeError) as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)
            if not self._screener_sim_lock.acquire(blocking=False):
                return JSONResponse({"ok": False, "error": "A simulation is already running; try again in a moment"},
                                    status_code=429)
            try:
                # The capital-to-go-live re-run without the pool is asked for only on a single run,
                # not on the target x stop grid, so a grid stays one replay per setting.
                uncapped = bool(body.get("uncapped")) and len(configs) <= 2
                request_json = json.dumps({"db": str(Path(self.store.path).parent / 'screener.sqlite3'),
                                           "day": day.isoformat(), "configs": configs, "criteria": criteria,
                                           "uncapped": uncapped})
                done = subprocess.run([sys.executable, "-m", "quick_scalp_live.screener_sim"], input=request_json,
                                      capture_output=True, text=True, timeout=90,
                                      preexec_fn=(lambda: os.nice(15)) if hasattr(os, "nice") else None)
                if done.returncode != 0:
                    return JSONResponse({"ok": False, "error": "Simulation failed: " + (done.stderr or "")[-300:]},
                                        status_code=500)
                out = json.loads(done.stdout or "{}")
                return JSONResponse(out, status_code=200 if out.get("ok") else 422)
            except subprocess.TimeoutExpired:
                return JSONResponse({"ok": False, "error": "Simulation took too long"}, status_code=504)
            finally:
                self._screener_sim_lock.release()

        @self.app.get('/api/screener/st-config', dependencies=[auth])
        def screener_st_config(book: str = "option") -> JSONResponse:
            """A screener paper book's settings, options or stocks (the simulator can apply new ones)."""
            from pathlib import Path
            from .screener import ST_CONFIG_FILES, load_st_config
            if self.store is None:
                return JSONResponse({"ok": False, "error": "Store unavailable"}, status_code=503)
            if book not in ST_CONFIG_FILES:
                return JSONResponse({"ok": False, "error": "book must be option or stock"}, status_code=422)
            return JSONResponse({"ok": True, "book": book, "config": load_st_config(
                Path(self.store.path).parent / ST_CONFIG_FILES[book], book).to_dict()})

        @self.app.put('/api/screener/st-config', dependencies=[auth])
        def screener_st_config_save(request: Request, body: dict[str, Any] = Body(...),
                                    book: str = "option") -> JSONResponse:
            """Apply settings to a screener paper book (new entries from its next minute; paper only)."""
            self._require_control_header(request)
            import json
            from pathlib import Path
            from .screener import ST_CONFIG_FILES
            from .screener_st import ExitConfig
            if self.store is None:
                return JSONResponse({"ok": False, "error": "Store unavailable"}, status_code=503)
            if book not in ST_CONFIG_FILES:
                return JSONResponse({"ok": False, "error": "book must be option or stock"}, status_code=422)
            try:
                cfg = ExitConfig.from_dict(dict(body.get("config") or {}, instrument=book))
            except (ValueError, TypeError) as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)
            path = Path(self.store.path).parent / ST_CONFIG_FILES[book]
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(cfg.to_dict()), encoding="utf-8")
            tmp.replace(path)
            return JSONResponse({"ok": True, "book": book, "config": cfg.to_dict(),
                                 "message": f"Saved: the {'stocks' if book == 'stock' else 'options'} paper book "
                                            "uses these settings for new entries"})

        # -- the Zerodha stock executor (its own service; these only read its database and leave it settings/commands)
        def _exec_path():
            from pathlib import Path
            from .stock_executor import DB_FILE
            return Path(self.store.path).parent / DB_FILE

        @self.app.get('/api/stock-exec', dependencies=[auth])
        def stock_exec_status() -> JSONResponse:
            from .stock_executor import read_status
            if self.store is None:
                return JSONResponse({"ok": False, "error": "Store unavailable"}, status_code=503)
            return JSONResponse(read_status(_exec_path()))

        @self.app.put('/api/stock-exec/settings', dependencies=[auth])
        def stock_exec_settings(request: Request, body: dict[str, Any] = Body(...)) -> JSONResponse:
            """Executor settings. Turning live on needs ``confirm: "LIVE"`` here as well as the server's
            STOCK_LIVE_CONFIRM; the executor applies new settings on its next pass (about a second)."""
            self._require_control_header(request)
            from .stock_executor import ExecSettings, ExecStore
            if self.store is None:
                return JSONResponse({"ok": False, "error": "Store unavailable"}, status_code=503)
            store = ExecStore(_exec_path())
            current = store.settings()
            try:
                new = ExecSettings.from_dict(dict(current.to_dict(), **(body.get("settings") or {})))
            except (ValueError, TypeError) as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)
            if new.mode == "live" and current.mode != "live" and body.get("confirm") != "LIVE":
                return JSONResponse({"ok": False, "error": 'Turning live on needs confirm: "LIVE"'}, status_code=422)
            store.save_settings(new)
            store.event("WARNING" if new.mode == "live" else "INFO", "SETTINGS_SAVED", source="dashboard",
                        **new.to_dict())
            return JSONResponse({"ok": True, "settings": new.to_dict(),
                                 "message": f"Saved: executor {new.mode.replace('_', '-')}; new entries stay paused until resumed"
                                 if new.mode != current.mode else "Saved"})

        @self.app.post('/api/stock-exec/command', dependencies=[auth])
        def stock_exec_command(request: Request, body: dict[str, Any] = Body(...)) -> JSONResponse:
            self._require_control_header(request)
            from .stock_executor import ExecStore
            if self.store is None:
                return JSONResponse({"ok": False, "error": "Store unavailable"}, status_code=503)
            command = str(body.get("command") or "")
            if command not in ("pause", "resume", "flatten", "clear_attention"):
                return JSONResponse({"ok": False, "error": "command must be pause, resume, flatten or clear_attention"},
                                    status_code=422)
            ExecStore(_exec_path()).command(command)
            return JSONResponse({"ok": True, "message": f"Sent: {command.replace('_', ' ')} (applied within about a second)"})

        @self.app.get('/setups', response_class=HTMLResponse, dependencies=[auth])
        def setups_page():
            return page('setups.html')

        @self.app.get('/api/setups', dependencies=[auth])
        def setups(execution_mode: str = 'all', days: str = 'all', index: str = 'all') -> JSONResponse:
            """The setups: every strategy id ranked on its closed legs, in option points."""
            from datetime import timedelta
            from .setups import compute
            if self.store is None:
                return JSONResponse({"ok": False, "error": "Trade store unavailable"}, status_code=503)
            mode = str(execution_mode or 'all').lower()
            idx = str(index or 'all').upper()
            if mode not in {'all', 'live', 'paper'}:
                return JSONResponse({"ok": False, "error": "Mode must be all, live or paper"}, status_code=422)
            if idx not in {'ALL', 'NIFTY', 'SENSEX'}:
                return JSONResponse({"ok": False, "error": "Index must be all, NIFTY or SENSEX"}, status_code=422)
            if days != 'all' and not (str(days).isdigit() and 1 <= int(days) <= 3660):
                return JSONResponse({"ok": False, "error": "days must be a number of days or all"}, status_code=422)
            try:
                status = self.status_provider() or {}
            except Exception:  # the page still ranks from the store alone
                status = {}
            meta: dict[str, dict] = {}
            for value in status.values():
                if isinstance(value, dict) and value.get('strategy_id'):
                    meta[str(value['strategy_id'])] = {
                        'name': value.get('strategy_name'), 'controls': value.get('trade_controls') or {},
                        'mode': value.get('mode'), 'running': False, 'retired': value.get('enabled') is False}
            for row in status.get('deployments') or []:
                if not isinstance(row, dict) or not row.get('strategy_id'):
                    continue
                dep = row.get('deployment') or {}
                meta[str(row['strategy_id'])] = {
                    'name': dep.get('name'), 'kind': dep.get('label'), 'deployment': True,
                    'controls': row.get('trade_controls') or {}, 'mode': row.get('mode') or dep.get('mode'),
                    'retired': bool(row.get('retired')), 'running': not row.get('retired')}
            today = datetime.now(IST).date()
            start = None if days == 'all' else (today - timedelta(days=int(days) - 1)).isoformat()
            rows = self.store.trade_log(start=start, end=today.isoformat(),
                                        execution_mode=None if mode == 'all' else mode, limit=5000)
            result = compute(rows, meta, index=None if idx == 'ALL' else idx)
            result.update(filters={"execution_mode": mode, "days": days, "index": idx, "start": start,
                                   "end": today.isoformat()}, truncated=len(rows) >= 5000)
            return JSONResponse(result)

        @self.app.get('/rulebook', response_class=HTMLResponse, dependencies=[auth])
        def rulebook_page():
            return page('rulebook.html')

        @self.app.get('/api/rulebook', dependencies=[auth])
        def rulebook(request: Request, execution_mode: str = 'live', days: str = 'all', index: str = 'all',
                     replay: str = 'whole') -> JSONResponse:
            """Rulebook Lab: closed legs replayed under the rules in the query string. Display only."""
            from datetime import timedelta
            from .rulebook import compute, parse_rules
            if self.store is None:
                return JSONResponse({"ok": False, "error": "Trade store unavailable"}, status_code=503)
            mode = str(execution_mode or 'live').lower()
            idx = str(index or 'all').upper()
            try:
                if mode not in {'all', 'live', 'paper'}:
                    raise ValueError("Mode must be all, live or paper")
                if idx not in {'ALL', 'NIFTY', 'SENSEX'}:
                    raise ValueError("Index must be all, NIFTY or SENSEX")
                if days != 'all' and not (str(days).isdigit() and 1 <= int(days) <= 3660):
                    raise ValueError("days must be a number of days or all")
                rules = parse_rules(dict(request.query_params))
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)
            today = datetime.now(IST).date()
            start = None if days == 'all' else (today - timedelta(days=int(days) - 1)).isoformat()
            rows = self.store.trade_log(start=start, end=today.isoformat(),
                                        execution_mode=None if mode == 'all' else mode, limit=5000)
            result = compute(rows, rules, index=None if idx == 'ALL' else idx, replay=replay)
            result.update(filters={"execution_mode": mode, "days": days, "index": idx, "start": start,
                                   "end": today.isoformat()}, truncated=len(rows) >= 5000)
            return JSONResponse(result)

        @self.app.get('/clock', response_class=HTMLResponse, dependencies=[auth])
        def clock_page():
            return page('clock.html')

        @self.app.get('/api/clock', dependencies=[auth])
        def clock(execution_mode: str = 'all', days: str = '90', index: str = 'all', by: str = 'entry',
                  strategy_id: str | None = None) -> JSONResponse:
            """The Clock: P&L by half-hour of the session (entry or exit time)."""
            from datetime import timedelta
            from .clock import compute
            if self.store is None:
                return JSONResponse({"ok": False, "error": "Trade store unavailable"}, status_code=503)
            mode = str(execution_mode or 'all').lower()
            if mode not in {'all', 'live', 'paper'}:
                return JSONResponse({"ok": False, "error": "Mode must be all, live or paper"}, status_code=422)
            idx = str(index or 'all').upper()
            if idx not in {'ALL', 'NIFTY', 'SENSEX'}:
                return JSONResponse({"ok": False, "error": "Index must be all, NIFTY or SENSEX"}, status_code=422)
            if days != 'all' and not (str(days).isdigit() and 1 <= int(days) <= 3660):
                return JSONResponse({"ok": False, "error": "days must be a number of days or all"}, status_code=422)
            today = datetime.now(IST).date()
            start = None if days == 'all' else (today - timedelta(days=int(days) - 1)).isoformat()
            rows = self.store.trade_log(start=start, end=today.isoformat(),
                                        execution_mode=None if mode == 'all' else mode, limit=5000)
            result = compute(rows, by=by, index=None if idx == 'ALL' else idx, strategy_id=strategy_id or None)
            result.update(filters={"execution_mode": mode, "days": days, "index": idx, "by": result["by"],
                                   "strategy_id": strategy_id, "start": start, "end": today.isoformat()},
                          truncated=len(rows) >= 5000)
            return JSONResponse(result)

        @self.app.get('/funnel', response_class=HTMLResponse, dependencies=[auth])
        def funnel_page():
            return page('funnel.html')

        @self.app.get('/api/funnel', dependencies=[auth])
        def funnel(execution_mode: str = 'live', strategy_id: str | None = None,
                   start: str | None = None, end: str | None = None) -> JSONResponse:
            """Signal funnel: what became of every entry signal between two IST dates."""
            from datetime import date, timedelta
            from .funnel import EVENT_NAMES, compute
            if self.store is None:
                return JSONResponse({"ok": False, "error": "Trade store unavailable"}, status_code=503)
            try:
                today = datetime.now(IST).date()
                hi = date.fromisoformat(end) if end else today
                lo = date.fromisoformat(start) if start else hi - timedelta(days=6)
                if lo > hi:
                    raise ValueError("start is after end")
                if (hi - lo).days > 400:
                    raise ValueError("Pick a range of 400 days or less")
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)
            status = {}
            try:
                status = self.status_provider() or {}
            except Exception:  # the page still works from the store alone
                status = {}
            modes: dict[str, str] = {}
            for value in status.values():
                if isinstance(value, dict) and value.get('strategy_id') and value.get('mode'):
                    modes[str(value['strategy_id'])] = str(value['mode'])
            for row in status.get('deployments') or []:
                if isinstance(row, dict) and row.get('strategy_id') and row.get('mode'):
                    modes[str(row['strategy_id'])] = str(row['mode'])
            data = self.store.funnel_inputs(lo.isoformat(), hi.isoformat(), EVENT_NAMES)
            result = compute(data['intents'], data['events'], data['trades'],
                             execution_mode=execution_mode, strategy_id=strategy_id or None,
                             current_modes=modes)
            result.update(range={"start": lo.isoformat(), "end": hi.isoformat(),
                                 "first_day": self.store.first_intent_date()},
                          filters={"execution_mode": execution_mode, "strategy_id": strategy_id})
            return JSONResponse(result)

        @self.app.get('/assets/lightweight-charts.js', dependencies=[auth])
        def chart_library():
            from pathlib import Path
            source = Path(__file__).with_name('static') / 'lightweight-charts.standalone.production.js'
            return Response(source.read_bytes(), media_type='application/javascript')

        @self.app.get('/api/deployments', dependencies=[auth])
        def deployments_list():
            from .deployments import MAX_ACTIVE, MAX_LIVE_ACTIVE, MAX_LIVE_LOTS, TYPES, param_specs
            status = self.status_provider() or {}
            return {'ok': True, 'deployments': status.get('deployments', []),
                    'types': {key: dict(value) for key, value in TYPES.items()},
                    'params': param_specs(), 'max_active': MAX_ACTIVE,
                    'max_live': MAX_LIVE_ACTIVE, 'max_live_lots': MAX_LIVE_LOTS}

        @self.app.post('/api/builtins/{strategy_id}/{command}', dependencies=[auth])
        def builtin_park(strategy_id: str, command: str, request: Request):
            """Park (hide, no entries) or unpark (listed again, paused) a built-in strategy."""
            self._require_control_header(request)
            if command not in ('park', 'unpark'):
                raise HTTPException(status_code=404, detail='Unknown built-in command')
            return JSONResponse(self._command('builtin_park', {'strategy_id': strategy_id,
                                                               'parked': command == 'park'}))

        @self.app.post('/api/deployments/name-preview', dependencies=[auth])
        def deployments_name_preview(value: dict[str, Any] = Body(...)):
            """The name the system would give these settings (a pure function: no trading thread)."""
            from . import sl_rules
            from .deployment_names import auto_name
            from .deployments import SENSEX_TYPES, ST_TYPES, TYPES
            kind = str(value.get('type', '')).upper()
            params = value.get('params') if isinstance(value.get('params'), dict) else {}
            if kind not in TYPES:
                raise HTTPException(status_code=422, detail='Unknown deployment type')
            dte, params, note = self._today_dte(kind in SENSEX_TYPES), dict(params), None
            if kind in ST_TYPES:
                try:
                    rule, multiple = sl_rules.validated(params.get('sl_rule'), params.get('sl_multiple'))
                    median = (sl_rules.median_best_move(self.store, 'SENSEX' if kind in SENSEX_TYPES else 'NIFTY', dte)
                              if rule == 'MEDIAN_MOVE' and self.store is not None else None)
                    params['sl_points'] = sl_rules.points(
                        rule, multiple, median=median, typed=float(params.get('sl_points') or 0),
                        target_points=float(params.get('target_points') or 0),
                        target_percent=float(params.get('target_percent') or 0))
                    if median:
                        note = (f"Stop from the median best move: {median['points']:g} points over "
                                f"{median['legs']} live trades ({median['basis']})")
                except (TypeError, ValueError) as exc:
                    note = str(exc)
            return {'ok': True, 'name': auto_name(kind, params, dte), 'note': note}

        @self.app.get('/api/move-reference', dependencies=[auth])
        def move_reference(index: str = 'NIFTY', family: str = 'ST', days: int = 30,
                           execution_mode: str = 'live'):
            """Best move after entry by days to expiry, from closed trades (read-only)."""
            if self.store is None:
                raise HTTPException(status_code=503, detail='Store unavailable')
            if execution_mode not in ('live', 'paper'):
                raise HTTPException(status_code=422, detail='execution_mode must be live or paper')
            return self.store.move_reference(index=index, family=family, days=days,
                                             execution_mode=execution_mode)

        @self.app.post('/api/deployments', dependencies=[auth])
        def deployments_create(request: Request, value: dict[str, Any] = Body(...)):
            self._require_control_header(request)
            return JSONResponse(self._command('deployment_control', {**value, 'command': 'create'}))

        @self.app.put('/api/deployments/{deployment_id}', dependencies=[auth])
        def deployments_update(deployment_id: str, request: Request,
                               value: dict[str, Any] = Body(...)):
            self._require_control_header(request)
            return JSONResponse(self._command(
                'deployment_control', {**value, 'command': 'update', 'id': deployment_id}))

        @self.app.post('/api/deployments/{deployment_id}/{command}', dependencies=[auth])
        def deployments_command(deployment_id: str, command: str, request: Request,
                                body: dict[str, Any] | None = Body(None)):
            self._require_control_header(request)
            if command not in {'start', 'pause', 'exit', 'retire', 'clone', 'ladder', 'position', 'trail',
                               'allow-entries'}:
                raise HTTPException(status_code=404, detail='Unknown deployment command')
            value = (dict(body or {}) if command in {'clone', 'ladder', 'position', 'trail', 'allow-entries'}
                     else {})
            return JSONResponse(self._command(
                'deployment_control', {**value, 'command': command, 'id': deployment_id}))

        @self.app.get('/api/candles', dependencies=[auth])
        def candles(security_id: str, tf: int = 1, st_period: int | None = None,
                    st_mult: float | None = None, st_tfs: str | None = None):
            if self.candles_provider is None:
                raise HTTPException(status_code=503, detail='Candles are unavailable')
            if st_period is not None and st_mult is not None:
                extra = {}
                if st_tfs:
                    try:
                        extra['st_tfs'] = tuple(int(x) for x in st_tfs.split(',') if x.strip())
                    except ValueError:
                        raise HTTPException(status_code=422, detail='st_tfs must be minutes, e.g. 1,3,5,15')
                result = self.candles_provider(security_id, tf, st=(st_period, st_mult), **extra)
            else:
                result = self.candles_provider(security_id, tf)
            if result.get('ok'):
                return JSONResponse(result)
            if result.get('pending'):
                return JSONResponse(result, status_code=202)
            raise HTTPException(status_code=int(result.get('status_code', 404)),
                                detail=str(result.get('error', 'no candles')))

        @self.app.get('/api/trades/{trade_id}/autopsy', dependencies=[auth])
        def trade_autopsy(trade_id: str):
            """How far one trade's option and index ran (202 while candles load)."""
            if self.autopsy_provider is None:
                raise HTTPException(status_code=503, detail='Trade details are unavailable')
            result = self.autopsy_provider(trade_id)
            if result.get('ok'):
                return JSONResponse(result)
            if result.get('pending'):
                return JSONResponse(result, status_code=202)
            raise HTTPException(status_code=int(result.get('status_code', 404)),
                                detail=str(result.get('error', 'trade not found')))

        @self.app.get('/admin', response_class=HTMLResponse, dependencies=[auth])
        def admin_page():
            from pathlib import Path
            return HTMLResponse(Path(__file__).with_name('admin.html').read_text(encoding='utf-8'))

        @self.app.get('/api/admin/status', dependencies=[auth])
        def admin_status():
            snapshot = self.status_provider()
            return JSONResponse({key: snapshot.get(key) for key in (
                'timestamp', 'governance', 'operational_halted', 'feed_safe_for_entries',
                'market_feed_connected', 'pending_market_events', 'consumer_lag_seconds',
                'history_service', 'subscription_count', 'data_health')})

        @self.app.get('/api/admin/files/{name}', dependencies=[auth])
        def admin_download(name: str):
            from pathlib import Path
            from fastapi.responses import FileResponse
            if self.store is None or Path(name).name != name or not name.endswith(('.sqlite3', '.jsonl.gz', '.manifest.json')):
                raise HTTPException(404, 'Unknown maintenance file')
            directory = (self.store.path.parent / 'archives').resolve()
            target = (directory / name).resolve()
            if target.parent != directory or not target.is_file():
                raise HTTPException(404, 'Maintenance file not found')
            return FileResponse(target, filename=name, media_type='application/octet-stream')

        @self.app.put('/api/admin/settings', dependencies=[auth])
        async def admin_settings(request: Request):
            self._require_control_header(request)
            try:
                value = await request.json()
            except Exception:
                raise HTTPException(400, 'Invalid JSON body')
            if not isinstance(value, dict):
                raise HTTPException(400, 'JSON object required')
            result = self._command('governance_settings', value)
            return JSONResponse(result, status_code=result.get('status_code', 200))

        @self.app.post('/api/admin/actions/{action}', dependencies=[auth])
        def admin_action(action: str, request: Request):
            self._require_control_header(request)
            if action not in {'backup', 'archive_preview', 'archive_apply', 'validate_credentials',
                              'refresh_candles', 'reconnect_feed', 'check_positions'}:
                raise HTTPException(404, 'Unknown administrative action')
            result = self._command('governance_action', {'action': action})
            return JSONResponse(result, status_code=result.get('status_code', 200))

        # Legacy API Endpoints (Preserved for backwards compatibility)
        @self.app.get("/api/status", dependencies=[auth])
        def status() -> JSONResponse:
            return JSONResponse(self.status_provider())

        @self.app.get("/api/performance", dependencies=[auth])
        def performance(start: str | None = None, end: str | None = None,
                        strategy_id: str | None = None,
                        execution_mode: str | None = None,
                        symbol: str | None = None) -> JSONResponse:
            if self.store is None:
                return JSONResponse({"ok": False, "error": "Trade store unavailable"},
                                    status_code=503)
            try:
                return JSONResponse({"ok": True, **self.store.performance_analytics(
                    start=start, end=end, strategy_id=strategy_id,
                    execution_mode=execution_mode, symbol=symbol)})
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)

        @self.app.post('/api/manual-positions/control', dependencies=[auth])
        async def manual_position_control(request: Request) -> JSONResponse:
            self._require_control_header(request)
            value = await request.json()
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail='JSON object required')
            result = self._command('manual_position', value)
            return JSONResponse(result, status_code=result.get('status_code', 200))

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

        @self.app.post("/api/operations/emergency-halt", dependencies=[auth])
        def emergency_halt(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("emergency_halt", {}))

        @self.app.post("/api/operations/resume-monitoring", dependencies=[auth])
        def resume_monitoring(request: Request) -> JSONResponse:
            self._require_control_header(request)
            return JSONResponse(self._command("resume_monitoring", {}))

        @self.app.post("/api/operations/clear-bot-state", dependencies=[auth])
        async def clear_bot_state(request: Request) -> JSONResponse:
            self._require_control_header(request)
            try:
                value = await request.json()
            except Exception:
                raise HTTPException(status_code=400, detail="Invalid JSON body")
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            result = self._command("clear_bot_state", {
                "confirmation": value.get("confirmation", "")})
            return JSONResponse(result, status_code=result.get("status_code", 200))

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
            keys = ("existing_strategy", "ma_crossover_strategy",
                    "sensex_existing_strategy", "sensex_ma_crossover_strategy",
                    "index_consensus_strategy", "nifty_st_arm_strategy",
                    "sensex_index_consensus_strategy")
            strategies = [{"strategy_id": {"existing_strategy": "EXISTING",
                           "ma_crossover_strategy": "NIFTY_MA_CROSSOVER", "sensex_existing_strategy": "SENSEX_EXISTING",
                           "sensex_ma_crossover_strategy": "SENSEX_MA_CROSSOVER",
                           "index_consensus_strategy": "NIFTY_INDEX_CONSENSUS",
                           "nifty_st_arm_strategy": "NIFTY_ST_ARM",
                           "sensex_index_consensus_strategy": "SENSEX_INDEX_CONSENSUS"}[key],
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
        @self.app.post("/risk/exit-and-reset", dependencies=[auth])
        async def exit_and_reset(request: Request) -> JSONResponse:
            self._require_control_header(request)
            value = await request.json()
            if not isinstance(value, dict) or not isinstance(value.get("strategy_id"), str):
                raise HTTPException(status_code=400, detail="strategy_id is required; use ALL for all strategies")
            result = self._command("exit_and_reset", value)
            return JSONResponse(result, status_code=result.get("status_code", 200))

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

        @self.app.post("/risk/exit-paper-positions", dependencies=[auth])
        async def exit_paper_positions(request: Request) -> JSONResponse:
            self._require_control_header(request)
            try:
                value = await request.json()
            except Exception:
                value = {}
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            return JSONResponse(self._command("exit_paper_positions", value))

        @self.app.post("/positions/exit", dependencies=[auth])
        async def exit_live_position(request: Request) -> JSONResponse:
            """Close one exact live position and reject stale dashboard clicks."""
            self._require_control_header(request)
            try:
                value = await request.json()
            except Exception:
                raise HTTPException(status_code=400, detail="Invalid JSON body")
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            strategy_id = value.get("strategy_id")
            trade_id = value.get("trade_id")
            if not isinstance(strategy_id, str) or not strategy_id.strip():
                raise HTTPException(status_code=422, detail="strategy_id is required")
            if not isinstance(trade_id, str) or not trade_id.strip():
                raise HTTPException(status_code=422, detail="trade_id is required")
            return JSONResponse(self._command("exit_live_position", {
                "strategy_id": strategy_id.strip(), "trade_id": trade_id.strip()}))

        @self.app.post("/positions/reconcile", dependencies=[auth])
        async def reconcile_position(request: Request) -> JSONResponse:
            """Compare one live position with Dhan; settle it only when apply is true. No buy or sell."""
            self._require_control_header(request)
            try:
                value = await request.json()
            except Exception:
                raise HTTPException(status_code=400, detail="Invalid JSON body")
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            strategy_id = str(value.get("strategy_id") or "").strip()
            trade_id = str(value.get("trade_id") or "").strip()
            if not strategy_id or not trade_id:
                raise HTTPException(status_code=422, detail="strategy_id and trade_id are required")
            result = self._command("reconcile_position", {
                "strategy_id": strategy_id, "trade_id": trade_id, "apply": value.get("apply") is True})
            return JSONResponse(result, status_code=result.get("status_code", 200))

        @self.app.post("/positions/clear-stale", dependencies=[auth])
        async def clear_stale_position(request: Request) -> JSONResponse:
            """Clear local position state only after the broker proves it is flat."""
            self._require_control_header(request)
            try:
                value = await request.json()
            except Exception:
                raise HTTPException(status_code=400, detail="Invalid JSON body")
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            strategy_id = str(value.get("strategy_id", "")).strip()
            trade_id = str(value.get("trade_id", "")).strip()
            if not strategy_id or not trade_id:
                raise HTTPException(status_code=422, detail="strategy_id and trade_id are required")
            result = self._command("clear_stale_position", {
                "strategy_id": strategy_id, "trade_id": trade_id,
                "confirmation": str(value.get("confirmation", ""))})
            return JSONResponse(result, status_code=result.get("status_code", 200))

        @self.app.post("/positions/add", dependencies=[auth])
        async def add_algo_position(request: Request) -> JSONResponse:
            """Add lots only through the owning strategy's validated entry path."""
            self._require_control_header(request)
            try:
                value = await request.json()
            except Exception:
                raise HTTPException(status_code=400, detail="Invalid JSON body")
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            result = self._command("add_algo_position", value)
            return JSONResponse(result, status_code=result.get("status_code", 200))

        @self.app.post("/positions/ownership", dependencies=[auth])
        async def transfer_position_ownership(request: Request) -> JSONResponse:
            """Transfer exit-management ownership without placing a broker order."""
            self._require_control_header(request)
            try:
                value = await request.json()
            except Exception:
                raise HTTPException(status_code=400, detail="Invalid JSON body")
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            result = self._command("transfer_position_ownership", value)
            return JSONResponse(result, status_code=result.get("status_code", 200))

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

        @self.app.put("/risk/no-trade-zones", dependencies=[auth])
        async def no_trade_zones(request: Request) -> JSONResponse:
            self._require_control_header(request)
            value = await request.json()
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            result = self._command("set_no_trade_zones", value)
            return JSONResponse(result, status_code=result.get("status_code", 200))

        @self.app.put("/risk/trailing-floor", dependencies=[auth])
        async def trailing_floor(request: Request) -> JSONResponse:
            self._require_control_header(request)
            value = await request.json()
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            result = self._command("set_trailing_profit_floor", value)
            return JSONResponse(result, status_code=result.get("status_code", 200))

        @self.app.put("/positions/pnl-lock", dependencies=[auth])
        async def position_pnl_lock(request: Request) -> JSONResponse:
            self._require_control_header(request)
            value = await request.json()
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            return JSONResponse(self._command("position_pnl_lock", value))

        @self.app.put("/positions/pnl-target", dependencies=[auth])
        async def position_pnl_target(request: Request) -> JSONResponse:
            self._require_control_header(request)
            value = await request.json()
            if not isinstance(value, dict):
                raise HTTPException(status_code=400, detail="JSON object required")
            return JSONResponse(self._command("position_pnl_target", value))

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
