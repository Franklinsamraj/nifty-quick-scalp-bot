from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import csv
import io
import json
import logging
import struct
import threading
import time as time_module
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests
import websocket

from .models import Candle, Instrument, Tick


IST = ZoneInfo("Asia/Kolkata")
LOG = logging.getLogger(__name__)


class DhanApiError(RuntimeError):
    pass


def _error_text(response: requests.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:500] or response.reason
    if isinstance(body, dict):
        return str(body.get("errorMessage") or body.get("errorType")
                   or body.get("message") or body)
    return str(body)


class DhanRestClient:
    """Dhan v2 REST client; order POST retries are deliberately handled elsewhere."""

    def __init__(self, client_id: str, access_token: str, base_url: str,
                 timeout: float = 15, session: requests.Session | None = None):
        self.client_id = client_id
        self.access_token = access_token
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = session or requests.Session()
        self._last_data_call = 0.0
        self._data_lock = threading.RLock()
        self._history_service = None
        self._last_option_call = 0.0
        self._expiry_cache: dict[tuple[str, str, date], list[date]] = {}
        self._option_chain_cache: dict[tuple[str, str, date, date], dict[str, Any]] = {}
        self._instrument_csv_cache: dict[tuple[str, date], InstrumentIndex] = {}

    @property
    def headers(self) -> dict[str, str]:
        return {"Accept": "application/json", "Content-Type": "application/json",
                "access-token": self.access_token, "client-id": self.client_id}

    def request(self, method: str, path: str, *, payload: dict[str, Any] | None = None,
                retry_safe: bool = True, allow_404: bool = False) -> Any:
        attempts = 4 if retry_safe else 1
        for attempt in range(attempts):
            try:
                response = self.session.request(
                    method, f"{self.base_url}{path}", headers=self.headers,
                    json=payload, timeout=self.timeout)
            except requests.RequestException as exc:
                if attempt + 1 < attempts:
                    time_module.sleep(0.5 * (2 ** attempt))
                    continue
                raise DhanApiError(f"Dhan {method} {path} failed: {exc}") from exc
            if allow_404 and response.status_code == 404:
                return None
            if response.status_code == 429 and attempt + 1 < attempts:
                try:
                    wait = max(1.0, float(response.headers.get("Retry-After", "1")))
                except ValueError:
                    wait = float(2 ** attempt)
                time_module.sleep(wait)
                continue
            if response.status_code >= 400:
                raise DhanApiError(
                    f"Dhan {method} {path} returned {response.status_code}: "
                    f"{_error_text(response)}")
            if response.status_code == 204 or not response.content:
                return {}
            try:
                body = response.json()
            except ValueError as exc:
                raise DhanApiError(f"Dhan {method} {path} returned non-JSON data") from exc
            if isinstance(body, dict) and (body.get("errorCode") or body.get("errorType")):
                raise DhanApiError(
                    f"Dhan {method} {path} error: "
                    f"{body.get('errorMessage') or body.get('errorType') or body.get('errorCode')}")
            return body
        raise DhanApiError(f"Dhan {method} {path} remained rate limited")

    def data_post(self, path: str, payload: dict[str, Any]) -> Any:
        if path.startswith("/optionchain"):
            # Wait out the ~3 s option-chain spacing *before* taking the shared
            # data lock, so finalized-candle fetches are not held up behind a
            # sleeping chain call. Re-checked under the lock: another chain call
            # may have gone first while this one waited.
            owner = getattr(self, '_pacing_owner', self)
            while True:
                wait = 3.05 - (time_module.monotonic() - owner._last_option_call)
                if wait > 0:
                    time_module.sleep(wait)
                    continue
                with self._data_lock:
                    if time_module.monotonic() - owner._last_option_call >= 3.05:
                        return self._paced_data_post(path, payload)
        with self._data_lock:
            return self._paced_data_post(path, payload)

    def option_chain_wait(self) -> float:
        """Seconds until the next option-chain call may go out (0 when it can go now).

        A chain call made sooner sleeps out this spacing on the caller's thread; the trading
        thread checks it first and comes back later instead of sleeping.
        """
        owner = getattr(self, '_pacing_owner', self)
        return max(0.0, 3.05 - (time_module.monotonic() - owner._last_option_call))

    def _paced_data_post(self, path: str, payload: dict[str, Any]) -> Any:
        owner = getattr(self, '_pacing_owner', self)
        # Option/data APIs have tighter limits; keep a margin below five calls/second.
        elapsed = time_module.monotonic() - owner._last_data_call
        if elapsed < 0.25:
            time_module.sleep(0.25 - elapsed)
        if path.startswith("/optionchain"):
            option_elapsed = time_module.monotonic() - owner._last_option_call
            if option_elapsed < 3.05:
                time_module.sleep(3.05 - option_elapsed)
        try:
            return self.request("POST", path, payload=payload, retry_safe=True)
        finally:
            owner._last_data_call = time_module.monotonic()
            if path.startswith("/optionchain"):
                owner._last_option_call = owner._last_data_call

    def profile(self) -> dict[str, Any]:
        body = self.request("GET", "/profile")
        if not isinstance(body, dict):
            raise DhanApiError("Dhan profile response is invalid")
        return body

    def static_ips(self) -> dict[str, Any]:
        body = self.request("GET", "/ip/getIP")
        if not isinstance(body, dict):
            raise DhanApiError("Dhan static-IP response is invalid")
        return body

    def expiries(self, underlying_security_id: str = "13",
                 underlying_segment: str = "IDX_I") -> list[date]:
        cache_key = (underlying_security_id, underlying_segment, datetime.now(IST).date())
        if cache_key in self._expiry_cache:
            return list(self._expiry_cache[cache_key])
        body = self.data_post("/optionchain/expirylist", {
            "UnderlyingScrip": int(underlying_security_id),
            "UnderlyingSeg": underlying_segment,
        })
        values = body.get("data") if isinstance(body, dict) else None
        if not isinstance(values, list):
            raise DhanApiError("Dhan expiry list is invalid")
        try:
            expiries = sorted(date.fromisoformat(str(value)) for value in values)
        except ValueError as exc:
            raise DhanApiError("Dhan expiry list contains an invalid date") from exc
        self._expiry_cache[cache_key] = expiries
        return list(expiries)

    def option_security_ids(self, expiry: date, call_strike: float, put_strike: float,
                            underlying_security_id: str = "13",
                            underlying_segment: str = "IDX_I") -> tuple[str, str]:
        cache_key = (underlying_security_id, underlying_segment, expiry, datetime.now(IST).date())

        def load_chain() -> dict[str, Any]:
            body = self.data_post("/optionchain", {
                "UnderlyingScrip": int(underlying_security_id),
                "UnderlyingSeg": underlying_segment,
                "Expiry": expiry.isoformat(),
            })
            data = body.get("data", {}) if isinstance(body, dict) else {}
            chain = data.get("oc", {}) if isinstance(data, dict) else {}
            if not isinstance(chain, dict):
                raise DhanApiError("Dhan option chain is invalid")
            self._option_chain_cache[cache_key] = chain
            return chain

        chain = self._option_chain_cache.get(cache_key)
        from_cache = chain is not None
        if chain is None:
            chain = load_chain()

        def node(strike: float, kind: str) -> str:
            candidates = (str(strike), f"{strike:.1f}", f"{strike:.6f}", f"{strike:g}")
            row = next((chain[key] for key in candidates if key in chain), None)
            if row is None:
                for key, value in chain.items():
                    try:
                        if math_isclose(float(key), strike):
                            row = value
                            break
                    except (TypeError, ValueError):
                        continue
            option = row.get(kind) if isinstance(row, dict) else None
            if not isinstance(option, dict) or option.get("security_id") is None:
                raise DhanApiError(f"Dhan option chain has no {kind.upper()} at {strike:g}")
            return str(option["security_id"])

        try:
            return node(call_strike, "ce"), node(put_strike, "pe")
        except DhanApiError:
            # New strikes can appear during the session; refresh a cached chain once.
            if not from_cache:
                raise
            chain = load_chain()
            return node(call_strike, "ce"), node(put_strike, "pe")

    def fresh_option_chain(self, expiry: date, underlying_security_id: str = "13",
                           underlying_segment: str = "IDX_I") -> dict[str, Any]:
        """Uncached option chain with live premiums (paced like every data call)."""
        body = self.data_post("/optionchain", {
            "UnderlyingScrip": int(underlying_security_id),
            "UnderlyingSeg": underlying_segment,
            "Expiry": expiry.isoformat(),
        })
        data = body.get("data", {}) if isinstance(body, dict) else {}
        chain = data.get("oc", {}) if isinstance(data, dict) else {}
        if not isinstance(chain, dict) or not chain:
            raise DhanApiError("Dhan option chain is invalid")
        # Security ids never change intraday; refresh the id cache as a bonus.
        self._option_chain_cache[(underlying_security_id, underlying_segment, expiry,
                                  datetime.now(IST).date())] = chain
        return chain

    def best_bid(self, instrument: Instrument) -> float:
        """Fresh REST depth snapshot for an explicitly requested dashboard buy."""
        import math
        started = time_module.monotonic()
        body = self.data_post('/marketfeed/quote', {
            instrument.exchange_segment: [int(instrument.security_id)]})
        if time_module.monotonic() - started > 5:
            raise DhanApiError('Depth request took too long; click again for a fresh bid')
        row = body.get('data', {}).get(instrument.exchange_segment, {}).get(instrument.security_id, {})
        try:
            stamp = datetime.strptime(row['last_trade_time'], '%d/%m/%Y %H:%M:%S').replace(tzinfo=IST)
            if not 0 <= (datetime.now(IST)-stamp).total_seconds() <= 10:
                raise ValueError('stale quote')
            bids = [float(level['price']) for level in row['depth']['buy']
                    if float(level.get('quantity', 0)) > 0
                    and math.isfinite(float(level['price'])) and float(level['price']) > 0]
            if not bids:
                raise ValueError('empty bid book')
            return max(bids)
        except (KeyError, TypeError, ValueError) as exc:
            raise DhanApiError('Fresh best bid unavailable; no order submitted') from exc

    def intraday(self, instrument: Instrument, start: datetime,
                 end: datetime) -> list[Candle]:
        if start.tzinfo is None or end.tzinfo is None:
            raise ValueError("intraday timestamps must be timezone-aware")
        # Dhan's /charts/intraday treats fromDate as exclusive (> fromDate), so query
        # from 1 minute earlier and let the timestamp filter below include the exact start.
        query_start = start - timedelta(minutes=1)
        body = self.data_post("/charts/intraday", {
            "securityId": instrument.security_id,
            "exchangeSegment": instrument.exchange_segment,
            "instrument": instrument.instrument_type,
            "interval": "1",
            "oi": False,
            "fromDate": query_start.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S"),
            "toDate": end.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S"),
        })
        raw = body.get("data", body) if isinstance(body, dict) else None
        fields = ("timestamp", "open", "high", "low", "close", "volume")
        if not isinstance(raw, dict) or any(not isinstance(raw.get(key), list)
                                            for key in fields):
            raise DhanApiError("Dhan intraday response is missing OHLCV arrays")
        sizes = {len(raw[key]) for key in fields}
        if len(sizes) != 1:
            raise DhanApiError("Dhan intraday OHLCV arrays have different lengths")
        candles: list[Candle] = []
        for index in range(next(iter(sizes))):
            timestamp = datetime.fromtimestamp(float(raw["timestamp"][index]), IST)
            if start <= timestamp <= end:
                candles.append(Candle(
                    instrument.security_id, timestamp.replace(second=0, microsecond=0),
                    float(raw["open"][index]), float(raw["high"][index]),
                    float(raw["low"][index]), float(raw["close"][index]),
                    float(raw["volume"][index])))
        result = sorted({c.timestamp: c for c in candles}.values(), key=lambda c: c.timestamp)
        if self._history_service is not None:
            self._history_service.seed(instrument, result, start, end)
        return result

    def start_history_service(self):
        from .history_service import CandleHistoryService
        if self._history_service is None:
            client = DhanRestClient(self.client_id, self.access_token, self.base_url,
                                   min(self.timeout, 5))
            client._pacing_owner = self
            client._data_lock = self._data_lock
            def fetch(instrument, start, end):
                client.access_token = self.access_token
                return client.intraday(instrument, start, end)
            self._history_service = CandleHistoryService(fetch)
        self._history_service.start()

    def cached_intraday(self, instrument, start, end, *, require_current=False):
        if self._history_service is None:
            return self.intraday(instrument, start, end)
        return self._history_service.read(instrument, start, end,
                                          require_current=require_current)

    def instrument_metadata(self, security_ids: set[str],
                            exchange_segment: str = "NSE_FNO") -> dict[str, dict[str, Any]]:
        cache_key = (exchange_segment, datetime.now(IST).date())
        index = self._instrument_csv_cache.get(cache_key)
        from_cache = index is not None
        if index is None:
            response = self.session.get(
                f"{self.base_url}/instrument/{exchange_segment}", headers=self.headers,
                timeout=max(self.timeout, 30))
            if response.status_code >= 400:
                raise DhanApiError(
                    f"Dhan instrument list returned {response.status_code}: {_error_text(response)}")
            index = InstrumentIndex(response.text)
            self._instrument_csv_cache = {key: value for key, value in self._instrument_csv_cache.items()
                                          if key[1] == cache_key[1]}
            self._instrument_csv_cache[cache_key] = index
        try:
            return index.metadata(security_ids)
        except DhanApiError as exc:
            if not from_cache or "missing security IDs" not in str(exc):
                raise
            self._instrument_csv_cache.pop(cache_key, None)
            return self.instrument_metadata(security_ids, exchange_segment)

    def positions(self) -> list[dict[str, Any]]:
        body = self.request("GET", "/positions")
        if not isinstance(body, list):
            raise DhanApiError("Dhan positions response is invalid")
        return [row for row in body if isinstance(row, dict)]

    def fund_limits(self) -> dict[str, Any]:
        """Return Dhan's account-level balance and margin snapshot."""
        body = self.request("GET", "/fundlimit")
        if not isinstance(body, dict):
            raise DhanApiError("Dhan fund-limit response is invalid")
        return body

    def orders(self) -> list[dict[str, Any]]:
        body = self.request("GET", "/orders")
        if not isinstance(body, list):
            raise DhanApiError("Dhan order-book response is invalid")
        return [row for row in body if isinstance(row, dict)]

    def trades_for_order(self, order_id: str) -> list[dict[str, Any]]:
        body = self.request("GET", f"/trades/{quote(order_id, safe='')}")
        if not isinstance(body, list):
            raise DhanApiError("Dhan trade response is invalid")
        return [row for row in body if isinstance(row, dict)]

    def trade_book(self) -> list[dict[str, Any]]:
        """Trades executed today; unlike trade history, this is available intraday."""
        body = self.request("GET", "/trades")
        if not isinstance(body, list):
            raise DhanApiError("Dhan trade-book response is invalid")
        return [row for row in body if isinstance(row, dict)]

    def trade_history(self, from_date: date, to_date: date, page: int = 0) -> list[dict[str, Any]]:
        """Detailed Dhan trade statement, including statutory and brokerage charges."""
        if page < 0 or to_date < from_date:
            raise ValueError("Invalid trade-history range or page")
        body = self.request(
            "GET", f"/trades/{from_date.isoformat()}/{to_date.isoformat()}/{page}")
        if not isinstance(body, list):
            raise DhanApiError("Dhan trade-history response is invalid")
        return [row for row in body if isinstance(row, dict)]


