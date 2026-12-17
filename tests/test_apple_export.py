"""The importer of the Health app's export. Every record here is made up."""

import json
import zipfile
from collections.abc import Iterator
from datetime import date
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from zoneinfo import ZoneInfo

import pytest

from health_sync import apple_export
from health_sync.apple_export import IDENTIFIERS, Export, batches, bodies, main
from health_sync.metrics import METRICS
from health_sync.models import IngestPayload
from health_sync.service import HealthService, sleep_stage, stood
from health_sync.store import MemoryStore

TZ = ZoneInfo("America/Fortaleza")
WATCH = "Apple\N{NO-BREAK SPACE}Watch de Fulano"

# Cut in the middle of a declaration, as some iOS versions wrote it, and with an entity.
DOCTYPE = """<!DOCTYPE HealthData [
<!-- HealthKit Export Version: 17 -->
<!ENTITY secret SYSTEM "file:///etc/passwd">
<!ATTLIST Record
  type CDATA #REQUIRED
  unit CDATA
]>"""


def record(
    key: str, start: str, value: str = "", unit: str = "", end: str = "", inner: str = "", **other
) -> str:
    """One `<Record>`. Times are "14 08:00:00", in December 2026."""
    attributes = {
        "type": IDENTIFIERS.get(key, key),
        "sourceName": other.pop("source", WATCH),
        "unit": unit,
        "creationDate": "2026-12-15 09:00:00 -0300",
        "startDate": f"2026-12-{start} -0300",
        "endDate": f"2026-12-{end or start} -0300",
        "value": value,
        **other,
    }
    text = " ".join(f'{name}="{x}"' for name, x in attributes.items() if x)
    return f"<Record {text}>{inner}</Record>"


def document(*elements: str, exported: str = "2026-12-20 10:00:00 -0300") -> BytesIO:
    body = "\n ".join(elements)
    return BytesIO(
        f'<?xml version="1.0" encoding="UTF-8"?>\n{DOCTYPE}\n<HealthData locale="pt_BR">\n'
        f' <ExportDate value="{exported}"/>\n <Me HKCharacteristicTypeIdentifierBloodType="x"/>\n'
        f" {body}\n</HealthData>\n".encode()
    )


def export_of(*elements: str, **options: Any) -> Export:
    export = Export(TZ, **options)
    export.read(document(*elements))
    return export


def sent(export: Export, kind: str) -> list[dict[str, Any]]:
    return [json.loads(sample) for _, sample in export.samples(kind)]


@pytest.fixture
def store() -> MemoryStore:
    return MemoryStore()


@pytest.fixture
def service(store: MemoryStore) -> HealthService:
    return HealthService(store, TZ)


async def load(service: HealthService, export: Export, limit: int = 4_000_000) -> int:
    """Send it all to a server in memory, months later. Returns how many objects changed."""
    changed = 0
    for _, body in bodies(export, limit, today=date(2027, 3, 1)):
        result = await service.ingest(IngestPayload.model_validate_json(body))
        changed += result["objects_written"]
    return changed


# ---- what a record becomes -------------------------------------------------------


def test_every_type_has_one_identifier() -> None:
    assert len(set(IDENTIFIERS.values())) == len(METRICS)
    for key, identifier in IDENTIFIERS.items():
        prefix = "HKQuantity" if METRICS[key].numeric else "HKCategory"
        prefix = "HKData" if key == "ecg" else prefix
        assert identifier.startswith(f"{prefix}TypeIdentifier"), key


def test_a_sample_goes_as_the_shortcut_sends_it() -> None:
    export = export_of(record("heart_rate", "14 08:00:00", "61.5", "count/min", "14 08:00:05"))
    assert sent(export, "heart_rate") == [
        {
            "type": "heart_rate",
            "start": "2026-12-14T08:00:00-03:00",
            "end": "2026-12-14T08:00:05-03:00",
            "value": 61.5,
            "unit": "count/min",
            "source": "Apple Watch de Fulano",  # with plain spaces
        }
    ]


def test_times_come_out_in_the_local_zone_wherever_the_export_was_made() -> None:
    abroad = record("hrv", "14 08:00:00", "40", "ms").replace("-0300", "+0100")
    assert sent(export_of(abroad), "hrv")[0]["start"] == "2026-12-14T04:00:00-03:00"


