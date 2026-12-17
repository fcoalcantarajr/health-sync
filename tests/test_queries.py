"""Unbroken uploads and the read tools beyond sleep and steps. All data is synthetic."""

from datetime import date, datetime, timedelta
from itertools import permutations
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from health_sync.metrics import _KG, METRICS, MetricKey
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


def at(day: int, hour: int, minute: int = 0) -> datetime:
    """A fixed moment in December 2026 (14/12 is a Monday)."""
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)


# ---- uploads of an unbroken run of samples -------------------------------------


async def heart_rates(service: HealthService, first: int, last: int) -> list[tuple[str, float]]:
    """(start, value) of every stored heart rate sample from day `first` to `last`."""
    out = await service.samples("heart_rate", date(2026, 12, first), date(2026, 12, last))
    return [(x["start"][8:16], x["value"]) for x in out["samples"]]


async def test_complete_upload_drops_what_the_iphone_no_longer_has(
    service: HealthService,
) -> None:
    await upload(
        service,
        sample("heart_rate", at(9, 8), 50),  # before the run: not judged by it
        sample("heart_rate", at(12, 8), 60),
        sample("heart_rate", at(13, 8), 70),
        sample("heart_rate", at(13, 9), 71),
        sample("steps", at(13, 8), 100),
    )
    # Since then Health merged the 8:00 reading into a longer one and lost the 9:00 one.
    result = await upload(
        service,
        sample("heart_rate", at(12, 8), 60),
        sample("heart_rate", at(13, 8), 72, minutes=10),
        sample("heart_rate", at(14, 7), 73),
        heart_rate_complete="true",
    )
    assert result["stale_removed"] == 2
    assert await heart_rates(service, 8, 14) == [
        ("09T08:00", 50.0),
        ("12T08:00", 60.0),
        ("13T08:00", 72.0),
        ("14T07:00", 73.0),
    ]
    steps = (await service.daily_summary(date(2026, 12, 13)))["metrics"]["steps"]["value"]
    assert steps == 100  # other types have their own run
    assert (await service.overview())["status"]["last_ingest_removed"] == 2


async def test_complete_upload_cut_short_deletes_nothing_outside_it(
    service: HealthService,
) -> None:
    # "The latest N": the cut may fall among equal starts, so the ends are never cleared.
    stored = [sample("heart_rate", at(d, 8), 60 + d) for d in (11, 12, 13, 14)]
    twin = {**sample("heart_rate", at(12, 8), 99), "source": "iPhone"}
    await upload(service, *stored, twin)
    cut = await upload(service, stored[1], stored[2], heart_rate_complete="true")
    assert cut["stale_removed"] == 0
    # Sorted the wrong way, the same search returns the oldest; newer data must survive.
    oldest = await upload(service, stored[0], stored[1], heart_rate_complete="true")
    assert oldest["stale_removed"] == 0
    assert len(await heart_rates(service, 11, 14)) == 5


async def test_complete_type_without_samples_keeps_everything(service: HealthService) -> None:
    await upload(service, sample("heart_rate", at(13, 8), 70))
    result = await upload(service, sample("steps", at(13, 8), 100), heart_rate_complete="true")
    assert result["stale_removed"] == 0
    assert (await service.latest("heart_rate"))[0]["value"] == 70


async def test_day_emptied_by_a_complete_upload_no_longer_counts(
    service: HealthService,
) -> None:
    weights = [sample("weight", at(d, 8), 80 + d) for d in (11, 12, 13)]
    await upload(service, *weights)
    await upload(service, weights[0], weights[2], weight_complete="true")
    coverage = (await service.overview())["coverage"]["weight"]
    assert (coverage["first_day"], coverage["last_day"], coverage["days"]) == (
        "2026-12-11",
        "2026-12-13",
        2,
    )


async def test_load_grouped_by_day_only_adds(service: HealthService) -> None:
    await upload(service, sample("active_energy", at(13, 8), 10))
    daily = sample("active_energy", at(13, 0), 300, minutes=1439)
    assert (await upload(service, daily))["stale_removed"] == 0
    metrics = (await service.daily_summary(date(2026, 12, 13)))["metrics"]
    assert metrics["active_energy"]["value"] == 310


