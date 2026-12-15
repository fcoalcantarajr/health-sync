"""Windowed uploads and the read tools beyond sleep and steps. All data is synthetic."""

from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from health_sync.metrics import METRICS
from health_sync.models import IngestPayload, Sample
from health_sync.service import HealthService, day_stats
from health_sync.store import MemoryStore

TZ = ZoneInfo("America/Fortaleza")


def sample(
    kind: str, start: datetime, value: object, minutes: float = 1, unit: str | None = None
) -> dict[str, Any]:
    end = start + timedelta(minutes=minutes)
    return {
        "type": kind,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "value": value,
        "unit": unit,
        "source": "Watch",
    }


@pytest.fixture
def store() -> MemoryStore:
    return MemoryStore()


@pytest.fixture
def service(store: MemoryStore) -> HealthService:
    return HealthService(store, TZ)


async def upload(
    service: HealthService, *samples: dict[str, Any], **extra: object
) -> dict[str, int]:
    return await service.ingest(IngestPayload.model_validate({"samples": list(samples), **extra}))


def days_ago(days: int, hour: int, minute: int = 0) -> datetime:
    """A moment relative to now: windows are checked against the real clock."""
    day = datetime.now(TZ).date() - timedelta(days=days)
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ)


def at(day: int, hour: int, minute: int = 0) -> datetime:
    """A fixed moment in December 2026 (14/12 is a Monday)."""
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)


# ---- windowed uploads -------------------------------------------------------


async def test_window_drops_what_the_iphone_no_longer_has(service: HealthService) -> None:
    old = sample("heart_rate", days_ago(5, 8), 50)  # before the window: not judged by it
    await upload(
        service,
        old,
        sample("heart_rate", days_ago(2, 8), 60),
        sample("heart_rate", days_ago(1, 8), 70),
        sample("heart_rate", days_ago(1, 9), 71),
        sample("steps", days_ago(1, 8), 100),
    )
    # Since then Health merged the 8:00 reading into a longer one and lost the 9:00 one.
    result = await upload(
        service,
        sample("heart_rate", days_ago(2, 8), 60),
        sample("heart_rate", days_ago(1, 8), 72, minutes=10),
        heart_rate_days=3,
    )
    assert result["stale_removed"] == 2

    yesterday = service.today() - timedelta(days=1)
    metrics = (await service.daily_summary(yesterday))["metrics"]
    assert metrics["heart_rate"] == {"value": 72.0, "unit": "bpm"}
    assert metrics["steps"]["value"] == 100  # other types have their own window
    before = await service.daily_summary(service.today() - timedelta(days=5))
    assert before["metrics"]["heart_rate"]["value"] == 50
    assert (await service.overview())["status"]["last_ingest_removed"] == 2


async def test_window_without_samples_keeps_everything(service: HealthService) -> None:
    await upload(service, sample("heart_rate", days_ago(1, 8), 70))
    result = await upload(
        service,
        sample("steps", days_ago(1, 8), 100),
        heart_rate_days=3,
    )
    assert result["stale_removed"] == 0
    assert (await service.latest("heart_rate"))[0]["value"] == 70


async def test_day_emptied_by_a_window_no_longer_counts(service: HealthService) -> None:
    await upload(service, sample("weight", days_ago(1, 8), 80))
    await upload(service, sample("weight", days_ago(2, 8), 81), weight_days=3)
    coverage = (await service.overview())["coverage"]["weight"]
    day = (service.today() - timedelta(days=2)).isoformat()
    assert (coverage["first_day"], coverage["last_day"], coverage["days"]) == (day, day, 1)


async def test_history_without_a_window_only_adds(service: HealthService) -> None:
    await upload(service, sample("active_energy", days_ago(1, 8), 10))
    daily = sample("active_energy", days_ago(1, 0), 300, minutes=1439)
    assert (await upload(service, daily))["stale_removed"] == 0
    metrics = (await service.daily_summary(service.today() - timedelta(days=1)))["metrics"]
    assert metrics["active_energy"]["value"] == 310


async def test_window_covers_the_night_a_sleep_sample_ends(service: HealthService) -> None:
    night = days_ago(2, 23)
    await upload(service, sample("sleep", night, "Essencial", minutes=60))
    await upload(
        service,
        sample("sleep", night, "REM", minutes=90),
        sleep_days=3,
    )
    nights = await service.sleep(*[service.today() - timedelta(days=1)] * 2)
    assert nights[0]["stages_min"] == {"core": 0.0, "deep": 0.0, "rem": 90.0}


