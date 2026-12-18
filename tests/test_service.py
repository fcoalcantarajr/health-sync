import asyncio
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from health_sync.models import IngestPayload, Sample
from health_sync.service import (
    HealthService,
    latest_versions,
    night_of,
    sleep_stage,
    summarize_sleep,
)
from health_sync.store import IO_CONCURRENCY, MemoryStore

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
    assert first == {
        "samples": 5,
        "workouts": 1,
        "windows": 0,
        "objects_written": 5,
        "stale_removed": 0,
    }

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
        "label": "steps",
        "unit": "count",
        "first_day": "2026-12-14",
        "last_day": "2026-12-14",
        "days": 1,
    }
    assert overview["coverage"]["workouts"]["days"] == 1
    assert "heart_rate" in overview["no_data"] and "steps" not in overview["no_data"]
    assert overview["status"]["last_ingest_samples"] == 1
    assert set(overview["status"]["by_type"]) == {"steps", "resting_hr", "hrv", "sleep", "workouts"}


async def test_range_limits(service: HealthService) -> None:
    with pytest.raises(ValueError, match="before"):
        await service.sleep(date(2026, 12, 14), date(2026, 12, 1))
    with pytest.raises(ValueError, match="too long"):
        await service.workouts(date(2025, 12, 1), date(2026, 12, 2))  # 367 days
    with pytest.raises(ValueError, match="too long"):
        await service.trend("steps", date(2026, 12, 1), 367)
    with pytest.raises(ValueError, match="at least"):
        await service.trend("steps", date(2026, 12, 1), 0)
    assert await service.workouts(date(2025, 12, 1), date(2026, 12, 1)) == []  # 366 days


async def test_a_year_of_history(service: HealthService) -> None:
    first, days = date(2025, 12, 1), 366
    samples = []
    for i in range(days):
        d = first + timedelta(days=i)
        samples.append(s("steps", f"{d}T10:00:00-03:00", f"{d}T10:30:00-03:00", 1000 + i))
        samples.append(s("sleep", f"{d}T00:00:00-03:00", f"{d}T07:00:00-03:00", "Essencial"))
    written = await service.ingest(IngestPayload.model_validate({"samples": samples}))
    assert written["objects_written"] == 2 * days

    last = first + timedelta(days=days - 1)
    steps = await service.trend("steps", last, days)
    assert steps["days_with_data"] == days
    assert steps["series"][0] == {"date": "2025-12-01", "value": 1000.0}
    assert steps["series"][-1] == {"date": "2026-12-01", "value": 1365.0}
    nights = await service.sleep(first, last)
    assert len(nights) == days and {n["asleep_min"] for n in nights} == {420.0}
    assert (await service.overview())["coverage"]["sleep"]["days"] == days


class CountingStore(MemoryStore):
    """Memory store that records how many calls were in flight at once."""

    def __init__(self) -> None:
        super().__init__()
        self.in_flight = 0
        self.peak = 0

    async def _enter(self) -> None:
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        await asyncio.sleep(0.001)
        self.in_flight -= 1

    async def get_json(self, key: str) -> Any | None:
        await self._enter()
        return await super().get_json(key)

    async def put_json(self, key: str, value: Any) -> None:
        await self._enter()
        await super().put_json(key, value)


async def test_bucket_calls_run_in_parallel_but_bounded() -> None:
    store = CountingStore()
    service = HealthService(store, TZ)
    samples = [
        s(
            "hrv",
            f"{date(2026, 1, 1) + timedelta(days=i)}T03:00:00-03:00",
            f"{date(2026, 1, 1) + timedelta(days=i)}T03:01:00-03:00",
            40,
        )
        for i in range(100)
    ]
    await service.ingest(IngestPayload.model_validate({"samples": samples}))
    assert 1 < store.peak <= IO_CONCURRENCY
    store.peak = 0
    trend = await service.trend("hrv", date(2026, 4, 10), 100)
    assert trend["days_with_data"] == 100
    assert 1 < store.peak <= IO_CONCURRENCY


SLOW_DAY = "samples/hrv/2026-12-02.json"


class FlakyStore(MemoryStore):
    """The first write of `slow` lags; writes of `failing` raise."""

    def __init__(self, failing: str | None = None, slow: str = SLOW_DAY) -> None:
        super().__init__()
        self.failing = failing
        self.slow = slow
        self.lagged = False

    async def put_json(self, key: str, value: Any) -> None:
        if key == self.failing:
            raise RuntimeError("bucket unavailable")
        if key == self.slow and not self.lagged:
            self.lagged = True
            await asyncio.sleep(0.05)
        await super().put_json(key, value)


