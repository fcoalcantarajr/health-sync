import json

import boto3
import pytest
from moto import mock_aws
from starlette.testclient import TestClient

from health_sync.app import Settings, build_app, create_app
from health_sync.store import MemoryStore, S3Store

INGEST = "ingest-secret"
MCP = "mcp-secret"
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}

PAYLOAD = {
    "samples": [
        {
            "type": "resting_hr",
            "start": "2026-12-14T07:00:00-03:00",
            "end": "2026-12-14T07:00:00-03:00",
            "value": "58",
        }
    ]
}


@pytest.fixture
def client() -> TestClient:
    app = build_app(Settings(ingest_token=INGEST, mcp_token=MCP), MemoryStore())
    with TestClient(app) as c:
        yield c


def rpc(method: str, params: dict | None = None) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})


def test_health_is_public(client: TestClient) -> None:
    assert client.get("/health").json() == {"status": "ok"}


def test_ingest_auth_and_validation(client: TestClient) -> None:
    assert client.post("/ingest", json=PAYLOAD).status_code == 401
    bad = client.post("/ingest", json={"samples": [{"type": "x"}]}, headers=_auth(INGEST))
    assert bad.status_code == 422
    ok = client.post("/ingest", json=PAYLOAD, headers=_auth(INGEST))
    assert ok.status_code == 200
    assert ok.json() == {
        "ok": True,
        "samples": 1,
        "workouts": 0,
        "windows": 0,
        "objects_written": 1,
        "stale_removed": 0,
    }


def test_types_without_a_value_do_not_cost_the_group_they_come_in(client: TestClient) -> None:
    times = {"start": "2026-12-14T08:00:00-03:00", "end": "2026-12-14T08:05:00-03:00"}
    bare = {**times, "value": "", "unit": "", "source": ""}
    types = {
        "mindful_min": bare,
        "high_hr_events": bare,
        "daylight_min": {**times, "value": "5", "unit": "min", "source": "Watch"},
    }
    group = {f"{kind}_{k}": v for kind, columns in types.items() for k, v in columns.items()}
    sent = client.post("/ingest?reply=text", json=group, headers=_auth(INGEST))
    assert (sent.status_code, sent.text) == (200, "accepted")
    day = client.post(
        "/mcp",
        content=rpc(
            "tools/call", {"name": "get_daily_summary", "arguments": {"date": "2026-12-14"}}
        ),
        headers={**MCP_HEADERS, **_auth(MCP)},
    ).json()["result"]["structuredContent"]
    assert {kind: x["value"] for kind, x in day["metrics"].items()} == {
        "mindful_min": 5.0,
        "high_hr_events": 1.0,
        "daylight_min": 5.0,
    }


def test_an_unfinished_sync_says_which_groups_arrived(client: TestClient) -> None:
    def recent(*groups: str, minutes: str = "60") -> str:
        params: dict[str, str | list[str]] = {"minutes": minutes, "group": list(groups)}
        return client.get("/ingest/recent", params=params, headers=_auth(INGEST)).text

    assert recent("steps") == "due"
    sample = {"start": "2026-12-14T08:00:00-03:00", "end": "2026-12-14T08:05:00-03:00"}
    readings = [{**sample, "type": kind, "value": 1} for kind in ("steps", "weight")]
    client.post("/ingest", json={"samples": readings}, headers=_auth(INGEST))
    assert recent("steps", "steps,distance", "weight,steps") == "due [1] [3]"
    assert recent("steps", minutes="0") == "due"  # too long ago
    assert recent("", "no-such-type") == "due"
    assert recent() == "due"  # version 9 of the Shortcut lists no groups: it sends them all
    client.post("/ingest", json={"sync_finished": "true"}, headers=_auth(INGEST))
    assert recent("steps", "distance") == "recent"


