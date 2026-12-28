import json
import logging
import urllib.error
import urllib.request
from contextlib import nullcontext
from email.message import Message
from zoneinfo import ZoneInfo

import pytest
from starlette.testclient import TestClient

from health_sync.app import Settings, build_app
from health_sync.embalo import Embalo, _NoRedirect
from health_sync.store import MemoryStore

URL = "https://embalo.invalid"
KEY = "bypass-secret"
AUTH = {"Authorization": "Bearer ingest-secret"}


def workout(start: str, end: str) -> dict[str, str]:
    return {"activity": "Running", "start": start, "end": end, "energy_kcal": "300"}


RUN = workout("2026-12-21T17:10:00-03:00", "2026-12-21T17:40:00-03:00")


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []
    monkeypatch.setattr(Embalo, "_post", lambda self, days: calls.append(days))
    return calls


def client(url: str | None = URL, key: str | None = KEY) -> TestClient:
    settings = Settings("ingest-secret", "mcp-secret", embalo_url=url, embalo_key=key)
    return TestClient(build_app(settings, MemoryStore()))


def test_an_upload_with_workouts_tells_embalo_the_local_days(sent: list[list[str]]) -> None:
    late = workout("2026-12-21T01:30:00+00:00", "2026-12-21T02:00:00+00:00")  # the 20th here
    mistake = workout("2026-12-19T08:00:00-03:00", "2026-12-19T08:00:02-03:00")
    old = workout("2026-08-24T08:00:00-03:00", "2026-08-24T08:30:00-03:00")
    body = {"workouts": [RUN, RUN, late, mistake, old]}
    answer = client().post("/ingest?reply=text", json=body, headers=AUTH)
    assert (answer.status_code, answer.text) == (200, "accepted")
    assert sent == [["2026-12-20", "2026-12-21"]]


def test_no_notice_without_workouts_setting_or_permission(sent: list[list[str]]) -> None:
    weight = {**RUN, "type": "weight", "value": 1}
    client().post("/ingest", json={"samples": [weight]}, headers=AUTH)
    client().post("/ingest", json={"workouts": [RUN]})
    client(None, None).post("/ingest", json={"workouts": [RUN]}, headers=AUTH)
    assert sent == []


def test_the_request_has_only_the_days_and_the_key_in_a_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[urllib.request.Request] = []

    class Opener:
        def open(self, request: urllib.request.Request, timeout: float) -> nullcontext[None]:
            requests.append(request)
            return nullcontext()

    embalo = Embalo(URL + "/", KEY, ZoneInfo("America/Fortaleza"))
    monkeypatch.setattr(embalo, "_opener", Opener())
    embalo._post(["2026-12-21"])
    [request] = requests
    assert request.full_url == URL + "/api/workouts"
    assert request.get_method() == "POST"
    assert request.get_header("X-vercel-protection-bypass") == KEY
    assert json.loads(request.data) == {  # type: ignore[arg-type]
        "format": "embalo-workouts-1",
        "days": ["2026-12-21"],
    }


def test_a_failed_notice_keeps_the_upload_and_hides_the_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(self: Embalo, days: list[str]) -> None:
        raise urllib.error.HTTPError(f"{URL}?{KEY}", 302, KEY, Message(), None)

    monkeypatch.setattr(Embalo, "_post", refuse)
    with caplog.at_level(logging.WARNING):
        answer = client().post("/ingest", json={"workouts": [RUN]}, headers=AUTH)
    assert answer.json()["workouts"] == 1
    assert "HTTPError 302" in caplog.text
    assert KEY not in caplog.text and URL not in caplog.text


def test_a_redirect_is_not_followed_and_the_address_must_be_https() -> None:
    assert _NoRedirect().redirect_request() is None
    with pytest.raises(RuntimeError, match="https"):
        Embalo("http://embalo.invalid", KEY, ZoneInfo("America/Fortaleza"))


def test_the_two_variables_come_together(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INGEST_TOKEN", "a")
    monkeypatch.setenv("MCP_TOKEN", "b")
    monkeypatch.setenv("EMBALO_URL", URL)
    monkeypatch.delenv("EMBALO_KEY", raising=False)
    with pytest.raises(RuntimeError, match="together"):
        Settings.from_env()
    monkeypatch.setenv("EMBALO_KEY", KEY)
    assert Settings.from_env().embalo_key == KEY