def math_isclose(left: float, right: float) -> bool:
    return abs(left - right) <= 1e-6


SECURITY_ID_COLUMNS = ("SECURITY_ID", "SEM_SMST_SECURITY_ID", "SEM_SECURITY_ID", "SM_SECURITY_ID")


class InstrumentIndex:
    """A day's instrument master, indexed once by security id.

    Every strike switch used to parse the whole F&O master (~0.8 s of CPU for 100k
    rows on the dev PC, more on the server, holding the GIL the trading thread
    needs). The index is built once a day; a lookup parses only the rows asked
    for, with the same parser as before.
    """

    def __init__(self, text: str):
        self._text: str | None = None
        self._header = ""
        self._rows: dict[str, str] = {}
        try:
            self._build(text.lstrip("﻿"))
        except Exception:      # unusual layout: fall back to parsing the full text
            self._text, self._rows = text, {}

    def _build(self, text: str) -> None:
        lines = text.splitlines()
        if not lines:
            raise ValueError("empty instrument master")
        header = [name.strip().upper() for name in next(csv.reader([lines[0]]))]
        columns = [header.index(name) for name in SECURITY_ID_COLUMNS if name in header]
        if not columns:
            raise ValueError("instrument master has no security id column")
        rows: dict[str, str] = {}
        for line in lines[1:]:
            fields = next(csv.reader([line])) if '"' in line else line.split(",")
            security_id = next((fields[i].strip() for i in columns
                                if i < len(fields) and fields[i].strip()), "")
            if security_id:
                rows[security_id] = line
        self._header, self._rows = lines[0], rows

    def metadata(self, wanted_ids: set[str]) -> dict[str, dict[str, Any]]:
        if self._text is not None:
            return parse_instrument_csv(self._text, wanted_ids)
        lines = [self._header, *(self._rows[sid] for sid in wanted_ids if sid in self._rows)]
        return parse_instrument_csv("\n".join(lines), wanted_ids)


