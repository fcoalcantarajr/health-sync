import pytest
from pydantic import ValidationError

from health_sync.metrics import METRICS
from health_sync.models import IngestPayload, Sample, Workout, parse_number


@pytest.mark.parametrize(
    ("raw", "integer", "expected"),
    [
        (72, False, 72.0),
        ("72,5", False, 72.5),
        ("72.5", False, 72.5),
        ("1.234,5", False, 1234.5),
        ("1,234.5", False, 1234.5),
        ("8.432", True, 8432.0),
        ("8,432", True, 8432.0),
        ("12.345.678", True, 12345678.0),
        ("8432", True, 8432.0),
        ("8432,0", True, 8432.0),
        (" 58 ", False, 58.0),
    ],
)
def test_parse_number(raw: object, integer: bool, expected: float) -> None:
    assert parse_number(raw, integer=integer) == expected  # type: ignore[arg-type]


@pytest.mark.parametrize("raw", ["", "abc", True])
def test_parse_number_rejects(raw: object) -> None:
    with pytest.raises(ValueError):
        parse_number(raw)  # type: ignore[arg-type]


def test_sample_requires_offset() -> None:
    with pytest.raises(ValidationError):
        Sample(type="hrv", start="2026-12-14T08:00:00", end="2026-12-14T08:01:00", value=40)  # type: ignore[arg-type]


def test_sample_end_before_start() -> None:
    with pytest.raises(ValidationError):
        Sample(
            type="hrv",
            start="2026-12-14T08:00:00-03:00",  # type: ignore[arg-type]
            end="2026-12-14T07:00:00-03:00",  # type: ignore[arg-type]
            value=40,
        )


def test_sleep_value_kept_as_text() -> None:
    s = Sample(
        type="sleep",
        start="2026-12-14T01:00:00-03:00",  # type: ignore[arg-type]
        end="2026-12-14T02:00:00-03:00",  # type: ignore[arg-type]
        value=" Core ",
    )
    assert s.value == "Core"


def test_workout_duration_defaults_and_locale_numbers() -> None:
    w = Workout(
        activity="Corrida",
        start="2026-12-14T06:00:00-03:00",  # type: ignore[arg-type]
        end="2026-12-14T06:45:00-03:00",  # type: ignore[arg-type]
        energy_kcal="412,7",  # type: ignore[arg-type]
        distance_km="",  # type: ignore[arg-type]
    )
    assert w.duration_min == 45.0
    assert w.energy_kcal == 412.7
    assert w.distance_km is None


def test_workout_requires_offset() -> None:
    with pytest.raises(ValidationError):
        Workout(activity="x", start="2026-12-14T06:00:00", end="2026-12-14T06:10:00")  # type: ignore[arg-type]


def test_workout_rejects_non_number() -> None:
    with pytest.raises(ValidationError):
        Workout(
            activity="x",
            start="2026-12-14T06:00:00-03:00",  # type: ignore[arg-type]
            end="2026-12-14T06:10:00-03:00",  # type: ignore[arg-type]
            energy_kcal=[1],  # type: ignore[arg-type]
        )


def test_columns_become_samples() -> None:
    from health_sync.models import IngestPayload

    p = IngestPayload.model_validate(
        {
            "steps_start": "2026-12-13T00:00:00-03:00\n2026-12-14T00:00:00-03:00",
            "steps_end": "2026-12-13T23:59:59-03:00\n2026-12-14T23:59:59-03:00",
            "steps_value": "8.432\n1200",
            "steps_unit": "count\ncount",
            "steps_source": 'iPhone de "F"\nWatch',
            "hrv_start": "",
            "hrv_end": "",
            "hrv_value": "",
            "sleep_start": "2026-12-14T01:00:00-03:00",
            "sleep_end": "2026-12-14T02:00:00-03:00",
            "sleep_value": "Essencial",
            "workouts": [],
        }
    )
    assert [s.type for s in p.samples] == ["steps", "steps", "sleep"]
    assert p.samples[0].value == 8432.0
    assert p.samples[0].source == 'iPhone de "F"'
    assert p.samples[2].unit is None


def test_columns_length_mismatch_rejected() -> None:
    from health_sync.models import IngestPayload

    with pytest.raises(ValidationError):
        IngestPayload.model_validate(
            {"hrv_start": "2026-12-14T01:00:00-03:00", "hrv_end": "", "hrv_value": "40"}
        )


TWO_ROWS = {
    "start": "2026-12-14T08:00:00-03:00\n2026-12-14T09:00:00-03:00",
    "end": "2026-12-14T08:05:00-03:00\n2026-12-14T09:05:00-03:00",
}


@pytest.mark.parametrize("kind", ["mindful_min", "high_hr_events", "noise_events", "ecg"])
@pytest.mark.parametrize("value", [None, "", "\n", "1", "1\n2\n3"])
def test_types_that_only_count_time_need_no_value(kind: str, value: str | None) -> None:
    # The iPhone may send these with a start and an end, and nothing else.
    columns = {**TWO_ROWS, "value": value, "unit": "", "source": ""}
    payload = IngestPayload.model_validate({f"{kind}_{k}": v for k, v in columns.items()})
    assert [(x.start.hour, x.value, x.unit, x.source) for x in payload.samples] == [
        (8, "", None, None),
        (9, "", None, None),
    ]


