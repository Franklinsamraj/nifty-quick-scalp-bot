from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

# Use the operating system's trusted certificate roots.  This keeps HTTPS
# verification enabled on Windows networks that install their own trusted CA.
import truststore
truststore.inject_into_ssl()

from .broker import DhanLiveBroker
from .config import ConfigurationError, load_settings
from .marketdata import DhanRestClient
from .runner import TradingBot, configure_logging, install_signal_handlers
from .store import StateStore


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="nifty-quick-scalp",
        description="Dhan NIFTY ITM+1 09:15-high/VWAP trading service")
    root.add_argument("command", nargs="?", default="run",
                      choices=("run", "preflight", "status", "screener", "screener-rebuild", "screener-stock-backfill",
                               "stock-executor"))
    root.add_argument("--config", default="config.yaml",
                      help="YAML config path (default: config.yaml)")
    root.add_argument("--mode", choices=("paper", "live"),
                      help="paper is default; live also requires LIVE_TRADING_CONFIRM")
    root.add_argument("--lots", type=int, help="number of exchange lots")
    root.add_argument("--verbose", action="store_true")
    root.add_argument("--day", default="", help="screener-rebuild: YYYY-MM-DD (a past day) or 'today' after 15:31")
    return root


def main(argv: list[str] | None = None) -> None:
    args = parser().parse_args(argv)
    if args.command == "screener":
        # Its own process and log stream (journald); it never places orders.
        from .screener import main as screener_main
        screener_main(args.config)
        return
    if args.command == "screener-stock-backfill":
        # A past day's stocks paper book replayed from the simulator's saved bars; never places orders.
        from .screener import stock_backfill_main
        print(json.dumps(stock_backfill_main(args.config, args.day), indent=2, default=str))
        return
    if args.command == "stock-executor":
        # Its own process: copies the screener's stocks paper book to Zerodha (off / dry_run / live).
        from .stock_executor import main as executor_main
        executor_main(args.config)
        return
    if args.command == "screener-rebuild":
        # A past day's screener Supertrend replay from Dhan history; never places orders.
        from .screener import rebuild_main
        print(json.dumps(rebuild_main(args.config, args.day), indent=2, default=str))
        return
    try:
        # Preflight itself does not place orders, so it can inspect static-IP setup
        # without requiring the live-order unlock phrase.
        selected_mode = "paper" if args.command == "preflight" else args.mode
        settings = load_settings(
            args.config, mode=selected_mode, lots=args.lots,
            max_loss_per_trade=None)
        configure_logging(settings.log_file, args.verbose)
        if args.command == "status":
            print(json.dumps(StateStore(settings.state_database).status(),
                             indent=2, default=str))
            return
        if args.command == "preflight":
            rest = DhanRestClient(
                settings.client_id, settings.access_token,
                settings.api_base_url, settings.request_timeout)
            result = DhanLiveBroker(
                rest, option_stop_limit_buffer_ticks=settings.option_stop_limit_buffer_ticks).preflight()
            print(json.dumps({"ok": True, **result}, indent=2, default=str))
            return
        bot = TradingBot(settings)
        install_signal_handlers(bot)
        bot.run()
    except (ConfigurationError, RuntimeError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


if __name__ == "__main__":
    main()