def _first(row: dict[str, str], names: tuple[str, ...], default: str = "") -> str:
    upper = {str(key).strip().upper(): str(value).strip() for key, value in row.items()}
    return next((upper[name] for name in names if upper.get(name)), default)


def parse_instrument_csv(text: str, wanted_ids: set[str]) -> dict[str, dict[str, Any]]:
    """Parse both Dhan detailed and compact instrument-master column names."""
    result: dict[str, dict[str, Any]] = {}
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    for row in reader:
        security_id = _first(row, (
            "SECURITY_ID", "SEM_SMST_SECURITY_ID", "SEM_SECURITY_ID", "SM_SECURITY_ID"))
        if security_id not in wanted_ids:
            continue
        lot_text = _first(row, ("LOT_SIZE", "SEM_LOT_UNITS"))
        tick_text = _first(row, ("TICK_SIZE", "SEM_TICK_SIZE"), "0.05")
        try:
            lot_size = int(float(lot_text))
            tick_size = float(tick_text)
        except ValueError as exc:
            raise DhanApiError(f"invalid lot/tick metadata for security {security_id}") from exc
        # Dhan compact instrument master can expose option tick size in paise
        # (for example "5" means Rs 0.05). Keep detailed decimal values intact.
        if tick_size >= 1:
            tick_size = tick_size / 100.0
        if lot_size <= 0 or tick_size <= 0:
            raise DhanApiError(f"non-positive lot/tick metadata for security {security_id}")
        result[security_id] = {
            "lot_size": lot_size,
            "tick_size": tick_size,
            "symbol": _first(row, ("DISPLAY_NAME", "SEM_CUSTOM_SYMBOL", "SYMBOL_NAME",
                                    "SM_SYMBOL_NAME", "SEM_TRADING_SYMBOL"), security_id),
        }
        instrument_type = _first(row, ("INSTRUMENT", "INSTRUMENT_TYPE", "SEM_INSTRUMENT_NAME"))
        if instrument_type:
            result[security_id]['instrument_type'] = instrument_type
        expiry = _first(row, ('EXPIRY_DATE', 'SEM_EXPIRY_DATE', 'SM_EXPIRY_DATE'))
        if expiry:
            result[security_id]['expiry'] = expiry[:10]
    missing = wanted_ids - set(result)
    if missing:
        raise DhanApiError("instrument master is missing security IDs: " + ", ".join(sorted(missing)))
    return result