@pytest.mark.parametrize(
    ("kind", "fraction", "percent"),
    [("oxygen", "0.97", 97.0), ("double_support", "0.28", 28.0), ("walking_asymmetry", "0", 0.0)],
)
def test_percentages_leave_as_0_to_100(kind: str, fraction: str, percent: float) -> None:
    (sample,) = sent(export_of(record(kind, "14 08:00:00", fraction, "%")), kind)
    assert (sample["value"], sample["unit"]) == (percent, "%")


@pytest.mark.parametrize(
    ("value", "label", "stage"),
    [
        ("InBed", "Na Cama", "in_bed"),
        ("Asleep", "Dormindo", "asleep"),
        ("AsleepUnspecified", "Dormindo", "asleep"),
        ("Awake", "Sem Dormir", "awake"),
        ("AsleepCore", "Essencial", "core"),
        ("AsleepDeep", "Profundo", "deep"),
        ("AsleepREM", "REM", "rem"),
    ],
)
def test_sleep_stages_go_by_the_iphone_label_and_without_source(
    value: str, label: str, stage: str
) -> None:
    asleep = record("sleep", "14 01:00:00", f"HKCategoryValueSleepAnalysis{value}")
    (sample,) = sent(export_of(asleep), "sleep")
    assert (sample["value"], sample["source"], sample["unit"]) == (label, None, None)
    assert sleep_stage(label) == stage


def test_the_other_categories() -> None:
    export = export_of(
        record("stand_hours", "14 08:00:00", "HKCategoryValueAppleStandHourStood"),
        record("stand_hours", "14 09:00:00", "HKCategoryValueAppleStandHourIdle"),
        record("mindful_min", "14 08:00:00", end="14 08:10:00"),
        record("high_hr_events", "14 08:00:00", "HKCategoryValueNotApplicable"),
        record("hypertension_events", "14 08:00:00", "HKCategoryValueNotApplicable"),
    )
    assert [stood(x["value"]) for x in sent(export, "stand_hours")] == [True, False]
    for kind in ("mindful_min", "high_hr_events", "hypertension_events"):
        (sample,) = sent(export, kind)
        assert (sample["value"], sample["source"]) == ("", None)


def test_samples_go_by_start_and_none_is_dropped() -> None:
    export = export_of(
        record("steps", "14 09:00:00", "20", "count"),
        record("steps", "14 08:00:00", "10", "count"),
        record("steps", "14 08:00:00", "10", "count"),  # the Watch recorded the walk twice
        record("steps", "14 08:00:00", "7", "count", source="iPhone"),
        # in bed on the iPhone and asleep on the Watch, at the same time: no source tells them
        record("sleep", "14 01:00:00", "HKCategoryValueSleepAnalysisAsleepREM"),
        record("sleep", "14 01:00:00", "HKCategoryValueSleepAnalysisInBed"),
    )
    found = [(x["start"][11:13], x["source"], x["value"]) for x in sent(export, "steps")]
    assert sorted(found) == [
        ("08", "Apple Watch de Fulano", 10.0),
        ("08", "Apple Watch de Fulano", 10.0),
        ("08", "iPhone", 7.0),
        ("09", "Apple Watch de Fulano", 20.0),
    ]
    assert found[-1][0] == "09"
    assert sorted(x["value"] for x in sent(export, "sleep")) == ["Na Cama", "REM"]


@pytest.mark.parametrize("limit", [4_000_000, 500])
async def test_a_walk_recorded_twice_counts_twice(service: HealthService, limit: int) -> None:
    # Also when an upload ends between the two, as happens with the small limit.
    twice = [record("steps", "13 08:00:00", "10", "count", "13 08:05:00")] * 2
    others = [record("steps", f"{d} 08:00:00", "1", "count") for d in (11, 12, 14)]
    export = export_of(*others, *twice)
    sizes = [len(json.loads(body)["samples"]) for _, body in bodies(export, limit)]
    assert (len(sizes) > 1) == (limit == 500)
    await load(service, export, limit)
    assert (await service.daily_summary(date(2026, 12, 13)))["steps"] == 20
    assert await load(service, export, limit) == 0


def test_only_the_days_and_types_asked_for() -> None:
    days = [record("steps", f"{d} 23:59:59", "1", "count") for d in (11, 12, 13, 14)]
    export = export_of(
        *days,
        record("hrv", "12 08:00:00", "40", "ms"),
        since=date(2026, 12, 12),
        until=date(2026, 12, 13),
        types=("steps",),
    )
    assert export.kinds() == ["steps"]
    assert [x["start"][8:10] for x in sent(export, "steps")] == ["12", "13"]


