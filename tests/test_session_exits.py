import pytest

from quick_scalp_live.models import Tick
from quick_scalp_live.session_exits import late_session, option_pair_exit, LATE_EXIT_RULE
from quick_scalp_live.workers import ExistingStrategyWorker, VwmaStrategyWorker
from quick_scalp_live.ma_worker import MaCrossoverWorker
from quick_scalp_live.nifty_st_worker import NiftyStWorker
from quick_scalp_live.sensex_st_worker import SensexStWorker
from quick_scalp_live.nifty_st_arm_worker import NiftyStArmWorker
from test_trade_controls import make_worker, enter, NOW
from test_manual_positions import manager

AFTER_1515 = NOW.replace(hour=15, minute=16)


def test_1515_handover_is_disabled():
    assert not late_session(AFTER_1515)
    assert option_pair_exit({}, 'held', 'opposite', AFTER_1515) is None


@pytest.mark.parametrize('cls', [ExistingStrategyWorker, VwmaStrategyWorker,
    MaCrossoverWorker, NiftyStWorker, SensexStWorker, NiftyStArmWorker])
def test_worker_families_do_not_switch_to_1515_exit(tmp_path, monkeypatch, cls):
    worker = make_worker(cls, tmp_path, monkeypatch)
    enter(worker)
    position = worker.position

    assert not worker.late_session_exit(AFTER_1515)
    assert worker.position is position
    assert position.exit_plan.get('session_exit_rule') != LATE_EXIT_RULE


def test_normal_hard_stop_remains_active_after_1515(tmp_path, monkeypatch):
    worker = make_worker(NiftyStWorker, tmp_path, monkeypatch)
    enter(worker)
    position = worker.position
    position.hard_stop_price = 90

    worker.plan_tick(Tick(position.security_id, AFTER_1515, 89))

    assert worker.position is None


def test_manual_position_does_not_switch_at_1515(tmp_path, monkeypatch):
    monkeypatch.setattr('quick_scalp_live.manual_positions.late_session', late_session)
    manual, _, _ = manager(tmp_path)
    record = next(iter(manual.records.values()))
    original_mode = record['position']['exit_plan']['trailing_mode']
    original_lots = record['position']['exit_plan']['trailing_lots']

    manual._prepare_session_exit(record, AFTER_1515)

    assert record['position']['exit_plan']['trailing_mode'] == original_mode
    assert record['position']['exit_plan']['trailing_lots'] == original_lots