def _parse_dhan_epoch(epoch: int, timezone: ZoneInfo = IST) -> datetime:
    """Decode Dhan epoch, correcting for any pre-applied IST offset."""
    dt = datetime.fromtimestamp(epoch, timezone)
    now = datetime.now(timezone)
    if (dt - now).total_seconds() > 3600:
        dt = dt - timedelta(seconds=19800)
    return dt


def parse_market_packets(data: bytes, timezone: ZoneInfo = IST) -> list[Tick]:
    """Decode Dhan quote/full packets using the documented little-endian layout."""
    ticks: list[Tick] = []
    offset = 0
    while offset + 8 <= len(data):
        code = data[offset]
        length = struct.unpack_from("<H", data, offset + 1)[0]
        if length < 8 or offset + length > len(data):
            break
        security_id = str(struct.unpack_from("<I", data, offset + 4)[0])
        if code == 2 and length >= 16:
            price = float(struct.unpack_from("<f", data, offset + 8)[0])
            epoch = int(struct.unpack_from("<I", data, offset + 12)[0])
            ticks.append(Tick(security_id, _parse_dhan_epoch(epoch, timezone), price, None))
        elif code in (4, 8) and length >= 26:
            price = float(struct.unpack_from("<f", data, offset + 8)[0])
            epoch = int(struct.unpack_from("<I", data, offset + 14)[0])
            volume = float(struct.unpack_from("<I", data, offset + 22)[0])
            ticks.append(Tick(security_id, _parse_dhan_epoch(epoch, timezone), price, volume))
        offset += length
    return ticks


