"""Token notices, Telegram retry (/renewtoken), re-initialize (/reloadtoken) and self-repair."""
from concurrent.futures import Future
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from quick_scalp_live import token_renewal
from quick_scalp_live.runner import TradingBot
from quick_scalp_live.telegram import TelegramBot

IST = ZoneInfo("Asia/Kolkata")
EVENING = datetime(2026, 11, 19, 20, 0, tzinfo=IST)


class Executor:
    def submit(self, fn, *args):
        future = Future()
        try:
            future.set_result(fn(*args))
        except Exception as exc:
            future.set_exception(exc)
        return future


def make_bot(tmp_path, *, expires_in=timedelta(hours=11), ready=True):
    bot = object.__new__(TradingBot)
    bot.settings = SimpleNamespace(client_id="1101", access_token="O" * 30, api_base_url="https://api",
                                   request_timeout=5, state_database=tmp_path / "state.sqlite3")
    bot.credentials_ready = ready
    bot.operational_halted = False
    bot._token_renewal_future = None
    bot._token_renewal_attempted = None
    bot._renewed_token_pending = None
    bot._token_renewal_state = {"last_renewed_at": None, "last_error": None}
    bot._token_validity = (EVENING + expires_in).strftime("%d/%m/%Y %H:%M")
    bot.events, bot.notices, bot.applied = [], [], []
    bot.store = SimpleNamespace(event=lambda level, event, **payload: bot.events.append(event))
    bot.telegram = SimpleNamespace(notify_token=lambda title, detail: bot.notices.append((title, detail)),
                                   notify_alert=lambda *a, **k: None)
    bot._token_executor = Executor()
    bot._persist_access_token = lambda token: None
    return bot


def test_renewal_success_and_failure_send_token_notices(tmp_path, monkeypatch):
    bot = make_bot(tmp_path)
    bot._update_access_token = lambda token, source="dashboard": {"ok": True, "token_validity": "20/11/2026 20:00"}
    monkeypatch.setattr(token_renewal, "renew_access_token", lambda *a: "N" * 30)
    bot._maybe_renew_token(EVENING)
    bot._maybe_renew_token(EVENING)
    assert bot.notices[-1][0] == "Dhan token renewed" and "20/11/2026 20:00" in bot.notices[-1][1]

    bot2 = make_bot(tmp_path)

    def fail(*a):
        raise ValueError("Dhan RenewToken returned 401: denied")
    monkeypatch.setattr(token_renewal, "renew_access_token", fail)
    bot2._maybe_renew_token(EVENING)
    bot2._maybe_renew_token(EVENING)
    assert [n[0] for n in bot2.notices] == ["Dhan token renewal failed"]
    assert "/renewtoken" in bot2.notices[0][1] and "/reloadtoken" in bot2.notices[0][1]
    bot2._token_renewal_attempted -= token_renewal.RETRY_SECONDS
    bot2._maybe_renew_token(EVENING)
    bot2._maybe_renew_token(EVENING)
    assert len(bot2.notices) == 1                       # hourly at most while hours remain


