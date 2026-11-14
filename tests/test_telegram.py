from typing import Any
import pytest

from quick_scalp_live.telegram import TelegramBot


class DummyResponse:
    def __init__(self, status_code: int = 200, json_data: Any = None):
        self.status_code = status_code
        self._json = json_data or {}
        self.text = "ok"

    def json(self) -> Any:
        return self._json


class FakeSession:
    def __init__(self):
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.gets: list[tuple[str, dict[str, Any]]] = []

    def post(self, url: str, json: dict[str, Any], timeout: float = 8) -> DummyResponse:
        del timeout
        self.posts.append((url, json))
        return DummyResponse(200, {"ok": True})

    def get(self, url: str, params: dict[str, Any] | None = None, timeout: float = 20) -> DummyResponse:
        del timeout
        self.gets.append((url, params or {}))
        return DummyResponse(200, {"ok": True, "result": []})


def test_telegram_unconfigured_does_not_start():
    bot = TelegramBot("", "", lambda: {}, lambda a, p: {})
    assert not bot.is_configured
    bot.start()
    bot.send("Hello")
    bot.stop()


def test_alerts_are_throttled_and_halt_mute_discards_queue(monkeypatch):
    clock = {'now': 1000.0}
    monkeypatch.setattr('quick_scalp_live.telegram.time_module.monotonic',
                        lambda: clock['now'])
    bot = TelegramBot('token', '123', lambda: {}, lambda a, p: {})
    bot.notify_alert('Exit failed', 'first')
    bot.notify_alert('Exit failed', 'duplicate with changing detail')
    assert bot._outbound_queue.qsize() == 1
    bot.set_muted(True, discard_pending=True)
    assert bot.muted and bot._outbound_queue.empty()
    clock['now'] += 301
    bot.notify_alert('Exit failed', 'muted')
    assert bot._outbound_queue.empty()
    bot.send('operator reply', force=True)
    assert bot._outbound_queue.qsize() == 1
    bot.set_muted(False)
    assert not bot.muted


def test_telegram_halt_and_monitor_commands_use_engine_controls():
    calls = []
    bot = TelegramBot('token', '123', lambda: {},
                      lambda action, payload: calls.append((action, payload)) or {'ok': True})
    assert 'HALTED' in bot._dispatch_command('/halt')
    assert calls[-1] == ('emergency_halt', {})
    assert 'MONITORING RESUMED' in bot._dispatch_command('/monitor')
    assert calls[-1] == ('resume_monitoring', {})


def test_telegram_command_help():
    bot = TelegramBot("test_token", "12345", lambda: {}, lambda a, p: {})
    reply = bot._dispatch_command("/help")
    assert "/status" in reply
    assert "/lots" in reply
    assert "/kill" in reply


def test_telegram_command_status():
    status_data = {
        "mode": "paper",
        "phase": "WAITING_FOR_SESSION",
        "market_feed_connected": True,
        "manual_paused": False,
        "day_locked": False,
        "realized_pnl": 500.0,
        "parameters": {"lots": 1, "initial_stop_points": 10.0, "trailing_activation_minutes": 1, "target_points": 10.0},
        "position": None,
    }
    bot = TelegramBot("test_token", "12345", lambda: status_data, lambda a, p: {})
    reply = bot._dispatch_command("/status")
    assert "WAITING_FOR_SESSION" in reply
    assert "₹+500.00" in reply
    assert "Connected" in reply
    assert "Flat" in reply


def test_telegram_command_lots_and_risk_updates():
    commands_issued: list[tuple[str, dict[str, Any]]] = []

    def fake_control(action: str, payload: dict[str, Any]) -> dict[str, Any]:
        commands_issued.append((action, payload))
        return {"ok": True, "message": "saved"}

    status_data = {
        "parameters": {"lots": 1, "initial_stop_points": 10.0, "trailing_activation_minutes": 1, "target_points": 10.0}
    }
    bot = TelegramBot("test_token", "12345", lambda: status_data, fake_control)

    reply_lots = bot._dispatch_command("/lots 3")
    assert "Settings Updated Successfully" in reply_lots
    assert commands_issued[-1] == ("settings", {"lots": 3, "target_points": 10.0})

    reply_risk = bot._dispatch_command("/risk 3000")
    assert "Unknown command" in reply_risk


def test_telegram_command_pause_resume_kill():
    commands_issued: list[str] = []

    def fake_control(action: str, payload: dict[str, Any]) -> dict[str, Any]:
        del payload
        commands_issued.append(action)
        return {"ok": True}

    bot = TelegramBot("test_token", "12345", lambda: {}, fake_control)
    assert "PAUSED" in bot._dispatch_command("/pause")
    assert "RESUMED" in bot._dispatch_command("/resume")
    assert "EMERGENCY EXIT" in bot._dispatch_command("/kill")
    assert commands_issued == ["pause", "resume", "kill"]


