"""Workouts sent as columns. All data is synthetic.

The Shortcut reads workouts through the Actions app, which writes a distance as "2.746,215 m"
and the energy as a bare number. The other texts here are what Apple's own formatters write in
Portuguese and in English.
"""

import json
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError
from starlette.testclient import TestClient

from health_sync.app import Settings, build_app
from health_sync.models import IngestPayload, Workout
from health_sync.service import HealthService
from health_sync.store import MemoryStore

TZ = ZoneInfo("America/Fortaleza")
HEART = ("hr_average", "hr_min", "hr_max")
FIELDS = ("start", "end", "activity", "duration", "energy", "distance", "source", *HEART)


def at(day: int, hour: int, minute: int = 0) -> datetime:
    """A fixed moment in December 2026 (14/12 is a Monday)."""
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)


def row(start: datetime, activity: str = "Corrida", minutes: int = 45, **texts: str) -> dict:
    """One workout, by column. `texts` are the columns the iPhone may leave blank."""
    end = start + timedelta(minutes=minutes)
    return {"start": start.isoformat(), "end": end.isoformat(), "activity": activity, **texts}


def columns(*rows: dict[str, str], **extra: object) -> dict[str, object]:
    """The upload the Shortcut makes: one text per column, one line per workout."""
    sent = {f"workout_{f}": "\n".join(r.get(f, "") for r in rows) for f in FIELDS}
    return {**sent, **extra}


def workouts(*rows: dict[str, str]) -> list[Workout]:
    return IngestPayload.model_validate(columns(*rows)).workouts


def one(minutes: int = 45, **texts: str) -> Workout:
    (workout,) = workouts(row(at(14, 6), minutes=minutes, **texts))
    return workout


# ---- reading the columns --------------------------------------------------------


def test_each_row_is_a_workout() -> None:
    run, lift = workouts(
        row(at(14, 6), duration="40 min", energy="350 kcal", distance="5,2 km", source="Watch"),
        row(at(15, 7), "Musculação", 60, energy="1.464 kJ"),
    )
    assert run.model_dump() == {
        "activity": "Corrida",
        "start": at(14, 6),
        "end": at(14, 6, 45),
        "duration_min": 40.0,
        "energy_kcal": 350.0,
        "distance_km": 5.2,
        "source": "Watch",
        "hr_average_bpm": None,
        "hr_min_bpm": None,
        "hr_max_bpm": None,
    }
    # blank lines: the duration comes from the start and the end, the rest is unknown
    assert (lift.activity, lift.duration_min, lift.energy_kcal) == ("Musculação", 60.0, 349.904)
    assert (lift.distance_km, lift.source) == (None, None)


def test_only_start_end_and_activity_are_required() -> None:
    payload = IngestPayload.model_validate(
        {f"workout_{field}": text for field, text in row(at(14, 6)).items()}
    )
    (workout,) = payload.workouts
    assert (workout.duration_min, workout.energy_kcal, workout.distance_km) == (45.0, None, None)


@pytest.mark.parametrize(
    ("text", "minutes"),
    [
        ("45", 45),
        ("45,5", 45.5),
        ("45.5", 45.5),
        ("45 min", 45),
        ("45\N{NO-BREAK SPACE}min", 45),
        ("45m", 45),
        ("45,2 min", 45.2),
        ("1 h 5 min", 65),
        ("1h 5min", 65),
        ("1 hr 5 min", 65),
        ("1 hr, 5 min", 65),
        ("2 hrs", 120),
        ("1 h e 5 min", 65),
        ("1 h, 5 min e 12 seg", 65.2),
        ("1 hora e 5 minutos", 65),
        ("1 hour, 5 minutes, 12 seconds", 65.2),
        ("1:05:00", 65),
        ("0:45:12", 45.2),
        ("45:12", 45.2),
        ("59 secs", 0.983),
        ("2712 s", 45.2),
        ("2.712 seg", 45.2),
        ("2,712 sec", 45.2),
        ("1,087 h", 65.22),
        ("1.087 hr", 65.22),
    ],
)
def test_duration(text: str, minutes: float) -> None:
    assert one(minutes=120, duration=text).duration_min == minutes