class DhanMarketFeed:
    """Reconnecting Dhan quote feed. Calls are made from its background thread."""

    def __init__(self, client_id: str, access_token: str, base_url: str,
                 on_tick: Callable[[Tick], None],
                 on_status: Callable[[str, str | None], None] | None = None):
        self.base_url = base_url
        self.url = self._url(client_id, access_token)
        self.on_tick = on_tick
        self.on_status = on_status or (lambda _state, _detail: None)
        self._lock = threading.RLock()
        self._instruments: dict[str, Instrument] = {}
        self._socket: websocket.WebSocketApp | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.connected = False
        self.last_message_at = 0.0
        self.last_tick_at: dict[str, float] = {}
        self.last_tick_timestamp: dict[str, datetime] = {}
        self.last_error: str | None = None

    def _url(self, client_id: str, access_token: str) -> str:
        return (f"{self.base_url}?version=2&token={quote(access_token)}"
                f"&clientId={quote(client_id)}&authType=2")

    def update_credentials(self, client_id: str, access_token: str) -> None:
        """Apply new credentials and reconnect without exposing them in status."""
        with self._lock:
            self.url = self._url(client_id, access_token)
            socket = self._socket
        if socket is not None:
            socket.close()

    def set_instruments(self, instruments: Iterable[Instrument]) -> None:
        instruments = list(instruments)
        with self._lock:
            additions = [item for item in instruments
                         if item.security_id not in self._instruments]
            for item in instruments:
                self._instruments[item.security_id] = item
            socket = self._socket
        if additions and socket is not None and self.connected:
            socket.send(self._subscription(additions))

    def replace_instruments(self, instruments: Iterable[Instrument]) -> None:
        wanted = {item.security_id: item for item in instruments}
        with self._lock:
            removed = [item for key, item in self._instruments.items() if key not in wanted]
            additions = [item for key, item in wanted.items() if key not in self._instruments]
            self._instruments = wanted
            socket, connected = self._socket, self.connected
        if socket is not None and connected:
            if additions:
                socket.send(self._subscription(additions))
            if removed:
                payload = json.loads(self._subscription(removed))
                payload['RequestCode'] = 18
                socket.send(json.dumps(payload))
        for item in removed:
            self.last_tick_at.pop(item.security_id, None)
            self.last_tick_timestamp.pop(item.security_id, None)

    def resubscribe(self, instruments: Iterable[Instrument]) -> bool:
        """Request ticks again for already-registered instruments."""
        unique = {item.security_id: item for item in instruments}
        if not unique:
            return False
        with self._lock:
            socket = self._socket
            connected = self.connected
        if socket is None or not connected:
            return False
        socket.send(self._subscription(unique.values()))
        return True

    @staticmethod
    def _subscription(instruments: Iterable[Instrument]) -> str:
        items = list(instruments)
        return json.dumps({
            "RequestCode": 17,
            "InstrumentCount": len(items),
            "InstrumentList": [{"ExchangeSegment": item.exchange_segment,
                                "SecurityId": item.security_id} for item in items],
        })

    def start(self) -> None:
        self._stop.clear()
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="dhan-market-feed", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            socket = self._socket
        if socket is not None:
            socket.close()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)

    def force_reconnect(self) -> None:
        """Close the active socket; the run loop reconnects with backoff."""
        with self._lock:
            socket = self._socket
        if socket is not None:
            socket.close()

    def _run(self) -> None:
        delay = 1.0
        rate_limited_until = 0.0
        while not self._stop.is_set():
            wait_for = rate_limited_until - time_module.monotonic()
            if wait_for > 0 and self._stop.wait(wait_for):
                break

            def opened(ws: websocket.WebSocketApp) -> None:
                nonlocal delay
                with self._lock:
                    self.connected = True
                    self._socket = ws
                    instruments = list(self._instruments.values())
                # A handshake is not proof of a healthy session. Reset backoff
                # only after actual wanted market data arrives.
                self.last_error = None
                self.on_status("CONNECTED", None)
                if instruments:
                    ws.send(self._subscription(instruments))

            def message(_ws: websocket.WebSocketApp, data: object) -> None:
                self.last_message_at = time_module.monotonic()
                if isinstance(data, (bytes, bytearray)):
                    for tick in parse_market_packets(bytes(data)):
                        with self._lock:
                            wanted = tick.security_id in self._instruments
                        if wanted:
                            nonlocal delay
                            delay = 1.0
                            self.last_tick_at[tick.security_id] = time_module.monotonic()
                            self.last_tick_timestamp[tick.security_id] = tick.timestamp
                            self.on_tick(tick)

            def failed(_ws: websocket.WebSocketApp, error: object) -> None:
                nonlocal delay, rate_limited_until
                detail = str(error)
                self.last_error = detail
                self.on_status("ERROR", detail)
                if "429" in detail or "Too Many Requests" in detail:
                    delay = max(delay, 60.0)
                    rate_limited_until = max(rate_limited_until,
                                             time_module.monotonic() + delay)
                    LOG.warning("Dhan market WebSocket rate limited; pausing reconnects for %.0fs", delay)
                elif '401' in detail or '403' in detail or 'invalid token' in detail.lower():
                    rate_limited_until = max(rate_limited_until, time_module.monotonic() + 300)

            def closed(_ws: websocket.WebSocketApp, _code: object, reason: object) -> None:
                self.connected = False
                self.on_status("DISCONNECTED", str(reason) if reason else None)

            app = websocket.WebSocketApp(
                self.url, on_open=opened, on_message=message,
                on_error=failed, on_close=closed)
            with self._lock:
                self._socket = app
            try:
                app.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as exc:  # pragma: no cover - library/network boundary
                self.on_status("ERROR", str(exc))
            self.connected = False
            if self._stop.wait(delay):
                break
            delay = min(300.0, delay * 2)