def test_the_day_of_the_export_is_left_to_the_shortcut() -> None:
    steps = [record("steps", f"{d} 08:00:00", "1", "count") for d in (19, 20)]
    assert [x["start"][8:10] for x in sent(export_of(*steps), "steps")] == ["19"]
    asked = export_of(*steps, until=date(2026, 12, 20))
    assert len(sent(asked, "steps")) == 2


def test_only_records_of_their_own_count() -> None:
    # What is inside a correlation or a workout shows up again, or is not a reading of the day.
    inside = record("steps", "14 08:00:00", "10", "count")
    export = export_of(
        f'<Correlation type="x" startDate="" endDate="">{inside}</Correlation>',
        record("HKQuantityTypeIdentifierHeight", "14 08:00:00", "170", "cm"),
    )
    assert export.kinds() == []
    assert export.ignored == {"HKQuantityTypeIdentifierHeight": 1}


def test_entities_are_never_resolved() -> None:
    with pytest.raises(SyntaxError, match="undefined entity"):  # ParseError is one
        export_of(record("steps", "14 08:00:00", "1", "&secret;"))


# ---- workouts and goals ----------------------------------------------------------


def statistic(kind: str, total: str, unit: str) -> str:
    return f'<WorkoutStatistics type="HKQuantityTypeIdentifier{kind}" sum="{total}" unit="{unit}"/>'


def workout(activity: str, start: str, end: str, *inner: str, duration: str = "40.123") -> str:
    return (
        f'<Workout workoutActivityType="HKWorkoutActivityType{activity}" sourceName="{WATCH}"'
        f' duration="{duration}" durationUnit="min" startDate="2026-12-{start} -0300"'
        f' endDate="2026-12-{end} -0300">{"".join(inner)}</Workout>'
    )


def summary(day: str, energy: str, exercise: str, stand: str, unit: str = "Cal") -> str:
    return (
        f'<ActivitySummary dateComponents="{day}" activeEnergyBurnedGoal="{energy}"'
        f' activeEnergyBurnedUnit="{unit}" appleExerciseTimeGoal="{exercise}"'
        f' appleStandHoursGoal="{stand}" activeEnergyBurned="1"/>'
    )


async def test_workouts_arrive_whole(service: HealthService) -> None:
    part = f"<WorkoutActivity>{statistic('ActiveEnergyBurned', '999', 'Cal')}</WorkoutActivity>"
    elements = [
        workout(
            "TraditionalStrengthTraining",
            "14 07:00:00",
            "14 08:00:00",
            statistic("BasalEnergyBurned", "80", "Cal"),
            statistic("ActiveEnergyBurned", "301.234", "Cal"),
            part,
        ),
        workout(
            "SwimBikeRun",
            "12 06:00:00",
            "12 08:00:00",
            statistic("ActiveEnergyBurned", "4184", "kJ"),
            statistic("DistanceSwimming", "750", "m"),
            statistic("DistanceCycling", "20.123", "km"),
        ),
        workout("Yoga", "20 06:00:00", "20 06:30:00"),  # on the day of the export, over already
        record("heart_rate", "14 07:30:00", "120", "count/min"),
    ]
    assert await load(service, export_of(*elements)) == 4
    found = await service.workout_heart_rate(date(2026, 12, 1), date(2026, 12, 20))
    assert [
        (w["activity"], w["duration_min"], w["energy_kcal"], w["distance_km"]) for w in found
    ] == [
        ("Swim Bike Run", 40.123, 1000.0, 20.873),
        ("Traditional Strength Training", 40.123, 301.234, None),
        ("Yoga", 40.123, None, None),
    ]
    assert found[1]["source"] == "Apple Watch de Fulano"
    assert found[1]["heart_rate"]["average"] == 120.0
    assert await load(service, export_of(*elements)) == 0


def heart_statistic(unit: str = "count/min", **values: str) -> str:
    kept = {"average": "135.4", "minimum": "98", "maximum": "171", **values}
    text = " ".join(f'{name}="{x}"' for name, x in kept.items() if x)
    identifier = IDENTIFIERS["heart_rate"]
    return f'<WorkoutStatistics type="{identifier}" {text} unit="{unit}"/>'


async def test_a_workout_brings_its_heart_rate(service: HealthService) -> None:
    """Its readings would say 120 to 130: Health merged them, and lost the ends."""
    elements = [
        workout("Running", "14 06:00:00", "14 07:00:00", heart_statistic()),
        record("heart_rate", "14 06:10:00", "120", "count/min", "14 06:25:00"),
        record("heart_rate", "14 06:30:00", "130", "count/min"),
    ]
    await load(service, export_of(*elements))
    day = date(2026, 12, 14)
    (found,) = await service.workouts(day, day)
    assert found["heart_rate"] == {"average": 135.4, "min": 98.0, "max": 171.0}
    assert await load(service, export_of(*elements)) == 0