@pytest.mark.parametrize(
    ("text", "kcal"),
    [
        ("350", 350),
        ("350,5", 350.5),
        ("350 kcal", 350),
        ("0 kcal", 0),
        ("1.464 kJ", 349.904),
        ("1,464 kJ", 349.904),
        ("1464.4 kJ", 350),
        ("1.464 kcal", 1464),
        ("1.464,5 kcal", 1464.5),
        # three decimals, not thousands: nobody burns 350 thousand kcal
        ("350,123 kcal", 350.123),
        ("350.123 kcal", 350.123),
        ("9,876 kcal", 9.876),
        # how iOS writes kilocalories for a workout
        ("350 cal", 350),
        ("350 Cal", 350),
        ("350 calorias", 350),
        ("350 quilocalorias", 350),
        ("350 kilocalories", 350),
    ],
)
def test_energy(text: str, kcal: float) -> None:
    assert one(energy=text).energy_kcal == kcal


@pytest.mark.parametrize(
    ("text", "km"),
    [
        ("5,2", 5.2),
        ("5,2 km", 5.2),
        ("5.2 km", 5.2),
        ("5,2 quilômetros", 5.2),
        ("5200 m", 5.2),
        ("5.200 m", 5.2),
        ("5,200 m", 5.2),
        ("800 metros", 0.8),
        ("3.2 mi", 5.15),
        ("3,2 milhas", 5.15),
        ("3.231 mi", 5.2),
        ("12,345 km", 12.345),
        ("12.345 km", 12.345),
        ("0,497 km", 0.497),
        ("1,093.6 yd", 1),
        ("2,625 ft", 0.8),
    ],
)
def test_distance(text: str, km: float) -> None:
    assert one(distance=text).distance_km == km


def test_a_number_below_one_is_never_thousands() -> None:
    # Over five hours, 497 km would pass for a distance.
    assert one(minutes=300, distance="0,497 km").distance_km == 0.497


def heart(average: str, low: str, high: str) -> dict[str, str]:
    """The heart rate columns of one workout."""
    return dict(zip(HEART, (average, low, high), strict=True))


def test_heart_rate_is_plain_numbers_in_bpm() -> None:
    assert one(**heart("135,4", "98", "171.25")).heart_rate() == (135.4, 98.0, 171.25)
    assert one(**heart("120", "120", "120")).heart_rate() == (120.0, 120.0, 120.0)
    assert one().heart_rate() is None


# ---- what is refused ------------------------------------------------------------


@pytest.mark.parametrize(
    ("column", "text"),
    [
        ("start", "ontem"),
        ("start", "2026-12-14T06:00:00"),  # no offset
        ("start", ""),
        ("end", "2026-12-14T06:45"),
        ("end", "2026-12-14T05:59:00-03:00"),  # before the start
        ("activity", ""),
        ("duration", "quarenta e cinco minutos"),
        ("duration", "45 kcal"),
        ("duration", "1 h 5"),
        ("duration", "-45 min"),
        ("energy", "350 W"),
        ("energy", "0,41 kWh"),
        ("energy", "45:12"),
        ("energy", "1.46.4 kJ"),
        ("distance", "5,2 min"),
        ("distance", "--"),
    ],
)
def test_unreadable_text_names_its_column_and_row(column: str, text: str) -> None:
    good = row(at(13, 6), duration="45 min", energy="350 kcal", distance="5,2 km")
    with pytest.raises(ValidationError, match=f"workout_{column} row 2: ") as caught:
        workouts(good, {**good, **row(at(14, 6)), column: text})
    assert caught.value.error_count() == 1


