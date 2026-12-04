"""Black-Scholes implied volatility and delta for European stock options (NSE stock options are European).

Used to describe paper trades: the IV and delta at entry and exit, from the option premium, the
stock price, the strike and the time left to expiry. No API call; a few microseconds a trade.
Dividends are ignored and the risk-free rate is a constant, so treat the numbers as close
estimates, not the exchange's or the broker's figures.
"""
from __future__ import annotations

import math
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
RISK_FREE = 0.065                 # Indian T-bill yield, about 6.5 %
EXPIRY_CLOSE = time(15, 30)
MIN_YEARS = 1 / (365 * 24 * 4)    # 15 minutes: keeps expiry-day maths finite
IV_LOW, IV_HIGH = 0.005, 5.0      # 0.5 % to 500 % a year


def _ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def years_to_expiry(expiry: date | str | None, now: datetime) -> float | None:
    """Calendar years from ``now`` to 15:30 IST on the expiry day; None without an expiry."""
    if expiry is None or expiry == "":
        return None
    if isinstance(expiry, str):
        try:
            expiry = date.fromisoformat(expiry[:10])
        except ValueError:
            return None
    if isinstance(expiry, datetime):
        expiry = expiry.date()
    end = datetime.combine(expiry, EXPIRY_CLOSE, IST)
    seconds = (end - now.astimezone(IST)).total_seconds()
    if seconds < 0:
        return None
    return max(seconds / (365 * 24 * 3600), MIN_YEARS)


def bs_price(side: str, spot: float, strike: float, years: float, vol: float, rate: float = RISK_FREE) -> float:
    if vol <= 0 or years <= 0:
        intrinsic = spot - strike if side == "CE" else strike - spot
        return max(intrinsic, 0.0)
    sd = vol * math.sqrt(years)
    d1 = (math.log(spot / strike) + (rate + vol * vol / 2) * years) / sd
    d2 = d1 - sd
    disc = math.exp(-rate * years)
    if side == "CE":
        return spot * _ncdf(d1) - strike * disc * _ncdf(d2)
    return strike * disc * _ncdf(-d2) - spot * _ncdf(-d1)


def implied_vol(side: str, premium: float, spot: float, strike: float, years: float,
                rate: float = RISK_FREE) -> float | None:
    """Annual IV (0.25 = 25 %) that prices the option at ``premium``; None when no volatility fits
    (a premium below intrinsic value or above the price at 500 % volatility)."""
    if not all(isinstance(v, (int, float)) and math.isfinite(v) and v > 0 for v in (premium, spot, strike, years)):
        return None
    lo, hi = IV_LOW, IV_HIGH
    if not bs_price(side, spot, strike, years, lo, rate) <= premium <= bs_price(side, spot, strike, years, hi, rate):
        return None
    for _ in range(80):                       # bisection: price rises with volatility
        mid = (lo + hi) / 2
        if bs_price(side, spot, strike, years, mid, rate) < premium:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-5:
            break
    return (lo + hi) / 2


def delta(side: str, spot: float, strike: float, years: float, vol: float, rate: float = RISK_FREE) -> float:
    sd = vol * math.sqrt(years)
    d1 = (math.log(spot / strike) + (rate + vol * vol / 2) * years) / sd
    return _ncdf(d1) if side == "CE" else _ncdf(d1) - 1.0


def greeks(side: str, premium: float | None, spot: float | None, strike: float, expiry: date | str | None,
           now: datetime) -> dict[str, float | None]:
    """{"iv": % a year, "delta": -1..1, "dte": days to expiry} for a trade record; None where unknown."""
    years = years_to_expiry(expiry, now)
    out: dict[str, float | None] = {"iv": None, "delta": None,
                                    "dte": round(years * 365, 2) if years is not None else None}
    if years is None or premium is None or spot is None:
        return out
    vol = implied_vol(side, float(premium), float(spot), float(strike), years)
    if vol is None:
        return out
    out["iv"] = round(vol * 100, 2)
    out["delta"] = round(delta(side, float(spot), float(strike), years, vol), 3)
    return out