async def test_complete_upload_clears_sleep_stages_that_changed(service: HealthService) -> None:
    kept = [sample("sleep", at(13, 1), "Essencial", 60), sample("sleep", at(13, 4), "REM", 60)]
    await upload(service, *kept, sample("sleep", at(13, 2), "Profundo", 120))
    await upload(service, *kept, sleep_complete="true")
    (night,) = await service.sleep(date(2026, 12, 13), date(2026, 12, 13))
    assert night["stages_min"] == {"core": 60.0, "deep": 0.0, "rem": 60.0}


async def test_complete_upload_finds_stages_filed_in_the_next_night(
    service: HealthService,
) -> None:
    # Ending past 18:00 filed it under the next night; its corrected version ends before.
    await upload(service, sample("sleep", at(13, 17), "Essencial", 120))
    nap = [(16, 0, 60), (17, 0, 40), (17, 45, 10)]
    await upload(
        service,
        *[sample("sleep", at(13, h, m), "Essencial", length) for h, m, length in nap],
        sleep_complete="true",
    )
    nights = await service.sleep(date(2026, 12, 13), date(2026, 12, 14))
    assert [(n["night_ending"], n["asleep_min"]) for n in nights] == [("2026-12-13", 110.0)]


async def test_resending_the_same_data_writes_nothing(
    service: HealthService, store: MemoryStore
) -> None:
    samples = [sample("hrv", at(d, 3), 40 + d) for d in (12, 13, 14)]
    assert (await upload(service, *samples, hrv_complete="true"))["objects_written"] == 3
    before = dict(store.objects)
    again = await upload(service, *samples, hrv_complete="true")
    assert (again["objects_written"], again["stale_removed"]) == (0, 0)
    data = {k: v for k, v in store.objects.items() if not k.startswith("meta/")}
    assert data == {k: v for k, v in before.items() if not k.startswith("meta/")}


# ---- days an older load left as one aggregate ----------------------------------


def aggregate(kind: str, day: int, hour: int, value: float) -> dict[str, Any]:
    """What a load grouped by day leaves: one sample, without source, for the whole day."""
    return {
        **sample(kind, at(day, hour), value, minutes=60),
        "source": None,
        "daily_aggregate": True,
    }


@pytest.mark.parametrize("times", [1, 2])
@pytest.mark.parametrize("hour", [0, 15])  # before or after the first sample the upload brings
@pytest.mark.parametrize(
    ("kind", "loaded", "expected"), [("steps", 5000, [5000, 100, 7]), ("hrv", 90, [90, 50, 7])]
)
async def test_upload_replaces_aggregates_from_its_second_day_on(
    service: HealthService,
    kind: MetricKey,
    loaded: float,
    expected: list[float],
    hour: int,
    times: int,
) -> None:
    # It starts at 14:00 of the first day: nobody can tell whether that morning had samples.
    await upload(service, aggregate(kind, 1, hour, loaded), aggregate(kind, 2, hour, loaded))
    readings = [(1, 14, 30), (2, 9, 40), (2, 18, 60), (3, 8, 7)]
    for _ in range(times):
        await upload(
            service,
            *[sample(kind, at(day, h), value) for day, h, value in readings],
            **{f"{kind}_complete": "true"},
        )
    trend = await service.trend(kind, date(2026, 12, 3), 3)
    assert [x["value"] for x in trend["series"]] == expected
    found = await service.samples(kind, date(2026, 12, 1), date(2026, 12, 3))
    by_day = [(x["start"][8:10], x["source"]) for x in found["samples"]]
    assert by_day == [("01", None), ("02", "Watch"), ("02", "Watch"), ("03", "Watch")]


async def test_upload_that_is_not_complete_still_adds_to_an_aggregate(
    service: HealthService,
) -> None:
    await upload(service, aggregate("steps", 14, 0, 5000))
    await upload(service, sample("steps", at(14, 9), 100))
    assert (await service.daily_summary(date(2026, 12, 14)))["steps"] == 5100


async def test_readings_without_source_are_not_taken_for_an_aggregate(
    service: HealthService,
) -> None:
    morning, noon = ({**sample("hrv", at(14, h), v), "source": ""} for h, v in ((8, 40), (12, 60)))
    await upload(service, morning, hrv_complete="true")
    await upload(service, morning, noon, hrv_complete="true")  # it brings the stored one back
    assert (await service.daily_summary(date(2026, 12, 14)))["hrv_sdnn_ms"] == 50


