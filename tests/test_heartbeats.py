"""The beats behind each HRV reading: how they arrive, stay and come back. All made up."""

import json
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError
from starlette.testclient import TestClient

from health_sync.app import Settings, build_app
from health_sync.metrics import METRICS
from health_sync.models import IngestPayload
from health_sync.service import HealthService, beat_runs
from health_sync.store import MemoryStore

TZ = ZoneInfo("America/Fortaleza")
# 60 bpm is a beat a second. The one at 5.9 s says 67 bpm, 0.9 s after a beat that is not here.
BEATS = [[1.0, 60], [2.0, 60], [2.9, 67], [5.9, 67], [6.7, 75]]


def series(day: int = 14, hour: int = 3, **other: Any) -> dict[str, Any]:
    start = datetime(2026, 12, day, hour, tzinfo=TZ)
    return {
        "start": start.isoformat(),
        "end": (start + timedelta(seconds=60)).isoformat(),
        "source": "Watch",
        "beats": BEATS,
        **other,
    }


def reading(of: dict[str, Any], value: float) -> dict[str, Any]:
    """The HRV sample that goes with a series."""
    return {"type": "hrv", "value": value, "unit": "ms"} | {
        k: of[k] for k in ("start", "end", "source")
    }


@pytest.fixture
def store() -> MemoryStore:
    return MemoryStore()


@pytest.fixture
def service(store: MemoryStore) -> HealthService:
    return HealthService(store, TZ)


async def upload(service: HealthService, *heartbeats: dict, **other: object) -> int:
    payload = IngestPayload.model_validate({"heartbeats": list(heartbeats), **other})
    return (await service.ingest(payload))["objects_written"]


async def test_beats_come_back_in_runs_with_their_hrv_reading(service: HealthService) -> None:
    first, second = series(hour=3), series(hour=5, beats=[[0.5, 80]])
    await upload(service, second, first, samples=[reading(first, 43.21)])
    out = await service.heartbeats(date(2026, 12, 14), date(2026, 12, 14))
    assert (out["total"], out["limit"], out["truncated"]) == (2, 50, False)
    assert out["series"] == [
        {
            "start": "2026-12-14T03:00:00-03:00",
            "end": "2026-12-14T03:01:00-03:00",
            "source": "Watch",
            "hrv_sdnn_ms": 43.2,
            "beats": 5,
            # beats were lost before 5.9 s, so no interval goes across
            "runs": [
                {"first_beat_s": 1.0, "intervals_ms": [1000, 900]},
                {"first_beat_s": 5.9, "intervals_ms": [800]},
            ],
        },
        {
            "start": "2026-12-14T05:00:00-03:00",
            "end": "2026-12-14T05:01:00-03:00",
            "source": "Watch",
            "hrv_sdnn_ms": None,  # its reading is not on the server
            "beats": 1,
            "runs": [{"first_beat_s": 0.5, "intervals_ms": []}],
        },
    ]


async def test_one_object_a_day_and_resending_writes_nothing(
    service: HealthService, store: MemoryStore
) -> None:
    sent = [series(13, 23), series(14, 3), series(14, 5)]
    assert await upload(service, *sent) == 2
    assert await store.list_keys("heartbeats/") == [
        "heartbeats/2026-12-13.json",
        "heartbeats/2026-12-14.json",
    ]
    assert await upload(service, *sent) == 0
    assert await upload(service, series(14, 3, beats=[[1, 70]])) == 1  # same reading, new beats
    out = await service.heartbeats(date(2026, 12, 14), date(2026, 12, 14))
    assert [x["beats"] for x in out["series"]] == [1, 5]


