import pytest
from pydantic import ValidationError

from health_sync.models import Sample, Workout, parse_number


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
