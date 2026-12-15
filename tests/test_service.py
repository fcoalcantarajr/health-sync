from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from health_sync.models import IngestPayload, Sample
from health_sync.service import HealthService, night_of, sleep_stage, summarize_sleep
from health_sync.store import MemoryStore

TZ = ZoneInfo("America/Fortaleza")


def s(kind: str, start: str, end: str, value: object, source: str = "Watch") -> dict:
    return {"type": kind, "start": start, "end": end, "value": value, "source": source}


@pytest.mark.parametrize(
    ("raw", "stage"),
    [
        ("In Bed", "in_bed"),
        ("Na Cama", "in_bed"),
        ("Asleep", "asleep"),
        ("Asleep (Unspecified)", "asleep"),
        ("Dormindo (não especificado)", "asleep"),
        ("Asleep Core", "core"),
        ("Essencial", "core"),
        ("Sono Profundo", "deep"),
        ("REM", "rem"),
        ("Acordado", "awake"),
        ("Sem Dormir", "awake"),
        ("3", "core"),
        ("something", "unknown"),
    ],
)
def test_sleep_stage(raw: str, stage: str) -> None:
    assert sleep_stage(raw) == stage


def test_night_of() -> None:
    assert night_of(datetime.fromisoformat("2026-12-14T06:30:00-03:00"), TZ) == date(2026, 12, 14)
    assert night_of(datetime.fromisoformat("2026-12-13T23:10:00-03:00"), TZ) == date(2026, 12, 14)


def test_summarize_sleep_prefers_stages_and_merges_overlaps() -> None:
    samples = [
        Sample.model_validate(x)
        for x in [
            s(
                "sleep",
                "2026-12-13T22:30:00-03:00",
                "2026-12-14T06:30:00-03:00",
                "In Bed",
                "iPhone",
            ),
            s(
                "sleep",
                "2026-12-13T23:00:00-03:00",
                "2026-12-14T06:00:00-03:00",
                "Asleep",
                "iPhone",
            ),
            s("sleep", "2026-12-13T23:00:00-03:00", "2026-12-14T01:00:00-03:00", "Core"),
            s("sleep", "2026-12-14T00:30:00-03:00", "2026-12-14T02:00:00-03:00", "Core"),
            s("sleep", "2026-12-14T02:00:00-03:00", "2026-12-14T03:00:00-03:00", "Deep"),
            s("sleep", "2026-12-14T03:00:00-03:00", "2026-12-14T03:20:00-03:00", "Awake"),
            s("sleep", "2026-12-14T03:20:00-03:00", "2026-12-14T04:20:00-03:00", "REM"),
        ]
    ]
    out = summarize_sleep(samples, TZ)
    assert out is not None
    assert out["stages_min"] == {"core": 180.0, "deep": 60.0, "rem": 60.0}
    assert out["asleep_min"] == 300.0  # 23:00-03:00 + 03:20-04:20, unspecified ignored
    assert out["awake_min"] == 20.0
    assert out["in_bed_min"] == 480.0
    assert out["bedtime"] == "2026-12-13T22:30:00-03:00"
    assert out["wake_time"] == "2026-12-14T06:30:00-03:00"


def test_summarize_sleep_without_stages() -> None:
    samples = [
        Sample.model_validate(
            s("sleep", "2026-12-13T23:00:00-03:00", "2026-12-14T06:00:00-03:00", "Asleep")
        )
    ]
    out = summarize_sleep(samples, TZ)
    assert out is not None
    assert out["asleep_min"] == 420.0
    assert out["stages_min"] is None


def test_summarize_sleep_empty() -> None:
    assert summarize_sleep([], TZ) is None


def test_in_bed_counts_only_in_bed_samples() -> None:
    # The Health app shows "in bed" from the in-bed samples even when sleep runs past them.
    samples = [
        Sample.model_validate(x)
        for x in [
            s("sleep", "2026-12-12T18:00:00-03:00", "2026-12-12T21:00:00-03:00", "Essencial"),
            s("sleep", "2026-12-13T03:00:00-03:00", "2026-12-13T07:00:00-03:00", "Na Cama"),
            s("sleep", "2026-12-13T03:00:00-03:00", "2026-12-13T07:00:00-03:00", "REM"),
        ]
    ]
    out = summarize_sleep(samples, TZ)
    assert out is not None
    assert out["in_bed_min"] == 240.0
    assert out["asleep_min"] == 420.0


