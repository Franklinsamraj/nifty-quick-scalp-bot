from datetime import datetime
import struct
from zoneinfo import ZoneInfo

import pytest

from quick_scalp_live.marketdata import (IntervalCandleBuilder, MinuteCandleBuilder, parse_instrument_csv,
                                         parse_market_packets)
from quick_scalp_live.models import Tick


IST = ZoneInfo("Asia/Kolkata")


def test_subscription_replacement_unsubscribes_only_unwanted_contracts():
    import json
    from types import SimpleNamespace
    from quick_scalp_live.marketdata import DhanMarketFeed
    from quick_scalp_live.models import Instrument
    sent = []
    feed = DhanMarketFeed('id', 'token', 'wss://example.invalid', lambda *args: None, lambda *args: None)
    feed.connected = True
    feed._socket = SimpleNamespace(send=sent.append)
    first, held, new = [Instrument(str(index), 'NSE_FNO', 'OPTIDX', str(index)) for index in (1, 2, 3)]
    feed.set_instruments(iter([first, held]))
    feed.replace_instruments([held, new])
    assert set(feed._instruments) == {'2', '3'}
    unsubscribe = [json.loads(payload) for payload in sent if json.loads(payload)['RequestCode'] == 18]
    assert unsubscribe[0]['InstrumentList'] == [{'ExchangeSegment': 'NSE_FNO', 'SecurityId': '1'}]


def test_best_bid_uses_fresh_depth_and_rejects_empty_or_stale(monkeypatch):
    from quick_scalp_live.marketdata import DhanRestClient, DhanApiError
    from quick_scalp_live.models import Instrument
    rest = DhanRestClient('id', 'token', 'https://example.invalid')
    row = {'last_trade_time': datetime.now(IST).strftime('%d/%m/%Y %H:%M:%S'),
           'depth': {'buy': [{'price': 100, 'quantity': 65},
                             {'price': 101, 'quantity': 65},
                             {'price': 102, 'quantity': 0}]}}
    requests = []
    def post(path, body):
        requests.append((path, body))
        return {'data': {'NSE_FNO': {'123': row}}}
    monkeypatch.setattr(rest, 'data_post', post)
    inst = Instrument('123', 'NSE_FNO', 'OPTIDX', 'CALL')
    assert rest.best_bid(inst) == 101
    assert requests == [('/marketfeed/quote', {'NSE_FNO': [123]})]
    row['last_trade_time'] = '01/01/1980 00:00:00'
    with pytest.raises(DhanApiError, match='Fresh best bid'):
        rest.best_bid(inst)


def quote_packet(security_id: int, price: float, epoch: int, volume: int) -> bytes:
    packet = bytearray(50)
    struct.pack_into("<BHBI", packet, 0, 4, 50, 1, security_id)
    struct.pack_into("<f", packet, 8, price)
    struct.pack_into("<H", packet, 12, 65)
    struct.pack_into("<I", packet, 14, epoch)
    struct.pack_into("<I", packet, 22, volume)
    return bytes(packet)


def test_quote_binary_layout_decodes_ltp_time_and_cumulative_volume():
    epoch = 1788752705
    ticks = parse_market_packets(quote_packet(12345, 101.25, epoch, 900))
    assert len(ticks) == 1
    assert ticks[0].security_id == "12345"
    assert ticks[0].price == pytest.approx(101.25)
    assert ticks[0].cumulative_volume == 900


def test_candle_builder_uses_delta_not_cumulative_volume():
    builder = MinuteCandleBuilder()
    at = datetime(2026, 9, 7, 9, 17, 5, tzinfo=IST)
    builder.ingest(Tick("1", at, 100, 1000))
    builder.ingest(Tick("1", at.replace(second=20), 102, 1065))
    done = builder.ingest(Tick("1", at.replace(minute=18), 101, 1100))
    assert len(done) == 1
    assert done[0].open == 100 and done[0].high == 102 and done[0].close == 102
    assert done[0].volume == 65


def test_thirty_second_builder_closes_exchange_aligned_bars():
    builder = IntervalCandleBuilder(30)
    at = datetime(2026, 9, 7, 9, 17, 5, tzinfo=IST)
    assert builder.ingest(Tick('1', at, 100, 1000)) == []
    assert builder.ingest(Tick('1', at.replace(second=29), 102, 1065)) == []
    done = builder.ingest(Tick('1', at.replace(second=30), 101, 1100))
    assert len(done) == 1
    assert done[0].timestamp.second == 0
    assert (done[0].open, done[0].high, done[0].close, done[0].volume) == (100, 102, 102, 65)
    done = builder.ingest(Tick('1', at.replace(minute=18, second=0), 99, 1150))
    assert len(done) == 1 and done[0].timestamp.second == 30


def test_detailed_instrument_master_resolves_live_lot_and_tick_size():
    text = "SECURITY_ID,DISPLAY_NAME,LOT_SIZE,TICK_SIZE\n123,NIFTY OPT,65,0.05\n"
    result = parse_instrument_csv(text, {"123"})
    assert result["123"] == {"symbol": "NIFTY OPT", "lot_size": 65,
                              "tick_size": 0.05}


def test_compact_instrument_master_normalizes_paise_tick_size():
    text = "SEM_SMST_SECURITY_ID,SEM_CUSTOM_SYMBOL,SEM_LOT_UNITS,SEM_TICK_SIZE\n123,NIFTY OPT,65,5\n"
    result = parse_instrument_csv(text, {"123"})
    assert result["123"]["tick_size"] == pytest.approx(0.05)


def test_option_chain_spacing_wait_does_not_hold_the_data_lock(monkeypatch):
    """A chain call waiting out its ~3 s spacing must not block candle fetches."""
    import threading
    import time
    from quick_scalp_live import marketdata
    from quick_scalp_live.marketdata import DhanRestClient

    client = DhanRestClient("id", "token", "https://example.invalid")
    calls = []
    monkeypatch.setattr(client, "request", lambda method, path, **kw: calls.append(path) or {"data": {}})
    client._last_option_call = time.monotonic()      # a chain call just happened
    started, release = threading.Event(), threading.Event()

    def sleep(seconds):                               # the spacing wait blocks until released
        started.set()
        release.wait(2)
    monkeypatch.setattr(marketdata.time_module, "sleep", sleep)
    chain = threading.Thread(target=client.data_post, args=("/optionchain", {}))
    chain.start()
    assert started.wait(2)
    free = client._data_lock.acquire(timeout=0.3)     # free while the chain call waits
    if free:
        client._data_lock.release()
    client._last_option_call = 0.0                    # let the waiting chain call go
    release.set()
    chain.join(2)
    assert free
    assert calls == ["/optionchain"]
