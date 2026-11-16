"""Read-only compact audit for the latest N2 trade."""
import json
import sqlite3
from datetime import datetime, timedelta

DB = "/opt/nifty-quick-scalp/runtime/quick_scalp_live.sqlite3"
db = sqlite3.connect(DB)
db.row_factory = sqlite3.Row
t = dict(db.execute(
    "SELECT * FROM trades WHERE strategy_id='NIFTY_INDEX_CONSENSUS' "
    "ORDER BY entry_time DESC LIMIT 1"
).fetchone())
end = datetime.fromisoformat(t["exit_time"]) + timedelta(minutes=1)
rows = []
for r in db.execute(
    "SELECT correlation_id,created_at,role,status,outcome_reason,payload_json "
    "FROM order_intents WHERE strategy_id='NIFTY_INDEX_CONSENSUS' "
    "AND created_at BETWEEN ? AND ? ORDER BY created_at",
    (t["entry_time"], end.isoformat()),
):
    d = dict(r)
    try:
        payload = json.loads(d.pop("payload_json") or "{}")
    except json.JSONDecodeError:
        payload = {}
    d["payload"] = {k: payload.get(k) for k in (
        "trade_id", "reason", "quantity", "reference_price", "security_id"
    ) if k in payload}
    rows.append(d)
print(json.dumps({
    "trade": {k: t.get(k) for k in (
        "trade_id", "symbol", "lots", "quantity", "entry_time", "entry_price",
        "target_price", "highest_price", "exit_time", "exit_price", "exit_reason"
    )},
    "intents": rows,
}, indent=2))
