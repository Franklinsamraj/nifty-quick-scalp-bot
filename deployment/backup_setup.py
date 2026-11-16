"""Create a private recovery archive, including credentials and consistent SQLite copies."""
import argparse
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import sqlite3
import tarfile
import tempfile
import os


def backup(root: Path, destination: Path) -> Path:
    root = root.resolve()
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = destination / ("setup-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + ".tar.gz")
    excluded = {".git", ".venv", "__pycache__", ".pytest_cache", "backups", "review_artifacts"}
    with tempfile.TemporaryDirectory() as temporary:
        with tarfile.open(target, "x:gz") as archive:
            os.chmod(target, 0o600)
            for path in sorted(root.rglob("*")):
                relative = path.relative_to(root)
                if any(part in excluded or part.startswith(".venv-") for part in relative.parts):
                    continue
                if not path.is_file() or path.is_symlink() or destination.resolve() in path.parents:
                    continue
                if path.name.endswith((".tar.gz", "-wal", "-shm", ".pyc")):
                    continue
                source = path
                if path.suffix in {".sqlite3", ".sqlite", ".db"}:
                    source = Path(temporary) / str(len(archive.getmembers()))
                    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as original:
                        with sqlite3.connect(source) as snapshot:
                            original.backup(snapshot)
                            if snapshot.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                                raise RuntimeError("SQLite backup failed integrity check")
                archive.add(source, arcname=str(relative), recursive=False)
    with tarfile.open(target) as archive:
        for entry in archive.getmembers():
            with archive.extractfile(entry) as member:
                while member.read(1024 * 1024):
                    pass
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    print(f"Verified backup: {target}\nSHA256: {digest}\nContains secrets; keep private.")
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--destination", type=Path)
    args = parser.parse_args()
    backup(args.root, args.destination or args.root / "backups")
