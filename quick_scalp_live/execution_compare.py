"""Isolated, journalled Dhan/Kite execution comparison. No strategy routing side effects."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import argparse
import csv
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import time
import uuid

import requests
from dotenv import load_dotenv

from .marketdata import DhanRestClient


def now():
    return datetime.now(timezone.utc).isoformat()


class KiteClient:
    def __init__(self, key, token):
        self.session = requests.Session()
        self.session.headers.update({"X-Kite-Version": "3", "Authorization": f"token {key}:{token}"})

    def request(self, method, path, data=None, params=None):
        response = self.session.request(method, "https://api.kite.trade" + path,
                                        data=data, params=params, timeout=10)
        response.raise_for_status()
        body = response.json()
        if body.get("status") != "success":
            raise RuntimeError("Kite request failed")
        return body["data"]


class Journal:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = str(path)
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, experiment TEXT, broker TEXT, event TEXT, timestamp TEXT, data TEXT)")

    def write(self, experiment, broker, event, data):
        with sqlite3.connect(self.path, timeout=30) as db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("INSERT INTO events(experiment,broker,event,timestamp,data) VALUES(?,?,?,?,?)",
                       (experiment, broker, event, now(), json.dumps(data)))

    def events(self, experiment=None):
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT * FROM events WHERE (? IS NULL OR experiment=?) ORDER BY id",
                              (experiment, experiment)).fetchall()
        return [{**dict(row), "data": json.loads(row["data"])} for row in rows]


class Comparison:
    def __init__(self, dhan, kite, journal, data_source="dhan"):
        if data_source not in {"dhan", "zerodha"}:
            raise ValueError("Data source must be dhan or zerodha")
        self.dhan, self.kite, self.journal = dhan, kite, journal
        self.data_source = data_source
        self._last_quote_request = 0.0

    def quote(self, contract):
        # Both execution routes use one shared quote from the selected provider.
        wait = 1.05 - (time.monotonic() - self._last_quote_request)
        if wait > 0:
            time.sleep(wait)
        self._last_quote_request = time.monotonic()
        started = time.monotonic()
        if self.data_source == "dhan":
            response = self.dhan.request("POST", "/marketfeed/quote", retry_safe=False,
                                         payload={contract["dhan_exchange"]: [int(contract["dhan_security_id"])]})
            quote = response["data"][contract["dhan_exchange"]][str(contract["dhan_security_id"])]
            raw_stamp = str(quote["last_trade_time"])
            timestamp_kind = "last_trade_time"
        else:
            key = contract["kite_exchange"] + ":" + contract["kite_symbol"]
            quote = self.kite.request("GET", "/quote", params={"i": key})[key]
            raw_stamp = str(quote["timestamp"])
            timestamp_kind = "quote_timestamp"
        if time.monotonic() - started > 5:
            raise ValueError("Quote response is stale")
        bid = float(quote["depth"]["buy"][0]["price"])
        ask = float(quote["depth"]["sell"][0]["price"])
        if not (math.isfinite(bid) and math.isfinite(ask) and 0 < bid <= ask
                and quote["depth"]["buy"][0]["quantity"] > 0
                and quote["depth"]["sell"][0]["quantity"] > 0):
            raise ValueError("Invalid or empty market depth")
        # Dhan exposes last-trade time; Kite supplies a quote timestamp.
        try:
            stamp = datetime.fromisoformat(raw_stamp)
        except ValueError:
            stamp = datetime.strptime(raw_stamp, "%d/%m/%Y %H:%M:%S")
        if stamp.tzinfo is None:
            from zoneinfo import ZoneInfo
            stamp = stamp.replace(tzinfo=ZoneInfo("Asia/Kolkata"))
        if abs((datetime.now(timezone.utc) - stamp).total_seconds()) > 5:
            raise ValueError("Quote is stale; market must be open")
        return {"bid": bid, "ask": ask, "ltp": quote["last_price"],
                "source": self.data_source, "source_timestamp": raw_stamp,
                "timestamp_kind": timestamp_kind, "observed_at": now()}

    def assert_flat(self, contract, expected=None):
        dhan = self.dhan.request("GET", "/positions")
        kite = self.kite.request("GET", "/portfolio/positions")["net"]
        expected = expected or {"dhan": 0, "kite": 0}
        d_qty = sum(int(row.get("netQty", 0)) for row in dhan if str(row.get("securityId")) == str(contract["dhan_security_id"]))
        k_qty = sum(int(row.get("quantity", 0)) for row in kite if row.get("tradingsymbol") == contract["kite_symbol"] and row.get("exchange") == contract["kite_exchange"])
        if d_qty != expected["dhan"] or k_qty != expected["kite"]:
            raise ValueError("Broker positions differ from experiment quantities; inspect accounts")
        d_orders = self.dhan.request("GET", "/orders")
        k_orders = self.kite.request("GET", "/orders")
        if any(str(row.get("securityId")) == str(contract["dhan_security_id"]) and row.get("orderStatus") not in {"TRADED", "REJECTED", "CANCELLED", "EXPIRED"} for row in d_orders):
            raise ValueError("Dhan contract has pending orders")
        if any(row.get("tradingsymbol") == contract["kite_symbol"] and row.get("exchange") == contract["kite_exchange"] and row.get("status") not in {"COMPLETE", "REJECTED", "CANCELLED"} for row in k_orders):
            raise ValueError("Kite contract has pending orders")

    def order(self, experiment, broker, contract, side, quantity, quote, buffer, tag):
        tick = contract["tick_size"]
        benchmark = quote["ask" if side == "BUY" else "bid"]
        raw = benchmark + buffer if side == "BUY" else benchmark - buffer
        price = round((math.ceil(raw / tick - 1e-9) if side == "BUY" else math.floor(raw / tick + 1e-9)) * tick, 8)
        if price <= 0:
            raise ValueError("Invalid limit price")
        intent = {"side": side, "quantity": quantity, "price": price, "quote": quote, "tag": tag}
        self.journal.write(experiment, broker, "intent", intent)
        sent_at, sent = now(), time.monotonic()
        try:
            if broker == "dhan":
                response = self.dhan.request("POST", "/orders", retry_safe=False, payload={
                    "dhanClientId": self.dhan.client_id, "correlationId": tag,
                    "transactionType": side, "exchangeSegment": contract["dhan_exchange"],
                    "securityId": str(contract["dhan_security_id"]), "productType": "INTRADAY",
                    "orderType": "LIMIT", "validity": "IOC", "quantity": quantity,
                    "price": price, "triggerPrice": 0, "disclosedQuantity": 0, "afterMarketOrder": False})
                order_id = response["orderId"]
            else:
                response = self.kite.request("POST", "/orders/regular", data={
                    "exchange": contract["kite_exchange"], "tradingsymbol": contract["kite_symbol"],
                    "transaction_type": side, "quantity": quantity, "product": "MIS",
                    "order_type": "LIMIT", "validity": "IOC", "price": price, "tag": tag})
                order_id = response["order_id"]
            self.journal.write(experiment, broker, "ack", {"tag": tag, "order_id": order_id,
                               "sent_at": sent_at, "ack_ms": (time.monotonic() - sent) * 1000})
            return self.observe(experiment, broker, order_id, intent, sent)
        except Exception as error:
            # Never repeat an order POST after a timeout. Recovery searches its tag.
            self.journal.write(experiment, broker, "uncertain", {"tag": tag, "error_type": type(error).__name__})
            return {"broker": broker, "status": "UNCERTAIN", "tag": tag}

    def observe(self, experiment, broker, order_id, intent, sent=None):
        deadline = time.monotonic() + 15
        first_fill = None
        while time.monotonic() < deadline:
            if broker == "dhan":
                row = self.dhan.request("GET", f"/orders/{order_id}")
                status, filled, average = row["orderStatus"], int(row.get("filledQty", 0)), float(row.get("averageTradedPrice", 0) or 0)
                terminal = status in {"TRADED", "CANCELLED", "REJECTED", "EXPIRED"}
            else:
                row = self.kite.request("GET", f"/orders/{order_id}")[-1]
                status, filled, average = row["status"], int(row.get("filled_quantity", 0)), float(row.get("average_price", 0) or 0)
                terminal = status in {"COMPLETE", "CANCELLED", "REJECTED"}
            if filled and first_fill is None:
                first_fill = now()
            self.journal.write(experiment, broker, "observation", {
                "tag": intent["tag"], "order_id": order_id, "status": status,
                "filled": filled, "average": average})
            if terminal:
                benchmark = intent["quote"]["ask" if intent["side"] == "BUY" else "bid"]
                result = {"broker": broker, "tag": intent["tag"], "order_id": order_id,
                          "side": intent["side"], "status": status, "filled": filled,
                          "average": average, "slippage_points": ((average - benchmark) * (1 if intent["side"] == "BUY" else -1)) if filled else None,
                          "first_fill_observed_at": first_fill,
                          "observed_completion_ms": (time.monotonic() - sent) * 1000 if sent else None,
                          "exchange_timestamp": row.get("exchange_timestamp", row.get("exchangeTime")),
                          "rejection": row.get("status_message", row.get("omsErrorDescription"))}
                self.journal.write(experiment, broker, "result", result)
                return result
            time.sleep(0.5)
        raise TimeoutError("IOC order has not reached a final state")

    def pair(self, experiment, contract, side, quantities, buffer):
        quote = self.quote(contract)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.order, experiment, broker, contract, side, qty, quote, buffer,
                                   uuid.uuid4().hex[:20]) for broker, qty in quantities.items() if qty > 0]
            return [future.result() for future in futures]

    def recover(self, experiment):
        events = self.journal.events(experiment)
        intents = {(e["broker"], e["data"]["tag"]): e["data"] for e in events if e["event"] == "intent"}
        for (broker, tag), intent in intents.items():
            rows = self.dhan.request("GET", "/orders") if broker == "dhan" else self.kite.request("GET", "/orders")
            matches = [row for row in rows if row.get("correlationId" if broker == "dhan" else "tag") == tag]
            if len(matches) != 1:
                raise RuntimeError(f"Cannot resolve {broker} tag {tag}; inspect broker orderbook manually")
            order_id = matches[0]["orderId" if broker == "dhan" else "order_id"]
            self.observe(experiment, broker, order_id, intent)


def validate_contract(contract):
    for field in ("dhan_security_id", "dhan_exchange", "kite_symbol", "kite_exchange", "lot_size", "tick_size"):
        if not contract.get(field):
            raise ValueError("Missing contract field: " + field)
    if (contract["dhan_exchange"], contract["kite_exchange"]) not in {("NSE_FNO", "NFO"), ("BSE_FNO", "BFO")}:
        raise ValueError("Contract exchanges must match")
    if type(contract["lot_size"]) is not int or contract["lot_size"] <= 0 or not math.isfinite(contract["tick_size"]) or contract["tick_size"] <= 0:
        raise ValueError("Invalid lot size or tick size")


def report_rows(events):
    """One final row per order, deduplicating recovery observations."""
    acknowledgements = {(e["experiment"], e["broker"], e["data"]["tag"]): e["data"]
                        for e in events if e["event"] == "ack"}
    results = {(e["experiment"], e["broker"], e["data"]["tag"]): e["data"]
               for e in events if e["event"] == "result"}
    return [{"experiment": key[0], **value,
             "ack_ms": acknowledgements.get(key, {}).get("ack_ms"),
             "sent_at": acknowledgements.get(key, {}).get("sent_at")}
            for key, value in results.items()]


def main():
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["plan", "run", "recover", "close", "report"])
    parser.add_argument("--contract", type=Path)
    parser.add_argument("--journal", type=Path, default=Path("runtime/execution-comparison.sqlite3"))
    parser.add_argument("--experiment")
    parser.add_argument("--buffer", type=float, default=1.0)
    parser.add_argument("--hold-seconds", type=float, default=5)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--data-source", choices=["dhan", "zerodha"],
                        default=os.getenv("COMPARISON_DATA_SOURCE", "dhan"),
                        help="Shared bid/ask provider; Zerodha requires Connect market data")
    parser.add_argument("--csv", action="store_true", help="Export report rows as CSV to stdout")
    args = parser.parse_args()
    if args.data_source not in {"dhan", "zerodha"}:
        parser.error("COMPARISON_DATA_SOURCE must be dhan or zerodha")
    journal = Journal(args.journal)
    if args.action == "report":
        rows = report_rows(journal.events(args.experiment))
        if args.csv and rows:
            writer = csv.DictWriter(sys.stdout, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        elif not args.csv:
            print(json.dumps(rows, indent=2))
        return
    if args.action in {"recover", "close"} and not args.experiment:
        parser.error("--experiment required")
    if not math.isfinite(args.buffer) or not 0 <= args.buffer <= 10 or not math.isfinite(args.hold_seconds) or not 0 <= args.hold_seconds <= 60:
        parser.error("buffer must be 0..10 points and hold-seconds 0..60")
    if args.action in {"plan", "run"}:
        if not args.contract:
            parser.error("--contract required")
        contract = json.loads(args.contract.read_text())
        validate_contract(contract)
    else:
        starts = [e for e in journal.events(args.experiment) if e["event"] == "start"]
        if len(starts) != 1:
            parser.error("Experiment not found")
        contract = starts[0]["data"]["contract"]
    if args.action == "plan":
        print(json.dumps({"contract": contract, "lots_per_broker": 1, "order_type": "LIMIT IOC",
                          "buffer_points": args.buffer, "hold_seconds": args.hold_seconds,
                          "data_source": args.data_source}, indent=2))
        return
    if args.action in {"run", "close"} and not args.live:
        parser.error("--live required to submit real orders")
    names = ["DHAN_CLIENT_ID", "DHAN_ACCESS_TOKEN", "KITE_API_KEY", "KITE_ACCESS_TOKEN"]
    if any(not os.getenv(name) for name in names):
        parser.error("Set DHAN_CLIENT_ID, DHAN_ACCESS_TOKEN, KITE_API_KEY, KITE_ACCESS_TOKEN in .env")
    comparison = Comparison(DhanRestClient(os.environ[names[0]], os.environ[names[1]], "https://api.dhan.co/v2"),
                            KiteClient(os.environ[names[2]], os.environ[names[3]]), journal,
                            data_source=args.data_source)
    # Exclusive local lock prevents two comparison processes from trading together.
    lock = sqlite3.connect(str(args.journal) + ".lock", timeout=0)
    lock.execute("CREATE TABLE IF NOT EXISTS guard (id INTEGER)")
    lock.execute("BEGIN EXCLUSIVE")
    try:
        if args.action == "recover":
            comparison.recover(args.experiment)
            return
        if args.action == "run":
            prior = journal.events()
            starts = {e["experiment"] for e in prior if e["event"] == "start"}
            done = {e["experiment"] for e in prior if e["event"] == "flat"}
            if starts - done:
                raise RuntimeError("Resolve unfinished experiment before starting another")
            comparison.assert_flat(contract)
            args.experiment = uuid.uuid4().hex[:16]
            journal.write(args.experiment, "both", "start", {"contract": contract, "data_source": args.data_source})
            print("Experiment: " + args.experiment, flush=True)
            results = comparison.pair(args.experiment, contract, "BUY", {"dhan": contract["lot_size"], "kite": contract["lot_size"]}, args.buffer)
            if any(row["status"] == "UNCERTAIN" for row in results):
                raise RuntimeError("Uncertain order: use recover, then close; inspect broker positions now")
            time.sleep(args.hold_seconds)
        events = journal.events(args.experiment)
        # Last result per broker/tag is authoritative after recovery.
        results = {(e["broker"], e["data"]["tag"]): e["data"] for e in events if e["event"] == "result"}
        intents = {(e["broker"], e["data"]["tag"]) for e in events if e["event"] == "intent"}
        if intents - results.keys():
            raise RuntimeError("Unresolved order; recover before close")
        quantities = {broker: sum((1 if row["side"] == "BUY" else -1) * row["filled"] for (name, _), row in results.items() if name == broker) for broker in ("dhan", "kite")}
        if any(qty < 0 for qty in quantities.values()):
            raise RuntimeError("Unexpected short quantity; inspect accounts")
        comparison.assert_flat(contract, quantities)
        exits = comparison.pair(args.experiment, contract, "SELL", quantities, args.buffer) if any(quantities.values()) else []
        if any(row["status"] == "UNCERTAIN" or row.get("filled", 0) != quantities[row["broker"]] for row in exits):
            raise RuntimeError("Exit incomplete: recover, inspect positions, then close remaining quantity")
        comparison.assert_flat(contract)
        journal.write(args.experiment, "both", "flat", {})
        print(json.dumps(journal.events(args.experiment), indent=2))
    finally:
        lock.rollback()
        lock.close()


if __name__ == "__main__":
    main()
