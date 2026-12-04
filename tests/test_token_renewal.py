from concurrent.futures import Future
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from quick_scalp_live import token_renewal
from quick_scalp_live.runner import TradingBot
from quick_scalp_live.token_renewal import extract_token, renew_access_token, renewal_due

IST = ZoneInfo("Asia/Kolkata")
DAY = datetime(2026, 11, 19, tzinfo=IST)


@pytest.mark.parametrize("now,remaining,due", [
    ("08:00", timedelta(hours=13), False),     # plenty left
    ("08:00", timedelta(hours=11), True),      # pre-open, under 12 h
    ("20:00", timedelta(hours=11), True),      # after the close
    ("11:00", timedelta(hours=5), False),      # in session: wait for 15:40
    ("15:40", timedelta(hours=1), True),       # session over
    ("12:00", timedelta(minutes=15), True),    # last-resort renewal in session
    ("08:00", timedelta(seconds=-1), False),   # expired: cannot be renewed
])
def test_renewal_schedule(now, remaining, due):
    hour, minute = map(int, now.split(":"))
    at = DAY.replace(hour=hour, minute=minute)
    assert renewal_due(at, at + remaining) is due
    assert renewal_due(at, None) is False


def test_schedule_never_lets_a_24h_token_reach_the_session_unrenewed():
    """Simulate a week of 1-minute timer checks from any generation time."""
    for generated_hour in range(24):
        now = DAY.replace(hour=generated_hour)
        expiry = now + timedelta(hours=24)
        renewals = []
        for _ in range(7 * 24 * 60):
            now += timedelta(minutes=1)
            assert expiry - now > token_renewal.EMERGENCY_REMAINING, (generated_hour, now)
            if renewal_due(now, expiry):
                expiry = now + timedelta(hours=24)
                renewals.append(now)
        in_session = [r for r in renewals
                      if token_renewal.SESSION_START <= r.time() < token_renewal.SESSION_END]
        assert not in_session and len(renewals) <= 7 * 2 + 2


@pytest.mark.parametrize("body", [
    {"accessToken": "N" * 30, "expiryTime": "x"},
    {"data": {"token": "N" * 30}},
    {"status": "success", "data": {"access_token": "N" * 30}},
])
def test_token_is_found_in_the_response(body):
    assert extract_token(body) == "N" * 30


class FakeHttp:
    def __init__(self, status, body):
        self.status, self.body, self.calls = status, body, []

    def get(self, url, headers, timeout):
        self.calls.append((url, headers))
        body, status = self.body, self.status
        return SimpleNamespace(status_code=status, text="denied", json=lambda: body)


def test_renew_sends_dhan_headers_and_returns_the_new_token():
    http = FakeHttp(200, {"accessToken": "N" * 30})
    assert renew_access_token("1101", "O" * 30, "https://api.dhan.co/v2/", http=http) == "N" * 30
    url, headers = http.calls[0]
    assert url == "https://api.dhan.co/v2/RenewToken"
    assert headers["access-token"] == "O" * 30 and headers["dhanClientId"] == "1101"


@pytest.mark.parametrize("status,body", [(401, {}), (200, {"status": "ok"}), (200, {"token": "O" * 30})])
def test_renew_fails_without_a_new_token(status, body):
    with pytest.raises(ValueError):
        renew_access_token("1101", "O" * 30, "https://api", http=FakeHttp(status, body))


