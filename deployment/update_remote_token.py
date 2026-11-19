"""Install a new Dhan access token on the Lightsail host. Run through sudo.

The token is read from stdin so it never appears in a command argument.

1. It is handed to the running service (PUT /api/credentials/access-token on the
   local dashboard). The service checks it with Dhan, saves it to
   runtime/dhan_access_token and reconnects both feeds: no restart, so
   strategies keep their running/paused state.
2. DHAN_ACCESS_TOKEN in /etc/nifty-quick-scalp.env is updated as well.

If the service is not answering, the token is checked against Dhan's /profile
and written to both the env file and the runtime token file (the runtime file
takes priority at startup), and the helper exits 3 so the caller restarts.

Exit codes: 0 applied live, 2 Dhan rejected the token (nothing changed),
3 written to disk and a restart is needed, 1 any other failure.
"""

import base64
import json
import os
import stat
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path


ENV_PATH = Path("/etc/nifty-quick-scalp.env")
RUNTIME_TOKEN = Path("/opt/nifty-quick-scalp/runtime/dhan_access_token")
TOKEN_KEY = "DHAN_ACCESS_TOKEN="


def env_values(text):
    values = {}
    for line in text.splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def atomic_write(path, text, like):
    """Write ``text`` to ``path`` with the owner and mode of ``like``."""
    metadata = like.stat()
    descriptor, temporary = tempfile.mkstemp(prefix="." + path.name + "-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as output:
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
        if hasattr(os, "chown"):
            os.chown(temporary, metadata.st_uid, metadata.st_gid)
        os.chmod(temporary, stat.S_IMODE(metadata.st_mode) if like.is_file() else 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def update_env_file(token):
    original = ENV_PATH.read_text(encoding="utf-8")
    lines = original.splitlines(keepends=True)
    matches = [index for index, line in enumerate(lines) if line.startswith(TOKEN_KEY)]
    if len(matches) != 1:
        raise ValueError("Expected exactly one DHAN_ACCESS_TOKEN entry")
    index = matches[0]
    newline = "\r\n" if lines[index].endswith("\r\n") else "\n"
    lines[index] = TOKEN_KEY + token + newline
    atomic_write(ENV_PATH, "".join(lines), ENV_PATH)


def apply_to_running_service(token, env):
    """True/False for the service's verdict; None when the service is not answering."""
    host = env.get("DASHBOARD_HOST", "127.0.0.1")
    host = "127.0.0.1" if host in ("", "0.0.0.0") else host
    port = env.get("DASHBOARD_PORT", "8700")
    credentials = f"{env.get('DASHBOARD_USERNAME', '')}:{env.get('DASHBOARD_PASSWORD', '')}"
    request = urllib.request.Request(
        f"http://{host}:{port}/api/credentials/access-token", method="PUT",
        data=json.dumps({"access_token": token}).encode(),
        headers={"Content-Type": "application/json",
                 "X-Requested-With": "quick-scalp-dashboard",
                 "Authorization": "Basic " + base64.b64encode(credentials.encode()).decode()})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        print(f"Dashboard answered HTTP {exc.code}", file=sys.stderr)
        return False
    except (urllib.error.URLError, OSError):
        return None
    if body.get("ok"):
        print(f"Applied live; Dhan says the token is valid until {body.get('token_validity')}.")
        return True
    print("Token not applied: " + str(body.get("error") or body), file=sys.stderr)
    return False


def dhan_accepts(token, env):
    request = urllib.request.Request(
        "https://api.dhan.co/v2/profile",
        headers={"access-token": token, "client-id": env.get("DHAN_CLIENT_ID", ""),
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError):
        return False


def main():
    token = sys.stdin.readline().strip()
    if len(token) < 20 or any(char.isspace() or char == "\x00" for char in token):
        print("A nonempty, single-line access token is required", file=sys.stderr)
        return 1
    env = env_values(ENV_PATH.read_text(encoding="utf-8"))
    verdict = apply_to_running_service(token, env)
    if verdict is False:
        return 2
    if verdict is True:
        update_env_file(token)
        return 0
    print("Service is not answering; checking the token with Dhan directly.")
    if not dhan_accepts(token, env):
        print("Dhan rejected the token; nothing was changed.", file=sys.stderr)
        return 2
    update_env_file(token)
    atomic_write(RUNTIME_TOKEN, token + "\n",
                 RUNTIME_TOKEN if RUNTIME_TOKEN.exists() else RUNTIME_TOKEN.parent)
    return 3


if __name__ == "__main__":
    sys.exit(main())