@pytest.mark.parametrize(
    ("sent", "message"),
    [
        (heart("135", "", "171"), "must come together"),
        (heart("", "", "171"), "must come together"),
        (heart("135", "140", "171"), "not between the minimum and maximum"),
        (heart("172", "98", "171"), "not between the minimum and maximum"),
        (heart("0", "0", "0"), "hr_average_bpm"),
        (heart("135", "-98", "171"), "hr_min_bpm"),
        (heart("135", "98", "inf"), "hr_max_bpm|workout_hr_max"),
        (heart("nan", "98", "171"), "hr_average_bpm|workout_hr_average"),
        (heart("135", "98", "171 bpm"), "workout_hr_max row 1: "),
    ],
)
def test_a_heart_rate_that_cannot_be_is_refused(sent: dict[str, str], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        one(**sent)


def test_every_unreadable_column_shows_in_one_answer() -> None:
    # A test on the iPhone costs a person's time: one run should show all that is wrong.
    with pytest.raises(ValidationError) as caught:
        one(duration="x min", energy="y kcal", distance="z km")
    message = str(caught.value)
    assert "'x min'" in message and "'y kcal'" in message and "'z km'" in message


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"workout_start": ""}, "workout_start has 0 rows, expected 2"),
        ({"workout_end": at(13, 7).isoformat()}, "workout_end has 1 rows, expected 2"),
        ({"workout_activity": "\n"}, "workout_activity has 0 rows, expected 2"),
        # a search that skips the blank ones would give a distance to the wrong workout
        ({"workout_distance": "5,2 km"}, "workout_distance has 1 rows, expected 2"),
        ({"workouts": "x"}, "workouts must be a list"),
        ({"workout_complete": "sim"}, "workout_complete must be true or false"),
    ],
)
def test_columns_that_do_not_match_are_refused(change: dict[str, str], message: str) -> None:
    sent = columns(row(at(13, 6)), row(at(14, 6)))
    with pytest.raises(ValidationError, match=message):
        IngestPayload.model_validate(sent | change)


def test_an_optional_column_alone_is_refused() -> None:
    with pytest.raises(ValidationError, match="workout_duration has 1 rows, expected 0"):
        IngestPayload.model_validate({"workout_duration": "45 min"})


def test_the_endpoint_answers_422_with_the_column() -> None:
    app = build_app(Settings(ingest_token="ingest", mcp_token="mcp"), MemoryStore())
    headers = {"Authorization": "Bearer ingest"}
    with TestClient(app) as client:
        bad = client.post(
            "/ingest", json=columns(row(at(14, 6), duration="45 voltas")), headers=headers
        )
        good = client.post(
            "/ingest", json=columns(row(at(14, 6), duration="45 min")), headers=headers
        )
    assert bad.status_code == 422
    (detail,) = bad.json()["details"]
    assert "workout_duration row 1: cannot read '45 voltas'" in detail["msg"]
    assert (good.status_code, good.json()["workouts"]) == (200, 1)


# ---- storing them ---------------------------------------------------------------


@pytest.fixture
def store() -> MemoryStore:
    return MemoryStore()


@pytest.fixture
def service(store: MemoryStore) -> HealthService:
    return HealthService(store, TZ)


async def upload(service: HealthService, *rows: dict[str, str], **extra: object) -> dict[str, int]:
    return await service.ingest(IngestPayload.model_validate(columns(*rows, **extra)))


async def stored(service: HealthService) -> list[tuple[str, str]]:
    """(start, activity) of every workout of the month."""
    found = await service.workouts(date(2026, 12, 1), date(2026, 12, 31))
    return [(w["start"][8:16], w["activity"]) for w in found]