@pytest.mark.parametrize(
    ("inner", "sent"),
    [
        (heart_statistic(), ("135.4000", "98.0000", "171.0000")),
        (
            heart_statistic("count/s", average="2", minimum="1.5", maximum="3"),
            ("120.0000", "90.0000", "180.0000"),
        ),
        # all three or none: the server would refuse the rest, and the whole upload with it
        (heart_statistic("bananas"), ("", "", "")),
        (heart_statistic(minimum=""), ("", "", "")),
        (heart_statistic(minimum="0"), ("", "", "")),
        # of one part of the workout, not of all of it
        (f"<WorkoutActivity>{heart_statistic()}</WorkoutActivity>", ("", "", "")),
        ("", ("", "", "")),
    ],
)
def test_the_heart_rate_of_a_workout_goes_in_bpm_or_blank(
    inner: str, sent: tuple[str, str, str]
) -> None:
    export = export_of(workout("Running", "14 06:00:00", "14 07:00:00", inner))
    ((_, body),) = bodies(export, 4_000_000, today=date(2027, 3, 1))
    columns = json.loads(body)
    assert tuple(columns[f"workout_hr_{name}"] for name in ("average", "min", "max")) == sent
    assert len(IngestPayload.model_validate(columns).workouts) == 1


async def test_older_exports_keep_the_totals_on_the_workout(service: HealthService) -> None:
    def older(activity: str, hour: int, energy: str, distance: str, *inner: str) -> str:
        totals = (
            f'totalEnergyBurned="{energy}" totalEnergyBurnedUnit="kcal"'
            f' totalDistance="{distance}" totalDistanceUnit="km"'
        )
        whole = workout(activity, f"14 {hour:02}:00:00", f"14 {hour:02}:40:00", *inner)
        return whole.replace("<Workout ", f"<Workout {totals} ", 1)

    newer = (statistic("ActiveEnergyBurned", "210", "Cal"), statistic("DistanceWalking", "2", "km"))
    await load(
        service,
        export_of(
            older("Running", 6, "320.5", "5.25"),
            older("TraditionalStrengthTraining", 8, "0", "0"),  # zero: there was none to keep
            older("Walking", 10, "999", "99", *newer),  # the statistics say it better
        ),
    )
    day = date(2026, 12, 14)
    assert [(w["energy_kcal"], w["distance_km"]) for w in await service.workouts(day, day)] == [
        (320.5, 5.25),
        (None, None),
        (210.0, 2.0),
    ]


async def test_a_workout_gone_from_health_leaves_the_server(service: HealthService) -> None:
    days = [workout("Running", f"{d} 06:00:00", f"{d} 07:00:00") for d in (11, 12, 13)]
    await load(service, export_of(*days))
    await load(service, export_of(days[0], days[2]))
    left = await service.workouts(date(2026, 12, 1), date(2026, 12, 20))
    assert [w["start"][8:10] for w in left] == ["11", "13"]


async def test_each_day_gets_the_goals_it_had(service: HealthService) -> None:
    export = export_of(
        summary("2026-12-12", "500", "0", "0"),  # zero: no such goal that day
        summary("2026-12-13", "500", "30", "12"),
        summary("2026-12-14", "2510.4", "30", "12", "kJ"),
        record("active_energy", "13 08:00:00", "550", "Cal"),
        record("active_energy", "14 08:00:00", "550", "Cal"),
    )
    assert export.goals[date(2026, 12, 12)] == {"goal_active_energy": 500.0}
    await load(service, export)
    days = [await service.daily_summary(date(2026, 12, d)) for d in (12, 13, 14)]
    assert [d["goals"]["active_energy"]["goal"] for d in days] == [500.0, 500.0, 600.0]
    assert [d["goals"]["active_energy"]["met"] for d in days] == [None, True, False]
    assert ["exercise_min" in d["goals"] for d in days] == [False, True, True]
    assert await load(service, export) == 0