async def test_a_series_is_one_reading_so_another_source_is_another_series(
    service: HealthService,
) -> None:
    start = series()["start"]
    watch, other, instant = series(), series(source="Other"), series(end=start, beats=[[0, 60]])
    await upload(service, watch, other, instant, samples=[reading(watch, 43.2)])
    assert await upload(service, instant, other, watch) == 0  # in any order
    out = await service.heartbeats(date(2026, 12, 14), date(2026, 12, 14))
    assert [(x["end"] == start, x["source"], x["hrv_sdnn_ms"]) for x in out["series"]] == [
        (True, "Watch", None),
        (False, "Watch", 43.2),
        (False, "Other", None),
    ]


async def test_a_series_across_midnight_stays_with_its_reading(service: HealthService) -> None:
    start, end = "2026-12-14T23:59:30-03:00", "2026-12-15T00:00:30-03:00"
    late = series(start=start, end=end, beats=[[29, 60], [30, 60], [60, 2]])
    await upload(service, late, samples=[reading(late, 43.2)])
    for day, found in ((14, [43.2]), (15, [])):
        out = await service.heartbeats(date(2026, 12, day), date(2026, 12, day))
        assert [x["hrv_sdnn_ms"] for x in out["series"]] == found
        assert out["total"] == len(found)  # a day without series is an empty answer


async def test_an_hrv_total_of_the_day_or_in_another_unit_is_not_the_reading(
    service: HealthService,
) -> None:
    old = {
        "type": "hrv",
        "start": "2026-12-14T00:00:00-03:00",
        "end": "2026-12-14T23:59:00-03:00",
        "value": 50,
        "daily_aggregate": True,
    }
    await upload(service, samples=[old])
    sent = series()
    samples = [reading(sent, 43.2)]
    # On the first day of an unbroken upload the total stays and the readings do not enter.
    await upload(service, sent, samples=samples, hrv_complete="true")
    day = date(2026, 12, 14)
    assert (await service.samples("hrv", day, day))["total"] == 1
    assert [x["hrv_sdnn_ms"] for x in (await service.heartbeats(day, day))["series"]] == [None]
    await upload(service, samples=[{**samples[0], "value": 0.0432, "unit": "s"}])
    assert [x["hrv_sdnn_ms"] for x in (await service.heartbeats(day, day))["series"]] == [None]


async def test_an_unbroken_upload_clears_what_health_no_longer_has(
    service: HealthService,
) -> None:
    sent = [series(day) for day in (11, 12, 13, 14)]
    await upload(service, *sent, samples=[reading(x, 40) for x in sent])
    # HRV readings alone say nothing about the beats: the Shortcut sends only the readings.
    kept = [sent[0], sent[2], sent[3]]
    await upload(service, samples=[reading(x, 40) for x in kept], hrv_complete="true")
    first, last = date(2026, 12, 11), date(2026, 12, 14)
    out = await service.heartbeats(first, last)
    assert [x["hrv_sdnn_ms"] for x in out["series"]] == [40, None, 40, 40]
    # The one from the 12th is gone; the ends stay, as in any other type.
    assert await upload(service, sent[0], sent[2], heartbeats_complete="true") == 1
    out = await service.heartbeats(first, last)
    assert [x["start"][8:10] for x in out["series"]] == ["11", "13", "14"]