def test_a_value_that_fits_is_kept_where_it_is_not_needed() -> None:
    columns = {**TWO_ROWS, "value": "a\nb"}
    payload = IngestPayload.model_validate({f"mindful_min_{k}": v for k, v in columns.items()})
    assert [x.value for x in payload.samples] == ["a", "b"]


@pytest.mark.parametrize("kind", ["heart_rate", "steps", "stand_hours", "sleep"])
@pytest.mark.parametrize(("value", "rows"), [(None, 0), ("", 0), ("1", 1)])
def test_the_other_types_still_need_a_value_per_row(
    kind: str, value: str | None, rows: int
) -> None:
    columns = {**TWO_ROWS, "value": value}
    with pytest.raises(ValidationError, match=f"{kind}_value has {rows} rows, expected 2"):
        IngestPayload.model_validate({f"{kind}_{k}": v for k, v in columns.items()})


def test_every_metric_is_accepted_and_unknown_ones_are_not() -> None:
    start, end = "2026-12-14T08:00:00-03:00", "2026-12-14T08:01:00-03:00"
    for metric in METRICS.values():
        value: object = "1,5" if metric.numeric else "Essencial"
        sample = Sample.model_validate(
            {"type": metric.key, "start": start, "end": end, "value": value}
        )
        assert sample.value == (1.5 if metric.numeric else "Essencial")
    with pytest.raises(ValidationError, match="unknown sample type"):
        Sample.model_validate({"type": "blood", "start": start, "end": end, "value": 1})


def test_columns_say_when_a_type_is_complete() -> None:
    payload = IngestPayload.model_validate(
        {
            "heart_rate_start": "2026-12-14T08:00:00-03:00\n2026-12-14T08:05:00-03:00",
            "heart_rate_end": "2026-12-14T08:00:00-03:00\n2026-12-14T08:05:00-03:00",
            "heart_rate_value": "61\n64,5",
            "heart_rate_unit": "count/min\ncount/min",
            "heart_rate_complete": "true",
            "steps_complete": "",
            "sync_finished": "true",
        }
    )
    assert [x.value for x in payload.samples] == [61.0, 64.5]
    assert payload.complete == {"heart_rate"}
    assert payload.sync_finished is True


@pytest.mark.parametrize(
    "data",
    [
        {"heart_rate_complete": "3"},
        {"samples": "x", "steps_start": "2026-12-14T08:00:00-03:00"},
        {"shortcut_version": "8" * 21},
    ],
)
def test_bad_flags_and_samples_are_rejected(data: dict) -> None:
    with pytest.raises(ValidationError):
        IngestPayload.model_validate(data)


@pytest.mark.parametrize(
    ("fields", "goals"),
    [
        ({"goal_active_energy": 500}, {"active_energy": 500.0}),
        ({"goal_active_energy": "1.200"}, {"active_energy": 1200.0}),
        ({"goal_active_energy": "1.200,5"}, {"active_energy": 1200.5}),
        ({"goal_exercise_min": " 30 "}, {"exercise_min": 30.0}),
        ({"goal_stand_hours": "12"}, {"stand_hours": 12.0}),
        ({"goal_active_energy": "", "goal_exercise_min": " ", "goal_stand_hours": None}, {}),
        ({}, {}),
    ],
)
def test_goals_come_as_numbers_text_or_blank(fields: dict, goals: dict[str, float]) -> None:
    assert IngestPayload.model_validate(fields).goals_from_today == goals


@pytest.mark.parametrize(
    "raw", [0, "0,0", "-30", "trinta", "nan", "inf", True, pytest.param(10**400, id="huge")]
)
def test_bad_goals_are_rejected_by_name(raw: object) -> None:
    with pytest.raises(ValidationError) as error:
        IngestPayload.model_validate({"goal_exercise_min": raw, "goal_stand_hours": 12})
    assert [x["loc"] for x in error.value.errors()] == [("goal_exercise_min",)]


def test_listed_goals_may_repeat_a_date_if_they_agree() -> None:
    day = {"date": "2026-07-05"}
    rows = [{**day, "goal_active_energy": "1.200"}, {**day, "goal_active_energy": 1200}]
    payload = IngestPayload.model_validate({"goals": [*rows, {**day, "goal_stand_hours": 12}]})
    (energy,) = payload.goals_by_day["active_energy"].values()
    (stand,) = payload.goals_by_day["stand_hours"].values()
    assert (energy, stand) == (1200.0, 12.0)
    with pytest.raises(ValidationError, match="2026-07-05 .* active_energy"):
        IngestPayload.model_validate({"goals": [*rows, {**day, "goal_active_energy": 500}]})


@pytest.mark.parametrize(
    ("row", "field"),
    [
        ({"date": "2026-02-30"}, "date"),
        ({"date": "05/07/2026"}, "date"),
        ({"date": 0}, "date"),
        ({"goal_active_energy": 500}, "date"),
        ({"date": "2026-07-05", "goal_active_energy": 0}, "goal_active_energy"),
        ({"date": "2026-07-05", "goal_exercise_min": "-30"}, "goal_exercise_min"),
        ({"date": "2026-07-05", "goal_stand_hours": "doze"}, "goal_stand_hours"),
    ],
)
def test_bad_listed_goals_are_rejected_by_row_and_name(row: dict, field: str) -> None:
    with pytest.raises(ValidationError) as error:
        IngestPayload.model_validate({"goals": [{"date": "2026-07-04"}, row]})
    assert [x["loc"] for x in error.value.errors()] == [("goals", 1, field)]
