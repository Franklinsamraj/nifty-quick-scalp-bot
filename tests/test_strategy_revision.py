from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from quick_scalp_live.entry_conditions import evaluate, reversal
from quick_scalp_live.marketdata import aggregate_1m_to_3m
from quick_scalp_live.models import Candle, EntrySignal, Tick
from quick_scalp_live.ma_worker import MaCrossoverWorker
from quick_scalp_live.workers import ExistingStrategyWorker, VwmaStrategyWorker
from test_trade_controls import make_worker, enter, tick, NOW

IST = ZoneInfo('Asia/Kolkata')
START = datetime(2026, 9, 24, 9, 15, tzinfo=IST)


def histories(side='CALL', count=72, index='13'):
    ids = {'INDEX': index, 'CALL': '1001', 'PUT': '1002'}
    one = {}
    for name, sec in ids.items():
        direction = 1 if name == side or (name == 'INDEX' and side == 'CALL') else -1
        # Every option entry bar is red, but its MA / VWMA trend can be UP.
        one[sec] = [Candle(sec, START + timedelta(minutes=i),
                           1000 + direction*i*2 + .2, 1000 + direction*i*2 + .4,
                           1000 + direction*i*2 - .4, 1000 + direction*i*2,
                           0 if name == 'INDEX' else 100) for i in range(count)]
    return ids, one, {sec: aggregate_1m_to_3m(bars) for sec, bars in one.items()}, START + timedelta(minutes=count)


@pytest.mark.parametrize('index', ['13', '51'])
@pytest.mark.parametrize('kind', ['VWMA', 'MA'])
@pytest.mark.parametrize('side', ['CALL', 'PUT'])
def test_eight_conditions_allow_red_entry_option_on_both_indices(index, kind, side):
    ids, one, three, now = histories(side, index=index)
    result = evaluate(one, three, ids, now, kind)
    assert result.valid
    assert result.counts[side] == 8
    assert result.entry_side == side
    assert one[ids[side]][-1].close < one[ids[side]][-1].open
    assert result.values['INDEX_ST_1M']['multiplier'] == 1
    assert result.values['INDEX_ST_3M']['multiplier'] == 2


@pytest.mark.parametrize('kind', ['VWMA', 'MA'])
def test_seven_arms_eighth_enters_and_six_disarms(kind, monkeypatch):
    ids, one, three, now = histories()
    monkeypatch.setattr('quick_scalp_live.entry_conditions.calculate_supertrend',
                        lambda bars, period, multiplier: SimpleNamespace(
                            supertrend=100, trend='DOWN' if multiplier == 2 else 'UP'))
    result = evaluate(one, three, ids, now, kind)
    assert result.counts['CALL'] == 7 and result.armed_side == 'CALL'
    assert result.entry_side is None
    monkeypatch.setattr('quick_scalp_live.entry_conditions.calculate_supertrend',
                        lambda *args: SimpleNamespace(supertrend=100, trend='UP'))
    assert evaluate(one, three, ids, now, kind).entry_side == 'CALL'
    monkeypatch.setattr('quick_scalp_live.entry_conditions.calculate_supertrend',
                        lambda *args: SimpleNamespace(supertrend=100, trend='DOWN'))
    assert evaluate(one, three, ids, now, kind).armed_side is None


@pytest.mark.parametrize('kind', ['VWMA', 'MA'])
@pytest.mark.parametrize('count', [72, 73, 74])
def test_each_minute_between_three_minute_closes_is_eligible(kind, count):
    ids, one, three, now = histories(count=count)
    assert evaluate(one, three, ids, now, kind).entry_side == 'CALL'


@pytest.mark.parametrize('kind', ['VWMA', 'MA'])
def test_stale_misaligned_and_incomplete_candles_block_entry(kind):
    ids, one, three, now = histories()
    assert not evaluate(one, three, ids, now + timedelta(minutes=2), kind).valid
    assert not evaluate(one, three, ids, now - timedelta(seconds=1), kind).valid
    three['1002'] = three['1002'][:-1]
    assert not evaluate(one, three, ids, now, kind).valid
    three['1002'] = aggregate_1m_to_3m(one['1002'])
    one['1002'] = one['1002'][:-1]
    assert not evaluate(one, three, ids, now, kind).valid


