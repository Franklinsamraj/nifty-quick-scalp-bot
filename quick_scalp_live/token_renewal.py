"""Keep the Dhan Web access token alive with Dhan's RenewToken API.

``GET {api}/RenewToken`` (headers ``access-token`` and ``dhanClientId``) revokes a
still-valid Dhan Web token and returns a new one valid for another 24 hours. An
expired token cannot be renewed, so the bot renews well before expiry.

Renewal reconnects both feeds and re-runs the backfill barrier, so it is done
outside market hours: once 12 h or less remain and the time is outside
09:00-15:40 IST. A deferral is at most 6 h 40 m, well inside 12 h, so the
in-session fallback (20 min left) should never be needed. The schedule settles
on two renewals a day, both outside the session.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any

import requests

RENEW_WHEN_REMAINING = timedelta(hours=12)
EMERGENCY_REMAINING = timedelta(minutes=20)
SESSION_START, SESSION_END = time(9, 0), time(15, 40)
RETRY_SECONDS = 600


def renewal_due(now: datetime, expiry: datetime | None) -> bool:
    if expiry is None:
        return False
    remaining = expiry - now
    if remaining <= timedelta(0):
        return False                      # expired tokens cannot be renewed
    if remaining <= EMERGENCY_REMAINING:
        return True
    in_session = SESSION_START <= now.time() < SESSION_END
    return remaining <= RENEW_WHEN_REMAINING and not in_session


def extract_token(body: Any) -> str | None:
    """The new access token from a RenewToken response, wherever Dhan nests it."""
    if isinstance(body, dict):
        for key in ("accessToken", "access_token", "token"):
            value = body.get(key)
            if isinstance(value, str) and len(value.strip()) >= 20:
                return value.strip()
        for value in body.values():
            found = extract_token(value)
            if found:
                return found
    return None


def renew_access_token(client_id: str, access_token: str, base_url: str,
                       timeout: float = 10.0, http: Any = requests) -> str:
    response = http.get(
        f"{base_url.rstrip('/')}/RenewToken",
        headers={"access-token": access_token, "dhanClientId": client_id,
                 "Accept": "application/json"},
        timeout=timeout)
    if response.status_code >= 400:
        raise ValueError(f"Dhan RenewToken returned {response.status_code}: "
                         f"{str(getattr(response, 'text', ''))[:200]}")
    try:
        body = response.json()
    except ValueError as exc:
        raise ValueError("Dhan RenewToken returned a non-JSON response") from exc
    token = extract_token(body)
    if not token or token == access_token:
        raise ValueError("Dhan RenewToken response did not contain a new access token")
    return token
