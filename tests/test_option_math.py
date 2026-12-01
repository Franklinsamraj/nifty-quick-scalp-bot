"""Black-Scholes IV and delta used to describe screener paper trades."""
from datetime import datetime

import pytest

from quick_scalp_live.option_math import IST, bs_price, delta, greeks, implied_vol, years_to_expiry


@pytest.mark.parametrize("side,strike,vol", [("CE", 1000, 0.3), ("PE", 1020, 0.45), ("CE", 950, 0.8), ("PE", 980, 0.2)])
def test_implied_vol_recovers_the_volatility_that_priced_the_option(side, strike, vol):
    years = 20 / 365
    premium = bs_price(side, 1000.0, strike, years, vol)
    assert implied_vol(side, premium, 1000.0, strike, years) == pytest.approx(vol, abs=1e-4)


def test_delta_signs_and_atm_level():
    years = 30 / 365
    assert 0.5 < delta("CE", 1000, 1000, years, 0.3) < 0.56
    assert -0.5 < delta("PE", 1000, 1000, years, 0.3) < -0.44
    assert delta("CE", 1000, 900, years, 0.3) > 0.9


def test_no_iv_below_intrinsic_or_without_expiry():
    now = datetime(2026, 11, 23, 10, 0, tzinfo=IST)
    assert implied_vol("CE", 40.0, 1050.0, 1000.0, 10 / 365) is None          # below intrinsic 50
    assert greeks("CE", 30.0, 1000.0, 1000.0, None, now) == {"iv": None, "delta": None, "dte": None}
    assert years_to_expiry("2026-11-20", now) is None                          # already expired
    g = greeks("PE", 60.75, 1395.0, 1400.0, "2026-12-29", now)
    assert 20 < g["iv"] < 60 and -0.6 < g["delta"] < -0.4 and g["dte"] == pytest.approx(36.23, abs=0.01)
