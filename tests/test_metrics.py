from typing import get_args

import pytest

from health_sync.metrics import METRICS, MetricKey


def test_registry_is_consistent() -> None:
    assert set(METRICS) == set(get_args(MetricKey))
    names = [m.health_name for m in METRICS.values()]
    assert len(names) == len(set(names))  # two keys on one Health type would count twice
    assert METRICS["sleep"].nightly and METRICS["wrist_temp"].nightly
    assert not METRICS["steps"].nightly


@pytest.mark.parametrize(
    ("key", "value", "unit", "expected"),
    [
        ("active_energy", 418.4, "kJ", 100.0),
        ("distance", 2500, "m", 2.5),
        ("distance", 1, "mi", 1.609),
        ("walking_speed", 1, "m/s", 3.6),
        ("weight", 100, "lb", 45.359),
        ("wrist_temp", 95, "degF", 35.0),
        ("wrist_temp", 35.4, "degC", 35.4),
        ("exercise_min", 90, "s", 1.5),
        ("heart_rate", 61, "count/min", 61.0),
        ("hrv", 40, "unheard-of", 40.0),  # an unknown unit leaves the value as it came
        ("weight", 80, "degF", 80.0),  # so does one that only other types know
        ("steps", 10, None, 10.0),
        ("body_fat", 0.5, "%", 0.5),  # half a percent, not the fraction of 50%
    ],
)
def test_convert(key: str, value: float, unit: str | None, expected: float) -> None:
    assert METRICS[key].convert(value, unit) == pytest.approx(expected, abs=0.001)


# The unit HealthKit gives each numeric type by default, over every region macOS 27 lists. The
# first is Brazil's, always the tools' own unit under HealthKit's name.
HEALTHKIT_UNITS = {
    "steps": "count",
    "distance": "km mi",
    "flights": "count",
    "active_energy": "Cal kcal kJ",
    "basal_energy": "Cal kcal kJ",
    "exercise_min": "min",
    "stand_min": "min",
    "daylight_min": "min",
    "heart_rate": "count/min",
    "resting_hr": "count/min",
    "walking_hr": "count/min",
    "hrv": "ms",
    "respiratory_rate": "count/min",
    "oxygen": "%",
    "wrist_temp": "degC degF",
    "vo2max": "mL/min·kg",
    "breathing_disturbances": "count",
    "weight": "kg lb",
    "body_fat": "%",
    "bmi": "count",
    "lean_mass": "kg lb",
    "env_audio": "dBASPL",
    "sound_reduction": "dBASPL",
    "headphone_audio": "dBASPL",
    "walking_steadiness": "%",
    "walking_asymmetry": "%",
    "double_support": "%",
    "walking_speed": "km/hr mi/hr",
    "step_length": "cm in",
    "six_minute_walk": "m",
    "stair_up_speed": "m/s ft/s",
    "stair_down_speed": "m/s ft/s",
    "physical_effort": "kcal/hr·kg",
}


def test_every_numeric_type_knows_its_healthkit_units() -> None:
    assert set(HEALTHKIT_UNITS) == {m.key for m in METRICS.values() if m.numeric}
    for key, units in HEALTHKIT_UNITS.items():
        metric = METRICS[key]
        for unit in (*units.split(), metric.unit, None, ""):
            assert metric.knows(unit), (key, unit)
        assert metric.convert(1.5, units.split()[0]) == 1.5, key
        assert not metric.knows("unheard-of"), key


def test_a_unit_is_known_only_to_the_types_that_use_it() -> None:
    assert METRICS["wrist_temp"].knows("degF") and not METRICS["weight"].knows("degF")
    assert METRICS["sleep"].knows("unheard-of")  # a category has no unit to get wrong
