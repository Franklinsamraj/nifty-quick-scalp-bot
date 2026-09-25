import os
import tarfile

workspace = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
out_tar = os.path.join(workspace, "nifty-quick-scalp.tar.gz")

exclude = {
    ".venv",
    ".venv-broken-20260909",
    "__pycache__",
    ".pytest_cache",
    "test_tmp",
    ".pytest_tmp",
    "logs",
    "runtime",
    "review_artifacts",
    ".git",
    "nifty-quick-scalp.tar.gz",
    ".env",
}

def filt(ti):
    parts = ti.name.replace("\\", "/").split("/")
    if any(p in exclude or p.startswith(".venv-") or p.endswith(".pyc")
           or p.endswith(".log") or p.endswith(".sqlite3") for p in parts):
        return None
    return ti

with tarfile.open(out_tar, "w:gz") as tar:
    for name in ("quick_scalp_live", "deployment", "docs", "tests", "README.md", "config.yaml",
                 "pyproject.toml", "requirements.txt", ".env.example", "dashboard_ui.html"):
        source = os.path.join(workspace, name)
        if os.path.exists(source):
            tar.add(source, arcname="nifty-quick-scalp/" + name, filter=filt)

print(f"Package created: {out_tar} ({os.path.getsize(out_tar)} bytes)")
