from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from quick_scalp_live.models import Position
from quick_scalp_live.models import Tick
from quick_scalp_live.trade_controls import TradeControls


@pytest.mark.parametrize('strategy_id', ['NIFTY_VWMA', 'SENSEX_VWMA',
    'NIFTY_MA_CROSSOVER', 'SENSEX_MA_CROSSOVER', 'NIFTY_SUPERTREND', 'SENSEX_SUPERTREND'])
@pytest.mark.parametrize('target_points,sl_points', [(10, 5), (10, 20), (20, 20), (30, 10)])
def test_retrace_exit_threshold_all_non_quick_scalp(strategy_id, target_points, sl_points):
    worker = TradeControls()
    worker.strategy_id = strategy_id
    now = datetime(2026, 10, 5, 10, tzinfo=ZoneInfo('Asia/Kolkata'))
    worker.position = Position('TEST', 'CALL', '1001', 'CALL', 25000,
        65, 1, 100, 100 + target_points, 100 - sl_points, .05, now)
    exits = []
    worker._plan_close = lambda *args: exits.append(args)
    # No exit-plan snapshot: the safety rule also protects restored legacy trades.
    worker.plan_tick(Tick('1001', now, 109))
    limit = 1.5 * sl_points
    worker.plan_tick(Tick('1001', now, 109 - limit + .05))
    assert not exits
    worker.plan_tick(Tick('other', now, 1))
    assert not exits
    worker.plan_tick(Tick('1001', now, 109 - limit))
    assert exits[0][0] == f'Retrace Safety Exit ({limit:g} points)'


@pytest.mark.parametrize('strategy_id', ['EXISTING', 'SENSEX_EXISTING'])
def test_quick_scalp_excluded_from_retrace_exit(strategy_id):
    worker = TradeControls()
    worker.strategy_id = strategy_id
    now = datetime(2026, 10, 5, 10, tzinfo=ZoneInfo('Asia/Kolkata'))
    worker.position = Position('TEST', 'CALL', '1001', 'CALL', 25000,
        65, 1, 100, 110, 1, .05, now)
    worker._plan_close = lambda *args: pytest.fail('Quick Scalp must be excluded')
    assert worker.plan_tick(Tick('1001', now, 80)) is False


def test_position_exit_plan_uses_configured_retrace_multiplier():
    worker = TradeControls()
    worker.strategy_id = 'NIFTY_VWMA'
    now = datetime(2026, 10, 5, 10, tzinfo=ZoneInfo('Asia/Kolkata'))
    worker.position = Position('TEST', 'CALL', '1001', 'CALL', 25000,
        65, 1, 100, 110, 90, .05, now,
        exit_plan={'retrace_multiplier': 1.25, 'retrace_sl_points': 10})
    exits = []
    worker._plan_close = lambda *args: exits.append(args)
    worker.position.record_price(120)
    worker.plan_tick(Tick('1001', now, 107.5))
    assert exits[0][0] == 'Retrace Safety Exit (12.5 points)'


def test_position_tracks_high_water_mark_and_retrace_after_entry():
    position = Position(
        trade_id="TRACK-1", side="CALL", security_id="1001", symbol="NIFTY CALL",
        strike=25000, quantity=65, lots=1, entry_price=100.0,
        target_price=110.0, hard_stop_price=90.0, tick_size=0.05,
        opened_at=datetime(2026, 9, 30, 9, 30, tzinfo=ZoneInfo("Asia/Kolkata")),
    )

    position.record_price(109.9)
    position.record_price(104.0)

    assert position.highest_price == 109.9
    assert position.last_price == 104.0
    assert position.retrace_from_high == pytest.approx(5.9)
    assert Position.from_dict(position.to_dict()).highest_price == 109.9