async def test_session_crossing_six_pm_counts_in_the_later_night(service: HealthService) -> None:
    # An afternoon nap that runs on into the evening: its samples ending before 18:00
    # are stored under night 12, but the Health app counts the whole session in night 13.
    payload = IngestPayload.model_validate(
        {
            "samples": [
                s("sleep", "2026-12-11T23:00:00-03:00", "2026-12-12T07:00:00-03:00", "Essencial"),
                s("sleep", "2026-12-12T16:00:00-03:00", "2026-12-12T16:30:00-03:00", "Profundo"),
                s("sleep", "2026-12-12T16:30:00-03:00", "2026-12-12T16:35:00-03:00", "Sem Dormir"),
                s("sleep", "2026-12-12T16:35:00-03:00", "2026-12-12T17:30:00-03:00", "Essencial"),
                s("sleep", "2026-12-12T17:30:00-03:00", "2026-12-12T20:00:00-03:00", "REM"),
                s("sleep", "2026-12-13T02:00:00-03:00", "2026-12-13T06:00:00-03:00", "Essencial"),
            ]
        }
    )
    await service.ingest(payload)
    nights = {
        n["night_ending"]: n for n in await service.sleep(date(2026, 12, 12), date(2026, 12, 13))
    }
    assert nights["2026-12-12"]["asleep_min"] == 480.0  # 23:00-07:00 only
    assert nights["2026-12-13"]["asleep_min"] == 30 + 55 + 150 + 240
    assert nights["2026-12-13"]["awake_min"] == 5.0
    assert nights["2026-12-13"]["bedtime"] == "2026-12-12T16:00:00-03:00"
    # single-night reads see the whole session too
    assert (await service.daily_summary(date(2026, 12, 12)))["sleep"]["asleep_min"] == 480.0
    trend = await service.trend("sleep", date(2026, 12, 13), 2)
    assert [p["value"] for p in trend["series"]] == [8.0, 7.92]


@pytest.fixture
def service() -> HealthService:
    return HealthService(MemoryStore(), TZ)


async def test_ingest_is_idempotent_and_aggregates(service: HealthService) -> None:
    payload = IngestPayload.model_validate(
        {
            "samples": [
                s(
                    "steps",
                    "2026-12-14T00:00:00-03:00",
                    "2026-12-14T23:59:59-03:00",
                    "8.432",
                    "Health",
                ),
                s("resting_hr", "2026-12-14T07:00:00-03:00", "2026-12-14T07:00:00-03:00", 58),
                s("hrv", "2026-12-14T03:00:00-03:00", "2026-12-14T03:01:00-03:00", "40,5"),
                s("hrv", "2026-12-14T05:00:00-03:00", "2026-12-14T05:01:00-03:00", "50,5"),
                s("sleep", "2026-12-13T23:00:00-03:00", "2026-12-14T06:00:00-03:00", "Asleep"),
            ],
            "workouts": [
                {
                    "activity": "Corrida",
                    "start": "2026-12-14T06:00:00-03:00",
                    "end": "2026-12-14T06:40:00-03:00",
                    "energy_kcal": "350",
                }
            ],
        }
    )
    first = await service.ingest(payload)
    await service.ingest(payload)  # resend: must not double count
    assert first == {"samples": 5, "workouts": 1, "objects_written": 5}

    day = await service.daily_summary(date(2026, 12, 14))
    assert day["steps"] == 8432
    assert day["resting_hr_bpm"] == 58
    assert day["hrv_sdnn_ms"] == 45.5
    assert day["sleep"]["asleep_min"] == 420.0
    assert [w["activity"] for w in day["workouts"]] == ["Corrida"]

    # an updated daily step total replaces the earlier one (same key)
    update = IngestPayload.model_validate(
        {
            "samples": [
                s("steps", "2026-12-14T00:00:00-03:00", "2026-12-14T23:59:59-03:00", 9000, "Health")
            ]
        }
    )
    await service.ingest(update)
    assert (await service.daily_summary(date(2026, 12, 14)))["steps"] == 9000

    nights = await service.sleep(date(2026, 12, 13), date(2026, 12, 14))
    assert [n["night_ending"] for n in nights] == ["2026-12-14"]
    assert len(await service.workouts(date(2026, 12, 14), date(2026, 12, 14))) == 1

    trend = await service.trend("hrv", date(2026, 12, 15), 3)
    assert trend["days_with_data"] == 1 and trend["average"] == 45.5
    sleep_trend = await service.trend("sleep", date(2026, 12, 14), 1)
    assert sleep_trend["series"] == [{"date": "2026-12-14", "value": 7.0}]
    empty = await service.trend("steps", date(2026, 1, 1), 2)
    assert empty["average"] is None

    overview = await service.overview()
    assert overview["coverage"]["steps"] == {
        "first_day": "2026-12-14",
        "last_day": "2026-12-14",
        "days": 1,
    }
    assert overview["coverage"]["workouts"]["days"] == 1
    assert overview["status"]["last_ingest_samples"] == 1


async def test_range_limits(service: HealthService) -> None:
    with pytest.raises(ValueError, match="before"):
        await service.sleep(date(2026, 12, 14), date(2026, 12, 1))
    with pytest.raises(ValueError, match="too long"):
        await service.workouts(date(2026, 1, 1), date(2026, 12, 1))
    with pytest.raises(ValueError, match="at least"):
        await service.trend("steps", date(2026, 12, 1), 0)


def test_parse_date_defaults_to_today(service: HealthService) -> None:
    assert service.parse_date(None) == service.today()
    assert service.parse_date("2026-12-01") == date(2026, 12, 1)
