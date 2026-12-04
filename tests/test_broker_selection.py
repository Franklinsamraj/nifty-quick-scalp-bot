from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from quick_scalp_live.broker_selection import BrokerSelection
from quick_scalp_live.broker import BrokerError


def worker(**values):
    return SimpleNamespace(strategy_id="EXISTING", position=None, mode="paper", manual_paused=True, **values)


def setup(monkeypatch, saved=None):
    monkeypatch.delenv("ENABLE_ZERODHA_STRATEGY_EXECUTION", raising=False)
    store, dhan, w = Mock(), Mock(), worker()
    store.load_runtime_settings.return_value = saved
    store.has_unsettled_broker_intents.return_value = False
    controller = BrokerSelection(dhan, store, SimpleNamespace(), [w])
    return controller, store, dhan, w


def test_default_keeps_dhan_untouched(monkeypatch):
    controller, store, dhan, w = setup(monkeypatch)
    assert w.execution_broker == "dhan"
    assert controller.zerodha is None
    dhan.assert_not_called()
    store.save_runtime_settings.assert_not_called()


def test_zerodha_rollout_is_opt_in(monkeypatch):
    controller, store, dhan, w = setup(monkeypatch)
    with pytest.raises(ValueError, match="not enabled"):
        controller.select(w.strategy_id, "zerodha")
    store.save_runtime_settings.assert_not_called()


@pytest.mark.parametrize("open_position,paused", [(object(), True), (None, False)])
def test_broker_switch_requires_paused_and_flat(monkeypatch, open_position, paused):
    controller, store, dhan, w = setup(monkeypatch)
    w.position, w.manual_paused = open_position, paused
    with pytest.raises(ValueError):
        controller.select(w.strategy_id, "dhan")
    store.save_runtime_settings.assert_not_called()


def test_switch_binds_only_selected_worker_after_preflight(monkeypatch):
    controller, store, dhan, w = setup(monkeypatch)
    controller.enabled = True
    kite = Mock()
    w.mode = "live"
    with patch.object(controller, "_zerodha", return_value=kite):
        assert controller.select(w.strategy_id, "zerodha")["broker"] == "zerodha"
    kite.preflight.assert_called_once()
    assert w.broker is kite
    assert w._live_broker is kite
    controller.select(w.strategy_id, "dhan")
    assert w.broker is dhan


def test_restore_cannot_silently_route_zerodha_to_dhan(monkeypatch):
    with pytest.raises(BrokerError, match="Saved Zerodha"):
        setup(monkeypatch, {"broker": "zerodha"})


def test_unknown_order_prevents_switch_even_while_flat(monkeypatch):
    controller, store, dhan, w = setup(monkeypatch)
    store.has_unsettled_broker_intents.return_value = True
    with pytest.raises(ValueError, match="uncertain"):
        controller.select(w.strategy_id, "dhan")
    store.save_runtime_settings.assert_not_called()


def test_stop_closes_zerodha_snapshot_thread(monkeypatch):
    controller, store, dhan, w = setup(monkeypatch)
    controller.zerodha = Mock()
    controller.stop()
    controller.zerodha.stop_entry_snapshot_refresh.assert_called_once_with()