def test_shortcut_skips_a_run_right_after_a_full_sync(client: TestClient) -> None:
    def recent(**params: str) -> tuple[int, str]:
        resp = client.get("/ingest/recent", params=params, headers=_auth(INGEST))
        return resp.status_code, resp.text

    assert client.get("/ingest/recent").status_code == 401
    assert recent() == (200, "due")
    one_type = client.post("/ingest?reply=text", json=PAYLOAD, headers=_auth(INGEST))
    assert one_type.text == "accepted"
    assert recent() == (200, "due")  # one type is not a full sync
    client.post("/ingest", json={"sync_finished": "true"}, headers=_auth(INGEST))
    assert recent() == (200, "recent")
    assert recent(minutes="0") == (200, "due")
    assert recent(minutes="x")[0] == 422
    assert client.post("/ingest?reply=text", json={"samples": 1}, headers=_auth(INGEST)).text != (
        "accepted"
    )


def test_ingest_rejects_huge_body(client: TestClient) -> None:
    big = b"{" + b" " * (5 * 1024 * 1024 + 1) + b"}"
    assert client.post("/ingest", content=big, headers=_auth(INGEST)).status_code == 413
    assert client.get("/health").status_code == 200


def test_ingest_rejects_huge_streamed_body_without_length(client: TestClient) -> None:
    def chunks():  # no Content-Length: sent as chunked transfer
        for _ in range(6):
            yield b" " * (1024 * 1024)

    resp = client.post("/ingest", content=chunks(), headers=_auth(INGEST))
    assert resp.status_code == 413
    mcp = {**MCP_HEADERS, **_auth(MCP)}
    overview = client.post(
        "/mcp",
        content=rpc("tools/call", {"name": "get_health_overview", "arguments": {}}),
        headers=mcp,
    )
    assert overview.json()["result"]["structuredContent"]["status"] is None


def test_mcp_requires_token(client: TestClient) -> None:
    assert client.post("/mcp", content=rpc("tools/list"), headers=MCP_HEADERS).status_code == 401
    wrong = {**MCP_HEADERS, **_auth("nope")}
    assert client.post("/mcp", content=rpc("tools/list"), headers=wrong).status_code == 401


def test_tokens_are_not_interchangeable(client: TestClient) -> None:
    ingest_on_mcp = {**MCP_HEADERS, **_auth(INGEST)}
    assert client.post("/mcp", content=rpc("tools/list"), headers=ingest_on_mcp).status_code == 401
    assert client.post("/ingest", json=PAYLOAD, headers=_auth(MCP)).status_code == 401


def test_token_in_path_is_not_accepted(client: TestClient) -> None:
    resp = client.post(f"/k/{MCP}/mcp", content=rpc("tools/list"), headers=MCP_HEADERS)
    assert resp.status_code in (401, 404)


def test_mcp_tools(client: TestClient) -> None:
    client.post("/ingest", json=PAYLOAD, headers=_auth(INGEST))
    url, headers = "/mcp", {**MCP_HEADERS, **_auth(MCP)}

    listed = client.post(url, content=rpc("tools/list"), headers=headers)
    assert listed.status_code == 200, listed.text
    names = {t["name"] for t in listed.json()["result"]["tools"]}
    assert names == {
        "get_health_overview",
        "get_daily_summary",
        "get_weekly_summary",
        "get_sleep",
        "get_workouts",
        "get_workout_heart_rate",
        "get_trend",
        "get_samples",
        "get_latest",
        "get_heartbeats",
        "get_circadian_windows",
    }

    called = client.post(
        url,
        content=rpc(
            "tools/call", {"name": "get_daily_summary", "arguments": {"date": "2026-12-14"}}
        ),
        headers=headers,
    )
    result = called.json()["result"]
    assert result["structuredContent"]["resting_hr_bpm"] == 58

    latest = client.post(
        url,
        content=rpc("tools/call", {"name": "get_latest", "arguments": {"metric": "resting_hr"}}),
        headers=headers,
    ).json()["result"]
    assert json.loads(latest["content"][0]["text"])["value"] == 58
    wrong = client.post(
        url,
        content=rpc(
            "tools/call",
            {"name": "get_samples", "arguments": {"metric": "x", "start_date": "2026-12-14"}},
        ),
        headers=headers,
    ).json()["result"]
    assert wrong["isError"] is True


