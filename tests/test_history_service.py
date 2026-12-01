from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from threading import Event

import pytest

from quick_scalp_live.history_service import CandleHistoryService
from quick_scalp_live.marketdata import DhanApiError
from quick_scalp_live.models import Candle, Instrument

NOW = datetime(2026, 11, 6, 11, 0, 3, tzinfo=ZoneInfo('Asia/Kolkata'))
INST = Instrument('13', 'IDX_I', 'INDEX', 'NIFTY')


def bar(stamp, price=100):
    return Candle('13', stamp, price, price, price, price, 0)


def test_history_read_is_nonblocking_and_deduplicates_consumers():
    calls = []
    service = CandleHistoryService(lambda *args: calls.append(args) or [bar(NOW - timedelta(minutes=1))])
    start = NOW - timedelta(days=7)
    for _ in range(10):
        with pytest.raises(DhanApiError, match='background'):
            service.read(INST, start, NOW)
    assert calls == [] and service.status()['pending'] == 1
    assert service.refresh_one()
    assert len(service.read(INST, start, NOW)) == 1
    assert len(calls) == 1


def test_incremental_refresh_keeps_warmup_and_corrects_overlap():
    now = [0]
    calls = []
    start = NOW - timedelta(days=7)
    old = NOW.replace(second=0) - timedelta(minutes=1)
    service = CandleHistoryService(lambda inst, a, b: calls.append((a, b)) or [bar(old, 105), bar(old + timedelta(minutes=1), 110)], clock=lambda: now[0])
    service.seed(INST, [bar(start), bar(old)], start, NOW)
    later = NOW + timedelta(minutes=1)
    with pytest.raises(DhanApiError):
        service.read(INST, start, later, require_current=True)
    service.refresh_one()
    result = service.read(INST, start, later, require_current=True)
    assert calls[0][0] == old - timedelta(minutes=2)
    assert result[0].timestamp == start
    assert next(row for row in result if row.timestamp == old).close == 105
    assert result[-1].close == 110


def test_history_failures_do_not_replace_last_good_snapshot():
    service = CandleHistoryService(lambda *args: (_ for _ in ()).throw(RuntimeError('timeout')))
    start = NOW - timedelta(days=7)
    service.seed(INST, [bar(NOW.replace(second=0) - timedelta(minutes=1))], start, NOW)
    service.read(INST, start, NOW + timedelta(minutes=1))
    service.refresh_one()
    assert service.status()['errors']
    assert len(service.read(INST, start, NOW)) == 1


def test_halted_history_service_never_queues_network_work():
    service = CandleHistoryService(lambda *args: pytest.fail('Halt must not fetch'))
    service.stop()
    with pytest.raises(DhanApiError):
        service.read(INST, NOW - timedelta(days=7), NOW)
    assert service.status()['pending'] == 0


def test_slow_history_request_does_not_block_snapshot_readers():
    started, release = Event(), Event()
    def fetch(*args):
        started.set()
        release.wait(timeout=3)
        return []
    service = CandleHistoryService(fetch)
    start = NOW - timedelta(days=7)
    service.seed(INST, [bar(NOW.replace(second=0) - timedelta(minutes=1))], start, NOW)
    service.start()
    try:
        service.read(INST, start, NOW + timedelta(minutes=1))
        assert started.wait(timeout=1)
        for _ in range(100):
            assert len(service.read(INST, start, NOW)) == 1
        assert service.status()['inflight'] == 1
    finally:
        release.set()
        service.stop()


def test_missing_closed_minute_is_retried_every_second_just_after_the_close():
    clock = [0.0]
    published = []                                   # Dhan publishes the 10:59 bar late
    service = CandleHistoryService(lambda *args: list(published), clock=lambda: clock[0])
    start = NOW - timedelta(days=7)
    service.seed(INST, [bar(NOW.replace(second=0) - timedelta(minutes=2))], start, NOW)
    service.read(INST, start, NOW)                   # 11:00:03, the 10:59 bar is missing
    assert service.refresh_one() and service.fetches == 1
    clock[0] = 1.0
    published.append(bar(NOW.replace(second=0) - timedelta(minutes=1)))
    service.read(INST, start, NOW + timedelta(seconds=1))
    assert service.refresh_one()                      # retried after 1 s, not 3 s
    assert service.read(INST, start, NOW + timedelta(seconds=1))[-1].timestamp == NOW.replace(second=0) - timedelta(minutes=1)


def test_missing_minute_late_in_the_minute_keeps_the_3_second_retry():
    clock = [0.0]
    service = CandleHistoryService(lambda *args: [], clock=lambda: clock[0])
    start = NOW - timedelta(days=7)
    late = NOW.replace(second=40)                    # illiquid contract: no trade last minute
    service.seed(INST, [bar(NOW.replace(second=0) - timedelta(minutes=5))], start, late)
    service.read(INST, start, late)
    assert service.refresh_one()
    clock[0] = 1.5
    service.read(INST, start, late + timedelta(seconds=1))
    assert not service.refresh_one()
    clock[0] = 3.0
    service.read(INST, start, late + timedelta(seconds=3))
    assert service.refresh_one()