def hrv(day: str, hour: str, value: float) -> dict:
    return s("hrv", f"{day}T{hour}:00:00-03:00", f"{day}T{hour}:01:00-03:00", value)


async def _second_upload(service: HealthService) -> None:
    later = IngestPayload.model_validate({"samples": [hrv("2026-12-02", "04", 50)]})
    await service.ingest(later)
    await asyncio.sleep(0.1)  # let any write the first upload left behind land


async def test_failed_upload_finishes_its_writes_before_the_next_one() -> None:
    # One write fails while another is still running: the lock must not be released
    # until the running one lands, or the next upload is overwritten by a stale copy.
    store = FlakyStore(failing="samples/hrv/2026-12-01.json")
    service = HealthService(store, TZ)
    upload = {"samples": [hrv("2026-12-01", "03", 40), hrv("2026-12-02", "03", 41)]}
    first = asyncio.create_task(service.ingest(IngestPayload.model_validate(upload)))
    await asyncio.sleep(0.01)
    second = asyncio.create_task(_second_upload(service))
    with pytest.raises(RuntimeError, match="unavailable"):
        await first
    await second
    assert len(await store.get_json(SLOW_DAY) or {}) == 2


async def test_cancelled_upload_finishes_its_writes_before_the_next_one() -> None:
    store = FlakyStore()
    service = HealthService(store, TZ)
    upload = {"samples": [hrv("2026-12-02", "03", 41)]}
    first = asyncio.create_task(service.ingest(IngestPayload.model_validate(upload)))
    await asyncio.sleep(0.01)
    first.cancel()
    second = asyncio.create_task(_second_upload(service))
    with pytest.raises(asyncio.CancelledError):
        await first
    await second
    assert len(await store.get_json(SLOW_DAY) or {}) == 2


async def test_cancelled_upload_finishes_its_goals_before_the_next_one() -> None:
    # Both uploads rewrite the same object: without the lock and the shield, one is lost.
    store = FlakyStore(slow="meta/goals.json")
    service = HealthService(store, TZ)
    first = asyncio.create_task(service.ingest(IngestPayload(goal_active_energy=500)))
    await asyncio.sleep(0.01)
    first.cancel()
    second = asyncio.create_task(service.ingest(IngestPayload(goal_exercise_min=30)))
    with pytest.raises(asyncio.CancelledError):
        await first
    await second
    await asyncio.sleep(0.1)  # let any write the first upload left behind land
    assert set(await store.get_json("meta/goals.json")) == {"active_energy", "exercise_min"}


async def test_resting_hr_counts_only_the_latest_version(service: HealthService) -> None:
    # The Watch rewrites the day's resting HR with the same start and a later end;
    # every version is stored, the Health app shows the newest one.
    start = "2026-12-14T13:25:00-03:00"
    versions = [("17:19", 99), ("17:36", 98), ("20:09", 90), ("21:33", 88)]
    samples = [s("resting_hr", start, f"2026-12-14T{end}:00-03:00", v) for end, v in versions]
    samples.append(s("resting_hr", start, "2026-12-14T21:40:00-03:00", 70, "Outro relógio"))
    await service.ingest(IngestPayload.model_validate({"samples": samples}))

    day = await service.daily_summary(date(2026, 12, 14))
    assert day["resting_hr_bpm"] == 79.0  # newest Watch version (88) and the other source (70)
    trend = await service.trend("resting_hr", date(2026, 12, 14), 1)
    assert trend["series"] == [{"date": "2026-12-14", "value": 79.0}]


def test_latest_versions_keeps_distinct_starts() -> None:
    samples = [
        Sample.model_validate(s("resting_hr", f"2026-12-{d}T07:00:00-03:00", e, v))
        for d, e, v in [
            (13, "2026-12-13T08:00:00-03:00", 60),
            (14, "2026-12-14T08:00:00-03:00", 61),
            (14, "2026-12-14T09:00:00-03:00", 62),
        ]
    ]
    assert sorted(x.value for x in latest_versions(samples)) == [60, 62]


def test_parse_date_defaults_to_today(service: HealthService) -> None:
    assert service.parse_date(None) == service.today()
    assert service.parse_date("2026-12-01") == date(2026, 12, 1)