def test_goals_go_from_the_upload_to_the_daily_summary(client: TestClient) -> None:
    def todays_goals() -> dict | None:
        call = rpc("tools/call", {"name": "get_daily_summary", "arguments": {}})
        answer = client.post("/mcp", content=call, headers={**MCP_HEADERS, **_auth(MCP)})
        return answer.json()["result"]["structuredContent"].get("goals")

    bad = {**PAYLOAD, "goal_active_energy": "0", "goal_exercise_min": "x", "goal_stand_hours": "12"}
    refused = client.post("/ingest", json=bad, headers=_auth(INGEST))
    assert refused.status_code == 422
    named = [x["loc"] for x in refused.json()["details"]]
    assert named == [["goal_active_energy"], ["goal_exercise_min"]]
    assert todays_goals() is None  # the whole upload is refused, the valid goal included

    goals = {"goal_active_energy": "1.200", "goal_stand_hours": ""}
    accepted = client.post("/ingest", json=goals, headers=_auth(INGEST))
    assert (accepted.status_code, accepted.json()["objects_written"]) == (200, 1)
    assert todays_goals() == {
        "active_energy": {"goal": 1200.0, "value": None, "unit": "kcal", "met": None}
    }


def test_listed_goals_reach_the_day_they_are_about(client: TestClient) -> None:
    row = {"date": "2026-07-05", "goal_active_energy": 500, "goal_exercise_min": 30}
    bad = client.post("/ingest", json={"goals": [row, {"date": "x"}]}, headers=_auth(INGEST))
    assert (bad.status_code, bad.json()["details"][0]["loc"]) == (422, ["goals", 1, "date"])
    assert client.post("/ingest", json={"goals": [row]}, headers=_auth(INGEST)).status_code == 200
    call = rpc("tools/call", {"name": "get_daily_summary", "arguments": {"date": "2026-07-05"}})
    answer = client.post("/mcp", content=call, headers={**MCP_HEADERS, **_auth(MCP)}).json()
    goals = answer["result"]["structuredContent"]["goals"]
    assert {key: x["goal"] for key, x in goals.items()} == {
        "active_energy": 500,
        "exercise_min": 30,
    }


def test_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("INGEST_TOKEN", raising=False)
    monkeypatch.delenv("MCP_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="INGEST_TOKEN"):
        Settings.from_env()
    monkeypatch.setenv("INGEST_TOKEN", "a")
    monkeypatch.setenv("MCP_TOKEN", "b")
    assert Settings.from_env() == Settings("a", "b", "America/Fortaleza")


async def test_s3_store_and_create_app(monkeypatch: pytest.MonkeyPatch) -> None:
    with mock_aws():
        await _s3_roundtrip(monkeypatch)


async def _s3_roundtrip(monkeypatch: pytest.MonkeyPatch) -> None:
    boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="health-sync-test")
    for k, v in {
        "BUCKET": "health-sync-test",
        "ENDPOINT": "https://s3.amazonaws.com",
        "ACCESS_KEY_ID": "x",
        "SECRET_ACCESS_KEY": "y",
        "REGION": "us-east-1",
        "INGEST_TOKEN": "a",
        "MCP_TOKEN": "b",
    }.items():
        monkeypatch.setenv(k, v)
    assert create_app() is not None

    store = S3Store(
        bucket="health-sync-test",
        endpoint="https://s3.amazonaws.com",
        access_key_id="x",
        secret_access_key="y",
        region="us-east-1",
    )
    assert await store.get_json("missing.json") is None
    await store.put_json("a/1.json", {"v": 1})
    await store.put_json("a/2.json", {"v": 2})
    assert await store.get_json("a/1.json") == {"v": 1}
    assert await store.list_keys("a/") == ["a/1.json", "a/2.json"]
    await store.delete("a/1.json")
    await store.delete("a/missing.json")  # deleting nothing is fine
    assert await store.list_keys("a/") == ["a/2.json"]


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}
