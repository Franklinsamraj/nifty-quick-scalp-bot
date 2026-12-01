"""Zerodha (Kite) execution of the screener's stocks paper book: NSE equity intraday (MIS), long and short.

The stocks paper book (``screener_st`` in stock mode, run by the screener service) makes every
decision. This service copies those decisions to the user's Zerodha account:

* an entry the paper book has just made (at most ``fresh_seconds`` old) becomes a marketable LIMIT
  entry, sized from this service's own capital and risk settings; once it fills, a resting SL
  (stop-limit) order goes in at the paper trade's Supertrend stop;
* a partial exit closes the same share of the live position;
* an exit cancels the stop, then closes the rest with a marketable LIMIT order (re-priced once,
  then sent as MARKET);
* at ``square_off`` (15:15) every live position is closed, before Zerodha's own 15:20 square-off.

There is never a resting target order. A position has at most one exit order (the stop, or an
exit) at a time, so two fills can never turn a long into a short.

The service owns ``runtime/stock_executor.sqlite3`` (WAL, synchronous=FULL): settings, positions,
an append-only audit of every order request (uncertain network outcomes included), events,
commands from the dashboard, and its status.

Modes: ``off`` does nothing; ``dry_run`` runs everything against a simulated broker that fills at
the reference price and sends nothing; ``live`` sends real orders and also needs
``STOCK_LIVE_CONFIRM=I_UNDERSTAND_REAL_ORDERS`` in the service's environment. New entries start
paused after every start of the service. ``test_qty`` (default 1) trades exactly that many shares,
for the first live checks; 0 sizes from the risk settings.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import math
import os
import sqlite3
import time as time_module
from contextlib import contextmanager
from dataclasses import dataclass, field, fields
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

LOG = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
DB_FILE = "stock_executor.sqlite3"
LIVE_CONFIRM = "I_UNDERSTAND_REAL_ORDERS"
MODES = ("off", "dry_run", "live")
ENTRY_WAIT = 10.0        # seconds an entry may rest before the unfilled part is cancelled
EXIT_WAIT = 8.0          # seconds an exit LIMIT may rest before it is re-priced, then sent as MARKET
UNCERTAIN_WAIT = 20.0    # seconds to look for an order whose placement had no clear answer
SESSION_CHECK = 300.0    # seconds between Kite session checks
RECONCILE_EVERY = 60.0   # seconds between live position reconciliations
OPEN_STATES = ("ENTRY_PENDING", "OPEN", "EXIT_PENDING")


# ---------------------------------------------------------------- settings
@dataclass
class ExecSettings:
    mode: str = "off"
    capital: float = 100000.0        # rupees this service may use as margin
    # sizing, as in the stocks paper book: "risk" = risk_pct of capital lost at the paper stop;
    # "fixed" = per_trade_margin rupees of margin a trade; "pct" = alloc_pct % of the free margin
    size_mode: str = "risk"
    risk_pct: float = 0.5            # % of capital lost if the paper stop is hit
    per_trade_margin: float = 10000.0
    alloc_pct: float = 25.0
    leverage: float = 4.0            # intraday leverage assumed for the margin check (Zerodha sets the real one)
    max_open: int = 3                # live positions at once
    max_exposure: float = 300000.0   # rupees of stock per trade, at most
    daily_loss_limit: float = 5000.0 # realized + open loss that closes everything and stops entries for the day
    entry_until: str = "15:00"
    square_off: str = "15:15"
    entry_slip_pct: float = 0.3      # marketable LIMIT: this % past the reference price
    exit_slip_pct: float = 0.5
    stop_buffer_pct: float = 0.5     # SL order's limit price this % past its trigger
    fresh_seconds: int = 90          # only paper entries at most this old are copied
    max_qty: int = 5000              # shares per order, at most (a fat-finger cap)
    test_qty: int = 1                # >0: every trade is exactly this many shares (first live checks)

    @classmethod
    def from_dict(cls, raw: dict | None) -> "ExecSettings":
        raw = dict(raw or {})
        unknown = set(raw) - {f.name for f in fields(cls)}
        if unknown:
            raise ValueError("unknown executor settings: " + ", ".join(sorted(unknown)))
        s = cls(**raw)
        s.mode, s.size_mode = str(s.mode), str(s.size_mode)
        for name in ("capital", "risk_pct", "leverage", "max_exposure", "daily_loss_limit",
                     "entry_slip_pct", "exit_slip_pct", "stop_buffer_pct", "per_trade_margin", "alloc_pct"):
            setattr(s, name, float(getattr(s, name)))
        for name in ("max_open", "fresh_seconds", "max_qty", "test_qty"):
            setattr(s, name, int(getattr(s, name)))
        if s.mode not in MODES:
            raise ValueError("mode must be off, dry_run or live")
        if s.capital <= 0 or not 0 < s.risk_pct <= 2:
            raise ValueError("capital must be positive and risk 0 to 2% a trade")
        if s.size_mode not in ("risk", "fixed", "pct"):
            raise ValueError("sizing must be risk, fixed or pct")
        if not 0 < s.per_trade_margin <= s.capital or not 0 < s.alloc_pct <= 100:
            raise ValueError("margin per trade must be positive and within the capital; % of capital 1 to 100")
        if not 1 <= s.leverage <= 5:
            raise ValueError("leverage must be 1 to 5")
        if not 1 <= s.max_open <= 10 or s.max_exposure <= 0 or s.daily_loss_limit <= 0:
            raise ValueError("max open 1 to 10; exposure and daily loss limit positive")
        if not (0 < s.entry_slip_pct <= 2 and 0 < s.exit_slip_pct <= 3 and 0 < s.stop_buffer_pct <= 3):
            raise ValueError("slippage and stop buffer must be small positive percentages")
        if not 15 <= s.fresh_seconds <= 300 or not 1 <= s.max_qty <= 100000 or not 0 <= s.test_qty <= 100:
            raise ValueError("fresh seconds 15 to 300, max qty 1 to 100000, test qty 0 to 100")
        for name in ("entry_until", "square_off"):
            hh, mm = (int(x) for x in getattr(s, name).split(":"))
            if not time(9, 15) <= time(hh, mm) <= time(15, 20):
                raise ValueError(f"{name} must be within 09:15 to 15:20")
        return s

    def to_dict(self) -> dict:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    def clock(self, name: str) -> time:
        hh, mm = (int(x) for x in getattr(self, name).split(":"))
        return time(hh, mm)


# ---------------------------------------------------------------- storage
SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS positions (key TEXT PRIMARY KEY, trading_date TEXT, symbol TEXT, state TEXT,
  mode TEXT, data TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY, at TEXT, mode TEXT, action TEXT, tag TEXT,
  request TEXT, response TEXT, outcome TEXT);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, at TEXT, level TEXT, kind TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS commands (id INTEGER PRIMARY KEY, at TEXT, command TEXT, done_at TEXT, result TEXT);
"""


class ExecStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def _db(self):
        """One connection per call, committed and closed at once (the service runs for weeks)."""
        db = sqlite3.connect(self.path, timeout=30)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")    # order intents must survive a crash
            with db:
                yield db
        finally:
            db.close()

    def get(self, key: str, default: Any = None) -> Any:
        with self._db() as db:
            row = db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key: str, value: Any) -> None:
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO kv VALUES (?,?,?)",
                       (key, json.dumps(value, default=str), datetime.now(IST).isoformat()))

    def settings(self) -> ExecSettings:
        try:
            return ExecSettings.from_dict(self.get("settings"))
        except (TypeError, ValueError):
            return ExecSettings()

    def save_settings(self, settings: ExecSettings) -> None:
        self.put("settings", settings.to_dict())

    def positions(self, day: date | None = None, states: tuple[str, ...] | None = None) -> dict[str, dict]:
        sql, args = "SELECT data FROM positions WHERE 1=1", []
        if day is not None:
            sql, args = sql + " AND trading_date=?", args + [day.isoformat()]
        if states:
            sql, args = sql + f" AND state IN ({','.join('?' * len(states))})", args + list(states)
        with self._db() as db:
            rows = [json.loads(d) for (d,) in db.execute(sql, args)]
        return {p["key"]: p for p in rows}

    def save_position(self, pos: dict) -> None:
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO positions VALUES (?,?,?,?,?,?,?)",
                       (pos["key"], pos["trading_date"], pos["symbol"], pos["state"], pos.get("mode"),
                        json.dumps(pos, default=str), datetime.now(IST).isoformat()))

    def audit(self, mode: str, action: str, tag: str | None, request: dict, response: Any, outcome: str) -> None:
        with self._db() as db:
            db.execute("INSERT INTO audit(at,mode,action,tag,request,response,outcome) VALUES (?,?,?,?,?,?,?)",
                       (datetime.now(IST).isoformat(), mode, action, tag, json.dumps(request, default=str),
                        json.dumps(response, default=str), outcome))

    def event(self, level: str, kind: str, **data: Any) -> None:
        LOG.log(logging.WARNING if level in ("WARNING", "CRITICAL", "ERROR") else logging.INFO, "%s %s", kind, data)
        with self._db() as db:
            db.execute("INSERT INTO events(at,level,kind,data) VALUES (?,?,?,?)",
                       (datetime.now(IST).isoformat(), level, kind, json.dumps(data, default=str)))

    def command(self, command: str) -> None:
        with self._db() as db:
            db.execute("INSERT INTO commands(at,command) VALUES (?,?)", (datetime.now(IST).isoformat(), command))

    def pending_commands(self) -> list[tuple[int, str]]:
        with self._db() as db:
            return list(db.execute("SELECT id, command FROM commands WHERE done_at IS NULL ORDER BY id"))

    def done_command(self, cid: int, result: str) -> None:
        with self._db() as db:
            db.execute("UPDATE commands SET done_at=?, result=? WHERE id=?", (datetime.now(IST).isoformat(), result, cid))


def read_status(path: Path, limit: int = 40) -> dict[str, Any]:
    """Dashboard side (read-only): settings, status, today's positions, recent events and audit."""
    path = Path(path)
    if not path.exists():
        return {"ok": True, "available": False, "settings": ExecSettings().to_dict()}
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    try:
        kv = {k: json.loads(v) for k, v in db.execute("SELECT key, value FROM kv")}
        status = kv.get("status") or {}
        day = status.get("trading_date") or datetime.now(IST).date().isoformat()
        positions = [json.loads(d) for (d,) in db.execute(
            "SELECT data FROM positions WHERE trading_date=? ORDER BY key", (day,))]
        events = [{"at": a, "level": lv, "kind": k, "data": json.loads(d)} for a, lv, k, d in db.execute(
            "SELECT at, level, kind, data FROM events ORDER BY id DESC LIMIT ?", (limit,))]
        audit = [{"at": a, "mode": m, "action": ac, "tag": t, "outcome": o} for a, m, ac, t, o in db.execute(
            "SELECT at, mode, action, tag, outcome FROM audit ORDER BY id DESC LIMIT ?", (limit,))]
        try:
            settings = ExecSettings.from_dict(kv.get("settings")).to_dict()
        except (TypeError, ValueError):
            settings = ExecSettings().to_dict()
        return {"ok": True, "available": True, "settings": settings, "status": status,
                "positions": positions, "events": events, "audit": audit}
    finally:
        db.close()


# ---------------------------------------------------------------- brokers
def tick_round(price: float, tick: float, up: bool) -> float:
    steps = price / tick
    steps = math.ceil(steps - 1e-9) if up else math.floor(steps + 1e-9)
    return round(steps * tick, 2)


def make_tag(key: str, role: str, n: int = 0) -> str:
    """Kite order tags are at most 20 characters: stable per position, role and attempt."""
    return "se" + hashlib.sha1(f"{key}|{role}|{n}".encode()).hexdigest()[:16]


