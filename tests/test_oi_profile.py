"""OI profile shown beside open trades: levels, max pain, PCR, expected move and build-up (display only)."""
from datetime import date
from types import SimpleNamespace

import pytest

from quick_scalp_live import oi_profile
from quick_scalp_live.models import Instrument
from quick_scalp_live.runner import TradingBot


def leg(oi, prev_oi=None, ltp=None, prev_close=None, sid=None):
    out = {"oi": oi, "security_id": sid}
    if prev_oi is not None:
        out["previous_oi"] = prev_oi
    if ltp is not None:
        out["last_price"] = ltp
    if prev_close is not None:
        out["previous_close_price"] = prev_close
    return out


CHAIN = {
    "25700.000000": {"ce": leg(100, 90, 160, 150, 1), "pe": leg(900, 700, 20, 25, 2)},
    "25750.000000": {"ce": leg(200, 260, 120, 110, 3), "pe": leg(1200, 1000, 35, 40, 4)},   # PE writing: support
    "25800.000000": {"ce": leg(500, 400, 80, 85, 5), "pe": leg(600, 650, 60, 50, 6)},
    "25850.000000": {"ce": leg(1500, 1000, 50, 60, 7), "pe": leg(300, 320, 90, 80, 8)},     # CE writing: resistance
    "25900.000000": {"ce": leg(800, 900, 30, 28, 9), "pe": leg(100, 100, 130, 120, 10)},
}


def test_buildup_labels_follow_oi_and_price_change():
    assert oi_profile.buildup(10, 2) == "LB"
    assert oi_profile.buildup(10, -2) == "SB"
    assert oi_profile.buildup(-10, 2) == "SC"
    assert oi_profile.buildup(-10, -2) == "LU"
    assert oi_profile.buildup(0, 2) is None and oi_profile.buildup(None, 2) is None


def test_levels_below_and_above_spot():
    p = oi_profile.build(CHAIN, 25790, tracked={"6", "7"})
    assert p["atm"] == 25800
    assert p["support"] == {"strike": 25750, "oi": 1200, "chg": 200, "distance": -40}
    assert p["resistance"] == {"strike": 25850, "oi": 1500, "chg": 500, "distance": 60}
    assert p["fresh_support"]["strike"] == 25700 or p["fresh_support"]["strike"] == 25750   # both +200
    assert p["fresh_resistance"]["strike"] == 25850
    assert p["pcr"] == round(3100 / 3100, 2)
    assert p["expected_move"] == {"straddle": 140.0, "up": 25930.0, "down": 25650.0}
    assert p["tracked"]["6"]["buildup"] == "SC" and p["tracked"]["6"]["side"] == "PUT"      # OI down, price up
    assert p["tracked"]["7"]["buildup"] == "SB" and p["tracked"]["7"]["strike"] == 25850
    assert p["has_change"] is True


def test_max_pain_is_the_cheapest_strike_for_option_writers():
    # Buyers' payout: at 100 = 2000 + 500, at 200 = 1000 + 1000, at 300 = 2000 + 500.
    chain = {"100": {"ce": leg(10), "pe": leg(0)}, "200": {"ce": leg(5), "pe": leg(5)},
             "300": {"ce": leg(0), "pe": leg(10)}}
    assert oi_profile.build(chain, 200)["max_pain"] == 200
    assert oi_profile.max_pain([]) is None


def test_rows_are_a_window_around_atm():
    chain = {f"{k}": {"ce": leg(1), "pe": leg(1)} for k in range(100, 2100, 100)}
    p = oi_profile.build(chain, 1040, shown=2)
    assert [r["strike"] for r in p["rows"]] == [800, 900, 1000, 1100, 1200]


def test_without_previous_values_there_is_no_change_or_buildup():
    chain = {k: {"ce": {"oi": v["ce"]["oi"], "last_price": 10}, "pe": {"oi": v["pe"]["oi"], "last_price": 10}}
             for k, v in CHAIN.items()}
    p = oi_profile.build(chain, 25790)
    assert p["has_change"] is False and p["pcr_change"] is None and p["fresh_support"] is None
    assert all(r["ce"]["chg"] is None and r["ce"]["buildup"] is None for r in p["rows"])
    assert p["support"]["strike"] == 25750


@pytest.mark.parametrize("chain,spot", [({}, 25800), (CHAIN, None), (CHAIN, 0), ({"x": {}}, 25800)])
def test_unusable_input_gives_no_profile(chain, spot):
    assert oi_profile.build(chain, spot) is None


def test_runner_publishes_the_profile_from_the_greeks_chain(monkeypatch):
    expiry = date(2026, 12, 3)
    pe = Instrument('6', 'NSE_FNO', 'OPTIDX', 'PE', 25800, 'PUT', expiry, 65)
    calls = []

    class Rest:
        def fresh_option_chain(self, exp, index_id, segment):
            calls.append(index_id)
            return CHAIN

    class Now:
        def submit(self, fn):
            from concurrent.futures import Future
            future = Future(); future.set_result(fn()); return future

    clock = [1000.0]
    monkeypatch.setattr('quick_scalp_live.runner.time_module.monotonic', lambda: clock[0])
    bot = object.__new__(TradingBot)
    bot.credentials_ready, bot.operational_halted, bot.rest = True, False, Rest()
    bot._greeks_executor, bot._option_greeks, bot._greeks_future, bot._greeks_checked = Now(), {}, None, 0.0
    bot._subscribed_instruments = {'6': pe}
    bot.latest_prices = {'13': 25790.0}
    bot._refresh_option_greeks()
    bot._refresh_option_greeks()
    assert calls == ['13']                                     # no extra chain request
    [profile] = bot._oi_profiles_snapshot()
    assert profile["index_id"] == "13" and profile["expiry"] == "2026-12-03"
    assert profile["support"]["strike"] == 25750 and "6" in profile["tracked"] and "mono" not in profile
    clock[0] += 200
    assert bot._oi_profiles_snapshot() == []                  # stale profiles are not shown
