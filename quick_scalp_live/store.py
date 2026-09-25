from __future__ import annotations

from datetime import date, datetime
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any

from .models import Position, TradeResult


class StateStore:
    """Transactional restart state and append-only audit events."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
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
                    remaining_quantity INTEGER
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

    def retired_live_positions(self) -> list[str]:
        """Do not silently abandon a saved live position when removing a strategy."""
        retired = ("NIFTY_NEW_MA_CROSSOVER", "SENSEX_NEW_MA_CROSSOVER", "NIFTY_STRATEGY_5")
        with self._lock, self._connect() as db:
            rows = db.execute("""
                SELECT s.strategy_id, s.position_json FROM strategy_daily_state s
                WHERE s.execution_mode = 'live' AND s.strategy_id IN (?, ?, ?)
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

    def record_entry(self, position: Position, execution_mode: str) -> None:
        with self._lock, self._connect() as db:
            db.execute("""
                INSERT INTO trades
                    (trade_id, trading_date, execution_mode, side, security_id, symbol, strike,
                     lots, quantity, entry_time, entry_price, target_price,
                     hard_stop_price, tick_size, broker_order_id,
                     protective_order_id, status, strategy_id, product_type, remaining_quantity)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?)
                ON CONFLICT(trade_id) DO NOTHING
            """, (position.trade_id, position.opened_at.date().isoformat(), execution_mode,
                  position.side, position.security_id, position.symbol,
                  position.strike, position.lots, position.quantity,
                  position.opened_at.isoformat(), position.entry_price,
                  position.target_price, position.hard_stop_price, position.tick_size,
                  position.broker_order_id, position.protective_order_id,
                  position.strategy_id, position.product_type,
                  position.remaining_quantity or position.quantity))

    def record_exit(self, trade_id: str, result: TradeResult) -> None:
        with self._lock, self._connect() as db:
            if result.is_partial:
                db.execute("""
                    UPDATE trades SET
                        profit_loss = COALESCE(profit_loss, 0) + ?
                    WHERE trade_id=?
                """, (result.pnl, trade_id))
            else:
                db.execute("""
                    UPDATE trades SET exit_time=?, exit_price=?, exit_reason=?,
                        profit_loss=COALESCE(profit_loss, 0) + ?, status='CLOSED',
                        remaining_quantity=0
                    WHERE trade_id=? AND status='OPEN'
                """, (result.exit_fill.timestamp.isoformat(),
                      result.exit_fill.average_price, result.reason,
                      result.pnl, trade_id))

    def record_partial_exit(self, trade_id: str, remaining_qty: int, exit_fill: Fill, pnl: float) -> None:
        with self._lock, self._connect() as db:
            db.execute("""
                UPDATE trades SET
                    remaining_quantity = ?,
                    profit_loss = COALESCE(profit_loss, 0) + ?
                WHERE trade_id=? AND status='OPEN'
            """, (remaining_qty, pnl, trade_id))

    def event(self, level: str, event: str, *, strategy_id: str = "GLOBAL", **payload: Any) -> None:
        with self._lock, self._connect() as db:
            db.execute("""
                INSERT INTO events(timestamp, level, event, payload_json, strategy_id)
                VALUES (?, ?, ?, ?, ?)
            """, (datetime.now().astimezone().isoformat(), level, event,
                  json.dumps(payload, default=str, separators=(",", ":")), strategy_id))

    def load_runtime_settings(self, execution_mode: str, strategy_id: str = "EXISTING") -> dict[str, Any] | None:
        with self._lock, self._connect() as db:
            row = db.execute(
                """SELECT values_json FROM strategy_runtime_settings
                   WHERE strategy_id = ? AND execution_mode = ?""",
                (strategy_id, execution_mode)).fetchone()
            if row is None and strategy_id == "EXISTING":
                row = db.execute(
                    "SELECT values_json FROM runtime_settings WHERE execution_mode = ?",
                    (execution_mode,)).fetchone()
        if row is None:
            return None
        value = json.loads(row["values_json"])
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

    def clear_runtime_settings(self, execution_mode: str, strategy_id: str = "EXISTING") -> None:
        with self._lock, self._connect() as db:
            db.execute("DELETE FROM strategy_runtime_settings WHERE strategy_id = ? AND execution_mode = ?",
                       (strategy_id, execution_mode))
            if strategy_id == "EXISTING":
                db.execute("DELETE FROM runtime_settings WHERE execution_mode = ?",
                           (execution_mode,))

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
                               strategy_id, product_type
                        FROM trades WHERE strategy_id = ? AND trading_date = ? ORDER BY entry_time DESC
                    """, (strategy_id, date_filter)).fetchall()
                else:
                    trades = db.execute("""
                        SELECT trade_id, trading_date, execution_mode, side, symbol, lots, quantity,
                               remaining_quantity, entry_time, entry_price, target_price, hard_stop_price,
                               security_id, exit_time, exit_price, exit_reason, profit_loss, status,
                               strategy_id, product_type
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
                               strategy_id, product_type
                        FROM trades WHERE trading_date = ? ORDER BY entry_time DESC
                    """, (date_filter,)).fetchall()
                else:
                    trades = db.execute("""
                        SELECT trade_id, trading_date, execution_mode, side, symbol, lots, quantity,
                               remaining_quantity, entry_time, entry_price, target_price, hard_stop_price,
                               security_id, exit_time, exit_price, exit_reason, profit_loss, status,
                               strategy_id, product_type
                        FROM trades ORDER BY entry_time DESC LIMIT 20
                    """).fetchall()
        return {"daily": dict(daily) if daily else None,
                "trades": [dict(row) for row in trades]}