@pytest.mark.parametrize('side', ['CALL', 'PUT'])
def test_reversal_requires_index_against_position_and_opposite_green(side, monkeypatch):
    ids, one, _, now = histories(side)
    opposite = ids['PUT' if side == 'CALL' else 'CALL']
    against = 'DOWN' if side == 'CALL' else 'UP'
    def st(bars, period, multiplier):
        assert (period, multiplier) == (10, 1)
        return SimpleNamespace(trend=against if bars[0].security_id == ids['INDEX'] else 'UP')
    monkeypatch.setattr('quick_scalp_live.entry_conditions.calculate_supertrend', st)
    assert reversal(one, ids['INDEX'], opposite, side, now)['active']
    assert not reversal(one, ids['INDEX'], opposite, side, now + timedelta(minutes=2))['active']
    one[opposite] = one[opposite][:-1]
    assert not reversal(one, ids['INDEX'], opposite, side, now)['active']


@pytest.mark.parametrize('index', ['NIFTY', 'SENSEX'])
def test_s1_no_fixed_stop_and_partial_target_leaves_vwap_runner(tmp_path, monkeypatch, index):
    worker = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    worker.strategy_id = 'EXISTING' if index == 'NIFTY' else 'SENSEX_EXISTING'
    worker.update_trade_controls(dict(entry_lots=3, target_points=10 if index == 'NIFTY' else 20,
                                     trailing_mode='VWAP_1M', trailing_lots=1,
                                     partial_exit_lots=1, partial_target_points=5))
    enter(worker)
    pos = worker.position
    assert pos.hard_stop_price == 0 and pos.protective_order_id is None
    tick(worker, 80)
    assert worker.position is pos  # tick crossing is not a candle-close exit
    tick(worker, 105)
    assert pos.remaining_quantity == 2 * 65
    tick(worker, pos.target_price)
    assert pos.remaining_quantity == 65
    bar = Candle('1001', NOW, 100, 102, 80, 85, 100)
    worker.on_completed_candle(bar)
    assert worker.position is None


def test_s1_ignores_previous_entry_window_once_opening_bar_is_ready(tmp_path, monkeypatch):
    worker = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    worker.strategy.entry_start = datetime.strptime('10:00', '%H:%M').time()
    worker.strategy.entry_end = datetime.strptime('10:01', '%H:%M').time()
    for at in (NOW.replace(hour=9, minute=16), NOW.replace(hour=14, minute=30)):
        worker.strategy.legs['CALL'].pending = False
        assert worker.strategy.try_entry('CALL', at, 120, None) is not None


@pytest.mark.parametrize('cls', [VwmaStrategyWorker, MaCrossoverWorker])
def test_target_reentry_uses_next_option_tick_without_new_green_bar(cls, tmp_path, monkeypatch):
    worker = make_worker(cls, tmp_path, monkeypatch)
    ids, one, three, now = histories()
    worker.trading_date = now.date()
    if cls is VwmaStrategyWorker:
        worker.strategy.candles_1m, worker.strategy.candles_3m = one, three
    else:
        worker.candles = one
    allowed = lambda *args: (True, 'OK')
    worker._can_enter_callback = allowed
    worker.evaluate_entry(now, allowed)
    first = worker.position
    assert first is not None
    worker.on_tick(Tick('1001', now + timedelta(seconds=1), first.target_price))
    assert worker.position is None
    new_price = first.target_price + 1
    worker.on_tick(Tick('1001', now + timedelta(seconds=2), new_price))
    assert worker.position is not None
    assert worker.position.trade_id != first.trade_id
    assert worker.position.entry_price == new_price


@pytest.mark.parametrize('cls,mode', [(VwmaStrategyWorker, 'VWMA_3M'), (MaCrossoverWorker, 'SMA14_3M')])
def test_three_minute_close_trailing_sells_only_allocated_lots(cls, mode, tmp_path, monkeypatch):
    worker = make_worker(cls, tmp_path, monkeypatch)
    ids, one, three, now = histories('PUT')  # CALL option trending down
    worker.trading_date = now.date()
    if cls is VwmaStrategyWorker:
        worker.strategy.candles_1m, worker.strategy.candles_3m = one, three
    else:
        worker.candles = one
    worker.update_trade_controls(dict(entry_lots=3, trailing_mode=mode, trailing_lots=1))
    if cls is VwmaStrategyWorker:
        worker.enter('CALL', one['1001'][-1].close, now - timedelta(minutes=4))
    else:
        worker.enter('CALL', now - timedelta(minutes=4))
    pos = worker.position
    worker.plan_candle(one['1001'][-1], now)
    assert pos.remaining_quantity == 2 * 65
    worker.plan_candle(one['1001'][-1], now)
    assert pos.remaining_quantity == 2 * 65
    assert pos.exit_plan['trail_remaining'] == 0


