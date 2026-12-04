from unittest.mock import Mock, patch
import hashlib

import pytest
from dotenv import dotenv_values

from quick_scalp_live.kite_login import callback_server, exchange, request_token, save_credentials


def test_redirect_token_validation():
    assert request_token("https://127.0.0.1/?status=success&request_token=abc123") == "abc123"
    with pytest.raises(ValueError):
        request_token("https://127.0.0.1/?status=error&request_token=abc123")


def test_exchange_checksum():
    response = Mock(status_code=200)
    response.json.return_value = {"status": "success", "data": {"access_token": "test"}}
    with patch("quick_scalp_live.kite_login.requests.post", return_value=response) as post:
        assert exchange("key", "secret", "request")["access_token"] == "test"
        assert post.call_args.kwargs["data"]["checksum"] == hashlib.sha256(b"keyrequestsecret").hexdigest()


def test_save_preserves_existing_settings(tmp_path):
    path = tmp_path / ".env"
    path.write_text("# keep\nDHAN_ACCESS_TOKEN=existing\nCOMPARISON_DATA_SOURCE=dhan\n")
    save_credentials(path, "key", "token", "CLIENT")
    values = dotenv_values(path)
    assert values["DHAN_ACCESS_TOKEN"] == "existing"
    assert values["COMPARISON_DATA_SOURCE"] == "dhan"
    assert values["KITE_ACCESS_TOKEN"] == "token"
    assert "KITE_API_SECRET" not in values


def test_optional_remember_secret(tmp_path):
    path = tmp_path / ".env"
    save_credentials(path, "key", "token", "CLIENT", secret="private")
    assert dotenv_values(path)["KITE_API_SECRET"] == "private"


def test_callback_requires_state_and_captures_without_logging(capsys):
    from threading import Thread
    import requests
    with callback_server(0, "expected") as server:
        port = server.server_address[1]
        for state, status in [("wrong", 400), ("expected", 200)]:
            thread = Thread(target=server.handle_request)
            thread.start()
            response = requests.get(f"http://127.0.0.1:{port}/", params={
                "state": state, "status": "success", "request_token": "private123"}, timeout=3)
            thread.join(timeout=3)
            assert response.status_code == status
            assert response.headers["Cache-Control"] == "no-store"
            assert "private123" not in response.text
            assert server.captured_token == ("private123" if status == 200 else None)
    output = capsys.readouterr()
    assert "private123" not in output.out + output.err