async def test_complete_upload_drops_a_workout_deleted_in_the_middle(
    service: HealthService,
) -> None:
    await upload(
        service,
        row(at(9, 6), "Ciclismo"),
        row(at(11, 6)),
        row(at(12, 6), "Yoga"),
        row(at(13, 6), "Natação"),
        row(at(13, 18), "Caminhada"),
        row(at(14, 6)),
        row(at(14, 6), "Trilha"),
        row(at(15, 6), "Remo"),
    )
    kept = [row(at(14, 6)), row(at(13, 18), "Caminhada"), row(at(11, 6))]  # newest first
    result = await upload(service, *kept, workout_complete="true")
    assert (result["workouts"], result["stale_removed"]) == (3, 2)
    assert await stored(service) == [
        ("09T06:00", "Ciclismo"),  # before the first one sent
        ("11T06:00", "Corrida"),
        ("13T18:00", "Caminhada"),
        ("14T06:00", "Corrida"),
        ("14T06:00", "Trilha"),  # starts with the last one sent: the ends stay
        ("15T06:00", "Remo"),  # after it
    ]
    overview = await service.overview()
    assert overview["coverage"]["workouts"]["days"] == 5  # the 12th is gone
    assert overview["status"]["last_ingest_removed"] == 2


async def test_upload_not_marked_complete_only_adds(service: HealthService) -> None:
    await upload(service, row(at(12, 6), "Yoga"))
    result = await upload(service, row(at(11, 6)), row(at(13, 6)), workout_complete="false")
    assert result["stale_removed"] == 0
    assert len(await stored(service)) == 3


async def test_complete_upload_without_workouts_deletes_nothing(service: HealthService) -> None:
    await upload(service, *[row(at(d, 6)) for d in (11, 12, 13)])
    result = await upload(service, workout_complete="true")
    assert (result["workouts"], result["stale_removed"]) == (0, 0)
    assert len(await stored(service)) == 3


async def test_workouts_and_samples_are_cleared_apart(service: HealthService) -> None:
    moments = [at(d, 6) for d in (11, 12, 13)]
    readings = {
        "heart_rate_start": "\n".join(m.isoformat() for m in moments),
        "heart_rate_end": "\n".join(m.isoformat() for m in moments),
        "heart_rate_value": "100\n110\n120",
    }
    await upload(service, *[row(m) for m in moments], **readings)
    await upload(service, row(moments[0]), row(moments[2]), workout_complete="true")
    assert len(await stored(service)) == 2
    heart = await service.samples("heart_rate", date(2026, 12, 11), date(2026, 12, 13))
    assert heart["total"] == 3


async def test_resending_the_same_workouts_writes_nothing(
    service: HealthService, store: MemoryStore
) -> None:
    rows = [row(at(d, 6), energy="1.464 kJ", distance="3.2 mi", source="Watch") for d in (12, 13)]
    assert (await upload(service, *rows, workout_complete="true"))["objects_written"] == 2
    before = {k: v for k, v in store.objects.items() if k.startswith("workouts/")}
    again = await upload(service, *rows, workout_complete="true")
    assert (again["objects_written"], again["stale_removed"]) == (0, 0)
    assert {k: v for k, v in store.objects.items() if k.startswith("workouts/")} == before


async def test_the_list_of_objects_still_works_and_is_the_same_workout(
    service: HealthService,
) -> None:
    run = row(at(14, 6), source="Watch")
    listed: dict[str, Any] = {**run, "energy_kcal": "1.464", "duration_min": "40,5"}
    await service.ingest(IngestPayload.model_validate({"workouts": [listed]}))
    (before,) = await service.workouts(date(2026, 12, 14), date(2026, 12, 14))
    assert (before["energy_kcal"], before["duration_min"]) == (1.464, 40.5)  # read as always
    # Both at once, and the columns update the workout that came in the list.
    sent = columns({**run, "energy": "350 kcal"}, workouts=[row(at(15, 6), "Yoga")])
    assert (await service.ingest(IngestPayload.model_validate(sent)))["workouts"] == 2
    assert await stored(service) == [("14T06:00", "Corrida"), ("15T06:00", "Yoga")]
    (after,) = await service.workouts(date(2026, 12, 14), date(2026, 12, 14))
    assert after["energy_kcal"] == 350.0


