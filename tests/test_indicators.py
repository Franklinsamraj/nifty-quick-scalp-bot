from datetime import datetime, timedelta
import random

import pytest

from quick_scalp_live.indicators import calculate_supertrend, supertrend_series
from quick_scalp_live.models import Candle


def walk(count, seed):
    rng, price, start, out = random.Random(seed), 100.0, datetime(2026, 11, 17, 9, 15), []
    for i in range(count):
        close = max(1.0, price + rng.gauss(0, 1.5))
        out.append(Candle("1", start + timedelta(minutes=i), price, max(price, close) + rng.random(),
                          min(price, close) - rng.random(), close, 10))
        price = close
    return out


@pytest.mark.parametrize("period,multiplier", [(21, 1.0), (10, 1.0), (10, 2.0)])
def test_chart_series_matches_the_trading_supertrend_on_every_bar(period, multiplier):
    candles = walk(160, seed=period * 10 + int(multiplier))
    series = supertrend_series(candles, period, multiplier)
    assert len(series) == len(candles)
    for i in range(len(candles)):
        expected = calculate_supertrend(candles[:i + 1], period, multiplier)
        value, trend = series[i]
        if expected.supertrend is None:
            assert value is None and trend == "NEUTRAL"
        else:
            assert value == pytest.approx(expected.supertrend) and trend == expected.trend


def test_chart_series_is_empty_until_enough_bars():
    assert supertrend_series(walk(5, 1), 10, 1.0) == [(None, "NEUTRAL")] * 5
