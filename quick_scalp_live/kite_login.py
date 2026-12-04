"""Interactive Kite login; credentials are entered privately and never printed."""
import argparse
from getpass import getpass
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path
import secrets
import tempfile
import time
from urllib.parse import parse_qs, urlencode, urlparse

from dotenv import dotenv_values, set_key
import requests

from .execution_compare import KiteClient


def request_token(value):
    value = value.strip()
    if "://" in value:
        query = parse_qs(urlparse(value).query)
        if query.get("status", ["success"])[0] != "success":
            raise ValueError("Login did not succeed")
        tokens = query.get("request_token", [])
        if len(tokens) != 1:
            raise ValueError("Redirect URL must contain one request_token")
        value = tokens[0]
    if not value or not value.isalnum():
        raise ValueError("Invalid request token")
    return value


def exchange(key, secret, token):
    checksum = hashlib.sha256((key + token + secret).encode()).hexdigest()
    response = requests.post("https://api.kite.trade/session/token",
                             headers={"X-Kite-Version": "3"},
                             data={"api_key": key, "request_token": token, "checksum": checksum},
                             timeout=15)
    if response.status_code != 200:
        raise ValueError("Token exchange failed. Check credentials and repeat browser login for a fresh request token.")
    body = response.json()
    if body.get("status") != "success" or not body.get("data", {}).get("access_token"):
        raise ValueError("Token exchange did not return an access token")
    return body["data"]


def save_credentials(path, key, token, client, secret=None):
    # Build a complete replacement before touching the original settings file.
    fd, name = tempfile.mkstemp(prefix=".kite-login-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(path.read_text(encoding="utf-8") if path.exists() else "")
        values = {"KITE_API_KEY": key, "KITE_ACCESS_TOKEN": token, "KITE_CLIENT_ID": client}
        if secret is not None:
            values["KITE_API_SECRET"] = secret
        for field, value in values.items():
            set_key(str(temporary), field, value)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def callback_server(port, state):
    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # The request URL contains a credential; never log it.

        def do_GET(self):
            query = parse_qs(urlparse(self.path).query)
            valid_state = query.get("state", [])
            try:
                if (urlparse(self.path).path != "/" or len(valid_state) != 1
                        or not secrets.compare_digest(valid_state[0], state)):
                    raise ValueError("Invalid callback state")
                token = request_token("http://127.0.0.1" + self.path)
            except ValueError:
                self.send_response(400)
                message = "Invalid login callback. Return to the terminal and use its login link."
            else:
                self.server.captured_token = token
                self.send_response(200)
                message = "Login captured. Return to the terminal for account verification and confirmation."
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(message.encode())

    server = HTTPServer(("127.0.0.1", port), Callback)
    server.captured_token = None
    server.timeout = 1
    return server


def capture_token(key, port, timeout=180):
    state = secrets.token_urlsafe(32)
    with callback_server(port, state) as server:
        parameters = {"v": "3", "api_key": key, "redirect_params": urlencode({"state": state})}
        print(f"Registered Redirect URL must be http://127.0.0.1:{port}/")
        print("Open this URL in your browser and complete Zerodha login:", flush=True)
        print("https://kite.zerodha.com/connect/login?" + urlencode(parameters), flush=True)
        deadline = time.monotonic() + timeout
        while server.captured_token is None:
            if time.monotonic() >= deadline:
                raise ValueError("Login callback timed out")
            server.handle_request()
        return server.captured_token


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", type=Path, default=Path(".env"))
    parser.add_argument("--manual", action="store_true", help="Paste a redirect instead of automatic capture")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--remember-secret", action="store_true",
                        help="Save the API secret privately after successful account verification")
    args = parser.parse_args()
    path = args.env.resolve()
    if not path.parent.is_dir():
        parser.error("Settings directory does not exist")
    settings = dotenv_values(path)
    key = (settings.get("KITE_API_KEY") or getpass("Kite API key (hidden): ")).strip()
    secret = (settings.get("KITE_API_SECRET") or getpass("Kite API secret (hidden): ")).strip()
    client = (settings.get("KITE_CLIENT_ID") or input("Expected Zerodha client ID: ")).strip().upper()
    if not key or not secret or not client:
        parser.error("API key, secret and client ID are required")
    if not 1 <= args.port <= 65535:
        parser.error("Port must be between 1 and 65535")
    try:
        if args.manual:
            print("https://kite.zerodha.com/connect/login?" + urlencode({"v": "3", "api_key": key}))
            token = request_token(getpass("Paste redirect URL or request_token (hidden): "))
        else:
            token = capture_token(key, args.port)
        session = exchange(key, secret, token)
        profile = KiteClient(key, session["access_token"]).request("GET", "/user/profile")
        if str(profile.get("user_id", "")).upper() != client:
            raise ValueError("Logged-in account differs from expected client ID; credentials were not saved")
        save_credentials(path, key, session["access_token"], client,
                         secret=secret if args.remember_secret else None)
    except (ValueError, OSError, requests.RequestException):
        raise SystemExit("Login failed; credentials were not saved. Check the expected account and app settings, then retry with a fresh login.") from None
    print("Kite login verified. Credentials saved privately. No orders submitted.")


if __name__ == "__main__":
    main()