KITE_STATUS = {"COMPLETE": "FILLED", "REJECTED": "REJECTED", "CANCELLED": "CANCELLED"}


class KiteHttp:
    """Kite Connect v3 over HTTPS; credentials re-read when the login helper rewrites them."""

    def __init__(self, env_path: Path):
        import requests
        self.requests = requests
        self.env_path = Path(env_path)
        self._loaded: tuple[float, str, str] | None = None
        self.session = requests.Session()

    def _auth(self) -> None:
        from dotenv import dotenv_values
        mtime = self.env_path.stat().st_mtime if self.env_path.exists() else 0.0
        if self._loaded and self._loaded[0] == mtime:
            return
        values = dotenv_values(self.env_path) if self.env_path.exists() else {}
        key, token = values.get("KITE_API_KEY") or "", values.get("KITE_ACCESS_TOKEN") or ""
        if not key or not token:
            raise RuntimeError("Kite login missing: run the Kite login helper")
        self.session.headers.update({"X-Kite-Version": "3", "Authorization": f"token {key}:{token}"})
        self._loaded = (mtime, key, token)

    def request(self, method: str, path: str, data: dict | None = None) -> Any:
        self._auth()
        resp = self.session.request(method, "https://api.kite.trade" + path, data=data, timeout=10)
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code != 200 or body.get("status") != "success":
            raise KiteError(body.get("message") or f"HTTP {resp.status_code}", resp.status_code)
        return body["data"]

    def raw(self, path: str) -> str:
        self._auth()
        resp = self.session.get("https://api.kite.trade" + path, timeout=30)
        if resp.status_code != 200:
            raise KiteError(f"HTTP {resp.status_code}", resp.status_code)
        return resp.text


class KiteError(RuntimeError):
    """A clear refusal from Kite (the order was not placed / changed)."""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


class KiteEquityBroker:
    """NSE equity, MIS product. Every request goes through the audit log first and after."""

    def __init__(self, http: Any, store: ExecStore, mode: str = "live"):
        self.http, self.store, self.mode = http, store, mode
        self._master: tuple[date, dict[str, dict]] | None = None

    def instrument(self, symbol: str) -> dict | None:
        today = datetime.now(IST).date()
        if self._master is None or self._master[0] != today:
            rows = csv.DictReader(io.StringIO(self.http.raw("/instruments/NSE")))
            self._master = (today, {r["tradingsymbol"]: {"tradingsymbol": r["tradingsymbol"],
                                                        "tick": float(r.get("tick_size") or 0.05)}
                                    for r in rows if r.get("instrument_type") == "EQ" and r.get("segment") == "NSE"})
        return self._master[1].get(symbol)

    def _send(self, action: str, tag: str | None, method: str, path: str, data: dict | None) -> Any:
        request = {"method": method, "path": path, "data": data}
        self.store.audit(self.mode, action, tag, request, None, "SENDING")
        try:
            result = self.http.request(method, path, data=data)
        except KiteError as exc:
            self.store.audit(self.mode, action, tag, request, str(exc), "REJECTED")
            raise
        except Exception as exc:                          # network: the outcome is unknown
            self.store.audit(self.mode, action, tag, request, f"{type(exc).__name__}: {exc}", "UNCERTAIN")
            raise UncertainOrder(str(exc)) from exc
        self.store.audit(self.mode, action, tag, request, result, "OK")
        return result

    def place(self, tag: str, tradingsymbol: str, side: str, qty: int, order_type: str,
              price: float | None = None, trigger: float | None = None, ref: float | None = None) -> str:
        data = {"exchange": "NSE", "tradingsymbol": tradingsymbol, "transaction_type": side, "quantity": int(qty),
                "product": "MIS", "order_type": order_type, "validity": "DAY", "tag": tag}
        if price is not None:
            data["price"] = price
        if trigger is not None:
            data["trigger_price"] = trigger
        if order_type == "MARKET":
            data["market_protection"] = -1
        return str(self._send("place", tag, "POST", "/orders/regular", data)["order_id"])

    def cancel(self, order_id: str, tag: str | None = None) -> None:
        self._send("cancel", tag, "DELETE", f"/orders/regular/{order_id}", None)

    def orders(self) -> dict[str, dict]:
        """{order_id: {order_id, tag, status, filled, avg, qty}} with status FILLED, REJECTED, CANCELLED or PENDING."""
        out = {}
        for r in self.http.request("GET", "/orders"):
            out[str(r["order_id"])] = {"order_id": str(r["order_id"]), "tag": r.get("tag"),
                                       "status": KITE_STATUS.get(r.get("status"), "PENDING"),
                                       "filled": int(r.get("filled_quantity") or 0),
                                       "avg": float(r.get("average_price") or 0), "qty": int(r.get("quantity") or 0),
                                       "message": r.get("status_message")}
        return out

    def positions(self) -> dict[str, int]:
        """{tradingsymbol: net quantity} of NSE MIS positions."""
        rows = self.http.request("GET", "/portfolio/positions").get("net", [])
        return {r["tradingsymbol"]: int(r.get("quantity") or 0) for r in rows
                if r.get("exchange") == "NSE" and r.get("product") == "MIS"}

    def session_ok(self) -> bool:
        try:
            self.http.request("GET", "/user/profile")
            return True
        except Exception:
            return False


class UncertainOrder(RuntimeError):
    """The request may or may not have reached Kite."""