async def test_they_are_not_one_more_metric(service: HealthService) -> None:
    assert (await service.overview())["heartbeats"] is None
    await upload(service, series(12), series(14))
    overview = await service.overview()
    assert overview["heartbeats"] == {
        "first_day": "2026-12-12",
        "last_day": "2026-12-14",
        "days": 2,
    }
    assert overview["coverage"] == {} and overview["no_data"] == list(METRICS)
    assert overview["status"]["by_type"]["heartbeats"]["samples"] == 2


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"start": "2026-12-14T03:00:00"}, "must carry a UTC offset"),
        ({"end": "2026-12-14T02:00:00-03:00"}, "end is before start"),
        ({"beats": []}, "at least 1 item"),
        ({"beats": [[2, 60], [1.5, 60]]}, "in time order.* 1.5 s comes after the one at 2 s"),
        ({"beats": [[1, 60], [1, 60]]}, "in time order"),
        ({"beats": [[1, 60], [61, 60]]}, "61 s is after the end.*seconds after the start"),
        ({"beats": [[1, 60], [-1, 60]]}, r"beats\.1\.0\n.*greater than or equal to 0"),
        ({"beats": [[1, 60], [2, 0]]}, r"beats\.1\.1\n.*greater than 0"),
        ({"beats": [[1, 60], [2, "x"]]}, r"beats\.1\.1\n.*valid number"),
        ({"beats": [[1, 60], [2, "60"]]}, r"beats\.1\.1\n.*valid number"),
        ({"beats": [[1, 60], [2, True]]}, r"beats\.1\.1\n.*valid number"),
        ({"beats": [[1, 60], [2, float("nan")]]}, r"beats\.1\.1\n.*finite number"),
        ({"beats": [[1, 60], [float("inf"), 60]]}, r"beats\.1\.0\n.*finite number"),
        ({"beats": [[1]]}, "Field required"),
        ({"beats": ["1"]}, "valid tuple"),
    ],
)
def test_a_bad_series_is_refused(change: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        IngestPayload.model_validate({"heartbeats": [series(**change)]})


def test_a_beat_may_fall_on_the_start_and_on_the_end() -> None:
    # The end has no fraction of a second, and the last beat may fall within it.
    sent = [series(beats=[[0, 60], [60, 60], [60.99, 60]])]
    assert len(IngestPayload.model_validate({"heartbeats": sent}).heartbeats[0].beats) == 3


def test_a_pulse_too_slow_to_exist_does_not_break_the_reading() -> None:
    assert beat_runs([(1, 1e-320), (2, 60)]) == [{"first_beat_s": 1, "intervals_ms": [1000]}]


async def test_few_days_and_few_series_at_a_time(service: HealthService) -> None:
    await upload(service, *[series(14, hour) for hour in range(5)])
    day = date(2026, 12, 14)
    out = await service.heartbeats(day - timedelta(days=6), day, limit=2)
    assert (len(out["series"]), out["total"], out["limit"], out["truncated"]) == (2, 5, 2, True)
    with pytest.raises(ValueError, match="8 days"):
        await service.heartbeats(day - timedelta(days=7), day)
    for limit in (0, 101):
        with pytest.raises(ValueError, match="limit must be 1 to 100"):
            await service.heartbeats(day, day, limit)


def test_over_http_and_mcp() -> None:
    app = build_app(Settings(ingest_token="ingest", mcp_token="mcp"), MemoryStore())
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "Authorization": "Bearer mcp",
    }
    with TestClient(app) as client:

        def post(**change: Any) -> Any:
            body = {"heartbeats": [series(**change)]}
            return client.post("/ingest", json=body, headers={"Authorization": "Bearer ingest"})

        def ask(start: str, **more: int) -> Any:
            arguments = {"start_date": start, "end_date": "2026-12-14", **more}
            params = {"name": "get_heartbeats", "arguments": arguments}
            call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
            return client.post("/mcp", content=json.dumps(call), headers=headers).json()["result"]

        bad, good = post(beats=[[2, 60], [1, 60]]), post()
        answer = ask("2026-12-08")
        refused = [ask("2026-12-07"), ask("2026-12-14", limit=101), ask("2026-12-32")]
    assert (bad.status_code, good.status_code) == (422, 200)
    (detail,) = bad.json()["details"]
    assert detail["loc"] == ["heartbeats", 0] and "in time order" in detail["msg"]
    assert answer["structuredContent"]["series"][0]["beats"] == 5
    # Whoever asks must learn the limit, not just that something went wrong.
    assert all(x["isError"] for x in refused)
    messages = [x["content"][0]["text"].partition(": ")[2] for x in refused]
    assert messages[:2] == ["range too long: 8 days (max 7)", "limit must be 1 to 100"]
    assert "day" in messages[2]
