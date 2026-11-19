from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from quick_scalp_live import runner
from quick_scalp_live.marketdata import DhanApiError
from quick_scalp_live.models import Instrument
from quick_scalp_live.runner import TradingBot

NOW = datetime(2026, 11, 19, 9, 16, 2, tzinfo=ZoneInfo("Asia/Kolkata"))
LOADING = "Finalized candles are refreshing in background"


def inst(sid, segment="NSE_FNO"):
    return Instrument(sid, segment, "OPTIDX", f"OPT {sid}", 25000, "CALL", NOW.date(), 65, 0.05)


def test_loading_history_retries_every_second_for_30_seconds_then_every_10():
    bot = object.__new__(TradingBot)
    assert bot._prepare_retry_delay(LOADING, 100.0) == 1.0
    assert bot._prepare_retry_delay(LOADING, 129.0) == 1.0
    assert bot._prepare_retry_delay(LOADING, 131.0) == runner.PREPARE_RETRY_SECONDS
    assert bot._prepare_retry_delay("Dhan GET /profile returned 400", 132.0) == runner.PREPARE_RETRY_SECONDS
    assert bot._prepare_retry_delay(LOADING, 140.0) == 1.0     # a new loading spell starts a new window


class Worker:
    def __init__(self, name, contracts, fail_times=0):
        self.name, self.contracts, self.fail_times, self.calls = name, contracts, fail_times, 0
        self.spot = inst("51", "IDX_I")

    def prepare(self, *args):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise DhanApiError(LOADING)
        return list(self.contracts)


def prepare_bot():
    bot = object.__new__(TradingBot)
    bot.existing_worker = Worker("qs", [inst("101")])
    bot.sensex_existing_worker = Worker("sqs", [inst("201", "BSE_FNO")])
    bot.ma_worker = Worker("ma", [])
    bot.index_consensus_worker = Worker("n2", [inst("301")], fail_times=2)
    bot.nifty_st_arm_worker = Worker("arm", [])
    bot.sensex_workers = [bot.sensex_existing_worker]
    bot.sensex_index_consensus_worker = None
    bot.settings = SimpleNamespace(nifty_st_arm_enabled=False, sensex_st_enabled=False)
    bot.spot, bot.bank_nifty = inst("13", "IDX_I"), inst("25", "IDX_I")
    bot.rest, bot.started_at, bot._completed_candle_cache = None, NOW, {}
    bot.subscribed = []
    bot._on_new_instruments = bot.subscribed.extend
    bot.market_feed = SimpleNamespace(set_instruments=lambda instruments: None)
    bot.prepared = False
    return bot


def test_quick_scalp_prepares_once_while_a_later_worker_is_still_loading():
    bot = prepare_bot()
    for _ in range(2):
        with pytest.raises(DhanApiError):
            bot._prepare_all(NOW)
    bot._prepare_all(NOW)
    assert bot.prepared
    assert (bot.existing_worker.calls, bot.sensex_existing_worker.calls) == (1, 1)
    assert bot.index_consensus_worker.calls == 3
    assert {"101", "201", "301"} <= set(bot._subscribed_instruments)
    assert bot._quick_scalp_prepare_done is None


def test_a_new_day_or_a_finished_prepare_prepares_quick_scalp_again():
    bot = prepare_bot()
    with pytest.raises(DhanApiError):
        bot._prepare_all(NOW)
    tomorrow = NOW.replace(day=20)
    with pytest.raises(DhanApiError):
        bot._prepare_all(tomorrow)
    assert bot.existing_worker.calls == 2