async def test_resending_the_same_data_writes_nothing(
    service: HealthService, store: MemoryStore
) -> None:
    samples = [sample("hrv", days_ago(i, 3), 40 + i) for i in range(3)]
    window = {"hrv_days": "3"}
    assert (await upload(service, *samples, **window))["objects_written"] == 3
    before = dict(store.objects)
    again = await upload(service, *samples, **window)
    assert (again["objects_written"], again["stale_removed"]) == (0, 0)
    data = {k: v for k, v in store.objects.items() if not k.startswith("meta/")}
    assert data == {k: v for k, v in before.items() if not k.startswith("meta/")}


# ---- one day, per kind of metric ----------------------------------------------


@pytest.mark.parametrize(
    ("kind", "readings", "expected"),
    [
        ("active_energy", [(8, 100, "kcal", 1), (9, 418.4, "kJ", 1)], (200.0, None, None)),
        ("distance", [(8, 1500, "m", 1), (9, "0,75", "km", 1)], (2.25, None, None)),
        ("heart_rate", [(8, 50, None, 1), (9, 100, None, 1)], (75.0, 50.0, 100.0)),
        ("stair_up_speed", [(8, "0,456", "m/s", 1)], (0.46, 0.46, 0.46)),
        ("high_hr_events", [(8, "", None, 1), (9, "", None, 1)], (2.0, None, None)),
        ("mindful_min", [(8, "", None, 10), (8, "", None, 15)], (15.0, None, None)),
        ("stand_hours", [(8, "Stood", None, 60), (9, "Idle", None, 60)], (1.0, None, None)),
        # two records of the same hour are one hour standing
        ("stand_hours", [(8, "Stood", None, 60), (8.1, "Stood", None, 50)], (1.0, None, None)),
    ],
)
def test_day_stats(
    kind: str, readings: list[tuple], expected: tuple[float, float | None, float | None]
) -> None:
    samples = [
        Sample.model_validate(sample(kind, at(14, 0) + timedelta(hours=hour), value, minutes, unit))
        for hour, value, unit, minutes in readings
    ]
    stats = day_stats(METRICS[kind], samples)
    assert stats is not None
    assert (stats.value, stats.low, stats.high) == expected
    assert day_stats(METRICS[kind], []) is None


async def test_nightly_readings_belong_to_the_night_they_end(service: HealthService) -> None:
    await upload(service, sample("wrist_temp", at(13, 23), "35,21", minutes=420, unit="degC"))
    monday = (await service.daily_summary(date(2026, 12, 14)))["metrics"]
    assert monday["wrist_temp"] == {"value": 35.2, "unit": "°C"}
    assert "wrist_temp" not in (await service.daily_summary(date(2026, 12, 13)))["metrics"]


# ---- trend, samples, latest ---------------------------------------------------


async def test_trend_of_daily_lows_and_highs(service: HealthService) -> None:
    await upload(service, *[sample("heart_rate", at(14, h), v) for h, v in ((2, 48), (9, 90))])
    trend = await service.trend("heart_rate", date(2026, 12, 14), 7, "min")
    assert (trend["stat"], trend["series"]) == ("min", [{"date": "2026-12-14", "value": 48.0}])
    high = await service.trend("heart_rate", date(2026, 12, 14), 7, "max")
    assert high["average"] == 90.0
    with pytest.raises(ValueError, match="no daily min"):
        await service.trend("steps", date(2026, 12, 14), 7, "min")


async def test_samples_are_ordered_and_capped(service: HealthService) -> None:
    await upload(service, *[sample("heart_rate", at(d, 8), 60 + d) for d in (14, 12, 13)])
    out = await service.samples("heart_rate", date(2026, 12, 12), date(2026, 12, 14), limit=2)
    assert [x["value"] for x in out["samples"]] == [72.0, 73.0]
    assert (out["total"], out["truncated"], out["unit"]) == (3, True, "bpm")
    with pytest.raises(ValueError, match="too long"):
        await service.samples("heart_rate", date(2026, 11, 1), date(2026, 12, 14))
    with pytest.raises(ValueError, match="limit"):
        await service.samples("heart_rate", date(2026, 12, 14), date(2026, 12, 14), limit=0)