class DryRunBroker:
    """The whole pipeline without sending anything: LIMIT / MARKET orders fill at the reference
    price at once, SL orders rest until cancelled. Every call is audited as mode dry_run."""

    def __init__(self, store: ExecStore):
        self.store, self.mode = store, "dry_run"
        self.book: dict[str, dict] = {}
        self.n = 0

    def instrument(self, symbol: str) -> dict | None:
        return {"tradingsymbol": symbol, "tick": 0.05}

    def place(self, tag: str, tradingsymbol: str, side: str, qty: int, order_type: str,
              price: float | None = None, trigger: float | None = None, ref: float | None = None) -> str:
        self.n += 1
        oid = f"DRY{self.n}"
        filled = order_type in ("LIMIT", "MARKET")
        fill_px = ref if ref is not None else (price if price is not None else trigger)
        self.book[oid] = {"order_id": oid, "tag": tag, "status": "FILLED" if filled else "PENDING",
                          "filled": qty if filled else 0, "avg": fill_px if filled else 0.0, "qty": qty,
                          "symbol": tradingsymbol, "side": side, "message": None}
        self.store.audit("dry_run", "place", tag, {"tradingsymbol": tradingsymbol, "side": side, "qty": qty,
                                                  "order_type": order_type, "price": price, "trigger": trigger},
                         {"order_id": oid}, "OK")
        return oid

    def cancel(self, order_id: str, tag: str | None = None) -> None:
        o = self.book.get(order_id)
        if o and o["status"] == "PENDING":
            o["status"] = "CANCELLED"
        self.store.audit("dry_run", "cancel", tag, {"order_id": order_id}, None, "OK")

    def orders(self) -> dict[str, dict]:
        return {k: dict(v) for k, v in self.book.items()}

    def positions(self) -> dict[str, int]:
        net: dict[str, int] = {}
        for o in self.book.values():
            if o["filled"]:
                net[o["symbol"]] = net.get(o["symbol"], 0) + o["filled"] * (1 if o["side"] == "BUY" else -1)
        return net

    def session_ok(self) -> bool:
        return True


# ---------------------------------------------------------------- the paper book
def paper_trades_from(screener_db: Path) -> Callable[[date], list[dict]]:
    """Today's stocks-book paper trades and the latest price of each stock, read-only."""
    def read(day: date) -> list[dict]:
        if not Path(screener_db).exists():
            return []
        db = sqlite3.connect(f"file:{screener_db}?mode=ro", uri=True, timeout=5)
        try:
            if not db.execute("SELECT name FROM sqlite_master WHERE name='st_stock_trades'").fetchone():
                return []
            trades = [json.loads(d) for (d,) in db.execute(
                "SELECT data FROM st_stock_trades WHERE trading_date=? ORDER BY entry_at", (day.isoformat(),))]
            ts = db.execute("SELECT max(ts) FROM st_states WHERE trading_date=?", (day.isoformat(),)).fetchone()[0]
            prices = {s: json.loads(d).get("price") for s, d in db.execute(
                "SELECT symbol, data FROM st_states WHERE trading_date=? AND ts=?", (day.isoformat(), ts))} if ts else {}
            for t in trades:
                t["_price"] = prices.get(t["symbol"])
            return trades
        finally:
            db.close()
    return read


def _at(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp).astimezone(IST)