async def test_heart_rate_of_a_workout_sent_as_columns(service: HealthService) -> None:
    readings = [at(14, 5, 59), at(14, 6, 1), at(14, 6, 20), at(14, 6, 46)]
    moments = "\n".join(m.isoformat() for m in readings)
    await upload(
        service,
        row(at(14, 6), duration="40 min", energy="350 kcal"),
        heart_rate_start=moments,
        heart_rate_end=moments,
        heart_rate_value="70\n110\n160\n90",
    )
    (workout,) = await service.workout_heart_rate(date(2026, 12, 14), date(2026, 12, 14))
    assert (workout["activity"], workout["duration_min"], workout["energy_kcal"]) == (
        "Corrida",
        40.0,
        350.0,
    )
    heart = workout["heart_rate"]
    assert (heart["average"], heart["min"], heart["max"]) == (135.0, 110.0, 160.0)
    assert heart["series"] == [{"minute": 1, "bpm": 110.0}, {"minute": 20, "bpm": 160.0}]


DAY_14 = date(2026, 12, 14)


async def shown(service: HealthService) -> list[dict[str, Any]]:
    """The heart rate of the only workout of the 14th, in each tool that has it."""
    (listed,) = await service.workouts(DAY_14, DAY_14)
    (of_day,) = (await service.daily_summary(DAY_14))["workouts"]
    (detailed,) = await service.workout_heart_rate(DAY_14, DAY_14)
    return [w["heart_rate"] for w in (listed, of_day, detailed)]


def long_reading() -> dict[str, object]:
    """Two readings, and the second is the average of many minutes: its peak is not there."""
    start = f"{at(14, 6, 1).isoformat()}\n{at(14, 6, 10).isoformat()}"
    end = f"{at(14, 6, 1).isoformat()}\n{at(14, 6, 27).isoformat()}"
    return {"heart_rate_start": start, "heart_rate_end": end, "heart_rate_value": "110\n140"}


async def test_the_heart_rate_that_came_with_the_workout_wins(service: HealthService) -> None:
    await upload(service, row(at(14, 6), **heart("135.44", "98", "171")), **long_reading())
    listed, of_day, detailed = await shown(service)
    assert listed == of_day == {"average": 135.4, "min": 98.0, "max": 171.0}
    assert detailed == {
        **listed,
        "readings": 2,
        "minutes_per_point": 1,
        "series": [{"minute": 1, "bpm": 110.0}, {"minute": 10, "bpm": 140.0}],
    }


async def test_without_it_every_tool_goes_by_the_readings(service: HealthService) -> None:
    await upload(service, row(at(14, 6)), **long_reading())
    listed, of_day, detailed = await shown(service)
    assert listed == of_day == {"average": 138.8, "min": 110.0, "max": 140.0}
    assert detailed.items() >= listed.items()


async def test_a_workout_without_readings(service: HealthService) -> None:
    await upload(service, row(at(14, 6)))
    assert await shown(service) == [None, None, None]
    await upload(service, row(at(14, 6), **heart("135", "98", "171")))
    listed, of_day, detailed = await shown(service)
    assert listed == of_day == {"average": 135.0, "min": 98.0, "max": 171.0}
    assert detailed == {**listed, "readings": 0, "minutes_per_point": 1, "series": []}


