import importlib.util
import io
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "update_remote_token", Path(__file__).resolve().parents[1] / "deployment" / "update_remote_token.py")
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)

NEW = "N" * 40


@pytest.fixture
def host(tmp_path, monkeypatch):
    env = tmp_path / "env"
    env.write_text("DHAN_CLIENT_ID=1101\nDHAN_ACCESS_TOKEN=OLD\nDASHBOARD_USERNAME=u\nDASHBOARD_PASSWORD=p\n",
                   encoding="utf-8")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "dhan_access_token").write_text("OLD\n", encoding="utf-8")
    monkeypatch.setattr(helper, "ENV_PATH", env)
    monkeypatch.setattr(helper, "RUNTIME_TOKEN", runtime / "dhan_access_token")
    monkeypatch.setattr("sys.stdin", io.StringIO(NEW + "\n"))
    return env, runtime / "dhan_access_token"


def test_running_service_applies_the_token_without_a_restart(host, monkeypatch):
    env, runtime = host
    seen = []
    monkeypatch.setattr(helper, "apply_to_running_service", lambda token, values: seen.append(values) or True)
    assert helper.main() == 0
    assert f"DHAN_ACCESS_TOKEN={NEW}\n" in env.read_text(encoding="utf-8")
    assert seen[0]["DASHBOARD_USERNAME"] == "u"
    assert runtime.read_text(encoding="utf-8") == "OLD\n"   # the service itself saves it


def test_rejected_token_changes_nothing(host, monkeypatch):
    env, runtime = host
    monkeypatch.setattr(helper, "apply_to_running_service", lambda *args: False)
    assert helper.main() == 2
    assert "DHAN_ACCESS_TOKEN=OLD" in env.read_text(encoding="utf-8")


def test_stopped_service_gets_both_files_and_asks_for_a_restart(host, monkeypatch):
    env, runtime = host
    monkeypatch.setattr(helper, "apply_to_running_service", lambda *args: None)
    monkeypatch.setattr(helper, "dhan_accepts", lambda token, values: values["DHAN_CLIENT_ID"] == "1101")
    assert helper.main() == 3
    assert runtime.read_text(encoding="utf-8") == NEW + "\n"   # runtime file wins at startup
    assert f"DHAN_ACCESS_TOKEN={NEW}" in env.read_text(encoding="utf-8")


def test_stopped_service_and_rejected_token_changes_nothing(host, monkeypatch):
    env, runtime = host
    monkeypatch.setattr(helper, "apply_to_running_service", lambda *args: None)
    monkeypatch.setattr(helper, "dhan_accepts", lambda *args: False)
    assert helper.main() == 2
    assert runtime.read_text(encoding="utf-8") == "OLD\n"
