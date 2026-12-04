"""Live deployments: confirmation, caps, cloning and combined N2 entry orders."""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from quick_scalp_live import deployments as deployments_module
from quick_scalp_live.broker import BrokerError, PaperBroker
from quick_scalp_live.deployments import DeploymentManager, CombinedEntryBroker, MAX_LIVE_ACTIVE
from quick_scalp_live.models import Candle, Instrument, Tick
from test_deployments import NOW, make_bot


class FakeLive(PaperBroker):
    """Stands in for DhanLiveBroker: records orders instead of sending them."""

    def __init__(self, fail_stop_for=()):
        self.orders, self.stops, self.flattened = [], [], []
        self.fail_stop_for = set(fail_stop_for)

    def enter(self, instrument, signal, **kwargs):
        self.orders.append(dict(lots=kwargs["lots"], corr=kwargs["correlation_id"],
                                protective=kwargs["with_protective_stop"]))
        position = super().enter(instrument, signal, **kwargs)
        position.broker_order_id = f"ORDER{len(self.orders)}"
        return position

    def _place_protective_stop(self, instrument, quantity, stop, correlation_id, product_type="INTRADAY"):
        if any(correlation_id.startswith(prefix) for prefix in self.fail_stop_for):
            raise BrokerError("stop rejected")
        self.stops.append((correlation_id, quantity, stop))
        return "SL-" + correlation_id

    def _emergency_flatten_partial(self, security_id, quantity, correlation_id, product_type="INTRADAY"):
        self.flattened.append((security_id, quantity))


def live_bot(tmp_path, live=None):
    bot = make_bot(tmp_path)
    bot.settings.live_confirmation = "I_UNDERSTAND_REAL_ORDERS"
    bot.live_broker = live or FakeLive()
    bot.check_can_enter = lambda sid, side: (True, "OK")
    bot._ensure_order_feed_started = lambda: None
    return bot


def create(bot, kind="N2", name="Live", mode="live", confirm="LIVE", **params):
    return bot.deployments.handle(dict(command="create", type=kind, name=name, mode=mode,
                                       confirm=confirm, params=params or None))


def test_live_deployment_needs_confirmation_service_unlock_and_caps(tmp_path):
    bot = live_bot(tmp_path)
    assert not create(bot, confirm="")["ok"]
    result = create(bot, entry_lots=11)
    assert result["status_code"] == 422 and "capped" in result["error"]
    for index in range(MAX_LIVE_ACTIVE):
        assert create(bot, name=f"L{index}")["ok"]
    assert create(bot, name="one too many")["status_code"] == 409
    locked = live_bot(tmp_path / "locked")
    locked.settings.live_confirmation = ""
    assert "locked" in create(locked)["error"]


def test_live_deployment_uses_live_broker_and_starts_paused(tmp_path):
    bot = live_bot(tmp_path)
    result = create(bot)
    worker = bot.deployments.deployed[result["deployment"]["deployment"]["id"]]
    assert worker.mode == "live" and worker.manual_paused
    assert isinstance(worker.broker, CombinedEntryBroker)
    assert result["deployment"]["mode"] == "live"


def test_live_lots_are_capped_even_with_funds_sizing(tmp_path, monkeypatch):
    bot = live_bot(tmp_path)
    worker = bot.deployments.deployed[create(bot)["deployment"]["deployment"]["id"]]
    monkeypatch.setattr(deployments_module, "MAX_LIVE_LOTS", 2)
    DeploymentManager._cap_live_lots(worker)
    worker.trade_controls = lambda: {**type(worker).trade_controls(worker), "funds_percent": 50}
    monkeypatch.setattr("quick_scalp_live.nifty_st_worker.funds_lots", lambda *a: 40)
    worker._available_entry_funds = lambda: 1e7
    worker.call = Instrument("1001", "NSE_FNO", "OPTIDX", "C", 25000, "CALL", NOW.date(), 65, 0.05)
    assert worker.entry_lots_for_order("CALL", 100) == 2


def test_clone_runs_the_same_setup_in_paper(tmp_path):
    bot = live_bot(tmp_path)
    source = create(bot, entry_lots=2, target_percent=30)["deployment"]["deployment"]
    clone = bot.deployments.handle(dict(command="clone", id=source["id"], mode="paper"))
    assert clone["ok"]
    copy = clone["deployment"]["deployment"]
    assert copy["mode"] == "paper" and copy["params"] == source["params"]
    # Same settings in the other book: same generated name (the LIVE / PAPER pill tells them apart).
    assert copy["source"] == source["id"] and copy["name"] == source["name"]
    assert bot.deployments.deployed[copy["id"]].broker is bot.paper_broker


