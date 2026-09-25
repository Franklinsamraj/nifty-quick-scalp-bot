from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from quick_scalp_live.ma_crossover_strategy import (conditions, ema_hlc3, initial_stop,
                                                     ratchet_stop, sma_hlc3, values)
from quick_scalp_live.ma_worker import MaCrossoverWorker
from quick_scalp_live.models import Candle, Instrument

IST = ZoneInfo("Asia/Kolkata")


def candle(i, open_, close):
    return Candle("x", datetime(2026, 9, 10, 9, 15 + i, tzinfo=IST), open_, max(open_, close) + 1,
                  min(open_, close) - 1, close, 1)


def test_hlc3_mas_require_full_windows_and_trailing_never_relaxes():
    candles = [candle(i, 100 + i, 101 + i) for i in range(20)]
    assert sma_hlc3(candles[:8]) is None
    assert ema_hlc3(candles[:19]) is None
    assert sma_hlc3(candles) is not None
    assert ema_hlc3(candles) is not None
    assert initial_stop(100, 101) is None
    assert initial_stop(100, 95) == 95
    assert ratchet_stop(98, 97) == 98
    assert ratchet_stop(98, 99) == 99


def test_entry_trend_uses_a_14_period_slow_sma():
    candles = [candle(i, 100 + i, 101 + i) for i in range(14)]
    assert values(candles[:13]).sma20 is None
    assert values(candles).sma20 is not None


# Multi-timeframe entry, colors, freshness and re-entry are exercised with
# complete exchange-aligned histories in test_strategy_revision.py.
