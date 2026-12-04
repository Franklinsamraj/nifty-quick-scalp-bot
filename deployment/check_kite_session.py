"""Read-only credential presence and Kite session check. Never prints tokens."""
from pathlib import Path
import sys

from dotenv import dotenv_values

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from quick_scalp_live.execution_compare import KiteClient


def main():
    config = dotenv_values("/opt/nifty-quick-scalp/.env")
    names = ("KITE_API_KEY", "KITE_ACCESS_TOKEN", "KITE_CLIENT_ID")
    missing = [name for name in names if not config.get(name)]
    if missing:
        print("Missing settings: " + ", ".join(missing))
        return 1
    try:
        profile = KiteClient(config["KITE_API_KEY"], config["KITE_ACCESS_TOKEN"]).request("GET", "/user/profile")
    except Exception as error:
        print("Kite session verification failed: " + type(error).__name__)
        return 1
    if str(profile.get("user_id", "")).upper() != config["KITE_CLIENT_ID"].upper():
        print("Account mismatch")
        return 1
    print("Kite session verified; expected account matches.")
    print("Comparison data source: " + str(config.get("COMPARISON_DATA_SOURCE") or "dhan"))
    print("Enabled derivatives: " + ", ".join(segment for segment in ("NFO", "BFO") if segment in profile.get("exchanges", [])))
    print("Read-only verification complete; no orders submitted.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