# --------------------------------------------------------- combined entries
def prepared(worker, monkeypatch):
    call = Instrument("1001", "NSE_FNO", "OPTIDX", "NIFTY 25000 CE", 25000, "CALL", NOW.date(), 65, 0.05)
    put = Instrument("1002", "NSE_FNO", "OPTIDX", "NIFTY 25000 PE", 25000, "PUT", NOW.date(), 65, 0.05)
    worker.reset_day(NOW.date())
    worker.call, worker.put = call, put
    for inst in (worker.nifty, call, put):
        worker.candles[inst.security_id] = [Candle(inst.security_id, NOW - timedelta(minutes=i),
                                                   100, 101, 99, 100, 1) for i in range(5, 0, -1)]
        worker._quotes[inst.security_id] = Tick(inst.security_id, NOW, 100)
    worker.prepared, worker.manual_paused = True, False
    return worker


def combined_setup(tmp_path, monkeypatch, *, peer_lots=(2, 3), live=None, **params):
    bot = live_bot(tmp_path, live)
    ids = []
    for index, lots in enumerate((1,) + tuple(peer_lots)):
        result = create(bot, name=f"N2 {index}", entry_lots=lots, sl_points=10 + index, **params)
        ids.append(result["deployment"]["deployment"]["id"])
    workers = [prepared(bot.deployments.deployed[sid], monkeypatch) for sid in ids]
    bot._restart_paused_strategy_ids.clear()     # as pressing Start does
    for worker in workers[1:]:
        worker.would_enter_now = lambda side, now: True
    return bot, workers


def test_identical_live_n2_entries_share_one_order_and_split_the_fill(tmp_path, monkeypatch):
    bot, (leader, peer_a, peer_b) = combined_setup(tmp_path, monkeypatch)
    leader.enter("CALL", NOW, 100)
    live = bot.live_broker
    assert [order["lots"] for order in live.orders] == [6]          # one combined order
    assert live.orders[0]["protective"] is False
    positions = [w.position for w in (leader, peer_a, peer_b)]
    assert [p.lots for p in positions] == [1, 2, 3]
    assert {p.entry_price for p in positions} == {100.0}
    assert len({p.trade_id for p in positions}) == 3                  # separate dashboard rows
    assert {p.broker_order_id for p in positions} == {"ORDER1"}
    assert [p.hard_stop_price for p in positions] == [90.0, 89.0, 88.0]  # each own SL
    assert [s[1] for s in live.stops] == [130, 195, 65]
    assert all(p.exit_plan["combined_order_id"] == live.orders[0]["corr"] for p in positions)
    # exits remain per deployment
    peer_a.close("Test", 105)
    assert peer_a.position is None and leader.position is not None


def test_peers_that_would_not_enter_are_not_combined(tmp_path, monkeypatch):
    bot, (leader, peer_a, peer_b) = combined_setup(tmp_path, monkeypatch)
    peer_a.would_enter_now = lambda side, now: False
    bot.check_can_enter = lambda sid, side: (sid != peer_b.strategy_id, "BLOCKED")
    leader.enter("CALL", NOW, 100)
    assert [order["lots"] for order in bot.live_broker.orders] == [1]
    assert peer_a.position is None and peer_b.position is None


def test_different_entry_settings_are_never_combined(tmp_path, monkeypatch):
    bot, (leader, peer_a) = combined_setup(tmp_path, monkeypatch, peer_lots=(2,))
    peer_a.update_trade_controls({"call_strike_offset": 1})
    leader.enter("CALL", NOW, 100)
    assert [order["lots"] for order in bot.live_broker.orders] == [1]


def test_paper_deployments_are_never_combined(tmp_path, monkeypatch):
    bot = live_bot(tmp_path)
    ids = [create(bot, name=f"P{i}", mode="paper")["deployment"]["deployment"]["id"] for i in range(2)]
    leader, peer = (prepared(bot.deployments.deployed[sid], monkeypatch) for sid in ids)
    peer.would_enter_now = lambda side, now: True
    leader.enter("CALL", NOW, 100)
    assert bot.live_broker.orders == [] and peer.position is None


def test_failed_peer_stop_flattens_only_that_share(tmp_path, monkeypatch):
    live = FakeLive()
    bot, (leader, peer_a, peer_b) = combined_setup(tmp_path, monkeypatch, live=live)
    original = live._place_protective_stop
    calls = []

    def flaky(instrument, quantity, stop, correlation_id, product_type="INTRADAY"):
        calls.append(quantity)
        if quantity == 130:            # peer_a's 2 lots
            raise BrokerError("rejected")
        return original(instrument, quantity, stop, correlation_id, product_type)
    live._place_protective_stop = flaky
    leader.enter("CALL", NOW, 100)
    assert live.flattened == [("1001", 130)]
    assert peer_a.position is None
    assert leader.position.lots == 1 and peer_b.position.lots == 3


def test_combined_size_is_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(deployments_module, "MAX_COMBINED_LOTS", 4)
    bot, (leader, peer_a, peer_b) = combined_setup(tmp_path, monkeypatch)
    leader.enter("CALL", NOW, 100)
    assert [order["lots"] for order in bot.live_broker.orders] == [3]   # 1 + 2; 3 more would exceed 4
    assert peer_b.position is None
