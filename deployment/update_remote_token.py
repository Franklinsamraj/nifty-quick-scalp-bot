"""Replace only DHAN_ACCESS_TOKEN in the installed environment file.

The new token is read from stdin so it never appears in a command argument.
Run this helper through sudo on the Lightsail instance.
"""

import os
import stat
import sys
import tempfile
from pathlib import Path


ENV_PATH = Path("/etc/nifty-quick-scalp.env")
TOKEN_KEY = "DHAN_ACCESS_TOKEN="


def main() -> None:
    token = sys.stdin.readline().rstrip("\r\n")
    if not token or any(char in token for char in "\r\n\x00"):
        raise ValueError("A nonempty, single-line access token is required")

    original = ENV_PATH.read_text(encoding="utf-8")
    lines = original.splitlines(keepends=True)
    matches = [index for index, line in enumerate(lines) if line.startswith(TOKEN_KEY)]
    if len(matches) != 1:
        raise ValueError("Expected exactly one DHAN_ACCESS_TOKEN entry")

    index = matches[0]
    newline = "\r\n" if lines[index].endswith("\r\n") else "\n"
    lines[index] = TOKEN_KEY + token + newline
    metadata = ENV_PATH.stat()
    descriptor, temporary = tempfile.mkstemp(prefix=".nifty-quick-scalp.env-", dir=ENV_PATH.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as output:
            output.writelines(lines)
            output.flush()
            os.fsync(output.fileno())
        os.chown(temporary, metadata.st_uid, metadata.st_gid)
        os.chmod(temporary, stat.S_IMODE(metadata.st_mode))
        os.replace(temporary, ENV_PATH)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


if __name__ == "__main__":
    main()