@pytest.mark.parametrize(
    ("today", "still"),
    [(date(2026, 12, 15), True), (date(2026, 12, 16), True), (date(2026, 12, 17), False)],
)
def test_the_newest_goals_hold_from_today_on_if_the_file_is_recent(
    today: date, still: bool
) -> None:
    export = export_of(
        summary("2026-12-13", "400", "30", "12"), summary("2026-12-14", "500", "0", "12")
    )
    ((what, body),) = bodies(export, today=today)
    sent = json.loads(body)
    assert what == "goals: 2 days"
    assert sent.pop("goals") == [
        {
            "date": "2026-12-13",
            "goal_active_energy": 400.0,
            "goal_exercise_min": 30.0,
            "goal_stand_hours": 12.0,
        },
        {"date": "2026-12-14", "goal_active_energy": 500.0, "goal_stand_hours": 12.0},
    ]
    newest = {"goal_active_energy": 500.0, "goal_exercise_min": 30.0, "goal_stand_hours": 12.0}
    assert sent == (newest if still else {})


def beats(*times: str) -> str:
    listed = "".join(f'<InstantaneousBeatsPerMinute bpm="60" time="{x}"/>' for x in times)
    return f"<HeartRateVariabilityMetadataList>{listed}</HeartRateVariabilityMetadataList>"


@pytest.mark.parametrize(
    ("start", "times"),
    [
        ("14 08:00:00", ("08:00:01,20", "08:00:02,21")),
        ("14 13:00:00", ("1:00:01.20 PM", "1:00:02.21 PM")),  # an iPhone in English
        ("14 23:59:59", ("00:00:00,20", "00:00:01,21")),  # no date, and midnight in between
        ("14 23:59:59", ("12:00:00.20 AM", "12:00:01.21 AM")),
    ],
)
async def test_heartbeats_go_with_their_hrv_reading(
    service: HealthService, start: str, times: tuple[str, ...]
) -> None:
    end = "15 00:00:59" if start.endswith("59") else start[:-2] + "59"
    export = export_of(record("hrv", start, "40", "ms", end, inner=beats(*times)))
    assert await load(service, export) == 2
    day = date(2026, 12, 14)
    (found,) = (await service.heartbeats(day, day))["series"]
    assert (found["hrv_sdnn_ms"], found["source"]) == (40.0, "Apple Watch de Fulano")
    assert found["runs"] == [{"first_beat_s": 1.2, "intervals_ms": [1010]}]
    assert await load(service, export) == 0


def test_heartbeats_can_go_alone_and_include_the_day_of_the_export() -> None:
    elements = [
        record("hrv", f"{d} 08:00:00", "40", "ms", f"{d} 08:01:00", inner=beats("08:00:01,20"))
        for d in (18, 20)
    ]
    elements.append(record("hrv", "19 08:00:00", "40", "ms"))  # older readings have no list
    ((what, body),) = bodies(export_of(*elements, types=("heartbeats",)))
    sent = json.loads(body)["heartbeats"]
    assert what == "heartbeats: 2 series"
    assert [x["start"][8:10] for x in sent] == ["18", "20"]
    assert sent[0]["beats"] == [[1.2, 60.0]]


def test_heartbeats_keep_to_the_days_asked_for_and_count_once() -> None:
    def hrv(day: int, *times: str) -> str:
        return record("hrv", f"{day} 08:00:00", "40", "ms", f"{day} 08:01:00", inner=beats(*times))

    elements = [hrv(day, "08:00:01,20", "08:00:02,20") for day in (11, 12, 12, 13)]
    day = date(2026, 12, 12)
    export = export_of(*elements, types=("heartbeats",), since=day, until=day)
    (line,) = export.describe()
    assert line.split() == ["heartbeats", "1", "2026-12-12", "to", "2026-12-12", "2", "beats"]
    assert [what for what, _ in bodies(export)] == ["heartbeats: 1 series"]
    older = export_of(record("hrv", "14 08:00:00", "40", "ms"), types=("heartbeats",))
    assert (list(older.describe()), list(bodies(older))) == ([], [])


async def test_heartbeats_split_in_uploads_mirror_the_export(
    service: HealthService, store: MemoryStore
) -> None:
    def export(*days: int) -> Export:
        listed = beats("08:00:01,20", "08:00:02,20")
        times = [(f"{d} 08:00:00", f"{d} 08:01:00") for d in days]
        records = [record("hrv", start, "40", "ms", end, inner=listed) for start, end in times]
        return export_of(*records, types=("heartbeats",))

    def stored() -> dict[str, str]:
        return {k: v for k, v in store.objects.items() if not k.startswith("meta/")}

    days = range(11, 19)
    sizes = [len(body) for _, body in bodies(export(*days), 600)]
    assert len(sizes) > 2 and max(sizes) < 700
    await load(service, export(*days), 600)
    before = stored()
    assert [k[-7:-5] for k in before] == [str(d) for d in days]
    assert await load(service, export(*reversed(days)), 600) == 0
    assert stored() == before
    # What Health deleted goes away here too, wherever the uploads split.
    for gone in days[1:-1]:
        await load(service, export(*(d for d in days if d != gone)), 600)
        assert before.keys() - stored().keys() == {f"heartbeats/2026-12-{gone}.json"}