class DhanOrderFeed:
    """Reconnecting JSON order-update feed used to trigger immediate reconciliation."""

    def __init__(self, client_id: str, access_token: str, url: str,
                 on_update: Callable[[dict[str, Any]], None]):
        self.client_id = client_id
        self.access_token = access_token
        self.url = url
        self.on_update = on_update
        self._stop = threading.Event()
        self._socket: websocket.WebSocketApp | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="dhan-order-feed", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._socket is not None:
            self._socket.close()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)

    def update_credentials(self, client_id: str, access_token: str) -> None:
        self.client_id = client_id
        self.access_token = access_token
        if self._socket is not None:
            self._socket.close()

    def _run(self) -> None:
        delay = 1.0
        while not self._stop.is_set():
            def opened(ws: websocket.WebSocketApp) -> None:
                nonlocal delay
                delay = 1.0
                ws.send(json.dumps({"LoginReq": {"MsgCode": 42,
                                                  "ClientId": self.client_id,
                                                  "Token": self.access_token},
                                    "UserType": "SELF"}))

            def message(_ws: websocket.WebSocketApp, raw: object) -> None:
                try:
                    value = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
                except (ValueError, TypeError):
                    return
                if isinstance(value, dict):
                    self.on_update(value)

            app = websocket.WebSocketApp(self.url, on_open=opened, on_message=message)
            self._socket = app
            try:
                app.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as exc:  # pragma: no cover - library/network boundary
                LOG.warning("order-update WebSocket failed: %s", exc)
            if self._stop.wait(delay):
                break
            delay = min(15.0, delay * 2)