async def test_sleep_samples_come_with_stage_names(service: HealthService) -> None:
    await upload(
        service,
        sample("sleep", at(14, 1), "Na Cama", 300),
        sample("sleep", at(14, 1), "Profundo", 30),
    )
    out = await service.samples("sleep", date(2026, 12, 14), date(2026, 12, 14))
    assert sorted(x["value"] for x in out["samples"]) == ["deep", "in_bed"]


async def test_latest_reading_and_latest_total(service: HealthService) -> None:
    assert await service.latest() == []
    await upload(
        service,
        sample("weight", at(1, 7), 81),
        sample("weight", at(12, 7), 80),
        sample("steps", at(12, 9), "1.200"),
        sample("steps", at(14, 9), 300),
        sample("sleep", at(14, 1), "REM", 60),
    )
    weight = (await service.latest("weight"))[0]
    assert (weight["value"], weight["day"], weight["at"]) == (
        80.0,
        "2026-12-12",
        "2026-12-12T07:01:00-03:00",
    )
    latest = {x["metric"]: x for x in await service.latest()}
    assert set(latest) == {"weight", "steps", "sleep"}
    assert latest["steps"]["day_total"] == 300 and "value" not in latest["steps"]
    assert latest["sleep"]["stages_min"]["rem"] == 60.0


# ---- weeks and workouts ---------------------------------------------------------


async def test_weekly_summary(service: HealthService) -> None:
    workout = {
        "activity": "Musculação",
        "start": at(15, 7).isoformat(),
        "end": at(15, 8).isoformat(),
        "energy_kcal": "300",
    }
    await upload(
        service,
        sample("steps", at(7, 9), 1000),  # Monday of the previous week
        sample("steps", at(14, 9), 2000),
        sample("steps", at(16, 9), 4000),
        sample("heart_rate", at(14, 9), 60),
        sample("heart_rate", at(15, 9), 80),
        sample("sleep", at(15, 0), "Essencial", 420),
        workouts=[workout],
    )
    before, week = await service.weekly_summary(date(2026, 12, 17), weeks=2)
    assert (before["week_start"], before["week_end"]) == ("2026-12-07", "2026-12-13")
    assert before["metrics"]["steps"]["total"] == 1000
    assert before["sleep"] == {"nights": 0, "average_hours_asleep": None}
    assert week["week_start"] == "2026-12-14"
    assert week["metrics"]["steps"] == {
        "unit": "count",
        "days": 2,
        "daily_average": 3000.0,
        "total": 6000.0,
    }
    heart = week["metrics"]["heart_rate"]
    assert (heart["daily_average"], heart["min"], heart["max"]) == (70.0, 60.0, 80.0)
    assert week["sleep"] == {"nights": 1, "average_hours_asleep": 7.0}
    assert week["workouts"] == {
        "count": 1,
        "minutes": 60.0,
        "energy_kcal": 300.0,
        "activities": ["Musculação"],
    }
    with pytest.raises(ValueError, match="weeks"):
        await service.weekly_summary(date(2026, 12, 17), weeks=13)


async def test_heart_rate_during_workouts(service: HealthService) -> None:
    run = {"activity": "Corrida", "start": at(14, 6).isoformat(), "end": at(14, 6, 30).isoformat()}
    walk = {"activity": "Caminhada", "start": at(14, 18).isoformat(), "end": at(14, 19).isoformat()}
    long = {"activity": "Trilha", "start": at(13, 8).isoformat(), "end": at(13, 12).isoformat()}
    await upload(
        service,
        sample("heart_rate", at(14, 5, 59), 70),  # before the run: not part of it
        sample("heart_rate", at(14, 6, 1), 100),
        sample("heart_rate", at(14, 6, 1), 120, minutes=0.5),
        sample("heart_rate", at(14, 6, 20), 160),
        sample("heart_rate", at(13, 9), 110),
        workouts=[run, walk, long],
    )
    out = await service.workout_heart_rate(date(2026, 12, 13), date(2026, 12, 14))
    by_activity = {w["activity"]: w["heart_rate"] for w in out}
    assert by_activity["Caminhada"] is None
    run_hr = by_activity["Corrida"]
    assert (run_hr["average"], run_hr["min"], run_hr["max"]) == (126.7, 100.0, 160.0)
    assert run_hr["series"] == [{"minute": 1, "bpm": 110.0}, {"minute": 20, "bpm": 160.0}]
    # a four-hour workout is thinned to at most 120 points
    assert by_activity["Trilha"]["minutes_per_point"] == 2
    assert by_activity["Trilha"]["series"] == [{"minute": 60, "bpm": 110.0}]
