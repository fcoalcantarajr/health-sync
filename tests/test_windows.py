"""Circadian windows: a CSV that a circadian rhythm app's shortcut keeps. All data is synthetic."""

import asyncio
import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError
from starlette.testclient import TestClient

from health_sync.app import Settings, build_app
from health_sync.models import IngestPayload
from health_sync.service import HealthService
from health_sync.store import MemoryStore

TZ = ZoneInfo("America/Fortaleza")
HEADER = "collected_at,activity,optimal_start"


def csv(*rows: str) -> str:
    return "\n".join([HEADER, *rows]) + "\n"


def line(collected: str, activity: str, start: str) -> str:
    return f'2026-12-{collected}-03:00,"{activity}",2026-12-{start}-03:00'


def ingest(service: HealthService, text: str) -> dict[str, int]:
    return asyncio.run(service.ingest(IngestPayload.model_validate({"windows_csv": text})))


def windows(service: HealthService, first: str, last: str) -> list[dict]:
    return asyncio.run(
        service.circadian_windows(date.fromisoformat(first), date.fromisoformat(last))
    )["days"]


@pytest.fixture
def service() -> HealthService:
    return HealthService(MemoryStore(), TZ)


def test_rows_are_read_with_quotes_blank_lines_and_a_byte_order_mark() -> None:
    text = "﻿" + csv(
        line("14T06:00:00", "Decision Making", "14T10:00:00"),
        "",
        line("14T06:00:00", "Nap, short", "14T14:00:00"),
    )
    payload = IngestPayload.model_validate({"windows_csv": text})
    assert [w.activity for w in payload.windows] == ["Decision Making", "Nap, short"]


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("", "must start with the line"),
        ("activity,start\n", "must start with the line"),
        (csv('2026-12-14T06:00:00-03:00,"Study"'), "line 2 has 2 fields"),
        (csv('2026-12-14T06:00:00,"Study",2026-12-14T10:00:00'), "UTC offset"),
        (csv('2026-12-14T06:00:00-03:00,"",2026-12-14T10:00:00-03:00'), "activity"),
    ],
)
def test_a_bad_file_is_refused_without_quoting_it(text: str, error: str) -> None:
    with pytest.raises(ValidationError) as caught:
        IngestPayload.model_validate({"windows_csv": text})
    assert error in str(caught.value)


def test_each_forecast_is_kept_once_under_the_day_it_is_for(service: HealthService) -> None:
    text = csv(
        line("13T21:00:00", "Study", "14T10:00:00"),  # given the evening before
        line("14T06:00:00", "Nap", "14T14:00:00"),
    )
    assert ingest(service, text)["objects_written"] == 1
    assert ingest(service, text)["objects_written"] == 0  # the whole file again: nothing new
    (day,) = windows(service, "2026-12-13", "2026-12-14")
    assert day["date"] == "2026-12-14"
    assert [(w["activity"], w["start"]) for w in day["windows"]] == [
        ("Study", "2026-12-14T10:00:00-03:00"),
        ("Nap", "2026-12-14T14:00:00-03:00"),
    ]


def test_a_revised_forecast_is_the_latest_and_the_first_one_stays(
    service: HealthService,
) -> None:
    ingest(service, csv(line("14T06:00:00", "Study", "14T10:00:00")))
    ingest(
        service,
        csv(
            line("14T06:00:00", "Study", "14T10:00:00"),
            line("14T09:00:00", "Study", "14T10:30:00"),
            line("14T09:30:00", "Study", "14T10:00:00"),  # back to the first: not new
        ),
    )
    (day,) = windows(service, "2026-12-14", "2026-12-14")
    assert [(w["start"][11:16], w["forecast_at"][11:16], w["latest"]) for w in day["windows"]] == [
        ("10:00", "06:00", False),
        ("10:30", "09:00", True),
    ]


def test_the_overview_and_the_status_tell_the_windows_apart(service: HealthService) -> None:
    ingest(service, csv(line("14T06:00:00", "Study", "14T10:00:00")))
    overview = asyncio.run(service.overview())
    assert overview["coverage"]["circadian_windows"]["days"] == 1
    assert overview["status"]["by_type"]["windows"]["samples"] == 1
    assert "circadian_windows" not in overview["no_data"]


def given(ago: timedelta, for_day: timedelta) -> str:
    now = datetime.now(TZ).replace(microsecond=0)
    return f'{(now - ago).isoformat()},"Study",{(now + for_day).isoformat()}'


@pytest.mark.parametrize(("hours", "stale"), [(23, False), (25, True)])
def test_a_newest_forecast_over_a_day_old_is_flagged(
    service: HealthService, hours: int, stale: bool
) -> None:
    # The newest forecast is for today, and an older one already has a file for tomorrow.
    newest = timedelta(hours=hours)
    ingest(
        service,
        csv(
            given(timedelta(hours=40), timedelta(days=1)),
            given(newest, timedelta(0)),
        ),
    )
    # A range without forecasts still tells: that is when someone asks what happened.
    answer = asyncio.run(service.circadian_windows(date(2020, 1, 1), date(2020, 1, 2)))
    assert answer["days"] == []
    overview = asyncio.run(service.overview())["circadian_forecasts"]
    for found in (answer, overview):
        age = datetime.now(TZ) - datetime.fromisoformat(found["last_forecast_at"])
        assert newest <= age < newest + timedelta(minutes=1)
        assert found["stale"] is stale
        assert ("warning" in found) is stale


def test_without_any_forecast_there_is_nothing_to_flag(service: HealthService) -> None:
    answer = asyncio.run(service.circadian_windows(date(2026, 12, 14), date(2026, 12, 14)))
    assert answer == {"last_forecast_at": None, "stale": False, "days": []}
    assert asyncio.run(service.overview())["circadian_forecasts"] is None


def test_the_tool_answers_over_mcp() -> None:
    store = MemoryStore()
    with TestClient(build_app(Settings("in", "out"), store)) as client:
        sent = client.post(
            "/ingest",
            json={"windows_csv": csv(line("14T06:00:00", "Study", "14T10:00:00"))},
            headers={"Authorization": "Bearer in"},
        )
        assert sent.status_code == 200, sent.text
        refused = client.post(
            "/ingest",
            json={"windows_csv": csv('2026-12-14T06:00:00-03:00,"Secret"')},
            headers={"Authorization": "Bearer in"},
        )
        assert refused.status_code == 422
        assert "line 2" in refused.text and "Secret" not in refused.text  # the file is private
        called = client.post(
            "/mcp",
            content=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "get_circadian_windows",
                        "arguments": {"start_date": "2026-12-14", "end_date": "2026-12-14"},
                    },
                }
            ),
            headers={
                "Authorization": "Bearer out",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
        )
    result = called.json()["result"]
    assert result.get("isError") is not True, result
    (day,) = result["structuredContent"]["days"]
    assert day["windows"][0]["activity"] == "Study"
