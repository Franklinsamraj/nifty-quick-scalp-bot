"""Read-only reconciliation print for the performance analytics endpoint."""
import json

from quick_scalp_live.store import StateStore

result = StateStore(
    "/opt/nifty-quick-scalp/runtime/quick_scalp_live.sqlite3"
).performance_analytics(
    start="2026-11-13", end="2026-11-13", execution_mode="live"
)
print(json.dumps({key: result[key] for key in ("metrics", "daily", "costs")}, indent=2))