# ---------------------------------------------------------------- the executor
class StockExecutor:
    def __init__(self, store: ExecStore, paper: Callable[[date], list[dict]],
                 live_broker_factory: Callable[[], Any] | None = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(IST),
                 environ: dict | None = None, monotonic: Callable[[], float] = time_module.monotonic):
        self.store, self.paper, self.clock, self.monotonic = store, paper, clock, monotonic
        self.environ = os.environ if environ is None else environ
        self.live_broker_factory = live_broker_factory
        self.brokers: dict[str, Any] = {}
        self.paused = True                       # new entries wait for an explicit resume after every start
        self.store.put("paused", True)
        self.locked_day: str | None = self.store.get("locked_day")
        self.session = {"ok": None, "checked": -1e9}
        self.last_reconcile = -1e9
        self.attention: list[str] = []
        self.store.event("INFO", "EXECUTOR_START", mode=self.store.settings().mode)

    # -- plumbing
    def broker(self, mode: str) -> Any:
        if mode not in self.brokers:
            if mode == "live":
                if self.live_broker_factory is None:
                    raise RuntimeError("no live broker configured")
                self.brokers[mode] = self.live_broker_factory()
            else:
                self.brokers[mode] = DryRunBroker(self.store)
        return self.brokers[mode]

    def live_allowed(self) -> bool:
        return self.environ.get("STOCK_LIVE_CONFIRM") == LIVE_CONFIRM

    def _event(self, level: str, kind: str, **data: Any) -> None:
        self.store.event(level, kind, **data)

    # -- one pass, about once a second
    def tick(self) -> None:
        now = self.clock()
        s = self.store.settings()
        self._commands(now, s)
        active, note = s.mode, None
        if active == "live" and not self.live_allowed():
            active, note = "off", "live needs STOCK_LIVE_CONFIRM=I_UNDERSTAND_REAL_ORDERS on the server"
        today = now.date()
        everything = self.store.positions(today)
        trades: list[dict] | None = None
        for mode in ("live", "dry_run"):
            mine = {k: p for k, p in everything.items() if p.get("mode") == mode}
            has_open = any(p["state"] in OPEN_STATES for p in mine.values())
            if mode != active and not has_open:
                continue
            if mode == "live" and not self.live_allowed():
                continue                      # no orders without the server-side confirmation (exchange stops stay)
            broker = self.broker(mode)
            if mode == "live" and self.monotonic() - self.session["checked"] >= SESSION_CHECK:
                self.session = {"ok": broker.session_ok(), "checked": self.monotonic()}
                if not self.session["ok"]:
                    self._event("ERROR", "KITE_SESSION_FAILED", detail="run the Kite login helper")
            if trades is None:
                trades = self.paper(today)
            # a mode that is no longer selected only finishes what it has open
            self._sync(now, s, broker, mine)
            self._mirror(now, s, broker, mode, trades, mine, entries=mode == active)
            self._risk(now, s, broker, mode, trades, mine)
            if mode == "live" and self.monotonic() - self.last_reconcile >= RECONCILE_EVERY:
                self._reconcile(broker, mine)
            everything.update(mine)
        self._status(now, s, note, everything, trades)

    # -- dashboard commands
    def _commands(self, now: datetime, s: ExecSettings) -> None:
        for cid, command in self.store.pending_commands():
            if command == "pause":
                self.paused = True
                result = "new entries paused"
            elif command == "resume":
                if self.locked_day == now.date().isoformat():
                    result = "refused: the daily loss limit was hit today"
                elif self.attention:
                    result = "refused: " + "; ".join(self.attention)
                else:
                    self.paused = False
                    result = "new entries resumed"
            elif command == "flatten":
                self.paused = True
                for mode in ("live", "dry_run"):
                    open_ = {k: p for k, p in self.store.positions(now.date(), OPEN_STATES).items() if p.get("mode") == mode}
                    if open_ and (mode != "live" or self.live_allowed()):
                        broker = self.broker(mode)
                        for pos in open_.values():
                            self._exit(now, s, broker, pos, pos["open_qty"], "flatten from the dashboard", None)
                result = "closing every position; new entries paused"
            elif command == "clear_attention":
                self.attention = []
                result = "attention cleared"
            else:
                result = "unknown command"
            self.store.put("paused", self.paused)
            self.store.done_command(cid, result)
            self._event("INFO", "COMMAND", command=command, result=result)

    # -- order state
    def _sync(self, now: datetime, s: ExecSettings, broker: Any, positions: dict[str, dict]) -> None:
        pending = [p for p in positions.values() if p["state"] in OPEN_STATES]
        if not pending:
            return
        try:
            book = broker.orders()
        except Exception as exc:
            self._event("ERROR", "ORDERS_READ_FAILED", detail=str(exc))
            return
        by_tag = {o["tag"]: o for o in book.values() if o.get("tag")}
        for pos in pending:
            changed = False
            for slot in ("entry", "stop", "exit"):
                order = pos.get(slot)
                if order and not order.get("id"):                       # placement was uncertain
                    found = by_tag.get(order["tag"])
                    if found:
                        order["id"] = found["order_id"]
                        changed = True
                    elif (now - _at(order["placed_at"])).total_seconds() > UNCERTAIN_WAIT:
                        self._event("WARNING", "ORDER_NOT_FOUND", key=pos["key"], slot=slot, tag=order["tag"])
                        pos[slot] = None
                        changed = True
                        if slot == "entry":
                            self._close_state(pos, "SKIPPED", "entry order uncertain and not found")
                        elif slot == "stop" and pos["state"] == "OPEN":
                            self._place_stop(now, s, broker, pos)
            changed |= self._sync_entry(now, s, broker, pos, book)
            changed |= self._sync_stop(now, s, broker, pos, book)
            changed |= self._sync_exit(now, s, broker, pos, book)
            if changed:
                self.store.save_position(pos)

    def _sync_entry(self, now: datetime, s: ExecSettings, broker: Any, pos: dict, book: dict) -> bool:
        order = pos.get("entry")
        if pos["state"] != "ENTRY_PENDING" or not order or not order.get("id"):
            return False
        o = book.get(order["id"])
        if o is None:
            return False
        if o["status"] == "FILLED" or (o["status"] == "CANCELLED" and o["filled"] > 0):
            pos.update(qty=o["filled"], open_qty=o["filled"], entry_avg=o["avg"], state="OPEN")
            pos["fills"].append({"at": now.isoformat(), "qty": o["filled"], "px": o["avg"], "why": "entry"})
            pos["entry"] = None
            self._event("INFO", "ENTRY_FILLED", key=pos["key"], qty=o["filled"], avg=o["avg"])
            self._place_stop(now, s, broker, pos)
            return True
        if o["status"] in ("REJECTED", "CANCELLED"):
            self._close_state(pos, "SKIPPED", f"entry {o['status'].lower()}" + (f": {o['message']}" if o.get("message") else ""))
            return True
        if (now - _at(order["placed_at"])).total_seconds() > ENTRY_WAIT and not order.get("cancel_sent"):
            try:
                broker.cancel(order["id"], order["tag"])
                order["cancel_sent"] = True
            except Exception as exc:
                self._event("ERROR", "ENTRY_CANCEL_FAILED", key=pos["key"], detail=str(exc))
            return True
        return False

    def _place_stop(self, now: datetime, s: ExecSettings, broker: Any, pos: dict) -> None:
        sign, stop = pos["sign"], pos["stop_px"]
        if (pos["entry_avg"] - stop) * sign <= 0:                   # filled through the stop: out at once
            self._exit(now, s, broker, pos, pos["open_qty"], "filled beyond the stop", None)
            return
        n = pos.setdefault("stop_n", 0) + 1
        pos["stop_n"] = n
        tag = make_tag(pos["key"], "S", n)
        limit = tick_round(stop * (1 - sign * s.stop_buffer_pct / 100), pos["tick"], up=sign < 0)
        trigger = tick_round(stop, pos["tick"], up=sign < 0)
        pos["stop"] = {"tag": tag, "placed_at": now.isoformat(), "qty": pos["open_qty"], "id": None}
        try:
            pos["stop"]["id"] = broker.place(tag, pos["tradingsymbol"], "SELL" if sign > 0 else "BUY",
                                             pos["open_qty"], "SL", price=limit, trigger=trigger)
        except UncertainOrder:
            pass                                                     # looked up by tag on the next pass
        except Exception as exc:
            pos["stop"] = None
            self._event("CRITICAL", "STOP_REJECTED", key=pos["key"], detail=str(exc))
            self._exit(now, s, broker, pos, pos["open_qty"], "no protective stop", None)

    def _sync_stop(self, now: datetime, s: ExecSettings, broker: Any, pos: dict, book: dict) -> bool:
        order = pos.get("stop")
        if not order or not order.get("id"):
            return False
        o = book.get(order["id"])
        if o is None:
            return False
        if o["status"] == "FILLED" or (o["status"] == "CANCELLED" and o["filled"] > 0):
            done = o["filled"] - order.get("counted", 0)
            if done > 0:
                self._book_fill(now, pos, done, o["avg"], "exchange stop" if o["status"] == "FILLED" else "stop (part)")
            pos["stop"] = None
            if pos["open_qty"] <= 0:
                self._close_state(pos, "CLOSED", "exchange stop")
            elif pos["state"] == "OPEN":
                self._place_stop(now, s, broker, pos)
            return True
        if o["status"] in ("CANCELLED", "REJECTED"):
            pos["stop"] = None
            if o["status"] == "REJECTED":
                self._event("CRITICAL", "STOP_REJECTED", key=pos["key"], detail=o.get("message"))
                if pos["state"] == "OPEN":
                    self._exit(now, s, broker, pos, pos["open_qty"], "stop rejected", None)
            return True
        if o["filled"] > order.get("counted", 0):                    # a stop filling in parts
            self._book_fill(now, pos, o["filled"] - order.get("counted", 0), o["avg"], "stop (part)")
            order["counted"] = o["filled"]
            return True
        return False

    def _sync_exit(self, now: datetime, s: ExecSettings, broker: Any, pos: dict, book: dict) -> bool:
        if pos["state"] != "EXIT_PENDING":
            return False
        ex = pos["exit_plan"]
        stop = pos.get("stop")
        if stop:                                                     # waiting for the stop to go away first
            if stop.get("id") and not stop.get("cancel_sent"):
                try:
                    broker.cancel(stop["id"], stop["tag"])
                    stop["cancel_sent"] = True
                except Exception as exc:
                    self._event("ERROR", "STOP_CANCEL_FAILED", key=pos["key"], detail=str(exc))
            return True
        order = pos.get("exit")
        want = min(ex["qty"], pos["open_qty"])
        if order is None:
            if want <= 0:
                self._after_exit(now, s, broker, pos)
                return True
            self._send_exit(now, s, broker, pos, want, ex)
            return True
        if not order.get("id"):
            return False
        o = book.get(order["id"])
        if o is None:
            return False
        if o["filled"] > order.get("counted", 0):
            done = o["filled"] - order.get("counted", 0)
            self._book_fill(now, pos, done, o["avg"], ex["reason"])
            ex["qty"] -= done
            order["counted"] = o["filled"]
        if o["status"] in ("FILLED", "CANCELLED", "REJECTED"):
            if o["status"] == "REJECTED":
                self._event("CRITICAL", "EXIT_REJECTED", key=pos["key"], detail=o.get("message"))
                ex["market"] = True
            pos["exit"] = None
            if ex["qty"] <= 0 or pos["open_qty"] <= 0:
                self._after_exit(now, s, broker, pos)
            else:                                                   # the rest goes out again at once
                self._send_exit(now, s, broker, pos, min(ex["qty"], pos["open_qty"]), ex)
            return True
        if (now - _at(order["placed_at"])).total_seconds() > EXIT_WAIT and not order.get("cancel_sent"):
            ex["attempt"] = ex.get("attempt", 0) + 1                # re-price once, then MARKET
            ex["market"] = ex["attempt"] >= 2
            try:
                broker.cancel(order["id"], order["tag"])
                order["cancel_sent"] = True
            except Exception as exc:
                self._event("ERROR", "EXIT_CANCEL_FAILED", key=pos["key"], detail=str(exc))
            return True
        return False

    def _send_exit(self, now: datetime, s: ExecSettings, broker: Any, pos: dict, qty: int, ex: dict) -> None:
        sign = pos["sign"]
        n = pos.setdefault("exit_n", 0) + 1
        pos["exit_n"] = n
        tag = make_tag(pos["key"], "X", n)
        side = "SELL" if sign > 0 else "BUY"
        pos["exit"] = {"tag": tag, "placed_at": now.isoformat(), "qty": qty, "id": None}
        ref = ex.get("ref")
        try:
            if ex.get("market") or ref is None:
                pos["exit"]["id"] = broker.place(tag, pos["tradingsymbol"], side, qty, "MARKET", ref=ref or pos["entry_avg"])
            else:
                slip = s.exit_slip_pct * (1 + ex.get("attempt", 0)) / 100
                limit = tick_round(ref * (1 - sign * slip), pos["tick"], up=sign < 0)
                pos["exit"]["id"] = broker.place(tag, pos["tradingsymbol"], side, qty, "LIMIT", price=limit, ref=ref)
        except UncertainOrder:
            pass
        except Exception as exc:
            pos["exit"] = None
            ex["market"] = True
            self._event("CRITICAL", "EXIT_REFUSED", key=pos["key"], detail=str(exc))

    def _after_exit(self, now: datetime, s: ExecSettings, broker: Any, pos: dict) -> None:
        ex = pos.pop("exit_plan", None) or {}
        if pos["open_qty"] <= 0:
            self._close_state(pos, "CLOSED", ex.get("reason") or "exit")
        else:
            pos["state"] = "OPEN"
            self._place_stop(now, s, broker, pos)

    def _book_fill(self, now: datetime, pos: dict, qty: int, px: float, why: str) -> None:
        qty = min(qty, pos["open_qty"])
        pos["open_qty"] -= qty
        pnl = (px - pos["entry_avg"]) * qty * pos["sign"]
        pos["realized"] = round(pos.get("realized", 0.0) + pnl, 2)
        pos["fills"].append({"at": now.isoformat(), "qty": -qty, "px": px, "why": why})
        self._event("INFO", "EXIT_FILLED", key=pos["key"], qty=qty, px=px, why=why, realized=pos["realized"])

    def _close_state(self, pos: dict, state: str, why: str) -> None:
        pos["state"], pos["closed_why"] = state, why
        if state == "SKIPPED":
            self._event("INFO", "ENTRY_SKIPPED", key=pos["key"], why=why)

    def _exit(self, now: datetime, s: ExecSettings, broker: Any, pos: dict, qty: int, reason: str,
              ref: float | None) -> None:
        """Start closing ``qty`` shares: the stop is cancelled first, then the exit is sent."""
        if pos["state"] == "ENTRY_PENDING":
            order = pos.get("entry")
            if order and order.get("id") and not order.get("cancel_sent"):
                try:
                    broker.cancel(order["id"], order["tag"])
                    order["cancel_sent"] = True
                except Exception:
                    pass
            pos["exit_after_entry"] = reason
            self.store.save_position(pos)
            return
        if pos["state"] != "OPEN" or qty <= 0:
            return
        pos["state"] = "EXIT_PENDING"
        pos["exit_plan"] = {"qty": min(qty, pos["open_qty"]), "reason": reason, "ref": ref, "attempt": 0,
                            "market": ref is None}
        self._sync_exit(now, s, broker, pos, {})
        self.store.save_position(pos)

    # -- copying the paper book
    def _mirror(self, now: datetime, s: ExecSettings, broker: Any, mode: str, trades: list[dict],
                positions: dict[str, dict], entries: bool = True) -> None:
        for t in trades:
            key = f"{t['symbol']}|{t['entry_at']}"
            pos = positions.get(key)
            if pos is None:
                if entries and not t.get("exit_at"):
                    self._maybe_enter(now, s, broker, mode, t, key, positions)
                continue
            if pos.get("mode") != mode:
                continue
            if pos["state"] == "OPEN" and pos.get("exit_after_entry"):
                self._exit(now, s, broker, pos, pos["open_qty"], pos.pop("exit_after_entry"), None)
                continue
            if pos["state"] != "OPEN":
                continue
            fills = t.get("fills") or []
            if t.get("exit_at"):
                ref = fills[-1]["px"] if fills else t.get("exit")
                self._exit(now, s, broker, pos, pos["open_qty"], t.get("reason") or "paper exit", ref)
                continue
            done = pos.get("paper_fills", 0)
            if len(fills) > done:                                   # a partial exit on paper
                lots = sum(f["lots"] for f in fills[done:])
                share = lots / max(1, int(t.get("lots") or t.get("qty") or 1))
                qty = max(1, round(pos["qty"] * share))
                pos["paper_fills"] = len(fills)
                if qty >= pos["open_qty"]:
                    qty = pos["open_qty"]
                self._exit(now, s, broker, pos, qty, fills[-1].get("reason") or "paper partial", fills[-1]["px"])
                self.store.save_position(pos)

    def _maybe_enter(self, now: datetime, s: ExecSettings, broker: Any, mode: str, t: dict, key: str,
                     positions: dict[str, dict]) -> None:
        age = (now - _at(t["entry_at"])).total_seconds()
        if age > s.fresh_seconds:
            return                                                  # an old paper entry is never chased
        sign = int(t.get("sign") or 1)
        ref, stop = float(t["entry"]), t.get("stop_px")
        base = {"key": key, "trading_date": now.date().isoformat(), "symbol": t["symbol"], "mode": mode,
                "sign": sign, "entry_ref": ref, "stop_px": stop, "paper_entry_at": t["entry_at"], "fills": [],
                "realized": 0.0, "qty": 0, "open_qty": 0, "created_at": now.isoformat(), "paper_fills": 0}
        why = None
        live_open = [p for p in positions.values() if p["state"] in OPEN_STATES and p.get("mode") == mode]
        if self.paused:
            why = "new entries paused"
        elif self.locked_day == now.date().isoformat():
            why = "daily loss limit hit"
        elif now.time() >= s.clock("entry_until"):
            why = f"after {s.entry_until}"
        elif len(live_open) >= s.max_open:
            why = f"{len(live_open)} open (max {s.max_open})"
        elif mode == "live" and self.session.get("ok") is False:
            why = "Kite session failed"
        elif stop is None or (ref - stop) * sign <= 0:
            why = "no stop on the right side"
        inst = None if why else broker.instrument(t["symbol"])
        if not why and inst is None:
            why = f"{t['symbol']} not in the Kite NSE equity list"
        qty = 0
        if not why:
            qty = self._size(s, ref, abs(ref - stop), live_open,
                             sum(p.get("realized", 0.0) for p in positions.values() if p.get("mode") == mode))
            if qty < 1:
                why = "sizing gives no shares (risk, exposure or free margin)"
        if why:
            pos = dict(base, state="SKIPPED", closed_why=why)
            self.store.save_position(pos)
            positions[key] = pos
            self._event("INFO", "ENTRY_SKIPPED", key=key, why=why)
            return
        tag = make_tag(key, "E")
        limit = tick_round(ref * (1 + sign * s.entry_slip_pct / 100), inst["tick"], up=sign > 0)
        pos = dict(base, state="ENTRY_PENDING", tradingsymbol=inst["tradingsymbol"], tick=inst["tick"],
                   qty_wanted=qty, entry={"tag": tag, "placed_at": now.isoformat(), "id": None, "limit": limit})
        self.store.save_position(pos)                                # the intent is on disk before the order goes out
        positions[key] = pos
        try:
            pos["entry"]["id"] = broker.place(tag, inst["tradingsymbol"], "BUY" if sign > 0 else "SELL", qty,
                                              "LIMIT", price=limit, ref=ref)
            self._event("INFO", "ENTRY_SENT", key=key, qty=qty, limit=limit, mode=mode)
        except UncertainOrder:
            self._event("WARNING", "ENTRY_UNCERTAIN", key=key)
        except Exception as exc:
            self._close_state(pos, "SKIPPED", f"entry refused: {exc}")
        self.store.save_position(pos)

    def _size(self, s: ExecSettings, price: float, risk_pts: float, open_: list[dict], realized: float) -> int:
        """Shares for a new entry: test shares, else the sizing mode; then the caps (position value,
        fat-finger, and the margin still free at the leverage). Booked losses shrink the capital;
        booked profit is not spent."""
        used = sum(p.get("entry_avg", p.get("entry_ref", 0)) * max(p.get("open_qty", 0), p.get("qty_wanted", 0))
                   / s.leverage for p in open_)
        free = s.capital + min(0.0, realized) - used
        if s.test_qty:
            qty = s.test_qty
        elif s.size_mode == "fixed":                  # a set margin: the position is margin x leverage
            qty = int(s.per_trade_margin * s.leverage // price)
        elif s.size_mode == "pct":                    # a share of the margin still free
            qty = int(max(0.0, free) * s.alloc_pct / 100 * s.leverage // price)
        else:
            qty = int(s.capital * s.risk_pct / 100 // max(risk_pts, 0.01))
        qty = min(qty, int(s.max_exposure // price), s.max_qty)
        qty = min(qty, int(max(0.0, free) * s.leverage // price))
        return max(0, qty)

    # -- risk
    def _risk(self, now: datetime, s: ExecSettings, broker: Any, mode: str, trades: list[dict],
              positions: dict[str, dict]) -> None:
        positions = {k: p for k, p in positions.items() if p.get("mode") == mode}
        open_ = [p for p in positions.values() if p["state"] in OPEN_STATES]
        if now.time() >= s.clock("square_off"):
            for pos in open_:
                if pos["state"] in ("OPEN", "ENTRY_PENDING"):
                    self._exit(now, s, broker, pos, pos.get("open_qty", 0), f"{s.square_off} square-off", None)
        price = {t["symbol"]: t.get("_price") for t in trades}
        realized = sum(p.get("realized", 0.0) for p in positions.values())
        floating = sum((price.get(p["symbol"]) - p["entry_avg"]) * p["open_qty"] * p["sign"]
                       for p in open_ if p.get("entry_avg") and price.get(p["symbol"]) and p.get("open_qty"))
        day = now.date().isoformat()
        if mode != "live":
            return                                                  # a dry run never locks the live day
        if realized + floating <= -s.daily_loss_limit and self.locked_day != day:
            self.locked_day = day
            self.store.put("locked_day", day)
            self.paused = True
            self.store.put("paused", True)
            self._event("CRITICAL", "DAILY_LOSS_LIMIT", realized=round(realized, 2), floating=round(floating, 2),
                        limit=s.daily_loss_limit)
            for pos in open_:
                if pos["state"] in ("OPEN", "ENTRY_PENDING"):
                    self._exit(now, s, broker, pos, pos.get("open_qty", 0), "daily loss limit", None)

    def _reconcile(self, broker: Any, positions: dict[str, dict]) -> None:
        self.last_reconcile = self.monotonic()
        try:
            held = broker.positions()
        except Exception as exc:
            self._event("ERROR", "POSITIONS_READ_FAILED", detail=str(exc))
            return
        expected: dict[str, int] = {}
        for p in positions.values():
            if p.get("mode") == "live" and p.get("tradingsymbol") and p["state"] in OPEN_STATES:
                expected[p["tradingsymbol"]] = expected.get(p["tradingsymbol"], 0) + p.get("open_qty", 0) * p["sign"]
        settling = any(p.get("mode") == "live" and (p["state"] != "OPEN" or p.get("stop") and not p["stop"].get("id"))
                       for p in positions.values() if p["state"] in OPEN_STATES)
        if settling:
            return                                                  # orders in flight: check again later
        problems = [f"{sym}: Zerodha {held.get(sym, 0)}, executor {qty}"
                    for sym, qty in expected.items() if held.get(sym, 0) != qty]
        problems += [f"{sym}: Zerodha {qty}, executor 0" for sym, qty in held.items()
                     if qty and sym not in expected and self._ours(sym, positions)]
        if problems and problems != self.attention:
            self.attention = problems
            self.paused = True
            self.store.put("paused", True)
            self._event("CRITICAL", "RECONCILE_MISMATCH", problems=problems)

    @staticmethod
    def _ours(symbol: str, positions: dict[str, dict]) -> bool:
        """A Zerodha position in a stock this service traded today (others are the user's own)."""
        return any(p.get("tradingsymbol") == symbol and p.get("mode") == "live" for p in positions.values())

    def _status(self, now: datetime, s: ExecSettings, note: str | None, positions: dict | None = None,
                trades: list | None = None) -> None:
        positions = positions if positions is not None else self.store.positions(now.date())
        open_ = [p for p in positions.values() if p["state"] in OPEN_STATES]
        self.store.put("status", {
            "at": now.isoformat(), "trading_date": now.date().isoformat(), "mode": s.mode,
            "live_allowed": self.live_allowed(), "paused": self.paused,
            "locked": self.locked_day == now.date().isoformat(), "kite_session": self.session.get("ok"),
            "note": note, "attention": self.attention, "open": len(open_),
            "realized": {m: round(sum(p.get("realized", 0.0) for p in positions.values() if p.get("mode") == m), 2)
                         for m in ("live", "dry_run")},
            "paper_trades": len(trades) if trades is not None else None})

    def run_forever(self, interval: float = 1.0) -> None:
        while True:
            started = self.monotonic()
            try:
                self.tick()
            except Exception as exc:
                LOG.exception("stock executor pass failed")
                try:
                    self._event("ERROR", "PASS_FAILED", detail=str(exc))
                except Exception:
                    pass
            time_module.sleep(max(0.1, interval - (self.monotonic() - started)))


def main(config: str) -> None:
    from .config import load_settings
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = load_settings(config, mode="paper")
    runtime = Path(settings.state_database).parent
    store = ExecStore(runtime / DB_FILE)
    env_path = Path(settings.project_root) / ".env"
    executor = StockExecutor(store, paper_trades_from(runtime / "screener.sqlite3"),
                             live_broker_factory=lambda: KiteEquityBroker(KiteHttp(env_path), store))
    executor.run_forever()
