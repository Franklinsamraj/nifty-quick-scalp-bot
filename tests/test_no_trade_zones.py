"""Manual no-trade zones (4 Dec 2026): per-index price ranges where no strategy enters."""
import pytest

from quick_scalp_live.runner import TradingBot, _no_trade_zones_value
from test_fresh_ticks import _bot


def zoned(tmp_path, nifty=23900.0, sensex=None):
    bot = _bot(tmp_path)
    bot.latest_prices = {str(bot.settings.nifty_security_id): nifty}
    if sensex is not None:
        bot.latest_prices['51'] = sensex
    return bot


def test_entries_are_refused_inside_a_zone_edges_included(tmp_path):
    bot = zoned(tmp_path)
    assert bot._handle_control('set_no_trade_zones', {'zones': {'NIFTY': [[24000, 23755]]}})['ok']
    assert bot.check_can_enter('EXISTING', 'CALL') == (False, 'NO_TRADE_ZONE_NIFTY_23755-24000')
    for price, allowed in ((23755, False), (24000, False), (23754.95, True), (24000.05, True)):
        bot.latest_prices[str(bot.settings.nifty_security_id)] = price
        assert bot.check_can_enter('EXISTING', 'PUT')[0] is allowed, price


def test_each_index_has_its_own_zones(tmp_path):
    bot = zoned(tmp_path, nifty=23900, sensex=78200)
    bot._handle_control('set_no_trade_zones', {'zones': {'SENSEX': [[78000, 78400]]}})
    assert bot.check_can_enter('EXISTING', 'CALL') == (True, 'OK')            # Nifty has none
    assert bot._no_trade_zone_block('SENSEX_ST12_INDEX_CONSENSUS') == 'NO_TRADE_ZONE_SENSEX_78000-78400'
    assert bot._no_trade_zone_block('NIFTY_N230_INDEX_CONSENSUS') is None


def test_zones_survive_a_restart_and_can_be_cleared(tmp_path):
    bot = zoned(tmp_path)
    bot._handle_control('set_no_trade_zones', {'zones': {'NIFTY': [[23755, 24000], [24500, 24600]]}})
    saved = bot.store.load_runtime_settings('global', strategy_id='GLOBAL')['no_trade_zones']
    assert saved == {'NIFTY': [[23755.0, 24000.0], [24500.0, 24600.0]]}
    status = bot._no_trade_zones_status()['NIFTY']
    assert status['inside'] == [23755.0, 24000.0] and status['price'] == 23900
    bot._handle_control('set_no_trade_zones', {'zones': {'NIFTY': []}})
    assert bot.no_trade_zones == {} and bot.check_can_enter('EXISTING', 'CALL') == (True, 'OK')


def test_an_unknown_index_price_blocks_only_when_that_index_has_zones(tmp_path):
    bot = zoned(tmp_path)
    bot.latest_prices = {}
    assert bot.check_can_enter('EXISTING', 'CALL') == (True, 'OK')
    bot._handle_control('set_no_trade_zones', {'zones': {'NIFTY': [[23755, 24000]]}})
    assert bot.check_can_enter('EXISTING', 'CALL') == (False, 'NO_TRADE_ZONE_NIFTY_PRICE_UNKNOWN')


@pytest.mark.parametrize('bad', [{'BANKNIFTY': [[1, 2]]}, {'NIFTY': [[100, 100]]}, {'NIFTY': [[-5, 10]]},
                                 {'NIFTY': [[1]]}, {'NIFTY': [[1, 2]] * 6}, {'NIFTY': 'x'}])
def test_bad_zones_are_refused(tmp_path, bad):
    with pytest.raises(ValueError):
        _no_trade_zones_value(bad)
    bot = zoned(tmp_path)
    result = bot._handle_control('set_no_trade_zones', {'zones': bad})
    assert result['ok'] is False and result['status_code'] == 422
    assert getattr(bot, 'no_trade_zones', {}) == {}
