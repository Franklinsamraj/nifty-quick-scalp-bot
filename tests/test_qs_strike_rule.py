"""Quick Scalp strike rule (4 Dec 2026): ITM+1 (original) or ATM +/- offsets, from the 09:15 close.

The 09:15 candle closes at 09:16:00, so "ATM at 09:16" is the ATM of the 09:15 close.
"""
import pytest

from quick_scalp_live.deployment_names import auto_name
from quick_scalp_live.strategy import itm_plus_one_strikes, quick_scalp_strikes
from test_qs_strike_range import OPEN, fake_rest, range_worker, strikes


@pytest.mark.parametrize("spot, rule, call, put, expected", [
    (25110, "ITM+1", 0, 0, (25050, 25200)),          # the original rule, unchanged
    (25110, "ATM", 0, 0, (25100, 25100)),
    (25110, "ATM", 1, 1, (25050, 25150)),            # one strike ITM each side
    (25110, "ATM", -1, -2, (25150, 25000)),          # CE one OTM, PE two OTM
    (25125, "ATM", 0, 0, (25150, 25150)),            # exactly between strikes rounds up
])
def test_strikes_from_the_0915_close(spot, rule, call, put, expected):
    assert quick_scalp_strikes(spot, 50, rule, call, put) == expected


def test_itm_plus_one_is_the_default(tmp_path):
    w = range_worker(tmp_path, strike_premium_min=0, strike_premium_max=0)
    assert w.trade_controls()["strike_rule"] == "ITM+1"
    w.prepare(OPEN.replace(minute=16, second=1), fake_rest({}, []), OPEN)
    assert strikes(w) == itm_plus_one_strikes(25110, 50) == (25050, 25200)
    assert w.status({})["strike_rule"] == "ITM+1"


def test_atm_with_offsets_picks_those_strikes_at_prepare(tmp_path):
    w = range_worker(tmp_path, strike_premium_min=0, strike_premium_max=0,
                     strike_rule="ATM", call_strike_offset=1, put_strike_offset=0)
    w.prepare(OPEN.replace(minute=16, second=1), fake_rest({}, []), OPEN)
    assert strikes(w) == (25050, 25100)                   # 25110 close: ATM 25100, CE ITM1
    assert w.status({})["strike_rule"] == "ATM CE +1 / PE +0"


@pytest.mark.parametrize("values, error", [
    ({"strike_rule": "OTM"}, "ITM\+1 or ATM"),
    ({"strike_rule": "ATM", "call_strike_offset": 11}, "CE strike offset"),
])
def test_strike_rule_is_validated(tmp_path, values, error):
    w = range_worker(tmp_path, strike_premium_min=0, strike_premium_max=0)
    with pytest.raises(ValueError, match=error):
        w.update_trade_controls(values)


def test_strike_rule_shows_in_the_name():
    base = {"entry_lots": 1, "target_points": 10, "sl_points": 20, "trailing_mode": "VWAP_1M"}
    assert "ATM" not in auto_name("QS_NIFTY", base)
    assert "· ATM ·" in auto_name("QS_NIFTY", {**base, "strike_rule": "ATM"})
    assert "ITM1" in auto_name("QS_NIFTY", {**base, "strike_rule": "ATM", "call_strike_offset": 1,
                                            "put_strike_offset": 1})