async def test_overview_shows_the_shortcut_that_last_told_its_version(
    service: HealthService,
) -> None:
    await upload(service, sync_finished="true", shortcut_version="8")
    await upload(service, sample("steps", at(14, 8), 100))  # one that does not tell changes nothing
    status = (await service.overview())["status"]
    assert status["shortcut_version"] == "8"
    assert "last_full_sync_at" in status


# ---- one day, per kind of metric ----------------------------------------------


@pytest.mark.parametrize(
    ("kind", "readings", "expected"),
    [
        ("active_energy", [(8, 100, "kcal", 1), (9, 418.4, "kJ", 1)], (200.0, None, None)),
        ("distance", [(8, 1500, "m", 1), (9, "0,75", "km", 1)], (2.25, None, None)),
        ("heart_rate", [(8, 50, None, 1), (9, 100, None, 1)], (75.0, 50.0, 100.0)),
        ("stair_up_speed", [(8, "0,456", "m/s", 1)], (0.46, 0.46, 0.46)),
        # sound without a duration counts as 1 second: here 1 s at 80 dB and 59 s at 60 dB
        ("env_audio", [(8, 80, None, 0), (9, 60, None, 59 / 60)], (64.2, 60.0, 80.0)),
        # any number an upload may carry leaves the day readable
        ("env_audio", [(8, 5000, None, 1)], (5000.0, 5000.0, 5000.0)),
        # the other readings keep the plain average, however long each one lasted
        ("respiratory_rate", [(8, 12, None, 1), (9, 18, None, 59)], (15.0, 12.0, 18.0)),
        # heart rate weighs how long a reading lasted and up to 45 s of the gap to each neighbour
        ("heart_rate", [(8, 60, None, 1), (9, 100, None, 59)], (98.9, 60.0, 100.0)),
        # readings 6 s apart weigh 25.5 s, 6 s and 25.5 s; the lone one at noon, 45 s
        (
            "heart_rate",
            [(8, 150, None, 0), (8 + 1 / 600, 160, None, 0), (8 + 2 / 600, 170, None, 0)]
            + [(12, 60, None, 0)],
            (115.9, 60.0, 170.0),
        ),
        # a minute at 30 dB among 59 at 10 dB: 14.2 by energy, as HealthKit does, and not 20
        ("sound_reduction", [(8, 10, None, 59), (9, 30, None, 1)], (14.2, 10.0, 30.0)),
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


@pytest.mark.parametrize("minutes", [60, 0])  # 0: readings without a duration
@pytest.mark.parametrize("kind", ["env_audio", "sound_reduction", "headphone_audio"])
async def test_day_of_sound_averages_energy_not_decibels(
    service: HealthService, kind: str, minutes: float
) -> None:
    await upload(
        service,
        sample(kind, at(14, 8), "60,0", minutes, "dBASPL"),
        sample(kind, at(14, 9), "80,0", minutes, "dBASPL"),
    )
    metrics = (await service.daily_summary(date(2026, 12, 14)))["metrics"]
    assert metrics[kind] == {"value": 77.0, "unit": "dBA", "min": 60.0, "max": 80.0, "readings": 2}


@pytest.mark.parametrize("value", [0, 0.0, "0"])
async def test_category_values_may_come_as_numbers(service: HealthService, value: object) -> None:
    await upload(
        service,
        sample("stand_hours", at(14, 8), value, 60),
        sample("sleep", at(14, 1), 3 if value != "0" else "3", 60),
    )
    day = await service.daily_summary(date(2026, 12, 14))
    assert day["metrics"]["stand_hours"]["value"] == 1.0
    assert day["sleep"]["stages_min"]["core"] == 60.0


async def test_nightly_readings_belong_to_the_night_they_end(service: HealthService) -> None:
    await upload(service, sample("wrist_temp", at(13, 23), "35,21", minutes=420, unit="degC"))
    monday = (await service.daily_summary(date(2026, 12, 14)))["metrics"]
    assert monday["wrist_temp"] == {"value": 35.2, "unit": "°C"}
    assert "wrist_temp" not in (await service.daily_summary(date(2026, 12, 13)))["metrics"]


# ---- activity goals -------------------------------------------------------------

GOALS = "meta/goals.json"


class LoggedStore(MemoryStore):
    """Memory store that remembers which objects were read and written."""

    def __init__(self) -> None:
        super().__init__()
        self.reads: list[str] = []
        self.writes: list[str] = []

    async def get_json(self, key: str) -> Any | None:
        self.reads.append(key)
        return await super().get_json(key)

    async def put_json(self, key: str, value: Any) -> None:
        self.writes.append(key)
        await super().put_json(key, value)


async def send_goals(service: HealthService, day: date, **goals: object) -> None:
    """Upload goals as if today were `day`, the day they take effect."""
    with patch.object(service, "today", return_value=day):
        await upload(service, **{f"goal_{key}": goal for key, goal in goals.items()})


def morning(day: date) -> datetime:
    return datetime.fromisoformat(f"{day}T08:00:00-03:00")


async def test_goals_met_missed_and_without_data(service: HealthService) -> None:
    today = service.today()
    await send_goals(service, today, active_energy="500", exercise_min="30", stand_hours="12")
    await upload(
        service,
        sample("active_energy", morning(today), 200),
        sample("active_energy", morning(today) + timedelta(hours=1), 300),
        sample("exercise_min", morning(today), 29),
    )
    assert (await service.daily_summary(today))["goals"] == {
        "active_energy": {"goal": 500.0, "value": 500.0, "unit": "kcal", "met": True},
        "exercise_min": {"goal": 30.0, "value": 29.0, "unit": "min", "met": False},
        "stand_hours": {"goal": 12.0, "value": None, "unit": "hours", "met": None},
    }
    # An hour on record in which the person did not stand is data: zero, and a miss.
    await upload(service, sample("stand_hours", morning(today), "Idle", 60))
    stand = (await service.daily_summary(today))["goals"]["stand_hours"]
    assert (stand["value"], stand["met"]) == (0.0, False)


async def test_a_changed_goal_leaves_earlier_days_alone(service: HealthService) -> None:
    today = service.today()
    days = [today - timedelta(days=back) for back in range(5)]
    await upload(service, *[sample("active_energy", morning(day), 450) for day in days])
    await send_goals(service, days[3], active_energy=400)
    await send_goals(service, today, active_energy=500)

    seen = [(await service.daily_summary(day)).get("goals") for day in days]
    assert seen[4] is None  # the day before the first goal has data, but no goal to judge it
    assert [(x["active_energy"]["goal"], x["active_energy"]["met"]) for x in seen[:4]] == [
        (500.0, False),
        (400.0, True),
        (400.0, True),
        (400.0, True),
    ]


async def test_goals_are_written_only_when_they_change() -> None:
    store = LoggedStore()
    service = HealthService(store, TZ)
    today = service.today()
    yesterday = today - timedelta(days=1)
    await send_goals(service, yesterday, active_energy="1.200", stand_hours="12")
    await send_goals(service, yesterday, active_energy="1.200", stand_hours="12")
    await send_goals(service, today, active_energy=1200, exercise_min="", stand_hours=None)
    await upload(service, sample("steps", morning(today), 100))
    assert store.writes.count(GOALS) == 1

    # Twice on one day: the last counts, and a goal that was not sent stays as it was.
    await send_goals(service, today, active_energy=600)
    await send_goals(service, today, active_energy=650)
    assert await store.get_json(GOALS) == {
        "active_energy": {yesterday.isoformat(): 1200.0, today.isoformat(): 650.0},
        "stand_hours": {yesterday.isoformat(): 12.0},
    }


@pytest.mark.parametrize("zone", ["Pacific/Kiritimati", "Pacific/Pago_Pago"])
async def test_goals_take_effect_on_the_local_date(store: MemoryStore, zone: str) -> None:
    # 25 hours apart, so at any moment at least one of them is not on the UTC date.
    service = HealthService(store, ZoneInfo(zone))
    await upload(service, goal_exercise_min="30")
    today = datetime.now(ZoneInfo(zone)).date()
    assert await store.get_json(GOALS) == {"exercise_min": {today.isoformat(): 30.0}}


async def test_goals_reuse_the_values_of_the_summary() -> None:
    store = LoggedStore()
    service = HealthService(store, TZ)
    today = service.today()
    await send_goals(service, today, active_energy=500, exercise_min=30, stand_hours=12)
    store.reads.clear()
    await service.daily_summary(today)
    assert GOALS in store.reads
    assert len(store.reads) == len(set(store.reads))  # nothing is read twice


def listed(day: date, **goals: object) -> dict[str, object]:
    """One row of the `goals` list, as the Health export gives it."""
    return {"date": day.isoformat(), **{f"goal_{key}": goal for key, goal in goals.items()}}


async def energy_goals(service: HealthService, first: date, days: int) -> list[float | None]:
    """The energy goal of each day from `first`, None where the day shows none."""
    found = []
    for i in range(days):
        goals = (await service.daily_summary(first + timedelta(days=i))).get("goals", {})
        found.append(goals.get("active_energy", {}).get("goal"))
    return found


@pytest.mark.parametrize("before", [None, 450.0])
async def test_imported_goals_rule_only_on_their_days(
    service: HealthService, before: float | None
) -> None:
    await send_goals(service, date(2026, 6, 1), active_energy=before)
    await send_goals(service, date(2026, 7, 20), active_energy=550)
    rows = [
        listed(date(2026, 7, 5), active_energy="500"),
        listed(date(2026, 7, 6), exercise_min=30),  # no energy goal: the last one still holds
        listed(date(2026, 7, 7), active_energy=600),
    ]
    await upload(service, goals=rows)
    assert await energy_goals(service, date(2026, 7, 4), 5) == [before, 500, 500, 600, before]
    assert await energy_goals(service, date(2026, 7, 19), 2) == [before, 550]


async def test_import_order_and_repeats_make_no_difference() -> None:
    day = date(2026, 7, 5)
    lots = [
        [listed(day, active_energy=500), listed(day + timedelta(days=1))],
        [listed(day + timedelta(days=2), active_energy=500)],
        [listed(day + timedelta(days=3), active_energy=600)],
        [listed(day + timedelta(days=5), active_energy=600)],  # nothing on the day before
        [listed(day + timedelta(days=i), exercise_min=30) for i in range(4)],
    ]
    results = []
    for order in [[[row for lot in lots for row in lot]], *permutations(lots)]:
        store = MemoryStore()
        service = HealthService(store, TZ)
        await send_goals(service, date(2026, 6, 1), active_energy=450)
        for lot in order:
            await upload(service, goals=lot)
        results.append(await store.get_json(GOALS))
        assert (await upload(service, goals=order[0]))["objects_written"] == 0
    assert all(result == results[0] for result in results)
    assert await energy_goals(service, day, 7) == [500, 500, 500, 600, 450, 600, 450]


async def test_old_days_and_weeks_show_the_goals_of_their_time(
    service: HealthService, store: MemoryStore
) -> None:
    first = date(2025, 7, 1)
    days = [first + timedelta(days=i) for i in range(365)]
    rows = [listed(d, active_energy=400 if d.year == 2025 else 500) for d in days]
    await upload(service, *[sample("active_energy", morning(d), 450) for d in days], goals=rows)
    old = (await service.daily_summary(date(2025, 12, 31)))["goals"]["active_energy"]
    assert (old["goal"], old["met"]) == (400.0, True)
    (week,) = await service.weekly_summary(date(2025, 12, 31))  # Monday the 29th to the 4th
    assert week["goals"] == {"active_energy": {"days": 7, "days_met": 3}}
    # Only the changes are kept, not a goal per day.
    assert (await store.get_json(GOALS))["active_energy"] == {
        "2025-07-01/2025-12-31": 400.0,
        "2026-01-01/2026-06-30": 500.0,
    }


async def test_a_goal_sent_today_takes_over_from_the_import(service: HealthService) -> None:
    today = service.today()
    yesterday = today - timedelta(days=1)
    rows = [listed(yesterday, active_energy=500), listed(today, active_energy=500)]
    await upload(service, goals=rows)
    assert await energy_goals(service, yesterday, 3) == [500, 500, None]
    # The same goal, now said to hold from today on.
    await upload(service, goals=rows, goal_active_energy=500)
    assert await energy_goals(service, yesterday, 3) == [500, 500, 500]
    await upload(service, goal_active_energy=550)
    assert await energy_goals(service, yesterday, 3) == [500, 550, 550]


async def test_without_goals_there_is_no_goals_field(service: HealthService) -> None:
    await upload(service, sample("active_energy", at(14, 8), 500))
    assert "goals" not in await service.daily_summary(date(2026, 12, 14))


async def test_week_counts_the_days_each_goal_was_met(service: HealthService) -> None:
    await send_goals(service, date(2026, 12, 14), active_energy=500, stand_hours=12)
    await send_goals(service, date(2026, 12, 17), active_energy=400)
    energy = {13: 900, 14: 500, 15: 450, 17: 450, 18: 399}  # nothing on the 16th
    await upload(service, *[sample("active_energy", at(d, 8), x) for d, x in energy.items()])
    before, week = await service.weekly_summary(date(2026, 12, 20), weeks=2)
    assert "goals" not in before  # the goals came after that week
    # met on the 14th and the 17th, each by the goal of its day; no stand hours to judge
    assert week["goals"] == {"active_energy": {"days": 4, "days_met": 2}}


# ---- trend, samples, latest ---------------------------------------------------


async def test_trend_of_daily_lows_and_highs(service: HealthService) -> None:
    await upload(service, *[sample("heart_rate", at(14, h), v) for h, v in ((2, 48), (9, 90))])
    trend = await service.trend("heart_rate", date(2026, 12, 14), 7, "min")
    assert (trend["stat"], trend["series"]) == ("min", [{"date": "2026-12-14", "value": 48.0}])
    high = await service.trend("heart_rate", date(2026, 12, 14), 7, "max")
    assert high["average"] == 90.0
    with pytest.raises(ValueError, match="no daily min"):
        await service.trend("steps", date(2026, 12, 14), 7, "min")


@pytest.mark.parametrize("kind", ["env_audio", "sound_reduction", "headphone_audio"])
async def test_sound_across_midnight_counts_in_both_days(service: HealthService, kind: str) -> None:
    await upload(
        service,
        sample(kind, at(13, 23), 60, 59),
        sample(kind, at(13, 23, 59), 80, 60),  # 1 min before midnight and 59 after it
        sample(kind, at(14, 10), 60, 59),
    )
    trend = await service.trend(kind, date(2026, 12, 15), 5)
    assert [(x["date"], x["value"]) for x in trend["series"]] == [
        ("2026-12-13", 64.2),
        ("2026-12-14", 77.0),
    ]
    # the tail alone makes a day, at its own level
    await upload(service, sample(kind, at(14, 23), 70, 120))
    assert (await service.trend(kind, date(2026, 12, 15), 1))["series"][0]["value"] == 70.0


@pytest.mark.parametrize("kind", ["env_audio", "sound_reduction", "headphone_audio"])
async def test_trend_and_latest_of_sound(service: HealthService, kind: str) -> None:
    await upload(
        service,
        sample(kind, at(13, 8), 60, 60),
        sample(kind, at(14, 8), 90, 10),
        sample(kind, at(14, 9), 60, 50),
    )
    value, low, high = [
        await service.trend(kind, date(2026, 12, 14), 7, stat) for stat in ("value", "min", "max")
    ]
    assert [x["value"] for x in value["series"]] == [60.0, 82.2]
    assert value["average"] == 71.1  # between days, the plain average
    assert [x["value"] for x in low["series"]] == [60.0, 60.0]
    assert [x["value"] for x in high["series"]] == [60.0, 90.0]
    assert (await service.latest(kind))[0]["value"] == 60.0  # the newest reading, not the day's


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


# ---- units and labels ---------------------------------------------------------------

KG = (80.0, "kg")
ARROBA = (5.3333, "arroba")  # a real unit of weight that no Health type uses


async def unknown_units(service: HealthService) -> dict[str, list[str]]:
    return (await service.overview())["unknown_units"]


@pytest.mark.parametrize("readings", [(KG, ARROBA), (ARROBA, KG)])
async def test_reading_in_an_unknown_unit_is_shown_but_not_counted(
    service: HealthService, readings: tuple[tuple[float, str], ...]
) -> None:
    await upload(
        service,
        *[sample("weight", at(14, 8 + i), v, unit=u) for i, (v, u) in enumerate(readings)],
    )
    day = date(2026, 12, 14)
    # one reading counts, so there is no minimum or maximum to show
    assert (await service.daily_summary(day))["metrics"]["weight"] == {"value": 80.0, "unit": "kg"}
    samples = (await service.samples("weight", day, day))["samples"]
    assert [(x["value"], x["unit"]) for x in samples] == list(readings)
    (latest,) = await service.latest("weight")
    assert (latest["value"], latest["unit"]) == readings[1]
    assert latest["at"] == "2026-12-14T09:01:00-03:00"
    assert await unknown_units(service) == {"weight": ["arroba"]}


async def test_day_with_only_unknown_units_has_no_value(service: HealthService) -> None:
    await upload(
        service,
        sample("weight", at(13, 8), 80, unit="kg"),
        sample("weight", at(14, 8), 5, unit="arroba"),
        sample("active_energy", at(14, 8), 2, unit="BTU"),
        sample("active_energy", at(14, 9), 3, unit="BTU"),
    )
    assert (await service.daily_summary(date(2026, 12, 14)))["metrics"] == {}
    trend = await service.trend("weight", date(2026, 12, 14), 2)
    assert trend["series"] == [{"date": "2026-12-13", "value": 80.0}]
    (week,) = await service.weekly_summary(date(2026, 12, 14))
    assert week["metrics"] == {}
    # with no total to give, the newest sample goes as it came
    (energy,) = await service.latest("active_energy")
    assert (energy["value"], energy["unit"]) == (3.0, "BTU") and "day_total" not in energy
    assert await unknown_units(service) == {"active_energy": ["BTU"], "weight": ["arroba"]}


async def test_replaced_version_does_not_stand_in_for_an_unknown_unit(
    service: HealthService,
) -> None:
    # The 8:05 version replaced the 8:01 one. Not being able to read it does not bring back
    # a number the Health app no longer shows.
    versions = [(60, "count/min", 1), (61, "unheard-of", 5)]
    await upload(service, *[sample("resting_hr", at(14, 8), v, m, u) for v, u, m in versions])
    assert (await service.daily_summary(date(2026, 12, 14)))["resting_hr_bpm"] is None


async def test_workout_heart_rate_skips_unknown_units(service: HealthService) -> None:
    run = {"activity": "Corrida", "start": at(14, 6).isoformat(), "end": at(14, 7).isoformat()}
    await upload(
        service,
        sample("heart_rate", at(14, 6, 10), 120, unit="count/min"),
        sample("heart_rate", at(14, 6, 20), 2, unit="unheard-of"),
        workouts=[run],
    )
    (workout,) = await service.workout_heart_rate(date(2026, 12, 14), date(2026, 12, 14))
    heart = workout["heart_rate"]
    assert (heart["average"], heart["min"], heart["readings"]) == (120.0, 120.0, 1)
    assert heart["series"] == [{"minute": 10, "bpm": 120.0}]


async def test_overview_lists_a_type_while_its_unknown_unit_is_stored(
    service: HealthService, store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, last = (sample("weight", at(d, 8), 80, unit="kg") for d in (12, 14))
    odd = sample("weight", at(13, 8), 5, unit="arroba")
    await upload(service, first, odd, last)
    # a later upload without it says nothing about the one already stored
    await upload(service, sample("weight", at(15, 8), 80, unit="kg"))
    assert await unknown_units(service) == {"weight": ["arroba"]}

    with monkeypatch.context() as patch:  # the service learns the unit: no new upload needed
        patch.setitem(_KG, "arroba", 15.0)
        assert await unknown_units(service) == {}
        trend = await service.trend("weight", date(2026, 12, 13), 1)
        assert trend["series"] == [{"date": "2026-12-13", "value": 75.0}]

    await store.delete("meta/status.json")  # as if that upload had died before its last write
    assert (await upload(service, odd))["objects_written"] == 0
    assert await unknown_units(service) == {"weight": ["arroba"]}

    await upload(service, {**odd, "value": 75, "unit": "kg"})  # the same reading, corrected
    assert await unknown_units(service) == {}
    await upload(service, odd)
    assert await unknown_units(service) == {"weight": ["arroba"]}
    await upload(service, first, last, weight_complete="true")  # deleted in Health
    assert await unknown_units(service) == {}


async def test_status_keeps_only_the_objects_with_an_unknown_unit(store: MemoryStore) -> None:
    async def stored() -> dict[str, Any]:
        return await store.get_json("meta/status.json")

    steps = [sample("steps", at(d, 8), 100, unit="count") for d in range(1, 15)]
    odd = {"samples/weight/2026-12-14.json": ["arroba"]}
    await upload(HealthService(store, TZ), *steps, sample("weight", at(14, 8), 5, unit="arroba"))
    assert (await stored())["unknown_units"] == odd

    # It used to have an entry for every object. The next upload, whatever it brings, drops them.
    crowded = odd | {f"samples/steps/2026-12-{d:02}.json": [] for d in range(1, 15)}
    for anything in ([steps[0]], []):
        await store.put_json("meta/status.json", {**await stored(), "unknown_units": crowded})
        await upload(HealthService(store, TZ), *anything, sync_finished="true")
        assert (await stored())["unknown_units"] == odd


async def test_overview_finds_unknown_units_without_reading_samples() -> None:
    store = LoggedStore()
    days = range(1, 15)
    await upload(
        HealthService(store, TZ),
        *[sample("weight", at(d, 8), 5, unit="arroba") for d in days],
        *[sample("steps", at(d, 8), 100, unit="count") for d in days],
    )
    store.reads.clear()
    overview = await HealthService(store, TZ).overview()
    assert overview["unknown_units"] == {"weight": ["arroba"]}
    assert "unknown_units" not in overview["status"]  # listed once, by type
    assert store.reads == ["meta/status.json"]


async def test_percentages_go_from_0_to_100(service: HealthService) -> None:
    await upload(
        service,
        sample("body_fat", at(14, 8), "15,2", unit="%"),
        sample("walking_asymmetry", at(14, 8), "0,5", unit="%"),
    )
    latest = {x["metric"]: (x["value"], x["unit"]) for x in await service.latest()}
    assert latest == {"body_fat": (15.2, "%"), "walking_asymmetry": (0.5, "%")}


async def test_hours_standing_by_their_portuguese_labels(service: HealthService) -> None:
    labels = ["Ficou em pé"] * 3 + ["Ocioso"] * 5
    await upload(
        service, *[sample("stand_hours", at(14, 8 + i), x, 60) for i, x in enumerate(labels)]
    )
    metrics = (await service.daily_summary(date(2026, 12, 14)))["metrics"]
    assert metrics["stand_hours"] == {"value": 3.0, "unit": "hours"}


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
    assert (run_hr["average"], run_hr["min"], run_hr["max"]) == (130.6, 100.0, 160.0)
    assert run_hr["series"] == [{"minute": 1, "bpm": 110.0}, {"minute": 20, "bpm": 160.0}]
    # a four-hour workout is thinned to at most 120 points
    assert by_activity["Trilha"]["minutes_per_point"] == 2
    assert by_activity["Trilha"]["series"] == [{"minute": 60, "bpm": 110.0}]


async def test_separate_unsourced_readings_are_not_daily_totals(service: HealthService) -> None:
    for hour in (8, 12):
        reading = {**sample("hrv", at(14, hour), 40), "source": ""}
        await upload(service, reading, hrv_complete=True)
    await upload(service, sample("hrv", at(14, 16), 70), hrv_complete=True)
    assert (await service.daily_summary(date(2026, 12, 14)))["hrv_sdnn_ms"] == 50


async def test_newest_unknown_energy_is_not_the_daily_subtotal(service: HealthService) -> None:
    await upload(
        service,
        sample("active_energy", at(14, 8), 200, unit="kcal"),
        sample("active_energy", at(14, 9), 3, unit="BTU"),
    )
    (energy,) = await service.latest("active_energy")
    assert (energy["value"], energy["unit"]) == (3, "BTU")
    assert "day_total" not in energy
    assert (await service.trend("active_energy", date(2026, 12, 14), 1))["series"][0][
        "value"
    ] == 200


async def test_unsourced_individual_does_not_block_a_new_watch_reading(
    service: HealthService,
) -> None:
    await upload(service, {**sample("hrv", at(14, 8), 40), "source": None})
    await upload(service, sample("hrv", at(14, 16), 70), hrv_complete=True)
    assert (await service.daily_summary(date(2026, 12, 14)))["hrv_sdnn_ms"] == 55


async def test_pre_marker_grouped_history(service: HealthService, store: MemoryStore) -> None:
    key = "samples/steps/2026-12-14.json"
    old = Sample.model_validate(aggregate("steps", 14, 0, 5000))
    await store.put_json(key, {old.key(): old.model_dump(mode="json", exclude={"daily_aggregate"})})
    await upload(service, sample("steps", at(14, 16), 100), steps_complete=True)
    assert (await service.daily_summary(date(2026, 12, 14)))["steps"] == 5000


def test_grouped_steps_in_columns_are_explicit() -> None:
    payload = IngestPayload.model_validate(
        {
            "steps_start": at(14, 1).isoformat(),
            "steps_end": at(14, 23).isoformat(),
            "steps_value": "5000",
            "steps_daily_aggregate": "true",
        }
    )
    assert payload.samples[0].daily_aggregate
