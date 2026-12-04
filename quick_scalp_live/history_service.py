"""Shared incremental candle refreshes; readers never wait for HTTP."""
from collections import OrderedDict
from dataclasses import dataclass
from datetime import timedelta
from threading import Condition, Thread
import time

FAST_RETRY_WINDOW_SECONDS = 10   # seconds after a minute close with 1 s retries for that minute


@dataclass(frozen=True)
class HistorySnapshot:
    bars: tuple
    start: object
    checked_until: object


class CandleHistoryService:
    def __init__(self, fetch, *, max_instruments=128, max_bars=6000, clock=time.monotonic):
        self.fetch = fetch
        self.max_instruments, self.max_bars = max_instruments, max_bars
        self.clock = clock
        self._condition = Condition()
        self._snapshots = OrderedDict()
        self._pending = OrderedDict()
        self._inflight = set()
        self._last_attempt = {}
        self._errors = {}
        self._stopped = False
        self._thread = None
        self._auth_blocked = False
        self.fetches = 0

    @staticmethod
    def key(instrument):
        return instrument.exchange_segment, instrument.security_id, instrument.instrument_type

    def start(self):
        with self._condition:
            self._auth_blocked = False
            if self._thread and self._thread.is_alive():
                return
            self._stopped = False
            self._thread = Thread(target=self._run, name='finalized-candles', daemon=True)
            self._thread.start()

    def stop(self):
        with self._condition:
            self._stopped = True
            self._condition.notify_all()
        if self._thread:
            self._thread.join(timeout=2)

    def seed(self, instrument, bars, start, end):
        key = self.key(instrument)
        with self._condition:
            old = self._snapshots.get(key)
            merged = {bar.timestamp: bar for bar in old.bars} if old else {}
            merged.update((bar.timestamp, bar) for bar in bars)
            ordered = tuple(sorted(merged.values(), key=lambda bar: bar.timestamp)[-self.max_bars:])
            self._snapshots[key] = HistorySnapshot(
                ordered, min(start, old.start) if old else start,
                max(end, old.checked_until) if old else end)
            self._snapshots.move_to_end(key)
            while len(self._snapshots) > self.max_instruments:
                evicted, _ = self._snapshots.popitem(last=False)
                self._errors.pop(evicted, None)
                self._last_attempt.pop(evicted, None)

    def read(self, instrument, start, end, *, require_current=False):
        from .marketdata import DhanApiError
        key = self.key(instrument)
        minute = end.replace(second=0, microsecond=0)
        with self._condition:
            snapshot = self._snapshots.get(key)
            covered = snapshot is not None and snapshot.start <= start
            current = covered and snapshot.checked_until >= minute
            latest_complete = minute - timedelta(minutes=1)
            missing_latest = not snapshot or not snapshot.bars or snapshot.bars[-1].timestamp < latest_complete
            due = not current or missing_latest
            # Just after a minute closes, retry every second until Dhan publishes
            # that minute (it lands a moment after the close); otherwise every 3 s.
            # The fast retry is limited to the first seconds so an illiquid
            # contract with no trade in the last minute is not polled all minute.
            retry = 1 if missing_latest and end.second < FAST_RETRY_WINDOW_SECONDS else 3
            if not self._stopped and not self._auth_blocked and due and key not in self._inflight and self.clock() - self._last_attempt.get(key, float('-inf')) >= retry:
                previous = self._pending.get(key)
                self._pending[key] = (instrument, min(start, previous[1]) if previous else start, end)
                self._condition.notify()
            if not covered or (require_current and not current):
                raise DhanApiError('Finalized candles are refreshing in background')
            self._snapshots.move_to_end(key)
            return [bar for bar in snapshot.bars if start <= bar.timestamp < minute]

    def refresh_one(self):
        """Process one deduplicated request; also useful for deterministic tests."""
        with self._condition:
            if not self._pending:
                return False
            key, (instrument, start, end) = self._pending.popitem(last=False)
            self._inflight.add(key)
            self._last_attempt[key] = self.clock()
            old = self._snapshots.get(key)
        fetch_start = start
        if old and old.start <= start and old.bars:
            fetch_start = max(start, old.bars[-1].timestamp - timedelta(minutes=2))
        try:
            bars = self.fetch(instrument, fetch_start, end)
            self.seed(instrument, bars, start, end)
            with self._condition:
                self.fetches += 1
                self._errors.pop(key, None)
        except Exception as exc:
            with self._condition:
                self._errors[key] = str(exc)
                if '401' in str(exc) or '403' in str(exc):
                    self._auth_blocked = True
                    self._pending.clear()
        finally:
            with self._condition:
                self._inflight.discard(key)
        return True

    def _run(self):
        while True:
            with self._condition:
                if self._stopped:
                    return
                if not self._pending:
                    self._condition.wait(timeout=1)
                    continue
            self.refresh_one()

    def retain(self, instruments):
        keys = {self.key(instrument) for instrument in instruments}
        with self._condition:
            for mapping in (self._snapshots, self._pending, self._last_attempt, self._errors):
                for key in list(mapping):
                    if key not in keys and key not in self._inflight:
                        mapping.pop(key, None)

    def status(self):
        with self._condition:
            return dict(instruments=len(self._snapshots), pending=len(self._pending),
                        inflight=len(self._inflight), fetches=self.fetches,
                        authentication_blocked=self._auth_blocked,
                        errors={str(key): value for key, value in self._errors.items()})
