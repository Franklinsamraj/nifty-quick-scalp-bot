"""Entries and profit-taking exits act only on fresh ticks; prepare never holds the trading thread for long.

On 26 Nov 2026 (Sensex expiry) the 09:16 prepare held the trading thread ~13 s. Queued ticks then
showed the Sensex PUT above its trigger and target while the market was ~33 points lower: the bot
bought at 333.45 and sold 0.2 s later as "Fixed Target Hit" at 334.95 against a 368.45 target.
"""
import pytest

from quick_scalp_live import runner, tick_age
from quick_scalp_live.broker import PaperBroker
from quick_scalp_live.marketdata import DhanApiError
from quick_scalp_live.runner import TradingBot
from quick_scalp_live.store import StateStore
from quick_scalp_live.telegram import TelegramBot
from quick_scalp_live.workers import ExistingStrategyWorker, VwmaStrategyWorker
from test_dual_workers import make_test_settings
from test_exit_ladder import n2_tick
from test_nifty_st import setup_worker
from test_prepare_retry import NOW, prepare_bot
from test_trade_controls import NOW as QS_NOW, enter, make_worker, tick


@pytest.fixture(autouse=True)
def fresh():
    tick_age.set_age(0.0)
    yield
    tick_age.set_age(0.0)


def test_tick_age():
    tick_age.set_age(1.9)
    assert not tick_age.stale()
    tick_age.set_age(2.1)
    assert tick_age.stale() and tick_age.age() == 2.1
    tick_age.set_age(-3)
    assert tick_age.age() == 0.0


def _bot(tmp_path):
    settings = make_test_settings(tmp_path)
    bot = object.__new__(TradingBot)
    bot.settings = settings
    bot.store = StateStore(settings.state_database)
    bot.broker = PaperBroker()
    bot.telegram = TelegramBot("", "", lambda: {}, lambda a, p: {})
    bot.existing_worker = ExistingStrategyWorker(settings, bot.store, bot.broker, bot.telegram)
    bot.ma_worker = VwmaStrategyWorker(settings, bot.store, bot.broker, bot.telegram)
    return bot


def test_entries_need_a_tick_under_two_seconds_old(tmp_path):
    bot = _bot(tmp_path)
    bot._consumer_lag_seconds = 1.5
    assert bot.check_can_enter("EXISTING", "CALL") == (True, "OK")
    bot._consumer_lag_seconds = 2.5                      # was allowed up to 10 s
    assert bot.check_can_enter("EXISTING", "CALL") == (False, "MARKET_EVENT_CONSUMER_BEHIND")


def test_the_queue_records_each_ticks_age():
    bot = object.__new__(TradingBot)
    import queue
    bot.events = queue.Queue()
    seen = []
    bot._dispatch = lambda kind, value: seen.append(tick_age.age())
    bot.feed_safe = True
    old = runner.time_module.monotonic() - 7.0
    bot.events.put(("tick", None, old))
    bot.events.put(("tick", None, runner.time_module.monotonic()))
    bot.events.put(("other", None))
    bot._process_market_events()
    assert seen[0] == pytest.approx(7.0, abs=0.5) and seen[1] < 0.5 and seen[2] == 0.0


def test_quick_scalp_target_waits_for_a_fresh_tick(tmp_path, monkeypatch):
    w = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    w.update_trade_controls(dict(entry_lots=1, target_points=30))
    enter(w)
    pos = w.position
    tick_age.set_age(9.5)
    tick(w, pos.target_price + 5)                        # an old tick at the target: no order
    assert w.position is pos and pos.remaining_quantity == pos.quantity
    tick_age.set_age(0.1)
    tick(w, pos.target_price + 1)
    assert w.position is None


def test_quick_scalp_ladder_waits_but_the_stop_does_not(tmp_path, monkeypatch):
    w = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    w.update_trade_controls(dict(entry_lots=2, target_points=40, sl_points=10, exit_ladder=[
        {"trigger": "points", "value": 10, "qty": "lots", "amount": 1}]))
    enter(w)
    pos = w.position
    entry = pos.entry_price
    tick_age.set_age(5.0)
    tick(w, entry + 10)
    assert pos.remaining_quantity == 2 * 65 and not pos.exit_plan["ladder"][0].get("done")
    tick(w, pos.hard_stop_price - 1)                     # protective exits act on any tick
    assert w.position is None


