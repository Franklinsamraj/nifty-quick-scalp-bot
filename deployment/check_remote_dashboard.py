"""Read-only release check; never prints credentials or submits trading controls."""
import argparse
import base64
import json
from urllib.request import Request, urlopen

from dotenv import dotenv_values


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--require-flat", action="store_true")
    parser.add_argument("--require-controls", action="store_true")
    parser.add_argument("--require-manual", action="store_true")
    parser.add_argument("--port", type=int, default=8700)
    args = parser.parse_args()
    config = dotenv_values("/opt/nifty-quick-scalp/.env")
    auth = base64.b64encode(
        (config.get("DASHBOARD_USERNAME", "") + ":" + config.get("DASHBOARD_PASSWORD", "")).encode()
    ).decode()
    base = "http://127.0.0.1:" + str(args.port)
    def get(path):
        request = Request(base + path, headers={"Authorization": "Basic " + auth})
        with urlopen(request, timeout=20) as response:
            return response.read().decode()
    state = json.loads(get("/api/status"))
    keys = [key for key, value in state.items()
            if key.endswith('_strategy') and isinstance(value, dict)
            and value.get('strategy_id')]
    workers = {key: {"mode": state.get(key, {}).get("mode"),
                     "paused": state.get(key, {}).get("manual_paused"),
                     "open": bool(state.get(key, {}).get("position")),
                     "controls": bool(state.get(key, {}).get("trade_controls"))} for key in keys}
    markup = get("/")
    manual = state.get('manual_positions', {})
    print(json.dumps({"phase": state.get("phase"), "workers": workers,
                      "controls_ui": "index_consensus_strategy" in markup,
                      "manual_positions_available": manual.get('available'),
                      "manual_position_count": len(manual.get('positions', [])),
                      "manual_error": manual.get('error')}))
    if args.require_manual and (not isinstance(manual.get('positions'), list)
                               or 'id="manual-positions"' not in markup
                               or not manual.get('trailing_modes') or manual.get('error')):
        raise SystemExit('Manual position UI/status verification failed')
    if args.require_flat and any(worker["open"] for worker in workers.values()):
        raise SystemExit("Deployment blocked: an open strategy position needs review")
    expected = {'existing_strategy', 'ma_crossover_strategy', 'ib_strategy',
                'sensex_existing_strategy', 'sensex_ma_crossover_strategy',
                'index_consensus_strategy', 'sensex_index_consensus_strategy'}
    if args.require_controls and (not expected.issubset(workers)
                                  or not all(worker["controls"] for worker in workers.values())
                                  or "index_consensus_strategy" not in markup):
        raise SystemExit("Release verification failed: missing settings or controls UI")


if __name__ == "__main__":
    main()
