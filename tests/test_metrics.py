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
        ("steps", 10, None, 10.0),
    ],
)
def test_convert(key: str, value: float, unit: str | None, expected: float) -> None:
    assert METRICS[key].convert(value, unit) == pytest.approx(expected, abs=0.001)
