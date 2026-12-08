from __future__ import annotations

from datetime import date, timedelta, datetime
import json
from pathlib import Path
import sqlite3
import threading
import queue
import time
from typing import Any
from zoneinfo import ZoneInfo

from .models import Position, TradeResult


class StateStore:
    """Transactional restart state and append-only audit events."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        # (strategy_id, execution_mode) -> encoded JSON (or None). Only this
        # class writes the runtime-settings tables, always under self._lock, so
        # a write-through cache avoids a SQLite connection per hot-path read.
        self._runtime_cache: dict[tuple[str, str], str | None] = {}
        # Optional (strategy_id, security_id) -> {'index_price', 'delta'} provider, set by
        # the engine, so each trade keeps the index level and option delta at entry and
        # exit for later analysis. It never blocks or fails a trade write.
        self.market_context = None
        self._trade_name_cache: dict[str, str | None] = {}
        # Optional strategy_id -> {name, type, mode, controls} provider: each trade keeps the
        # settings it was opened with, so reviews never depend on a deployment's name.
        self.entry_config = None
        # Optional trade_id -> {'low', 'high'} provider (the engine's tick and history-seeded
        # extremes): each closed trade keeps its lowest premium since entry, so a review can
        # test a stop without guessing.
        self.price_extremes = None
        with self._connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=FULL;
                CREATE TABLE IF NOT EXISTS daily_state (
                    trading_date TEXT NOT NULL,
                    execution_mode TEXT NOT NULL,
                    used_sides TEXT NOT NULL DEFAULT '[]',
                    realized_pnl REAL NOT NULL DEFAULT 0,
                    day_locked INTEGER NOT NULL DEFAULT 0,
                    position_json TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (trading_date, execution_mode)
                );
                CREATE TABLE IF NOT EXISTS strategy_daily_state (
                    trading_date TEXT NOT NULL,
                    execution_mode TEXT NOT NULL,
                    strategy_id TEXT NOT NULL,
                    used_sides TEXT NOT NULL DEFAULT '[]',
                    realized_pnl REAL NOT NULL DEFAULT 0,
                    day_locked INTEGER NOT NULL DEFAULT 0,
                    trade_count INTEGER NOT NULL DEFAULT 0,
                    consecutive_losses INTEGER NOT NULL DEFAULT 0,
                    position_json TEXT,
                    extra_json TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (trading_date, execution_mode, strategy_id)
                );
                CREATE TABLE IF NOT EXISTS trades (
                    trade_id TEXT PRIMARY KEY,
                    trading_date TEXT NOT NULL,
                    execution_mode TEXT NOT NULL,
                    side TEXT NOT NULL,
                    security_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    strike REAL NOT NULL,
                    lots INTEGER NOT NULL,
                    quantity INTEGER NOT NULL,
                    entry_time TEXT NOT NULL,
                    entry_price REAL NOT NULL,
                    target_price REAL NOT NULL,
                    hard_stop_price REAL NOT NULL,
                    tick_size REAL NOT NULL DEFAULT 0.05,
                    exit_time TEXT,
                    exit_price REAL,
                    exit_reason TEXT,
                    profit_loss REAL,
                    broker_order_id TEXT,
                    protective_order_id TEXT,
                    status TEXT NOT NULL,
                    strategy_id TEXT NOT NULL DEFAULT 'EXISTING',
                    product_type TEXT NOT NULL DEFAULT 'INTRADAY',
                    remaining_quantity INTEGER,
                    entry_stage INTEGER NOT NULL DEFAULT 0,
                    highest_price REAL
                );
                CREATE TABLE IF NOT EXISTS order_intents (
                    correlation_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    role TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    strategy_id TEXT DEFAULT 'EXISTING',
                    product_type TEXT DEFAULT 'INTRADAY',
                    execution_mode TEXT NOT NULL DEFAULT 'live',
                    status TEXT NOT NULL DEFAULT 'SUBMITTED',
                    broker_order_id TEXT,
                    outcome_reason TEXT,
                    updated_at TEXT
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    level TEXT NOT NULL,
                    event TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    strategy_id TEXT DEFAULT 'GLOBAL'
                );
                CREATE TABLE IF NOT EXISTS runtime_settings (
                    execution_mode TEXT PRIMARY KEY,
                    values_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS strategy_runtime_settings (
                    strategy_id TEXT NOT NULL,
                    execution_mode TEXT NOT NULL,
                    values_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (strategy_id, execution_mode)
                );
                CREATE TABLE IF NOT EXISTS strategy_default_settings (
                    strategy_id TEXT PRIMARY KEY,
                    values_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
            """)
            self._migrate(db)
            db.executescript('''
                CREATE INDEX IF NOT EXISTS events_strategy_id_desc ON events(strategy_id, id DESC);
                CREATE INDEX IF NOT EXISTS events_timestamp ON events(timestamp);
                CREATE INDEX IF NOT EXISTS trades_date_strategy_time ON trades(trading_date, strategy_id, entry_time DESC);
                CREATE INDEX IF NOT EXISTS intents_status_time ON order_intents(status, created_at);
                CREATE INDEX IF NOT EXISTS intents_broker_order ON order_intents(broker_order_id);
                CREATE INDEX IF NOT EXISTS events_event_timestamp ON events(event, timestamp);
                CREATE INDEX IF NOT EXISTS intents_created_at ON order_intents(created_at);
                CREATE INDEX IF NOT EXISTS intents_strategy_mode_status ON order_intents(strategy_id, execution_mode, status);
            ''')

    def start_diagnostics(self):
        if getattr(self, '_diagnostic_thread', None) and self._diagnostic_thread.is_alive():
            return
        self._diagnostic_queue = queue.Queue(maxsize=2000)
        self._diagnostic_stop = threading.Event()
        self._diagnostic_dropped = 0
        def write():
            while not self._diagnostic_stop.is_set() or not self._diagnostic_queue.empty():
                grouped = {}
                try:
                    first = self._diagnostic_queue.get(timeout=0.25)
                except queue.Empty:
                    continue
                batch = [first]
                for _ in range(255):
                    try:
                        batch.append(self._diagnostic_queue.get_nowait())
                    except queue.Empty:
                        break
                for stamp, level, event, payload, strategy in batch:
                    key = (level, event, payload, strategy)
                    previous = grouped.get(key)
                    grouped[key] = (stamp, 1 + (previous[1] if previous else 0))
                try:
                    with self._lock, self._connect() as db:
                        for (level, event, payload, strategy), (stamp, count) in grouped.items():
                            body = json.loads(payload)
                            if count > 1:
                                body['repeat_count'] = count
                            db.execute('INSERT INTO events(timestamp,level,event,payload_json,strategy_id) VALUES (?,?,?,?,?)',
                                       (stamp, level, event, json.dumps(body), strategy))
                except sqlite3.Error:
                    self._diagnostic_dropped += len(batch)
        self._diagnostic_thread = threading.Thread(target=write, name='diagnostic-writer', daemon=True)
        self._diagnostic_thread.start()

    def stop_diagnostics(self):
        signal = getattr(self, '_diagnostic_stop', None)
        if signal is not None:
            signal.set()
            self._diagnostic_thread.join(timeout=5)

    def _migrate(self, db: sqlite3.Connection) -> None:
        """Idempotent database migration to ensure strategy_id and product_type columns exist."""
        # 1. trades table migration
        trade_cols = {row[1] for row in db.execute("PRAGMA table_info(trades)").fetchall()}
        if "strategy_id" not in trade_cols:
            db.execute("ALTER TABLE trades ADD COLUMN strategy_id TEXT NOT NULL DEFAULT 'EXISTING'")
        if "product_type" not in trade_cols:
            db.execute("ALTER TABLE trades ADD COLUMN product_type TEXT NOT NULL DEFAULT 'INTRADAY'")
        if "remaining_quantity" not in trade_cols:
            db.execute("ALTER TABLE trades ADD COLUMN remaining_quantity INTEGER")
        if "entry_stage" not in trade_cols:
            db.execute("ALTER TABLE trades ADD COLUMN entry_stage INTEGER NOT NULL DEFAULT 0")
        if "highest_price" not in trade_cols:
            db.execute("ALTER TABLE trades ADD COLUMN highest_price REAL")
        for column in ("entry_index_price", "exit_index_price", "entry_delta", "exit_delta", "lowest_price"):
            if column not in trade_cols:
                db.execute(f"ALTER TABLE trades ADD COLUMN {column} REAL")
        if "entry_config_json" not in trade_cols:
            db.execute("ALTER TABLE trades ADD COLUMN entry_config_json TEXT")

        # 2. order_intents table migration
        intent_cols = {row[1] for row in db.execute("PRAGMA table_info(order_intents)").fetchall()}
        if "strategy_id" not in intent_cols:
            db.execute("ALTER TABLE order_intents ADD COLUMN strategy_id TEXT DEFAULT 'EXISTING'")
        if "product_type" not in intent_cols:
            db.execute("ALTER TABLE order_intents ADD COLUMN product_type TEXT DEFAULT 'INTRADAY'")
        if "status" not in intent_cols:
            db.execute("ALTER TABLE order_intents ADD COLUMN status TEXT NOT NULL DEFAULT 'SUBMITTED'")
        if "broker_order_id" not in intent_cols:
            db.execute("ALTER TABLE order_intents ADD COLUMN broker_order_id TEXT")
        if "outcome_reason" not in intent_cols:
            db.execute("ALTER TABLE order_intents ADD COLUMN outcome_reason TEXT")
        if "updated_at" not in intent_cols:
            db.execute("ALTER TABLE order_intents ADD COLUMN updated_at TEXT")
        if "execution_mode" not in intent_cols:
            db.execute("ALTER TABLE order_intents ADD COLUMN execution_mode TEXT NOT NULL DEFAULT 'live'")
        db.execute("""UPDATE order_intents SET execution_mode='paper'
                      WHERE correlation_id LIKE 'PQS%' OR correlation_id LIKE 'PVWM%'
                         OR correlation_id LIKE 'PMAC%'""")

        # 3. events table migration
        event_cols = {row[1] for row in db.execute("PRAGMA table_info(events)").fetchall()}
        if "strategy_id" not in event_cols:
            db.execute("ALTER TABLE events ADD COLUMN strategy_id TEXT DEFAULT 'GLOBAL'")

        # 4. Migrate old daily_state rows to strategy_daily_state if not already present
        db.execute("""
            INSERT OR IGNORE INTO strategy_daily_state
                (trading_date, execution_mode, strategy_id, used_sides, realized_pnl, day_locked,
                 trade_count, consecutive_losses, position_json, extra_json, updated_at)
            SELECT trading_date, execution_mode, 'EXISTING', used_sides, realized_pnl, day_locked,
                   0, 0, position_json, '{}', updated_at
            FROM daily_state
        """)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def backup_and_clear_transient_state(self) -> dict[str, Any]:
        """Back up SQLite, then clear broker-reconciled transient engine state.

        Trade history, realized P/L, trade counts, and runtime settings are kept.
        The caller must verify the broker account is flat before invoking this.
        """
        stamp = datetime.now().astimezone()
        backup = self.path.with_name(
            self.path.name + ".before-clear-state-" + stamp.strftime("%Y%m%d-%H%M%S"))
        with self._lock, self._connect() as db:
            with sqlite3.connect(backup) as copy:
                db.backup(copy)
            strategy_rows = db.execute(
                "SELECT trading_date,execution_mode,strategy_id,extra_json "
                "FROM strategy_daily_state").fetchall()
            pending = db.execute(
                "SELECT COUNT(*) FROM order_intents WHERE status IN "
                "('SUBMITTED','UNKNOWN','RECONCILIATION_REQUIRED')").fetchone()[0]
            open_trades = db.execute(
                "SELECT COUNT(*) FROM trades WHERE status='OPEN'").fetchone()[0]
            now = stamp.isoformat()
            with db:
                for row in strategy_rows:
                    extra = json.loads(row["extra_json"] or "{}")
                    extra.update({
                        "manual_paused": True,
                        "consumed_side": None,
                        "last_exit_at": None,
                        "trailing_ma_mode": None,
                        "supertrend_trail": {
                            "lots": 0, "target_exited": False, "seen_green": False},
                    })
                    db.execute(
                        "UPDATE strategy_daily_state SET position_json=NULL,day_locked=0,"
                        "consecutive_losses=0,extra_json=?,updated_at=? WHERE trading_date=? "
                        "AND execution_mode=? AND strategy_id=?",
                        (json.dumps(extra, separators=(",", ":")), now,
                         row["trading_date"], row["execution_mode"], row["strategy_id"]))
                db.execute(
                    "UPDATE daily_state SET position_json=NULL,day_locked=0,updated_at=?", (now,))
                db.execute(
                    "UPDATE trades SET status='CLOSED',remaining_quantity=0,"
                    "exit_reason=COALESCE(exit_reason,'Manual broker cleanup; transient state cleared') "
                    "WHERE status='OPEN'")
                db.execute(
                    "UPDATE order_intents SET status='FAILED',"
                    "outcome_reason=COALESCE(outcome_reason,'Cleared after broker-flat manual recovery'),"
                    "updated_at=? WHERE status IN ('SUBMITTED','UNKNOWN','RECONCILIATION_REQUIRED')",
                    (now,))
                db.execute(
                    "INSERT INTO events(timestamp,level,event,payload_json,strategy_id) "
                    "VALUES (?,?,?,?,?)",
                    (now, "WARNING", "TRANSIENT_STATE_CLEARED",
                     json.dumps({"backup": str(backup), "open_trades": open_trades,
                                 "pending_intents": pending}), "GLOBAL"))
        return {"backup": str(backup), "open_trades": int(open_trades),
                "pending_intents": int(pending), "strategy_states": len(strategy_rows)}

    def retired_live_positions(self) -> list[str]:
        """Do not silently abandon a saved live position when removing a strategy."""
        retired = ("NIFTY_NEW_MA_CROSSOVER", "SENSEX_NEW_MA_CROSSOVER", "NIFTY_STRATEGY_5",
                   "NIFTY_VWMA", "NIFTY_SUPERTREND")
        with self._lock, self._connect() as db:
            rows = db.execute("""
                SELECT s.strategy_id, s.position_json FROM strategy_daily_state s
                WHERE s.execution_mode = 'live' AND s.strategy_id IN (?, ?, ?, ?, ?)
                AND s.trading_date = (
                    SELECT MAX(t.trading_date) FROM strategy_daily_state t
                    WHERE t.strategy_id = s.strategy_id AND t.execution_mode = s.execution_mode)
                """, retired).fetchall()
        return [row["strategy_id"] for row in rows if row["position_json"]
                and json.loads(row["position_json"])]

    def load_day(self, trading_date: date, execution_mode: str,
                 strategy_id: str = "EXISTING") -> dict[str, Any]:
        with self._lock, self._connect() as db:
            row = db.execute(
                """SELECT * FROM strategy_daily_state
                   WHERE trading_date = ? AND execution_mode = ? AND strategy_id = ?""",
                (trading_date.isoformat(), execution_mode, strategy_id)).fetchone()
            if row is None and strategy_id == "EXISTING":
                row = db.execute(
                    "SELECT * FROM daily_state WHERE trading_date = ? AND execution_mode = ?",
                    (trading_date.isoformat(), execution_mode)).fetchone()
        if row is None:
            return {"exists": False, "used_sides": set(), "realized_pnl": 0.0,
                    "day_locked": False, "trade_count": 0, "consecutive_losses": 0,
                    "position": None, "extra": {}}
        keys = set(row.keys())
        raw_position = json.loads(row["position_json"]) if row["position_json"] else None
        extra = json.loads(row["extra_json"]) if ("extra_json" in keys and row["extra_json"]) else {}
        return {"exists": True, "used_sides": set(json.loads(row["used_sides"])),
                "realized_pnl": float(row["realized_pnl"]),
                "day_locked": bool(row["day_locked"]),
                "trade_count": int(row["trade_count"]) if "trade_count" in keys else 0,
                "consecutive_losses": int(row["consecutive_losses"]) if "consecutive_losses" in keys else 0,
                "position": Position.from_dict(raw_position) if raw_position else None,
                "extra": extra}

    def save_day(self, trading_date: date, execution_mode: str, *,
                 strategy_id: str = "EXISTING",
                 used_sides: set[str], realized_pnl: float, day_locked: bool,
                 position: Position | None,
                 trade_count: int = 0, consecutive_losses: int = 0,
                 extra: dict[str, Any] | None = None) -> None:
        now = datetime.now().astimezone().isoformat()
        position_json = json.dumps(position.to_dict(), separators=(",", ":")) if position else None
        extra_json = json.dumps(extra or {}, separators=(",", ":"))
        with self._lock, self._connect() as db:
            db.execute("""
                INSERT INTO strategy_daily_state
                    (trading_date, execution_mode, strategy_id, used_sides, realized_pnl, day_locked,
                     trade_count, consecutive_losses, position_json, extra_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(trading_date, execution_mode, strategy_id) DO UPDATE SET
                    used_sides=excluded.used_sides,
                    realized_pnl=excluded.realized_pnl,
                    day_locked=excluded.day_locked,
                    trade_count=excluded.trade_count,
                    consecutive_losses=excluded.consecutive_losses,
                    position_json=excluded.position_json,
                    extra_json=excluded.extra_json,
                    updated_at=excluded.updated_at
            """, (trading_date.isoformat(), execution_mode, strategy_id,
                  json.dumps(sorted(used_sides)),
                  float(realized_pnl), int(day_locked), int(trade_count), int(consecutive_losses),
                  position_json, extra_json, now))

            if strategy_id == "EXISTING":
                db.execute("""
                    INSERT INTO daily_state
                        (trading_date, execution_mode, used_sides, realized_pnl, day_locked,
                         position_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(trading_date, execution_mode) DO UPDATE SET
                        used_sides=excluded.used_sides,
                        realized_pnl=excluded.realized_pnl,
                        day_locked=excluded.day_locked,
                        position_json=excluded.position_json,
                        updated_at=excluded.updated_at
                """, (trading_date.isoformat(), execution_mode,
                      json.dumps(sorted(used_sides)),
                      float(realized_pnl), int(day_locked), position_json, now))

    def record_intent(self, correlation_id: str, role: str,
                      payload: dict[str, Any], *,
                      strategy_id: str = "EXISTING",
                      product_type: str = "INTRADAY",
                      execution_mode: str = "live") -> bool:
        with self._lock, self._connect() as db:
            cursor = db.execute("""
                INSERT OR IGNORE INTO order_intents
                    (correlation_id, created_at, role, payload_json, strategy_id, product_type,
                     execution_mode, status, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'SUBMITTED', ?)
            """, (correlation_id, datetime.now().astimezone().isoformat(), role,
                  json.dumps(payload, default=str, separators=(",", ":")),
                  strategy_id, product_type, execution_mode.lower(),
                  datetime.now().astimezone().isoformat()))
            return cursor.rowcount == 1

    def update_order_intent(self, correlation_id: str, status: str, *,
                            broker_order_id: str | None = None,
                            reason: str | None = None) -> None:
        """Record the final broker outcome for an API order request."""
        with self._lock, self._connect() as db:
            db.execute("""
                UPDATE order_intents SET status=?, broker_order_id=COALESCE(?, broker_order_id),
                    outcome_reason=?, updated_at=? WHERE correlation_id=?
            """, (status.upper(), broker_order_id, reason,
                  datetime.now().astimezone().isoformat(), correlation_id))

    def update_broker_orders(self, order_id: str, status: str, reason: str | None) -> None:
        with self._lock, self._connect() as db:
            db.execute("""UPDATE order_intents SET status=?, outcome_reason=?, updated_at=?
                          WHERE broker_order_id=? AND role='POST'""",
                       (status, reason, datetime.now().astimezone().isoformat(), order_id))

    def order_audit(self, trading_date: date | str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        date_prefix = (trading_date.isoformat() if hasattr(trading_date, "isoformat")
                       else str(trading_date)) if trading_date else None
        with self._lock, self._connect() as db:
            if date_prefix:
                rows = db.execute("""
                    SELECT correlation_id, created_at, role, payload_json, strategy_id, product_type, execution_mode,
                           status, broker_order_id, outcome_reason, updated_at
                    FROM order_intents WHERE created_at LIKE ? ORDER BY created_at DESC LIMIT ?
                """, (f"{date_prefix}%", limit)).fetchall()
            else:
                rows = db.execute("""
                    SELECT correlation_id, created_at, role, payload_json, strategy_id, product_type, execution_mode,
                           status, broker_order_id, outcome_reason, updated_at
                    FROM order_intents ORDER BY created_at DESC LIMIT ?
                """, (limit,)).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            try:
                item["payload"] = json.loads(item.pop("payload_json"))
            except (TypeError, json.JSONDecodeError):
                item["payload"] = {}
            result.append(item)
        return result

    def pnl_by_mode(self, trading_date: date | str) -> dict[str, dict[str, Any]]:
        """Return independent live and paper totals from persisted trades."""
        day = trading_date.isoformat() if hasattr(trading_date, "isoformat") else str(trading_date)
        summary = {
            "live": {"realized_pnl": 0.0, "trade_count": 0, "open_count": 0},
            "paper": {"realized_pnl": 0.0, "trade_count": 0, "open_count": 0},
        }
        with self._lock, self._connect() as db:
            rows = db.execute("""
                SELECT execution_mode,
                       COALESCE(SUM(profit_loss), 0) AS realized_pnl,
                       COUNT(*) AS trade_count,
                       SUM(CASE WHEN status = 'OPEN' THEN 1 ELSE 0 END) AS open_count
                FROM trades WHERE trading_date = ? GROUP BY execution_mode
            """, (day,)).fetchall()
        for row in rows:
            mode = str(row["execution_mode"]).lower()
            if mode in summary:
                summary[mode] = {"realized_pnl": float(row["realized_pnl"] or 0),
                                 "trade_count": int(row["trade_count"] or 0),
                                 "open_count": int(row["open_count"] or 0)}
        return summary

    def live_pnl_by_strategy(self, trading_date: date | str) -> dict[str, float]:
        """Booked live P/L of one day for each strategy id, retired ones included."""
        day = trading_date.isoformat() if hasattr(trading_date, "isoformat") else str(trading_date)
        with self._lock, self._connect() as db:
            rows = db.execute("""SELECT strategy_id, COALESCE(SUM(profit_loss), 0) FROM trades
                                 WHERE trading_date=? AND execution_mode='live'
                                 GROUP BY strategy_id""", (day,)).fetchall()
        return {str(row[0]): float(row[1]) for row in rows}

    def entry_times(self, trading_date: date | str, strategy_id: str,
                    execution_mode: str) -> list[tuple[str, datetime]]:
        """(side, entry time) of a strategy's positions opened on one day, oldest first."""
        day = trading_date.isoformat() if hasattr(trading_date, "isoformat") else str(trading_date)
        with self._lock, self._connect() as db:
            rows = db.execute("""SELECT side, entry_time FROM trades
                                 WHERE trading_date=? AND strategy_id=? AND execution_mode=?
                                 ORDER BY entry_time""", (day, strategy_id, execution_mode)).fetchall()
        return [(str(row[0]), datetime.fromisoformat(str(row[1]))) for row in rows]

    def exit_intents_for_trade(self, trade_id: str) -> list[dict[str, Any]]:
        with self._lock, self._connect() as db:
            rows = db.execute("""SELECT * FROM order_intents WHERE role IN ('EXIT', 'PARTIAL_EXIT', 'RESET_EXIT')
                               AND json_valid(payload_json) AND json_extract(payload_json,'$.trade_id')=?""", (trade_id,)).fetchall()
        return [dict(row) for row in rows]

    def reentry_intents_for_trade(self, trade_id: str) -> list[dict[str, Any]]:
        """Confirmed partial re-entries of a trade, with the lots each one bought back."""
        with self._lock, self._connect() as db:
            rows = db.execute("""SELECT correlation_id, json_extract(payload_json,'$.lots') AS lots
                FROM order_intents WHERE role='PARTIAL_REENTRY' AND status='FILLED'
                AND json_valid(payload_json) AND json_extract(payload_json,'$.trade_id')=?""",
                              (trade_id,)).fetchall()
        return [dict(row) for row in rows]

    def has_unknown_execution(self, strategy_id):
        with self._lock, self._connect() as db:
            return db.execute("""SELECT 1 FROM order_intents WHERE strategy_id=? AND execution_mode='live'
                AND (status IN ('UNKNOWN','RECONCILIATION_REQUIRED') OR
                     (role IN ('ENTRY','POSITION_ADD','PARTIAL_REENTRY') AND status='SUBMITTED')) LIMIT 1""",
                              (strategy_id,)).fetchone() is not None

    def resolve_order_correlation(self, correlation, order_id, status, reason=None):
        if not correlation:
            return
        with self._lock, self._connect() as db:
            db.execute("""UPDATE order_intents SET status=CASE WHEN status IN ('FILLED','TRADED') THEN status WHEN role IN
                ('ENTRY','EXIT','PARTIAL_EXIT','POSITION_ADD','PARTIAL_REENTRY','RESET_EXIT') AND ?='TRADED'
                THEN 'FILLED' ELSE ? END,broker_order_id=?,outcome_reason=?,updated_at=?
                WHERE correlation_id=? OR (json_valid(payload_json) AND json_extract(payload_json,'$.correlation_id')=?)""",
                       (status, status, order_id, reason, datetime.now().astimezone().isoformat(), correlation, correlation))

    def strategy_order_references(self, strategy_id: str) -> set[str]:
        with self._lock, self._connect() as db:
            rows = db.execute("SELECT correlation_id, broker_order_id FROM order_intents WHERE strategy_id=? AND execution_mode='live'",
                              (strategy_id,)).fetchall()
        return {str(value) for row in rows for value in row if value}

    def open_trade_ids(self, strategy_id: str) -> list[str]:
        with self._lock, self._connect() as db:
            return [row[0] for row in db.execute("SELECT trade_id FROM trades WHERE strategy_id=? AND status='OPEN'", (strategy_id,))]

    def has_unsettled_broker_intents(self, strategy_id: str) -> bool:
        with self._lock, self._connect() as db:
            return db.execute("""SELECT 1 FROM order_intents
                WHERE strategy_id=? AND execution_mode='live'
                AND status IN ('SUBMITTED','UNKNOWN','RECONCILIATION_REQUIRED','ACKNOWLEDGED',
                               'TRANSIT','PENDING','PART_TRADED','CONFIRM','TRIGGERED') LIMIT 1""",
                              (strategy_id,)).fetchone() is not None

    def trade_strategies(self, execution_mode: str | None = None) -> list[dict[str, Any]]:
        """Strategies that have trades, newest first (the record page's picker)."""
        mode = str(execution_mode or "").strip().lower()
        where, values = ("WHERE lower(execution_mode)=?", [mode]) if mode else ("", [])
        with self._lock, self._connect() as db:
            return [dict(row) for row in db.execute(f"""
                SELECT strategy_id, COUNT(*) AS trades, MIN(trading_date) AS first_day,
                       MAX(trading_date) AS last_day
                FROM trades {where} GROUP BY strategy_id ORDER BY last_day DESC, trades DESC""",
                values).fetchall()]

    def funnel_inputs(self, start: str, end: str, event_names: tuple[str, ...]) -> dict[str, list[dict[str, Any]]]:
        """Entry intents, entry-refusal events and trades between two IST dates (inclusive).

        Read-only; feeds the signal funnel page. Dates are YYYY-MM-DD.
        """
        lo = date.fromisoformat(start).isoformat()
        hi = (date.fromisoformat(end) + timedelta(days=1)).isoformat()
        marks = ",".join("?" for _ in event_names) or "''"
        with self._lock, self._connect() as db:
            intents = [dict(r) for r in db.execute(
                """SELECT correlation_id, created_at, strategy_id, execution_mode, status,
                          outcome_reason, payload_json
                   FROM order_intents WHERE role='ENTRY' AND created_at>=? AND created_at<?
                   ORDER BY created_at""", (lo, hi)).fetchall()]
            events = [dict(r) for r in db.execute(
                f"""SELECT timestamp, event, strategy_id, payload_json FROM events
                    WHERE event IN ({marks}) AND timestamp>=? AND timestamp<? ORDER BY timestamp""",
                (*event_names, lo, hi)).fetchall()]
            trades = [dict(r) for r in db.execute(
                """SELECT trade_id, trading_date, execution_mode, strategy_id, side, symbol, status,
                          profit_loss, entry_time, exit_time
                   FROM trades WHERE trading_date>=? AND trading_date<=?""",
                (lo, date.fromisoformat(end).isoformat())).fetchall()]
        return {"intents": intents, "events": events, "trades": trades}

    def first_intent_date(self) -> str | None:
        with self._lock, self._connect() as db:
            row = db.execute("SELECT MIN(created_at) FROM order_intents WHERE role='ENTRY'").fetchone()
        return str(row[0])[:10] if row and row[0] else None

    def trade(self, trade_id: str) -> dict[str, Any] | None:
        """One trade row as a dict (read-only; for the dashboard's trade autopsy)."""
        with self._lock, self._connect() as db:
            row = db.execute("SELECT * FROM trades WHERE trade_id=?", (trade_id,)).fetchone()
        return dict(row) if row else None

    def booked_trade_pnl(self, trade_id: str) -> float:
        with self._lock, self._connect() as db:
            row = db.execute("SELECT COALESCE(profit_loss, 0) FROM trades WHERE trade_id=?", (trade_id,)).fetchone()
        return float(row[0]) if row else 0.0

    def alternating_loss_trades(self, trading_date: date, execution_mode: str,
                                strategy_id: str) -> list[dict[str, Any]]:
        """Three completed trades, including all booked partial-exit P/L."""
        with self._lock, self._connect() as db:
            rows = db.execute("""SELECT trade_id, side, profit_loss FROM trades
                WHERE trading_date=? AND execution_mode=? AND strategy_id=? AND status='CLOSED'
                ORDER BY exit_time DESC, rowid DESC LIMIT 3""",
                (trading_date.isoformat(), execution_mode, strategy_id)).fetchall()
        trades = [dict(row) for row in reversed(rows)]
        if (len(trades) == 3 and all(t['profit_loss'] is not None and t['profit_loss'] < 0 for t in trades)
                and [t['side'] for t in trades] in (['CALL', 'PUT', 'CALL'], ['PUT', 'CALL', 'PUT'])):
            return trades
        return []

    def _context(self, strategy_id: str, security_id: str) -> tuple[float | None, float | None]:
        provider = self.market_context
        if provider is None:
            return None, None
        try:
            values = provider(str(strategy_id), str(security_id)) or {}
            def finite(value):
                number = float(value)
                return number if number == number and abs(number) != float('inf') else None
            index = values.get('index_price')
            delta = values.get('delta')
            return (finite(index) if index is not None else None,
                    finite(delta) if delta is not None else None)
        except Exception:      # analysis data must never block recording a trade
            return None, None

    def _entry_config_json(self, position: Position) -> str | None:
        """The settings snapshot stored with a new trade; never blocks or fails the write."""
        try:
            provider = self.entry_config
            config = dict(provider(str(position.strategy_id)) or {}) if provider is not None else {}
            if position.exit_plan:
                config["exit_plan"] = position.exit_plan
            config.setdefault("lots", position.lots)
            # Days to expiry of the contract bought, so reviews can group by 0DTE, 1DTE ...
            config["dte"] = self.days_to_expiry(position.symbol, position.opened_at.date().isoformat())
            return json.dumps(config, separators=(",", ":"), default=str)
        except Exception:
            return None

    def _lowest_price(self, trade_id: str, exit_price: float | None) -> float | None:
        try:
            provider = self.price_extremes
            low = (provider(str(trade_id)) or {}).get("low") if provider is not None else None
            values = [float(v) for v in (low, exit_price) if v is not None and float(v) > 0]
            return min(values) if values else None
        except Exception:
            return None

    def record_entry(self, position: Position, execution_mode: str) -> None:
        entry_index, entry_delta = self._context(position.strategy_id, position.security_id)
        config_json = self._entry_config_json(position)
        with self._lock, self._connect() as db:
            db.execute("""
                INSERT INTO trades
                    (trade_id, trading_date, execution_mode, side, security_id, symbol, strike,
                     lots, quantity, entry_time, entry_price, target_price,
                     hard_stop_price, tick_size, broker_order_id,
                     protective_order_id, status, strategy_id, product_type, remaining_quantity,
                     entry_stage, highest_price, entry_index_price, entry_delta, lowest_price,
                     entry_config_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(trade_id) DO NOTHING
            """, (position.trade_id, position.opened_at.date().isoformat(), execution_mode,
                  position.side, position.security_id, position.symbol,
                  position.strike, position.lots, position.quantity,
                  position.opened_at.isoformat(), position.entry_price,
                  position.target_price, position.hard_stop_price, position.tick_size,
                  position.broker_order_id, position.protective_order_id,
                  position.strategy_id, position.product_type,
                  position.remaining_quantity or position.quantity,
                  position.entry_stage, position.highest_price or position.entry_price,
                  entry_index, entry_delta, position.entry_price, config_json))

    def record_exit(self, trade_id: str, result: TradeResult,
                    highest_price: float | None = None) -> None:
        with self._lock, self._connect() as db:
            if result.is_partial:
                db.execute("""
                    UPDATE trades SET
                        profit_loss = COALESCE(profit_loss, 0) + ?
                    WHERE trade_id=?
                """, (result.pnl, trade_id))
            else:
                row = db.execute("SELECT strategy_id, security_id FROM trades WHERE trade_id=?",
                                 (trade_id,)).fetchone()
                exit_index, exit_delta = (self._context(row["strategy_id"], row["security_id"])
                                          if row else (None, None))
                lowest = self._lowest_price(trade_id, result.exit_fill.average_price)
                db.execute("""
                    UPDATE trades SET exit_time=?, exit_price=?, exit_reason=?,
                        profit_loss=COALESCE(profit_loss, 0) + ?, status='CLOSED',
                        remaining_quantity=0,
                        highest_price=COALESCE(?, highest_price),
                        exit_index_price=COALESCE(?, exit_index_price),
                        exit_delta=COALESCE(?, exit_delta),
                        lowest_price=MIN(COALESCE(?, lowest_price, entry_price),
                                         COALESCE(lowest_price, entry_price))
                    WHERE trade_id=? AND status='OPEN'
                """, (result.exit_fill.timestamp.isoformat(),
                      result.exit_fill.average_price, result.reason,
                      result.pnl, highest_price, exit_index, exit_delta, lowest, trade_id))
                # The whole trade is settled: an earlier uncertain exit of it must not keep
                # blocking this strategy's entries (has_unknown_execution).
                self._settle_uncertain_exits(db, trade_id)

    @staticmethod
    def _settle_uncertain_exits(db: sqlite3.Connection, trade_id: str) -> None:
        db.execute("""UPDATE order_intents SET status='FAILED',updated_at=?
            WHERE role IN ('EXIT','PARTIAL_EXIT','RESET_EXIT')
            AND status IN ('UNKNOWN','RECONCILIATION_REQUIRED')
            AND json_valid(payload_json) AND json_extract(payload_json,'$.trade_id')=?""",
                   (datetime.now().astimezone().isoformat(), trade_id))

    def settle_uncertain_exits(self, trade_id: str) -> None:
        """Dhan shows none of this trade's uncertain sells filled: stop them blocking entries."""
        with self._lock, self._connect() as db:
            self._settle_uncertain_exits(db, trade_id)

    def clear_stale_trade(self, trade_id: str, strategy_id: str, *, reason: str) -> None:
        """Close only local state after an independently verified broker-flat exit."""
        stamp = datetime.now().astimezone().isoformat()
        with self._lock, self._connect() as db:
            trade = db.execute(
                "SELECT trading_date,execution_mode,status FROM trades WHERE trade_id=? AND strategy_id=?",
                (trade_id, strategy_id)).fetchone()
            if trade is None or trade["status"] != "OPEN":
                raise ValueError("The stale open trade no longer exists")
            with db:
                db.execute("""UPDATE trades SET status='CLOSED',remaining_quantity=0,
                    exit_time=?,exit_reason=? WHERE trade_id=? AND status='OPEN'""",
                    (stamp, reason, trade_id))
                row = db.execute("""SELECT extra_json FROM strategy_daily_state
                    WHERE trading_date=? AND execution_mode=? AND strategy_id=?""",
                    (trade["trading_date"], trade["execution_mode"], strategy_id)).fetchone()
                if row is not None:
                    extra = json.loads(row["extra_json"] or "{}")
                    extra.update(manual_paused=True, last_exit_at=stamp,
                                 trailing_ma_mode=None,
                                 supertrend_trail={"lots": 0, "target_exited": False,
                                                   "seen_green": False})
                    db.execute("""UPDATE strategy_daily_state SET position_json=NULL,
                        extra_json=?,updated_at=? WHERE trading_date=? AND execution_mode=?
                        AND strategy_id=?""",
                        (json.dumps(extra, separators=(",", ":")), stamp,
                         trade["trading_date"], trade["execution_mode"], strategy_id))
                db.execute("""UPDATE order_intents SET status='FAILED',updated_at=?,
                    outcome_reason=COALESCE(outcome_reason,?) WHERE strategy_id=?
                    AND execution_mode=? AND status IN
                    ('SUBMITTED','UNKNOWN','RECONCILIATION_REQUIRED','ACKNOWLEDGED',
                     'TRANSIT','PENDING','PART_TRADED','CONFIRM','TRIGGERED')""",
                    (stamp, reason, strategy_id, trade["execution_mode"]))
                db.execute("""INSERT INTO events(timestamp,level,event,payload_json,strategy_id)
                    VALUES (?,?,?,?,?)""",
                    (stamp, "WARNING", "STALE_ORDER_CLEARED",
                     json.dumps({"trade_id": trade_id, "reason": reason},
                                separators=(",", ":")), strategy_id))

    def record_partial_exit(self, trade_id: str, remaining_qty: int, exit_fill: Fill, pnl: float) -> None:
        with self._lock, self._connect() as db:
            db.execute("""
                UPDATE trades SET
                    remaining_quantity = ?,
                    profit_loss = COALESCE(profit_loss, 0) + ?
                WHERE trade_id=? AND status='OPEN'
            """, (remaining_qty, pnl, trade_id))

    def record_position_add(self, trade_id: str, *, lots: int, quantity: int,
                            remaining_quantity: int, entry_price: float) -> None:
        """Keep the open-trade ledger aligned after adding to an existing position."""
        with self._lock, self._connect() as db:
            db.execute("""UPDATE trades SET lots=?,quantity=?,remaining_quantity=?,entry_price=?
                WHERE trade_id=? AND status='OPEN'""",
                       (lots, quantity, remaining_quantity, entry_price, trade_id))

    def trade_actions(self, trading_date: date | str) -> list[dict[str, Any]]:
        """Return partial exits and re-entry fills for dashboard audit display."""
        day = (trading_date.isoformat() if hasattr(trading_date, 'isoformat')
               else str(trading_date))
        actions: list[dict[str, Any]] = []
        seen_correlations: set[str] = set()
        with self._lock, self._connect() as db:
            trades = {row['trade_id']: dict(row) for row in db.execute(
                '''SELECT trade_id,strategy_id,execution_mode,side,symbol,
                          entry_price,product_type
                   FROM trades WHERE trading_date=?''', (day,)).fetchall()}
            events = db.execute(
                '''SELECT id,timestamp,event,payload_json,strategy_id
                   FROM events WHERE timestamp >= ? AND timestamp < ?
                     AND event IN ('PARTIAL_EXIT_FILLED','POSITION_ADD_FILLED')
                   ORDER BY timestamp DESC''', (day, day + '~')).fetchall()
            for row in events:
                try:
                    payload = json.loads(row['payload_json'] or '{}')
                except json.JSONDecodeError:
                    continue
                parent = trades.get(str(payload.get('trade_id') or ''))
                if not parent:
                    continue
                correlation = str(payload.get('correlation_id') or '')
                if correlation:
                    seen_correlations.add(correlation)
                partial = row['event'] == 'PARTIAL_EXIT_FILLED'
                timestamp = str(row['timestamp'])
                actions.append({
                    **parent,
                    'trade_id': f"{parent['trade_id']}:action:{row['id']}",
                    'parent_trade_id': parent['trade_id'],
                    'trade_action': 'PARTIAL_EXIT' if partial else 'REENTRY',
                    'action_time': timestamp,
                    'entry_time': timestamp if not partial else None,
                    'exit_time': timestamp if partial else None,
                    'entry_price': (payload.get('entry_price') if not partial
                                    else parent.get('entry_price')),
                    'exit_price': payload.get('exit_price') if partial else None,
                    'profit_loss': payload.get('profit_loss') if partial else None,
                    'quantity': payload.get('quantity'),
                    'lots': payload.get('lots'),
                    'exit_reason': payload.get('reason') if partial else 'Configured-size re-entry',
                    'status': 'FILLED',
                })
            intents = db.execute(
                '''SELECT correlation_id,created_at,role,payload_json,strategy_id,
                          execution_mode
                   FROM order_intents
                   WHERE created_at >= ? AND created_at < ? AND status='FILLED'
                     AND role IN ('PARTIAL_REENTRY','POSITION_ADD')
                   ORDER BY created_at DESC''', (day, day + '~')).fetchall()
            for row in intents:
                if row['correlation_id'] in seen_correlations:
                    continue
                try:
                    payload = json.loads(row['payload_json'] or '{}')
                except json.JSONDecodeError:
                    continue
                parent = trades.get(str(payload.get('trade_id') or ''))
                if not parent:
                    continue
                timestamp = str(row['created_at'])
                actions.append({
                    **parent,
                    'trade_id': parent['trade_id'] + ':intent:' + row['correlation_id'],
                    'parent_trade_id': parent['trade_id'],
                    'trade_action': 'REENTRY',
                    'action_time': timestamp,
                    'entry_time': timestamp,
                    'exit_time': None,
                    'entry_price': payload.get('entry_price'),
                    'exit_price': None,
                    'profit_loss': None,
                    'quantity': payload.get('quantity'),
                    'lots': payload.get('lots'),
                    'exit_reason': 'Configured-size re-entry',
                    'status': 'FILLED',
                    'strategy_id': row['strategy_id'],
                    'execution_mode': row['execution_mode'],
                })
        return sorted(actions, key=lambda row: row['action_time'], reverse=True)

    def event(self, level: str, event: str, *, strategy_id: str = "GLOBAL", **payload: Any) -> None:
        diagnostics = getattr(self, '_diagnostic_queue', None)
        if (diagnostics is not None and not self._diagnostic_stop.is_set()
                and event.startswith(('MARKET_', 'INDEX_FINAL_', 'OPTION_FINAL_', 'PREPARE_', 'EVENT_QUEUE_'))):
            try:
                diagnostics.put_nowait((datetime.now().astimezone().isoformat(), level, event,
                                       json.dumps(payload, default=str), strategy_id))
            except queue.Full:
                self._diagnostic_dropped += 1
            return
        with self._lock, self._connect() as db:
            db.execute("""
                INSERT INTO events(timestamp, level, event, payload_json, strategy_id)
                VALUES (?, ?, ?, ?, ?)
            """, (datetime.now().astimezone().isoformat(), level, event,
                  json.dumps(payload, default=str, separators=(",", ":")), strategy_id))

    def load_runtime_settings(self, execution_mode: str, strategy_id: str = "EXISTING") -> dict[str, Any] | None:
        key = (strategy_id, execution_mode)
        with self._lock:
            if key in self._runtime_cache:
                encoded = self._runtime_cache[key]
            else:
                with self._connect() as db:
                    row = db.execute(
                        """SELECT values_json FROM strategy_runtime_settings
                           WHERE strategy_id = ? AND execution_mode = ?""",
                        (strategy_id, execution_mode)).fetchone()
                    if row is None and strategy_id == "EXISTING":
                        row = db.execute(
                            "SELECT values_json FROM runtime_settings WHERE execution_mode = ?",
                            (execution_mode,)).fetchone()
                encoded = None if row is None else row["values_json"]
                self._runtime_cache[key] = encoded
        if encoded is None:
            return None
        value = json.loads(encoded)  # fresh object: callers mutate the result
        return value if isinstance(value, dict) else None

    def save_runtime_settings(self, execution_mode: str,
                              values: dict[str, Any], strategy_id: str = "EXISTING") -> None:
        with self._lock, self._connect() as db:
            now = datetime.now().astimezone().isoformat()
            encoded = json.dumps(values, default=str, separators=(",", ":"))
            db.execute("""
                INSERT INTO strategy_runtime_settings(strategy_id, execution_mode, values_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(strategy_id, execution_mode) DO UPDATE SET
                    values_json=excluded.values_json,
                    updated_at=excluded.updated_at
            """, (strategy_id, execution_mode, encoded, now))

            if strategy_id == "EXISTING":
                db.execute("""
                    INSERT INTO runtime_settings(execution_mode, values_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(execution_mode) DO UPDATE SET
                        values_json=excluded.values_json,
                        updated_at=excluded.updated_at
                """, (execution_mode, encoded, now))
            # Invalidate rather than set: if the commit fails the next read
            # reloads the true value from SQLite.
            self._runtime_cache.pop((strategy_id, execution_mode), None)

    def runtime_settings_keys(self) -> list[tuple[str, str]]:
        """Every saved (strategy_id, execution_mode) settings row."""
        with self._lock, self._connect() as db:
            return [(row["strategy_id"], row["execution_mode"]) for row in db.execute(
                "SELECT strategy_id, execution_mode FROM strategy_runtime_settings ORDER BY strategy_id")]

    def clear_runtime_settings(self, execution_mode: str, strategy_id: str = "EXISTING") -> None:
        with self._lock, self._connect() as db:
            db.execute("DELETE FROM strategy_runtime_settings WHERE strategy_id = ? AND execution_mode = ?",
                       (strategy_id, execution_mode))
            if strategy_id == "EXISTING":
                db.execute("DELETE FROM runtime_settings WHERE execution_mode = ?",
                           (execution_mode,))
            self._runtime_cache.pop((strategy_id, execution_mode), None)

    def load_default_settings(self, strategy_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as db:
            row = db.execute(
                "SELECT values_json FROM strategy_default_settings WHERE strategy_id = ?",
                (strategy_id,)).fetchone()
            if not row or not row[0]:
                return None
            try:
                data = json.loads(str(row[0]))
                return data if isinstance(data, dict) else None
            except json.JSONDecodeError:
                return None

    def save_default_settings(self, strategy_id: str, values: dict[str, Any]) -> None:
        with self._lock, self._connect() as db:
            encoded = json.dumps(values, separators=(",", ":"), default=str)
            now = datetime.now().isoformat()
            db.execute("""
                INSERT INTO strategy_default_settings(strategy_id, values_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(strategy_id) DO UPDATE SET
                    values_json=excluded.values_json,
                    updated_at=excluded.updated_at
            """, (strategy_id, encoded, now))

    def clear_default_settings(self, strategy_id: str) -> None:
        with self._lock, self._connect() as db:
            db.execute("DELETE FROM strategy_default_settings WHERE strategy_id = ?",
                       (strategy_id,))

    def status(self, strategy_id: str | None = None,
               trading_date: date | str | None = None) -> dict[str, Any]:
        with self._lock, self._connect() as db:
            date_filter = (
                trading_date.isoformat() if hasattr(trading_date, "isoformat")
                else (str(trading_date) if trading_date else None)
            )
            if strategy_id:
                daily = db.execute(
                    """SELECT * FROM strategy_daily_state
                       WHERE strategy_id = ? ORDER BY trading_date DESC LIMIT 1""",
                    (strategy_id,)).fetchone()
                if date_filter:
                    trades = db.execute("""
                        SELECT trade_id, trading_date, execution_mode, side, symbol, lots, quantity,
                               remaining_quantity, entry_time, entry_price, target_price, hard_stop_price,
                               security_id, exit_time, exit_price, exit_reason, profit_loss, status,
                               strategy_id, product_type, entry_stage, highest_price,
                               entry_index_price, exit_index_price, entry_delta, exit_delta
                        FROM trades WHERE strategy_id = ? AND trading_date = ? ORDER BY entry_time DESC
                    """, (strategy_id, date_filter)).fetchall()
                else:
                    trades = db.execute("""
                        SELECT trade_id, trading_date, execution_mode, side, symbol, lots, quantity,
                               remaining_quantity, entry_time, entry_price, target_price, hard_stop_price,
                               security_id, exit_time, exit_price, exit_reason, profit_loss, status,
                               strategy_id, product_type, entry_stage, highest_price,
                               entry_index_price, exit_index_price, entry_delta, exit_delta
                        FROM trades WHERE strategy_id = ? ORDER BY entry_time DESC LIMIT 20
                    """, (strategy_id,)).fetchall()
            else:
                daily = db.execute(
                    "SELECT * FROM daily_state ORDER BY trading_date DESC LIMIT 1").fetchone()
                if date_filter:
                    trades = db.execute("""
                        SELECT trade_id, trading_date, execution_mode, side, symbol, lots, quantity,
                               remaining_quantity, entry_time, entry_price, target_price, hard_stop_price,
                               security_id, exit_time, exit_price, exit_reason, profit_loss, status,
                               strategy_id, product_type, entry_stage, highest_price,
                               entry_index_price, exit_index_price, entry_delta, exit_delta
                        FROM trades WHERE trading_date = ? ORDER BY entry_time DESC
                    """, (date_filter,)).fetchall()
                else:
                    trades = db.execute("""
                        SELECT trade_id, trading_date, execution_mode, side, symbol, lots, quantity,
                               remaining_quantity, entry_time, entry_price, target_price, hard_stop_price,
                               security_id, exit_time, exit_price, exit_reason, profit_loss, status,
                               strategy_id, product_type, entry_stage, highest_price,
                               entry_index_price, exit_index_price, entry_delta, exit_delta
                        FROM trades ORDER BY entry_time DESC LIMIT 20
                    """).fetchall()
        rows = [dict(row) for row in trades]
        names = self._trade_names([row["trade_id"] for row in rows])
        for row in rows:
            row["strategy_name"] = names.get(row["trade_id"])
        return {"daily": dict(daily) if daily else None,
                "trades": rows,
                "trade_actions": self.trade_actions(date_filter) if date_filter else []}

    def _trade_names(self, trade_ids: list[str]) -> dict[str, str | None]:
        """The strategy name each trade was opened with. It never changes, and the status is built
        every second, so each trade's settings are read and parsed once."""
        cache = self._trade_name_cache
        missing = [trade_id for trade_id in trade_ids if trade_id not in cache]
        if missing:
            if len(cache) > 5000:
                cache.clear()
                missing = list(trade_ids)
            with self._lock, self._connect() as db:
                for start in range(0, len(missing), 500):
                    part = missing[start:start + 500]
                    for row in db.execute(f"SELECT trade_id, entry_config_json FROM trades "
                                          f"WHERE trade_id IN ({','.join('?' * len(part))})", part):
                        try:
                            config = json.loads(row["entry_config_json"] or "{}")
                            cache[row["trade_id"]] = config.get("name")
                        except (TypeError, ValueError, AttributeError):
                            cache[row["trade_id"]] = None
        return {trade_id: cache.get(trade_id) for trade_id in trade_ids}

    def exit_edits(self, *, start_day: str, end_day: str | None = None,
                   trade_ids: set[str] | None = None) -> dict[str, list[dict[str, Any]]]:
        """POSITION_EXIT_EDITED events by trade, oldest first (uses the event/timestamp index)."""
        values: list[Any] = [start_day]
        clause = "event = 'POSITION_EXIT_EDITED' AND timestamp >= ?"
        if end_day:
            clause += " AND timestamp < ?"
            values.append((date.fromisoformat(end_day) + timedelta(days=1)).isoformat())
        out: dict[str, list[dict[str, Any]]] = {}
        with self._lock, self._connect() as db:
            rows = db.execute(f"SELECT timestamp, strategy_id, payload_json FROM events WHERE {clause} ORDER BY id",
                              values).fetchall()
        for row in rows:
            try:
                payload = json.loads(row['payload_json'])
            except (TypeError, ValueError):
                continue
            trade_id = payload.get('trade_id')
            if not trade_id or (trade_ids is not None and trade_id not in trade_ids):
                continue
            out.setdefault(trade_id, []).append({'at': row['timestamp'], 'action': payload.get('action'),
                                                 'changes': payload.get('changes') or {}})
        return out

    def trade_log(self, *, start: str | None = None, end: str | None = None,
                  execution_mode: str | None = None, strategy_id: str | None = None,
                  limit: int = 2000) -> list[dict[str, Any]]:
        """Trades (open and closed) by trading date, newest first, for the Trade log page."""
        try:
            start_day = date.fromisoformat(start).isoformat() if start else None
            end_day = date.fromisoformat(end).isoformat() if end else None
        except ValueError as exc:
            raise ValueError("Dates must use YYYY-MM-DD") from exc
        mode = str(execution_mode or "").strip().lower()
        if mode and mode not in {"live", "paper"}:
            raise ValueError("Mode must be live or paper")
        clauses, values = [], []
        if start_day:
            clauses.append("trading_date >= ?"); values.append(start_day)
        if end_day:
            clauses.append("trading_date <= ?"); values.append(end_day)
        if mode:
            clauses.append("lower(execution_mode) = ?"); values.append(mode)
        if strategy_id:
            clauses.append("strategy_id = ?"); values.append(str(strategy_id))
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        values.append(max(1, min(int(limit), 5000)))
        with self._lock, self._connect() as db:
            rows = [dict(row) for row in db.execute(f"""
                SELECT trade_id,trading_date,execution_mode,strategy_id,side,security_id,symbol,
                       strike,lots,quantity,remaining_quantity,entry_time,entry_price,exit_time,
                       exit_price,exit_reason,profit_loss,status,broker_order_id,entry_stage,
                       entry_index_price,exit_index_price,entry_delta,exit_delta,highest_price,
                       CASE WHEN json_valid(entry_config_json)
                            THEN json_extract(entry_config_json,'$.name') END AS strategy_name
                FROM trades {where}
                ORDER BY trading_date DESC, entry_time DESC LIMIT ?
            """, values).fetchall()]
        for row in rows:
            row['dte'] = self.days_to_expiry(row['symbol'], row['trading_date'])
        if rows:
            first = min(row['trading_date'] for row in rows)
            edits = self.exit_edits(start_day=first, end_day=max(row['trading_date'] for row in rows),
                                    trade_ids={row['trade_id'] for row in rows})
            for row in rows:
                row['exit_edits'] = edits.get(row['trade_id'], [])
        return rows

    MOVE_BUCKETS = (("0", "Expiry day", 0, 0), ("1", "1 day", 1, 1), ("2-3", "2-3 days", 2, 3),
                    ("4+", "4+ days", 4, 99))
    _MONTHS = {m: i for i, m in enumerate(
        "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}

    @classmethod
    def days_to_expiry(cls, symbol: str, trading_date: str) -> int | None:
        """Calendar days from the trade to its option's expiry, from a symbol such as
        'NIFTY 01 DEC 26100 PUT' (the year comes from the trading date)."""
        import re
        match = re.search(r"\b(\d{1,2})[ -]([A-Z]{3})\b", str(symbol or "").upper())
        if not match or match.group(2) not in cls._MONTHS:
            return None
        try:
            traded = date.fromisoformat(str(trading_date)[:10])
            expiry = date(traded.year, cls._MONTHS[match.group(2)], int(match.group(1)))
        except ValueError:
            return None
        if expiry < traded - timedelta(days=200):        # a December trade on a January expiry
            expiry = expiry.replace(year=expiry.year + 1)
        days = (expiry - traded).days
        return days if 0 <= days <= 60 else None

    def move_reference(self, *, index: str, family: str, days: int = 30,
                       execution_mode: str = "live", today: date | None = None) -> dict[str, Any]:
        """How far past trades went in their favour, by days to expiry: a reference for
        choosing a target. ``family`` is QS (Quick Scalp) or ST (the 5m + 3m Supertrend setups).

        Best move = highest premium after entry minus the entry price, from closed trades.
        Each bucket returns its sorted best moves so the page can show the hit rate of any
        target the user types.
        """
        index = str(index or "NIFTY").upper()
        family = str(family or "ST").upper()
        suffix = "_EXISTING" if family == "QS" else "_INDEX_CONSENSUS"
        days = max(5, min(int(days or 30), 120))
        start = ((today or date.today()) - timedelta(days=days)).isoformat()
        with self._connect() as db:
            rows = db.execute("""
                SELECT trading_date, symbol, entry_price, highest_price, exit_price
                FROM trades
                WHERE status='CLOSED' AND execution_mode=? AND trading_date>=?
                  AND strategy_id LIKE ? AND strategy_id <> 'SENSEX_INDEX_CONSENSUS'
                  AND symbol LIKE ? AND entry_price > 0 AND highest_price IS NOT NULL
            """, (execution_mode, start, "%" + suffix, index + "%")).fetchall()
        buckets = {key: dict(key=key, label=label, legs=0, premiums=[], moves=[])
                   for key, label, _, _ in self.MOVE_BUCKETS}
        for row in rows:
            dte = self.days_to_expiry(row["symbol"], row["trading_date"])
            if dte is None:
                continue
            key = next(k for k, _, lo, hi in self.MOVE_BUCKETS if lo <= dte <= hi)
            bucket = buckets[key]
            bucket["legs"] += 1
            bucket["premiums"].append(float(row["entry_price"]))
            bucket["moves"].append(round(max(0.0, float(row["highest_price"]) - float(row["entry_price"])), 1))

        def median(values: list[float]) -> float | None:
            ordered = sorted(values)
            if not ordered:
                return None
            middle = len(ordered) // 2
            return round(ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2, 1)

        out = []
        for bucket in buckets.values():
            out.append(dict(key=bucket["key"], label=bucket["label"], legs=bucket["legs"],
                            median_move=median(bucket["moves"]),
                            median_premium=median(bucket["premiums"]),
                            moves=sorted(bucket["moves"])))
        return dict(ok=True, index=index, family=family, execution_mode=execution_mode,
                    since=start, days=days, legs=sum(b["legs"] for b in out), buckets=out)

    def performance_analytics(self, *, start: str | None = None,
                              end: str | None = None,
                              strategy_id: str | None = None,
                              execution_mode: str | None = None,
                              symbol: str | None = None) -> dict[str, Any]:
        """Read-only realised performance from canonical closed parent trades."""
        ist = ZoneInfo("Asia/Kolkata")
        try:
            start_day = date.fromisoformat(start) if start else None
            end_day = date.fromisoformat(end) if end else None
        except ValueError as exc:
            raise ValueError("Dates must use YYYY-MM-DD") from exc
        if start_day and end_day and start_day > end_day:
            raise ValueError("Start date must not be after end date")
        mode = str(execution_mode or "").strip().lower()
        if mode and mode not in {"live", "paper"}:
            raise ValueError("Mode must be live or paper")
        strategy = str(strategy_id or "").strip()
        symbol_filter = str(symbol or "").strip().lower()
        with self._lock, self._connect() as db:
            rows = [dict(row) for row in db.execute("""
                SELECT trade_id,execution_mode,strategy_id,symbol,side,entry_time,
                       exit_time,profit_loss,quantity,lots,entry_stage
                FROM trades
                WHERE status='CLOSED' AND exit_time IS NOT NULL
                  AND profit_loss IS NOT NULL
                ORDER BY exit_time,rowid
            """).fetchall()]
        options = {
            "strategies": sorted({str(row["strategy_id"]) for row in rows}),
            "symbols": sorted({str(row["symbol"]) for row in rows}),
            "modes": sorted({str(row["execution_mode"]).lower() for row in rows}),
        }
        selected: list[tuple[dict[str, Any], date]] = []
        for row in rows:
            try:
                stamp = datetime.fromisoformat(str(row["exit_time"]))
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=ist)
                session = stamp.astimezone(ist).date()
            except (TypeError, ValueError):
                continue
            if start_day and session < start_day or end_day and session > end_day:
                continue
            if strategy and row["strategy_id"] != strategy:
                continue
            if mode and str(row["execution_mode"]).lower() != mode:
                continue
            if symbol_filter and symbol_filter not in str(row["symbol"]).lower():
                continue
            selected.append((row, session))
        daily_values: dict[date, float] = {}
        wins: list[float] = []
        losses: list[float] = []
        breakeven = 0
        for row, session in selected:
            pnl = float(row["profit_loss"])
            daily_values[session] = daily_values.get(session, 0.0) + pnl
            if pnl > 0:
                wins.append(pnl)
            elif pnl < 0:
                losses.append(pnl)
            else:
                breakeven += 1
        cumulative = 0.0
        peak = 0.0
        max_drawdown = 0.0
        daily = []
        for session, pnl in sorted(daily_values.items()):
            cumulative += pnl
            peak = max(peak, cumulative)
            max_drawdown = max(max_drawdown, peak - cumulative)
            daily.append({"date": session.isoformat(), "pnl": pnl,
                          "cumulative": cumulative})
        total_wins, total_losses = sum(wins), sum(losses)
        trade_count = len(selected)
        profit_factor = (total_wins / abs(total_losses) if total_losses < 0
                         else ("INF" if total_wins > 0 else None))
        first_session = min((session for _, session in selected), default=None)
        last_session = max((session for _, session in selected), default=None)
        return {
            "scope": {"start": start, "end": end, "strategy_id": strategy or None,
                      "execution_mode": mode or None, "symbol": symbol or None,
                      "timezone": "Asia/Kolkata"},
            "metrics": {
                "gross_pnl": cumulative,
                "best_day": max(daily_values.values()) if daily_values else None,
                "worst_day": min(daily_values.values()) if daily_values else None,
                "win_rate": (100.0 * len(wins) / trade_count if trade_count else None),
                "profit_factor": profit_factor,
                "average_win": (total_wins / len(wins) if wins else None),
                "average_loss": (total_losses / len(losses) if losses else None),
                "maximum_drawdown": max_drawdown,
                "trade_count": trade_count,
                "winning_trades": len(wins), "losing_trades": len(losses),
                "breakeven_trades": breakeven,
            },
            "daily": daily,
            "costs": {"amount": None, "status": "UNAVAILABLE",
                      "message": "Explicit costs are not stored per canonical trade/filter."},
            "options": options,
            "available_range": {
                "start": first_session.isoformat() if first_session else None,
                "end": last_session.isoformat() if last_session else None,
            },
            "definitions": {"trade_count": "Closed parent trades; partial exits remain in parent P&L.",
                            "breakeven": "Break-even trades count as non-wins.",
                            "drawdown": "Daily realised curve from an initial zero peak."},
        }