def test_workouts_and_goals_keep_to_the_days_and_types_asked_for() -> None:
    elements = [
        *[workout("Running", f"{d} 06:00:00", f"{d} 07:00:00") for d in (11, 12, 13)],
        *[summary(f"2026-12-{d}", "500", "30", "12") for d in (11, 12, 13)],
    ]
    day = date(2026, 12, 12)
    both = export_of(*elements, since=day, until=day)
    assert [w["start"][8:10] for w in both.workouts] == ["12"]
    assert list(both.goals) == [day]
    assert export_of(*elements, types=("goals",)).workouts == []
    assert export_of(*elements, types=("workouts",)).goals == {}


# ---- uploads ---------------------------------------------------------------------


def test_each_upload_goes_back_to_the_last_two_starts() -> None:
    samples = [(start, b"x" * 9) for start in (1, 2, 2, 3, 4, 5)]
    starts = []
    for batch in batches(iter([(s, b"%d" % s + b"x" * 8) for s, _ in samples]), limit=40):
        starts.append([int(x[:1]) for x in batch])
    assert starts == [[1, 2, 2, 3], [2, 2, 3, 4], [3, 4, 5]]


def test_batches_always_move_on() -> None:
    equal = [(1, b"%d" % i) for i in range(5)]  # nothing to go back to
    assert [x for b in batches(iter(equal), limit=1) for x in b] == [x for _, x in equal]
    assert list(batches(iter([]))) == []


async def test_importing_again_changes_nothing(service: HealthService, store: MemoryStore) -> None:
    records = [
        *[record("steps", f"{d} 08:00:00", str(d), "count", f"{d} 08:05:00") for d in (11, 12, 13)],
        *[record("hrv", f"{d} 03:00:00", "40.1234", "ms") for d in (11, 12, 13)],
        record("sleep", "12 23:00:00", "HKCategoryValueSleepAnalysisAsleepCore", "", "13 06:00:00"),
    ]
    assert await load(service, export_of(*records)) == 7
    before = {k: v for k, v in store.objects.items() if not k.startswith("meta/")}
    assert await load(service, export_of(*reversed(records))) == 0
    assert await load(service, export_of(*records), limit=400) == 0
    assert {k: v for k, v in store.objects.items() if not k.startswith("meta/")} == before
    assert (await service.overview())["status"].get("last_full_sync_at") is None


async def test_what_the_shortcut_sent_is_not_duplicated(service: HealthService) -> None:
    times = "2026-12-12T08:00:00-03:00\n2026-12-13T08:00:00-03:00\n2026-12-14T08:00:00-03:00"
    columns = {
        **{f"steps_{f}": times for f in ("start", "end")},
        "steps_value": "1.204\n80\n95",
        "steps_unit": "count\ncount\ncount",
        "steps_source": "\n".join(["Apple Watch de Fulano"] * 3),
        **{f"sleep_{f}": times for f in ("start", "end")},
        "sleep_value": "Essencial\nREM\nNa Cama",
    }
    await service.ingest(IngestPayload.model_validate(columns))
    asleep = "HKCategoryValueSleepAnalysis"
    export = export_of(
        record("steps", "12 08:00:00", "1204", "count"),
        record("steps", "13 08:00:00", "80", "count"),
        record("steps", "14 08:00:00", "95", "count"),
        record("sleep", "12 08:00:00", f"{asleep}AsleepCore"),
        record("sleep", "13 08:00:00", f"{asleep}AsleepREM"),
        record("sleep", "14 08:00:00", f"{asleep}InBed"),
    )
    assert await load(service, export) == 0  # the same samples, to the last field
    found = await service.samples("steps", date(2026, 12, 12), date(2026, 12, 14))
    assert found["total"] == 3


