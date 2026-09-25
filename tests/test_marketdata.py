from datetime import datetime
import struct
from zoneinfo import ZoneInfo

import pytest

from quick_scalp_live.marketdata import (MinuteCandleBuilder, parse_instrument_csv,
                                         parse_market_packets)
from quick_scalp_live.models import Tick


IST = ZoneInfo("Asia/Kolkata")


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


def test_detailed_instrument_master_resolves_live_lot_and_tick_size():
    text = "SECURITY_ID,DISPLAY_NAME,LOT_SIZE,TICK_SIZE\n123,NIFTY OPT,65,0.05\n"
    result = parse_instrument_csv(text, {"123"})
    assert result["123"] == {"symbol": "NIFTY OPT", "lot_size": 65,
                              "tick_size": 0.05}


def test_compact_instrument_master_normalizes_paise_tick_size():
    text = "SEM_SMST_SECURITY_ID,SEM_CUSTOM_SYMBOL,SEM_LOT_UNITS,SEM_TICK_SIZE\n123,NIFTY OPT,65,5\n"
    result = parse_instrument_csv(text, {"123"})
    assert result["123"]["tick_size"] == pytest.approx(0.05)