async def test_a_workout_kept_before_the_heart_rate_is_completed_by_the_next_import(
    service: HealthService, store: MemoryStore
) -> None:
    await upload(service, row(at(14, 6), source="Watch"), **long_reading())
    (path,) = [k for k in store.objects if k.startswith("workouts/")]
    old = json.loads(store.objects[path])
    for kept in old.values():
        for field in HEART:
            del kept[f"{field}_bpm"]
    store.objects[path] = json.dumps(old)
    assert (await shown(service))[0] == {"average": 138.8, "min": 110.0, "max": 140.0}

    again = row(at(14, 6), source="Watch", **heart("135", "98", "171"))
    assert (await upload(service, again, workout_complete="true"))["objects_written"] == 1
    assert (await shown(service))[0] == {"average": 135.0, "min": 98.0, "max": 171.0}
    assert (await upload(service, again, workout_complete="true"))["objects_written"] == 0


@pytest.mark.parametrize("duration", ["45:60", "1:60:00"])
def test_clock_rejects_invalid_fields(duration: str) -> None:
    with pytest.raises(ValidationError, match="invalid clock"):
        one(duration=duration)


# ---- a workout sent as it ends, and again by the export ----------------------------
#
# The Shortcut sends a workout soon after it ends, through the Actions app, and the export brings
# it again later. A workout is known by the text of its start, its activity and its source. The
# end is not part of that.

OFFICIAL = row(
    at(13, 6), "Running", source="Watch", duration="44.5 min", energy="350 kcal", distance="5.2 km"
)
DAY = date(2026, 12, 13)
BEFORE, AFTER = row(at(12, 6), "Yoga", source="Watch"), row(at(14, 6), "Yoga", source="Watch")
# Where the official one sits in the upload of the export, which is always marked complete.
PLACES = {
    "alone": [OFFICIAL],
    "middle": [BEFORE, OFFICIAL, AFTER],
    "first": [OFFICIAL, AFTER],
    "last": [BEFORE, OFFICIAL],
}


def moved(**seconds: int) -> dict[str, str]:
    """The official start or end, some seconds later."""
    return {
        field: (datetime.fromisoformat(OFFICIAL[field]) + timedelta(seconds=by)).isoformat()
        for field, by in seconds.items()
    }


@pytest.mark.parametrize(
    ("change", "left"),
    [
        ({}, {"alone": 1, "middle": 1, "first": 1, "last": 1}),
        (moved(end=1), {"alone": 1, "middle": 1, "first": 1, "last": 1}),
        (moved(end=-60), {"alone": 1, "middle": 1, "first": 1, "last": 1}),
        ({"activity": "Corrida"}, {"alone": 2, "middle": 1, "first": 2, "last": 2}),
        ({"source": ""}, {"alone": 2, "middle": 1, "first": 2, "last": 2}),
        ({"start": "2026-12-13T09:00:00+00:00"}, {"alone": 2, "middle": 1, "first": 2, "last": 2}),
        (moved(start=1), {"alone": 2, "middle": 1, "first": 1, "last": 2}),
        (moved(start=-1), {"alone": 2, "middle": 1, "first": 2, "last": 1}),
    ],
    ids=[
        "same times",
        "ends 1 s later",
        "ends 60 s sooner",
        "activity in Portuguese",
        "no source",
        "same start, in UTC",
        "starts 1 s later",
        "starts 1 s sooner",
    ],
)
async def test_how_many_stay_when_the_export_brings_a_provisional_workout(
    change: dict[str, str], left: dict[str, int]
) -> None:
    found = {}
    for place, sent in PLACES.items():
        service = HealthService(MemoryStore(), TZ)
        await upload(service, {**OFFICIAL, "energy": "340 kcal", "distance": "", **change})
        for _ in range(2):  # importing the same file again changes nothing
            await upload(service, *sent, workout_complete="true")
        kept = await service.workouts(DAY, DAY)
        found[place] = len(kept)
        official = [w for w in kept if w["energy_kcal"] == 350.0]
        assert [(w["activity"], w["distance_km"]) for w in official] == [("Running", 5.2)]
    assert found == left