@pytest.mark.parametrize("limit", [4_000_000, 700])
async def test_old_daily_totals_give_way_to_the_samples(service: HealthService, limit: int) -> None:
    # A history load left one total a day, without source. The first day of the import cannot
    # tell if its morning is missing, so there the server keeps the total.
    totals = [
        {
            "type": "steps",
            "start": f"2026-12-{d}T00:00:00-03:00",
            "end": f"2026-12-{d}T23:59:00-03:00",
            "value": 1000,
            "daily_aggregate": True,
        }
        for d in range(10, 15)
    ]
    await service.ingest(IngestPayload.model_validate({"samples": totals}))
    hours = [
        record("steps", f"{d} {h:02}:00:00", "10", "count") for d in range(10, 15) for h in (8, 12)
    ]
    export = export_of(*hours)
    assert (limit < 1000) == (len(list(bodies(export, limit))) > 1)
    await load(service, export, limit)
    trend = await service.trend("steps", date(2026, 12, 14), 5)
    assert [x["value"] for x in trend["series"]] == [1000, 20, 20, 20, 20]


# ---- ECGs, which are files of their own --------------------------------------------

ECG = """Nome,Fulano de Tal
Nascimento,"1 de jan. de 1990"
Data do Registro,{start}
Classificação,{result}
Sintomas,
Versão do Software,2.0
Dispositivo,"Watch0,0"
Taxa de Amostragem,512 hertz


Sensor,I
Unidade,µV

-10,5
12,25
"""
IN_ENGLISH = {
    "Nome": "Name",
    "Nascimento": "Date of Birth",
    "Data do Registro": "Recorded Date",
    "Classificação": "Classification",
}


def ecgs(*texts: str, **options: Any) -> Export:
    """What an export with these ECG files gives. The records come from 20 December."""
    export, file = export_of(**options), BytesIO()
    with zipfile.ZipFile(file, "w") as z:
        z.writestr("apple_health_export/workout-routes/route.gpx", "x")
        for i, text in enumerate(texts):
            z.writestr(f"apple_health_export/electrocardiograms/ecg_{i}.csv", text)
    with zipfile.ZipFile(file) as z:
        export.read_ecgs(z)
    return export


def ecg(day: int, result: str = "Ritmo Sinusal") -> str:
    return ECG.format(start=f"2026-12-{day} 08:00:00 -0300", result=result)


async def test_an_ecg_goes_with_its_date_and_result_and_nothing_else(
    service: HealthService,
) -> None:
    export = ecgs(ecg(14), ecg(14, '"Inconclusivo, sinal fraco"').replace("08:00", "09:00"))
    assert sent(export, "ecg")[0] == {
        "type": "ecg",
        "start": "2026-12-14T08:00:00-03:00",
        "end": "2026-12-14T08:00:00-03:00",
        "value": "Ritmo Sinusal",
        "unit": None,
        "source": None,
    }
    everything = b"".join(body for _, body in bodies(export)).decode()
    for private in ("Fulano", "1990", "Watch0", "12,25"):
        assert private not in everything

    await load(service, export)
    day = date(2026, 12, 14)
    found = await service.samples("ecg", day, day)
    assert [x["value"] for x in found["samples"]] == ["Ritmo Sinusal", "Inconclusivo, sinal fraco"]
    assert (await service.trend("ecg", day, 1))["series"][0]["value"] == 2


def test_an_ecg_of_an_iphone_in_english() -> None:
    text = "\ufeff" + ecg(14, "Sinus Rhythm").replace("\n", "\r\n")
    for ours, theirs in IN_ENGLISH.items():
        text = text.replace(ours, theirs)
    assert [x["value"] for x in sent(ecgs(text), "ecg")] == ["Sinus Rhythm"]


def test_ecgs_keep_to_the_days_and_types_asked_for() -> None:
    # 20 December is the day of the export, and only the export sends them.
    files = [ecg(12), ecg(14), ecg(20)]
    assert [x["start"][8:10] for x in sent(ecgs(*files), "ecg")] == ["12", "14", "20"]
    some = ecgs(*files, since=date(2026, 12, 13), until=date(2026, 12, 14))
    assert [x["start"][8:10] for x in sent(some, "ecg")] == ["14"]
    assert ecgs("not even read", types=["steps"]).kinds() == []


@pytest.mark.parametrize(
    "text",
    [
        ecg(14).replace("Classificação", "Klassifikation"),
        ecg(14).replace("Data do Registro", "Aufnahmedatum"),
        ecg(14, ""),
        ecg(14).replace("2026-12-14 08", "Fulano"),
    ],
)
def test_an_ecg_it_cannot_read_stops_without_quoting_the_file(text: str) -> None:
    with pytest.raises(ValueError, match="no date and result") as stopped:
        ecgs(text)
    assert "Fulano" not in str(stopped.value)


