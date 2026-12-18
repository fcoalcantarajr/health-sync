"""The secret MCP address, for clients such as ChatGPT that cannot send a header."""

import json
import logging
from collections.abc import Iterator

import pytest
from starlette.testclient import TestClient

from health_sync import doctor
from health_sync.__main__ import log_config
from health_sync.app import HideSecretPaths, Settings, build_app, hide_secret_paths, secret_path
from health_sync.store import MemoryStore

TOKEN = "mcp-secret"
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
LIST = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})


@pytest.fixture
def client() -> Iterator[TestClient]:
    app = build_app(Settings(ingest_token="ingest", mcp_token=TOKEN), MemoryStore())
    with TestClient(app) as c:
        yield c


def test_the_address_is_secret_and_does_not_show_the_token() -> None:
    secret = secret_path(TOKEN)
    assert len(secret) == 32
    assert TOKEN not in secret
    assert secret == secret_path(TOKEN)
    assert secret != secret_path("another token")


def test_the_secret_address_lists_the_tools_without_a_header(client: TestClient) -> None:
    answer = client.post(f"/mcp/{secret_path(TOKEN)}", content=LIST, headers=HEADERS)
    assert answer.status_code == 200
    names = {tool["name"] for tool in answer.json()["result"]["tools"]}
    assert "get_health_overview" in names


@pytest.mark.parametrize("path", ["/mcp", "/mcp/", "/mcp/wrong", f"/mcp/{secret_path('x')}"])
def test_any_other_address_needs_the_token(client: TestClient, path: str) -> None:
    assert client.post(path, content=LIST, headers=HEADERS).status_code == 401


def test_the_token_works_as_before(client: TestClient) -> None:
    auth = {**HEADERS, "Authorization": f"Bearer {TOKEN}"}
    assert client.post("/mcp", content=LIST, headers=auth).status_code == 200


def test_the_access_log_hides_the_secret(caplog: pytest.LogCaptureFixture) -> None:
    secret = secret_path(TOKEN)
    assert hide_secret_paths(f"POST /mcp/{secret}?a=1") == "POST /mcp/<hidden>?a=1"
    assert hide_secret_paths("POST /mcp HTTP/1.1") == "POST /mcp HTTP/1.1"
    record = logging.LogRecord(
        "uvicorn.access", 20, "", 0, "%s %s", ("POST", f"/mcp/{secret}"), None
    )
    HideSecretPaths().filter(record)
    assert secret not in record.getMessage()
    assert log_config()["handlers"]["access"]["filters"] == ["hide_secret"]


def test_the_command_copies_the_address_without_showing_it(monkeypatch) -> None:
    copied: list[str] = []
    monkeypatch.setattr(doctor, "secret_address_works", lambda url: 12)
    message = doctor.copy_secret_address("https://host", TOKEN, copied.append)
    assert copied == [f"https://host/mcp/{secret_path(TOKEN)}"]
    assert secret_path(TOKEN) not in message and TOKEN not in message
    assert "12 ferramentas" in message


def test_nothing_is_copied_when_the_server_refuses(monkeypatch) -> None:
    def refuse(url: str) -> int:
        raise doctor.NoAccess("o servidor recusou o endereço (HTTP 401)")

    copied: list[str] = []
    monkeypatch.setattr(doctor, "secret_address_works", refuse)
    with pytest.raises(doctor.NoAccess) as error:
        doctor.copy_secret_address("https://host", TOKEN, copied.append)
    assert copied == [] and secret_path(TOKEN) not in str(error.value)
