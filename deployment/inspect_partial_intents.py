import json
import sqlite3


db = sqlite3.connect('/opt/nifty-quick-scalp/runtime/quick_scalp_live.sqlite3')
db.row_factory = sqlite3.Row
rows = db.execute(
    """SELECT * FROM order_intents
        WHERE strategy_id=? AND created_at>=?
        ORDER BY created_at""",
    ('NIFTY_INDEX_CONSENSUS', '2026-10-30T14:15:00'),
).fetchall()
print(json.dumps([dict(row) for row in rows], indent=2, default=str))
