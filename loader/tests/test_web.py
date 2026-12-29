import pytest
from fastapi.testclient import TestClient

from core import web


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("TRIGGER_TOKEN", "right")
    monkeypatch.setenv("SOMA_HUB_URL", "https://hub.test")
    monkeypatch.setenv("SOMA_HUB_TOKEN", "t")
    monkeypatch.setattr(web, "run", lambda hub, prefix: {"prefix": prefix})
    return TestClient(web.web(), raise_server_exceptions=False)


@pytest.mark.parametrize("header", [None, "", "Bearer ", "Bearer wrong", "right"])
def test_only_the_trigger_token_starts_a_load(client, header):
    headers = {} if header is None else {"Authorization": header}
    assert client.post("/", headers=headers).status_code == 401


def test_the_caller_sees_the_result_and_any_failure(client, monkeypatch):
    good = {"Authorization": "Bearer right"}
    assert client.post("/", headers=good).json() == {"prefix": "raw/call-history/"}

    def fail(hub, prefix):
        raise RuntimeError("no snapshot")

    monkeypatch.setattr(web, "run", fail)
    assert client.post("/", headers=good).status_code == 500