def test_n2_target_waits_for_a_fresh_tick(tmp_path, monkeypatch):
    w = setup_worker(tmp_path, monkeypatch)
    w.update_trade_controls({"target_percent": 30})
    w.enter("CALL", QS_NOW, 100)
    tick_age.set_age(4.0)
    n2_tick(w, 131)
    assert w.position is not None
    tick_age.set_age(0.0)
    n2_tick(w, 131, 2)
    assert w.position is None


def test_prepare_works_in_slices_and_keeps_finished_steps(monkeypatch):
    bot = prepare_bot()
    clock = {"t": 0.0}
    monkeypatch.setattr(runner.time_module, "monotonic", lambda: clock["t"])
    slow = bot.ma_worker.prepare

    def slow_prepare(*args):
        clock["t"] += 3.0                                # a slow worker (REST calls)
        return slow(*args)
    bot.ma_worker.prepare = slow_prepare
    bot.index_consensus_worker.fail_times = 1
    assert bot._prepare_all(NOW) is False                # paused after the slow step
    assert not bot.prepared and bot.index_consensus_worker.calls == 0
    with pytest.raises(DhanApiError):                    # the next worker is still loading
        bot._prepare_all(NOW)
    assert bot._prepare_all(NOW) is True and bot.prepared
    assert bot.ma_worker.calls == 1                      # a finished step is not redone
    assert bot.index_consensus_worker.calls == 2
    assert {"101", "201", "301"} <= set(bot._subscribed_instruments)
    assert bot._prepare_steps_done is None


def test_quick_scalp_prepares_in_slices_nifty_then_sensex(monkeypatch):
    bot = prepare_bot()
    clock = {"t": 0.0}
    monkeypatch.setattr(runner.time_module, "monotonic", lambda: clock["t"])
    nifty = bot.existing_worker.prepare

    def slow_nifty(*args):
        clock["t"] += 2.0                                # spot + option history + chain
        return nifty(*args)
    bot.existing_worker.prepare = slow_nifty
    bot.index_consensus_worker.fail_times = 0
    assert bot._prepare_all(NOW) is False                # ticks drain before Sensex prepares
    assert (bot.existing_worker.calls, bot.sensex_existing_worker.calls) == (1, 0)
    assert [i.security_id for i in bot.subscribed] == ["101"]   # Nifty QS contracts subscribed at once
    assert bot._prepare_all(NOW) is True and bot.prepared
    assert (bot.existing_worker.calls, bot.sensex_existing_worker.calls) == (1, 1)
    assert {"101", "201"} <= set(bot._subscribed_instruments)


def test_quick_scalp_prepare_waits_out_the_option_chain_spacing_without_sleeping():
    bot = prepare_bot()
    bot.index_consensus_worker.fail_times = 0
    chain = {"wait": 2.4}
    bot.rest = type("Rest", (), {"option_chain_wait": lambda self: chain["wait"]})()
    bot.existing_worker.prepare_reads_option_chain = lambda now: False
    bot.sensex_existing_worker.prepare_reads_option_chain = lambda now: True
    assert bot._prepare_all(NOW) is False                # Nifty done; Sensex would sleep on the chain
    assert (bot.existing_worker.calls, bot.sensex_existing_worker.calls) == (1, 0)
    chain["wait"] = 0.0
    assert bot._prepare_all(NOW) is True and bot.prepared
    assert (bot.existing_worker.calls, bot.sensex_existing_worker.calls) == (1, 1)


def test_option_chain_wait_follows_the_shared_pacing_clock(monkeypatch):
    from quick_scalp_live.marketdata import DhanRestClient
    nifty = DhanRestClient("c", "t", "https://example.invalid")
    history = DhanRestClient("c", "t", "https://example.invalid")
    history._pacing_owner = nifty
    monkeypatch.setattr(runner.time_module, "monotonic", lambda: 100.0)
    nifty._last_option_call = 99.0
    assert history.option_chain_wait() == pytest.approx(2.05)
    nifty._last_option_call = 90.0
    assert history.option_chain_wait() == 0.0


def test_quick_scalp_reads_the_chain_at_prepare_only_until_todays_pick(tmp_path, monkeypatch):
    worker = make_worker(ExistingStrategyWorker, tmp_path, monkeypatch)
    assert worker.prepare_reads_option_chain(QS_NOW) is False      # no premium range set
    worker._range_enabled = lambda: (100.0, 200.0, "VOLUME")
    assert worker.prepare_reads_option_chain(QS_NOW) is True
    worker._range_pick = (QS_NOW.date(), {"CALL": 25000, "PUT": 25100})
    assert worker.prepare_reads_option_chain(QS_NOW) is False