@pytest.mark.parametrize('cls', [VwmaStrategyWorker, MaCrossoverWorker])
def test_reversal_trailing_and_position_warning_use_same_signal(cls, tmp_path, monkeypatch):
    worker = make_worker(cls, tmp_path, monkeypatch)
    ids, one, three, now = histories()
    worker.trading_date = now.date()
    if cls is VwmaStrategyWorker:
        worker.strategy.candles_1m, worker.strategy.candles_3m = one, three
        worker.enter('CALL', 100, now - timedelta(minutes=1))
    else:
        worker.candles = one
        worker.enter('CALL', now - timedelta(minutes=1))
    worker.configure_trailing('ST_REVERSAL_1M', 1)
    monkeypatch.setattr('quick_scalp_live.entry_conditions.calculate_supertrend',
                        lambda bars, *args: SimpleNamespace(
                            trend='DOWN' if bars[0].security_id == '13' else 'UP'))
    assert worker.reversal_status(now)['active']
    worker.plan_candle(one['1002'][-1], now)
    assert worker.position is None


def test_removed_features_have_no_routes():
    from fastapi.testclient import TestClient
    from quick_scalp_live.dashboard import DashboardServer
    client = TestClient(DashboardServer('127.0.0.1', 8787, '', '', lambda: {}, lambda *args: {}).app)
    for route in ('/replay', '/strategies/strategy-5/status', '/strategies/new-ma-crossover/status'):
        assert client.get(route).status_code == 404
    assert client.post('/strategies/sensex/s4/mode', json={'mode': 'paper'},
                       headers={'X-Requested-With': 'quick-scalp-dashboard'}).status_code == 404

def test_retired_position_guard_keeps_history_and_ignores_closed_latest_day(tmp_path, monkeypatch):
    worker = make_worker(MaCrossoverWorker, tmp_path, monkeypatch)
    enter(worker)
    store = worker.store
    def save(day, mode, position):
        store.save_day(day, mode, strategy_id="NIFTY_NEW_MA_CROSSOVER",
                       used_sides=set(), realized_pnl=0, day_locked=False, position=position)
    save(NOW.date(), "paper", worker.position)
    assert store.retired_live_positions() == []
    save(NOW.date(), "live", worker.position)
    assert store.retired_live_positions() == ["NIFTY_NEW_MA_CROSSOVER"]
    save((NOW + timedelta(days=1)).date(), "live", None)
    assert store.retired_live_positions() == []
    assert store.load_day(NOW.date(), "live", "NIFTY_NEW_MA_CROSSOVER")["position"] is not None

def test_bot_constructs_exactly_six_workers_with_index_target_defaults(tmp_path, monkeypatch):
    from dataclasses import replace
    from pathlib import Path
    from quick_scalp_live.config import load_settings
    from quick_scalp_live.runner import TradingBot
    monkeypatch.setattr("quick_scalp_live.config.load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setenv("DHAN_CLIENT_ID", "1111111111")
    monkeypatch.setenv("DHAN_ACCESS_TOKEN", "test-token")
    monkeypatch.setenv("DASHBOARD_USERNAME", "operator")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "test-password-long-enough")
    for key in ("TRADING_LOTS", "VWMA_ENTRY_LOTS", "VWMA_EXIT_LOTS",
                "MA_CROSSOVER_ENTRY_LOTS", "MA_CROSSOVER_EXIT_LOTS"):
        monkeypatch.delenv(key, raising=False)
    settings = load_settings(Path(__file__).resolve().parents[1] / "config.yaml", mode="paper")
    settings = replace(settings, state_database=tmp_path / "constructor.sqlite3",
                       telegram_bot_token="", telegram_chat_id="")
    bot = TradingBot(settings)
    workers = (bot.existing_worker, bot.vwma_worker, bot.ma_worker, *bot.sensex_workers)
    assert len(workers) == 6
    assert [w.trade_controls()["entry_lots"] for w in workers] == [1] * 6
    assert [w.trade_controls()["target_points"] for w in workers] == [10] * 3 + [20] * 3
    assert not hasattr(bot, "new_ma_worker") and not hasattr(bot, "strategy_5_worker")
    snapshot = bot.status()
    assert snapshot["sensex_ma_crossover_strategy"]["strategy_id"] == "SENSEX_MA_CROSSOVER"