# ---- the command -----------------------------------------------------------------


@pytest.fixture
def archive(tmp_path: Path) -> Path:
    path = tmp_path / "exportar.zip"
    content = document(
        record("steps", "12 08:00:00", "100", "count"),
        record("steps", "14 08:00:00", "100", "count"),
        record("weight", "14 08:00:00", "5", "arroba"),
        record(
            "hrv",
            "14 08:00:00",
            "40",
            "ms",
            inner=beats("08:00:00,10", "08:00:01,10", "08:00:02,10"),
        ),
        workout("Running", "13 06:00:00", "13 07:00:00"),
        *[summary(f"2026-12-{d}", goal, "30", "12") for d, goal in ((12, "400"), (13, "500"))],
    )
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("apple_health_export/exportar_cda.xml", "<ClinicalDocument/>")
        z.writestr("apple_health_export/exportar.xml", content.getvalue())
        z.writestr("apple_health_export/electrocardiograms/ecg_2026-12-14.csv", ecg(14))
    return path


@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    """Requests that would go out. Answers come from `replies`, or accept everything."""
    seen: list[Any] = []
    monkeypatch.setattr(apple_export.time, "sleep", lambda _: None)

    def urlopen(request: Any, timeout: float) -> BytesIO:
        seen.append(request)
        if replies:
            raise replies.pop(0)
        return BytesIO(b'{"ok": true, "objects_written": 1, "stale_removed": 0}')

    monkeypatch.setattr(apple_export, "urlopen", urlopen)
    yield seen
    replies.clear()


replies: list[Exception] = []


def refusal(code: int, text: str) -> HTTPError:
    return HTTPError("https://example.com/ingest", code, "", None, BytesIO(text.encode()))  # type: ignore[arg-type]


def test_dry_run_shows_what_there_is_and_sends_nothing(
    archive: Path,
    requests: list[Any],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("INGEST_TOKEN", raising=False)
    main([str(archive), "--dry-run"])
    lines = [" ".join(line.split()) for line in capsys.readouterr().out.splitlines()]
    assert lines == [
        "steps 2 2026-12-12 to 2026-12-14 count",
        "hrv 1 2026-12-14 to 2026-12-14 ms",
        "weight 1 2026-12-14 to 2026-12-14 arroba (unknown to the server)",
        "ecg 1 2026-12-14 to 2026-12-14 -",
        "heartbeats 1 2026-12-14 to 2026-12-14 3 beats",
        "workouts 1 2026-12-13 to 2026-12-13 -",
        "goals 2 2026-12-12 to 2026-12-13 1 changes",
    ]
    assert requests == []


def test_sending_uses_the_token_and_never_shows_it(
    archive: Path,
    requests: list[Any],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("INGEST_TOKEN", "top-secret")
    main([str(archive), "--url", "https://example.com/", "--types", "steps, hrv"])
    assert [r.full_url for r in requests] == ["https://example.com/ingest"] * 2
    assert {r.get_header("Authorization") for r in requests} == {"Bearer top-secret"}
    assert "Authorization" not in requests[0].headers  # so a redirect does not carry it
    body = json.loads(requests[0].data)
    assert (len(body["samples"]), body["steps_complete"]) == (2, "true")
    assert "sync_finished" not in body
    shown = capsys.readouterr()
    assert "top-secret" not in shown.out + shown.err


def test_a_passing_failure_is_tried_again_and_a_refusal_stops(
    archive: Path, requests: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INGEST_TOKEN", "t")
    send = [str(archive), "--url", "https://example.com", "--types", "steps"]
    replies.extend([URLError("asleep"), refusal(502, "waking up")])
    main(send)
    assert len(requests) == 3
    replies.append(refusal(422, "bad steps"))
    with pytest.raises(SystemExit, match="HTTP 422: bad steps"):
        main(send)
    assert len(requests) == 4


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ([], "INGEST_TOKEN"),
        (["--url", "http://example.com"], "https"),
        (["--types", "blood", "--dry-run"], "unknown type blood"),
    ],
)
def test_bad_arguments_are_explained(
    archive: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
    message: str,
) -> None:
    monkeypatch.delenv("INGEST_TOKEN", raising=False)
    with pytest.raises(SystemExit):
        main([str(archive), *arguments])
    assert message in capsys.readouterr().err


def test_a_zip_without_the_records_is_explained(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "other.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("readme.txt", "x")
    with pytest.raises(SystemExit):
        main([str(path), "--dry-run"])
    assert "no exportar.xml or export.xml" in capsys.readouterr().err