@dataclass
class _MutableCandle:
    security_id: str
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    def frozen(self) -> Candle:
        return Candle(self.security_id, self.timestamp, self.open, self.high,
                      self.low, self.close, self.volume)


class IntervalCandleBuilder:
    """Build closed OHLC candles on an exchange-aligned interval."""

    def __init__(self, seconds: int = 60):
        if seconds <= 0 or 60 % seconds:
            raise ValueError("interval must be a positive divisor of 60 seconds")
        self.seconds = seconds
        self._buckets: dict[str, _MutableCandle] = {}
        self._last_cumulative_volume: dict[str, float] = {}

    def ingest(self, tick: Tick) -> list[Candle]:
        stamp = tick.timestamp.astimezone(IST)
        minute = stamp.replace(second=(stamp.second // self.seconds) * self.seconds,
                               microsecond=0)
        active = self._buckets.get(tick.security_id)
        if active is not None and minute < active.timestamp:
            return []
        delta = 0.0
        if tick.cumulative_volume is not None:
            previous = self._last_cumulative_volume.get(tick.security_id)
            if previous is not None and tick.cumulative_volume >= previous:
                delta = tick.cumulative_volume - previous
            self._last_cumulative_volume[tick.security_id] = tick.cumulative_volume
        current = self._buckets.get(tick.security_id)
        completed: list[Candle] = []
        if current is not None and minute < current.timestamp:
            # WebSocket packets can arrive out of order. Never let a late tick
            # replace or contaminate the active minute's OHLC candle.
            return completed
        if current is not None and minute > current.timestamp:
            completed.append(current.frozen())
            current = None
        if current is None or minute != current.timestamp:
            self._buckets[tick.security_id] = _MutableCandle(
                tick.security_id, minute, tick.price, tick.price, tick.price, tick.price, delta)
        else:
            current.high = max(current.high, tick.price)
            current.low = min(current.low, tick.price)
            current.close = tick.price
            current.volume += delta
        return completed

    def flush(self, now: datetime) -> list[Candle]:
        stamp = now.astimezone(IST)
        cutoff = stamp.replace(second=(stamp.second // self.seconds) * self.seconds,
                               microsecond=0)
        completed: list[Candle] = []
        for security_id, bucket in list(self._buckets.items()):
            if bucket.timestamp < cutoff:
                completed.append(bucket.frozen())
                del self._buckets[security_id]
        return completed

    def running(self, security_id: str) -> Candle | None:
        value = self._buckets.get(security_id)
        return None if value is None else value.frozen()


class MinuteCandleBuilder(IntervalCandleBuilder):
    def __init__(self):
        super().__init__(60)


class ThreeMinuteCandleAggregator:
    """Aggregates exchange-aligned 3-minute candles starting at 09:15 IST (09:15-18, 09:18-21, etc.)."""

    def __init__(self):
        self._bars: dict[str, list[Candle]] = {}

    def add_1m_candle(self, candle: Candle) -> Candle | None:
        sec_id = candle.security_id
        if sec_id not in self._bars:
            self._bars[sec_id] = []
        bars = self._bars[sec_id]
        if bars:
            previous = bars[-1].timestamp.astimezone(IST)
            current = candle.timestamp.astimezone(IST)
            if current <= previous:
                return None
            if (current - previous).total_seconds() != 60:
                # Do not manufacture a 3-minute OHLC candle across a feed gap.
                bars.clear()
        bars.append(candle)

        ts = candle.timestamp.astimezone(IST)
        total_minutes = (ts.hour * 60 + ts.minute) - (9 * 60 + 15)
        # Exchange 3M boundaries complete at 09:17 (closes 09:15-09:18), 09:20 (closes 09:18-09:21), etc.
        if total_minutes >= 0 and total_minutes % 3 == 2:
            bars = self._bars[sec_id]
            self._bars[sec_id] = []
            if len(bars) != 3:
                return None
            start_time = bars[0].timestamp
            return Candle(
                security_id=sec_id,
                timestamp=start_time,
                open=bars[0].open,
                high=max(c.high for c in bars),
                low=min(c.low for c in bars),
                close=bars[-1].close,
                volume=sum(c.volume for c in bars),
            )
        return None


def aggregate_1m_to_5m(candles: list[Candle]) -> list[Candle]:
    """Complete consecutive 5m groups aligned to the 09:15 exchange open."""
    return aggregate_1m_aligned(candles, 5)


def aggregate_1m_to_15m(candles: list[Candle]) -> list[Candle]:
    """Complete 15m groups aligned to 09:15 (09:15-09:30, ..., 15:15-15:30)."""
    return aggregate_1m_aligned(candles, 15)


def aggregate_1m_aligned(candles: list[Candle], minutes: int) -> list[Candle]:
    """Complete ``minutes`` groups aligned to the 09:15 open; a group missing any minute is dropped."""
    groups = {}
    for candle in candles:
        ts = candle.timestamp.astimezone(IST)
        offset = ts.hour * 60 + ts.minute - 555
        if offset < 0:
            continue
        start = ts.replace(second=0, microsecond=0) - timedelta(minutes=offset % minutes)
        groups.setdefault((candle.security_id, start), {})[ts] = candle
    result = []
    for (sid, start), group in groups.items():
        stamps = [start + timedelta(minutes=i) for i in range(minutes)]
        if not all(ts in group for ts in stamps):
            continue
        bars = [group[ts] for ts in stamps]
        result.append(Candle(sid, start, bars[0].open, max(c.high for c in bars),
                            min(c.low for c in bars), bars[-1].close,
                            sum(c.volume for c in bars)))
    return sorted(result, key=lambda c: c.timestamp)


def aggregate_1m_to_3m(candles: list[Candle]) -> list[Candle]:
    """Aggregate a sequence of 1-minute candles into completed 3-minute candles."""
    candles_by_sec: dict[str, list[Candle]] = {}
    for c in candles:
        candles_by_sec.setdefault(c.security_id, []).append(c)

    results: list[Candle] = []
    for sec_id, seq in candles_by_sec.items():
        agg = ThreeMinuteCandleAggregator()
        for c in sorted(seq, key=lambda x: x.timestamp):
            three_m = agg.add_1m_candle(c)
            if three_m is not None:
                results.append(three_m)
    return sorted(results, key=lambda x: x.timestamp)