def test_telegram_rejects_unauthorized_chat_id():
    session = FakeSession()
    commands_issued: list[str] = []

    def fake_control(action: str, payload: dict[str, Any]) -> dict[str, Any]:
        del payload
        commands_issued.append(action)
        return {"ok": True}

    bot = TelegramBot("test_token", "12345", lambda: {}, fake_control, session=session)

    # Message from unauthorized attacker ID "99999"
    bot._handle_incoming_message({"chat": {"id": 99999}, "text": "/kill"})
    assert len(commands_issued) == 0
    assert bot._outbound_queue.empty()

    # Message from authorized user "12345"
    bot._handle_incoming_message({"chat": {"id": 12345}, "text": "/kill"})
    assert commands_issued == ["kill"]
    assert not bot._outbound_queue.empty()


def test_telegram_notifications_formatting():
    session = FakeSession()
    bot = TelegramBot("test_token", "12345", lambda: {}, lambda a, p: {}, session=session)

    bot.notify_session_prepared("2026-09-10", 24500.0, 24450.0, 120.0, 24600.0, 110.0, 1, "paper")
    bot.notify_entry_filled("CALL", 24450.0, 1, 65, 120.0, 130.0, 104.6, "paper")
    bot.notify_exit_filled("CALL", 24450.0, 65, 130.5, "Target Hit", 682.5, 682.5, "paper")
    bot.notify_alert("Test Alert", "Something happened")

    assert bot._outbound_queue.qsize() == 1


def test_live_trade_review_message_and_paper_filtering():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    bot = TelegramBot("test_token", "12345", lambda: {}, lambda a, p: {})
    opened = datetime(2026, 9, 16, 9, 24, 10, tzinfo=ZoneInfo("Asia/Kolkata"))
    closed = datetime(2026, 9, 16, 9, 28, 35, tzinfo=ZoneInfo("Asia/Kolkata"))
    common = dict(side="CALL", strike=25000.0, mode="live", strategy_name="S3 <MA>",
                  symbol="NIFTY <25000> CE", trade_id="MAC-1", expiry="2026-09-17",
                  product_type="INTRADAY", entry_order_id="entry-1")

    bot.notify_entry_filled(**common, lots=1, quantity=65, entry_price=120.0,
                            target_price=130.0, hard_stop_price=110.0,
                            entry_time=opened, protective_order_id="stop-1",
                            signal_reference=119.5)
    entry = bot._outbound_queue.get_nowait()
    assert "LIVE TRADE OPENED | S3 &lt;MA&gt;" in entry
    assert "NIFTY &lt;25000&gt; CE" in entry
    assert "MAC-1" in entry and "entry-1" in entry and "stop-1" in entry
    assert "16 Sep 2026, 09:24:10 IST" in entry
    assert "Signal reference:</b> ₹119.50" in entry

    bot.notify_exit_filled(**common, quantity=65, exit_price=130.0,
                           reason="Target <hit>", trade_pnl=650.0, day_pnl=650.0,
                           entry_price=120.0, entry_time=opened, exit_time=closed,
                           lots=1, exit_order_id="exit-1")
    exit_message = bot._outbound_queue.get_nowait()
    assert "LIVE TRADE CLOSED | S3 &lt;MA&gt;" in exit_message
    assert "Target &lt;hit&gt;" in exit_message
    assert "Held:</b> 4m 25s" in exit_message
    assert "Move:</b> +10.00 points" in exit_message
    assert "before charges" in exit_message and "exit-1" in exit_message

    bot.notify_entry_filled(**(common | {"mode": "paper"}), lots=1, quantity=65,
                            entry_price=120.0, target_price=130.0,
                            hard_stop_price=110.0)
    bot.notify_exit_filled(**(common | {"mode": "paper"}), quantity=65,
                           exit_price=130.0, reason="Target", trade_pnl=650.0,
                           day_pnl=650.0)
    bot.notify_session_prepared("2026-09-17", 25000, 24950, 100, 25050, 100, 1, "live")
    bot.notify_alert("Exit failed", "paper position", mode="paper")
    assert bot._outbound_queue.empty()


def test_sender_drains_live_alert_when_stopping():
    from threading import Thread

    session = FakeSession()
    bot = TelegramBot("test_token", "12345", lambda: {}, lambda a, p: {}, session=session)
    bot.notify_alert("Shutdown", "Trade MA-1 remains open", mode="live")
    bot._stop_event.set()
    sender = Thread(target=bot._sender_loop)
    sender.start()
    sender.join(timeout=2)
    assert not sender.is_alive()
    assert len(session.posts) == 1
    assert "MA-1" in session.posts[0][1]["text"]