async def test_a_double_lasts_until_the_export_has_a_newer_workout(service: HealthService) -> None:
    async def count() -> int:
        (week,) = await service.weekly_summary(date(2026, 12, 20))
        done: int = week["workouts"]["count"]
        return done

    latest = row(at(15, 6), "Running", source="Watch")
    await upload(service, {**latest, "activity": "Corrida"})
    # Newer than all in the export: it stays, and alone, which is right.
    await upload(service, row(at(14, 6), "Yoga"), workout_complete="true")
    assert await count() == 2
    # The export has it now, as its last one, and an upload never clears its own ends.
    for _ in range(2):
        await upload(service, row(at(14, 6), "Yoga"), latest, workout_complete="true")
        assert await count() == 3
    newer = row(at(16, 6), "Yoga")
    await upload(service, row(at(14, 6), "Yoga"), latest, newer, workout_complete="true")
    assert await count() == 3  # Yoga, Running, Yoga: the double is gone


async def test_a_workout_sent_late_without_figures_keeps_the_official_ones(
    service: HealthService,
) -> None:
    await upload(service, OFFICIAL, workout_complete="true")
    await upload(service, {**OFFICIAL, "duration": "", "energy": "", "distance": ""})
    (workout,) = await service.workouts(DAY, DAY)
    assert (workout["duration_min"], workout["energy_kcal"], workout["distance_km"]) == (
        44.5,
        350.0,
        5.2,
    )


async def test_the_shortcut_resending_a_workout_keeps_what_only_the_export_has(
    service: HealthService,
) -> None:
    # The export: Health's duration, without the pauses, the distance and the heart rate.
    exported = row(at(14, 6), "Musculação", 50, duration="40 min", energy="300", source="Watch")
    heart = {"hr_average": "120", "hr_min": "80", "hr_max": "160"}
    await upload(service, {**exported, "distance": "612 m", **heart})
    # The Shortcut, through the Actions app: no duration, no heart rate, here no distance either,
    # and an energy figure with more decimals.
    await upload(service, row(at(14, 6), "Musculação", 50, energy="300,25", source="Watch"))
    (found,) = await service.workouts(date(2026, 12, 14), date(2026, 12, 14))
    assert (found["duration_min"], found["energy_kcal"], found["distance_km"]) == (
        40,
        300.25,
        0.612,
    )
    assert found["heart_rate"] == {"average": 120, "min": 80, "max": 160}


async def test_a_new_workout_from_the_shortcut_lasts_from_start_to_end(
    service: HealthService,
) -> None:
    await upload(service, row(at(14, 6), "Caminhada", 30, distance="2.746,215 m", source="Watch"))
    (found,) = await service.workouts(date(2026, 12, 14), date(2026, 12, 14))
    assert (found["duration_min"], found["distance_km"], found["energy_kcal"]) == (30, 2.746, None)


def test_rows_split_by_tabs_are_workouts_and_may_leave_fields_blank() -> None:
    start, end = at(14, 6).isoformat(), at(14, 6, 30).isoformat()
    lines = [
        f"{start}\t{end}\tWalking\tWatch\t52,3170\t2.746,215 m",
        f"{end}\t{at(14, 7).isoformat()}\tTraditional Strength Training\tApp\t\t",
    ]
    walk, lift = IngestPayload.model_validate({"workout_rows": "\n".join(lines) + "\n"}).workouts
    assert (walk.activity, walk.source, walk.energy_kcal, walk.distance_km) == (
        "Walking",
        "Watch",
        52.317,
        2.746,
    )
    assert (lift.energy_kcal, lift.distance_km, lift.duration_min) == (None, None, 30)


@pytest.mark.parametrize(
    ("sent", "error"),
    [
        ({"workout_rows": "a\tb"}, "workout_rows line 1 does not have 6 fields"),
        ({"workout_rows": "\t".join("abcdef"), "workout_start": "x"}, "not both"),
    ],
)
def test_rows_must_be_whole_and_alone(sent: dict[str, str], error: str) -> None:
    with pytest.raises(ValidationError, match=error):
        IngestPayload.model_validate(sent)