def renewal_bot(monkeypatch, *, expires_in=timedelta(hours=11), apply_ok=True):
    bot = object.__new__(TradingBot)
    bot.settings = SimpleNamespace(client_id="1101", access_token="O" * 30,
                                   api_base_url="https://api", request_timeout=5)
    bot.credentials_ready = True
    bot._token_renewal_future = None
    bot._token_renewal_attempted = None
    bot._renewed_token_pending = None
    bot._token_renewal_state = {"last_renewed_at": None, "last_error": None}
    now = DAY.replace(hour=20)
    bot._token_validity = (now + expires_in).strftime("%d/%m/%Y %H:%M")
    bot.persisted, bot.applied, bot.events, bot.alerts = [], [], [], []
    bot._persist_access_token = bot.persisted.append

    def apply(token, source="dashboard"):
        bot.applied.append((token, source))
        return {"ok": True, "token_validity": "20/11/2026 20:00"} if apply_ok else {"ok": False, "error": "profile 500"}
    bot._update_access_token = apply
    bot.store = SimpleNamespace(event=lambda level, event, **payload: bot.events.append(event))
    bot.telegram = SimpleNamespace(notify_alert=lambda title, detail, **kw: bot.alerts.append(title))

    class Executor:
        def submit(self, fn, *args):
            future = Future()
            try:
                future.set_result(fn(*args))
            except Exception as exc:
                future.set_exception(exc)
            return future
    bot._token_executor = Executor()
    return bot, now


def test_runner_renews_saves_then_applies_the_new_token(monkeypatch):
    bot, now = renewal_bot(monkeypatch)
    monkeypatch.setattr(token_renewal, "renew_access_token", lambda *args: "N" * 30)
    bot._maybe_renew_token(now)                 # submits the renewal
    assert bot._token_renewal_future is not None and not bot.applied
    bot._maybe_renew_token(now)                 # harvests it
    assert bot.persisted == ["N" * 30]          # saved before applying: the old token is revoked
    assert bot.applied == [("N" * 30, "renewal")]
    assert "DHAN_ACCESS_TOKEN_RENEWED" in bot.events and bot._renewed_token_pending is None
    assert bot._token_renewal_state["last_renewed_at"] == now.isoformat()


def test_runner_does_not_renew_in_session_or_too_early(monkeypatch):
    bot, now = renewal_bot(monkeypatch, expires_in=timedelta(hours=20))
    monkeypatch.setattr(token_renewal, "renew_access_token",
                        lambda *args: pytest.fail("not due"))
    bot._maybe_renew_token(now)
    bot._token_validity = (now + timedelta(hours=5)).strftime("%d/%m/%Y %H:%M")
    bot._token_expiry_cache = None
    bot._maybe_renew_token(now.replace(hour=11))
    assert bot._token_renewal_future is None


def test_runner_alerts_and_waits_ten_minutes_after_a_failed_renewal(monkeypatch):
    bot, now = renewal_bot(monkeypatch)
    calls = []

    def fail(*args):
        calls.append(args)
        raise ValueError("Dhan RenewToken returned 401: denied")
    monkeypatch.setattr(token_renewal, "renew_access_token", fail)
    bot._maybe_renew_token(now)
    bot._maybe_renew_token(now)
    assert bot.alerts == ["Dhan token renewal failed"] and "DHAN_TOKEN_RENEW_FAILED" in bot.events
    assert "401" in bot._token_renewal_state["last_error"]
    bot._maybe_renew_token(now)
    assert len(calls) == 1                      # throttled
    bot._token_renewal_attempted -= token_renewal.RETRY_SECONDS
    bot._maybe_renew_token(now)
    assert len(calls) == 2


def test_runner_keeps_retrying_the_saved_token_when_apply_fails(monkeypatch):
    bot, now = renewal_bot(monkeypatch, apply_ok=False)
    monkeypatch.setattr(token_renewal, "renew_access_token", lambda *args: "N" * 30)
    bot._maybe_renew_token(now)
    bot._maybe_renew_token(now)
    assert bot._renewed_token_pending == "N" * 30 and bot.alerts
    bot._maybe_renew_token(now)
    assert len(bot.applied) == 1                # 30 s throttle
    bot._renewed_token_retry_at = 0
    bot._maybe_renew_token(now)
    assert len(bot.applied) == 2 and all(t == "N" * 30 for t, _ in bot.applied)