def test_renew_now_rules(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(token_renewal, "renew_access_token", lambda *a: calls.append(a) or "N" * 30)
    bot = make_bot(tmp_path)
    in_session = EVENING.replace(hour=11)
    res = bot._renew_token_now(False, now=in_session)
    assert not res["ok"] and res["needs_confirm"] and not calls
    res = bot._renew_token_now(True, now=in_session)
    assert res["ok"] and len(calls) == 1 and "DHAN_TOKEN_RENEW_REQUESTED" in bot.events
    assert bot._token_renewal_state["requested_by"] == "Telegram"
    # the harvest names who asked for it
    bot._update_access_token = lambda token, source="dashboard": {"ok": True, "token_validity": "x"}
    bot._maybe_renew_token(EVENING)
    assert "requested from Telegram" in bot.notices[-1][1]

    expired = make_bot(tmp_path, expires_in=timedelta(hours=-1))
    res = expired._renew_token_now(True, now=EVENING)
    assert not res["ok"] and "expired" in res["error"] and "/reloadtoken" in res["error"]
    rejected = make_bot(tmp_path, ready=False)
    assert "rejecting" in rejected._renew_token_now(True, now=EVENING)["error"]
    running = make_bot(tmp_path)
    running._token_renewal_future = Future()
    assert "already running" in running._renew_token_now(True, now=EVENING)["message"]


def test_reload_uses_the_saved_token_or_revalidates(tmp_path):
    bot = make_bot(tmp_path)
    bot._update_access_token = lambda token, source="dashboard": bot.applied.append((token, source)) or {"ok": True, "token_validity": "v"}
    bot._reset_dhan_connections = lambda: bot.applied.append(("reset", None)) or {"ok": True, "message": "reconnecting"}
    # no saved file, token working: nothing to do
    res = bot._reload_access_token()
    assert res["ok"] and "nothing to reload" in res["message"] and not bot.applied
    # force re-validates and reconnects
    assert bot._reload_access_token(force=True)["ok"] and bot.applied == [("reset", None)]
    # a different saved token (update script or a renewal) is applied
    (tmp_path / "dhan_access_token").write_text("S" * 30 + "\n", encoding="utf-8")
    res = bot._reload_access_token()
    assert res["ok"] and bot.applied[-1] == ("S" * 30, "telegram-reload") and "Saved token" in res["message"]
    # a junk file is ignored
    (tmp_path / "dhan_access_token").write_text("short", encoding="utf-8")
    bot.credentials_ready = False
    bot._reload_access_token()
    assert bot.applied[-1] == ("reset", None)


def test_self_repair_rechecks_the_saved_token_every_five_minutes(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, ready=False)
    (tmp_path / "dhan_access_token").write_text("S" * 30, encoding="utf-8")
    checked = []

    def validate(token):
        checked.append(token)
        if token != "S" * 30:
            raise ValueError("Dhan rejected it")
        return {"tokenValidity": "21/11/2026 08:00", "dhanClientId": "1101"}
    bot._validate_access_token = validate
    bot._apply_access_token = lambda token, profile, source: bot.applied.append((token, source)) or {"ok": True}
    bot._maybe_restore_credentials(EVENING)          # submits
    bot._maybe_restore_credentials(EVENING)          # harvests and applies
    assert bot.applied == [("S" * 30, "auto-restore")] and checked == ["S" * 30]
    assert bot.notices[-1][0] == "Dhan credentials restored"

    # nothing valid: one notice, then quiet; and no re-check inside 5 minutes
    bad = make_bot(tmp_path, ready=False)
    (tmp_path / "dhan_access_token").unlink()
    bad._validate_access_token = lambda token: (_ for _ in ()).throw(ValueError("401 invalid token"))
    bad._maybe_restore_credentials(EVENING)
    bad._maybe_restore_credentials(EVENING)
    assert [n[0] for n in bad.notices] == ["Dhan token still rejected"]
    bad._maybe_restore_credentials(EVENING)
    assert bad._credential_restore_future is None    # throttled: no new check yet
    bad._credential_restore_attempted -= 300
    bad._maybe_restore_credentials(EVENING)
    bad._maybe_restore_credentials(EVENING)
    assert len(bad.notices) == 1

    working = make_bot(tmp_path, ready=True)
    working._maybe_restore_credentials(EVENING)
    assert getattr(working, "_credential_restore_future", None) is None


def telegram(control):
    bot = TelegramBot("t", "1", lambda: {}, control, session=SimpleNamespace())
    bot.sent = []
    bot.send = lambda message, force=False: bot.sent.append((message, force))
    return bot


def test_telegram_token_commands():
    calls = []

    def control(action, payload):
        calls.append((action, payload))
        if action == "token_status":
            return {"ok": True, "credentials_ready": True, "token_expires_at": "2026-11-20T20:53:00+05:30",
                    "minutes_left": 1380, "last_renewed_at": "2026-11-19T20:53:00+05:30", "last_error": None}
        if action == "renew_token_now":
            return {"ok": False, "error": "Market hours: send /renewtoken confirm"} if not payload["confirm"] else {"ok": True, "message": "Renewal started."}
        return {"ok": True, "message": "Saved token verified and applied", "token_validity": "20/11/2026 20:53"}

    bot = telegram(control)
    status = bot._dispatch_command("/token")
    assert "23h 00m left" in status and "20 Nov 2026, 20:53:00 IST" in status and "yes" in status
    assert "confirm" in bot._dispatch_command("/renewtoken")
    assert "Renewal started" in bot._dispatch_command("/renewtoken confirm")
    assert calls[-1] == ("renew_token_now", {"confirm": True, "source": "Telegram"})
    reply = bot._dispatch_command("/reloadtoken force")
    assert calls[-1] == ("reload_access_token", {"force": True}) and "20/11/2026 20:53" in reply
    assert "/renewtoken" in bot._dispatch_command("/help")


def test_token_notices_are_sent_even_when_muted():
    bot = telegram(lambda a, p: {"ok": True})
    bot.set_muted(True)
    bot.notify_token("Dhan token renewed", "valid until x")
    assert bot.sent and bot.sent[0][1] is True and "DHAN TOKEN | Dhan token renewed" in bot.sent[0][0]
