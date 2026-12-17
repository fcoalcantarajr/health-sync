"""The Health data types this service knows, and how each one adds up per day.

A metric has a short key, used in the upload columns, in the bucket layout and by the
tools, and the name the Shortcuts app gives the type inside a shortcut. That name is in
English even on an iPhone in Portuguese, and it is not always the Health app's: active energy
is "Active Calories". It must match exactly, because a name Shortcuts does not know imports
without error and stops the shortcut at the search. Shortcuts cannot read every type.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal, get_args

# How the samples of one day become one number:
#   sum      total of the values, one source at a time; see service.merged_sum (steps, energy)
#   mean     average, minimum and maximum of the readings (heart rate)
#   minutes  minutes covered by the samples, overlaps once (mindful minutes)
#   count    number of samples (notifications)
#   stand    hours in which the person stood
#   sleep    regrouped into nights; see service.summarize_sleep
Kind = Literal["sum", "mean", "minutes", "count", "stand", "sleep"]

MetricKey = Literal[
    "steps",
    "distance",
    "flights",
    "active_energy",
    "basal_energy",
    "exercise_min",
    "stand_min",
    "stand_hours",
    "daylight_min",
    "mindful_min",
    "heart_rate",
    "resting_hr",
    "walking_hr",
    "hrv",
    "respiratory_rate",
    "oxygen",
    "wrist_temp",
    "vo2max",
    "breathing_disturbances",
    "weight",
    "body_fat",
    "bmi",
    "lean_mass",
    "env_audio",
    "sound_reduction",
    "headphone_audio",
    "noise_events",
    "high_hr_events",
    "hypertension_events",
    "ecg",
    "walking_steadiness",
    "walking_asymmetry",
    "double_support",
    "walking_speed",
    "step_length",
    "six_minute_walk",
    "stair_up_speed",
    "stair_down_speed",
    "physical_effort",
    "sleep",
]


@dataclass(frozen=True)
class Metric:
    key: str
    health_name: str | None  # in Shortcuts; None if it cannot read the type
    kind: Kind
    unit: str  # the unit the tools report
    label: str
    factors: Mapping[str, float] = field(default_factory=dict)  # HealthKit unit -> `unit`
    integer: bool = False  # whole counts: "8.432" is eight thousand
    versioned: bool = False  # the Watch rewrites the day's reading; only the newest counts
    equivalent_level: bool = False  # decibels are logarithmic: average their energy over time
    time_weighted: bool = False  # the day's average weighs each reading by the time it stands for
    nightly: bool = False  # measured during sleep: belongs to the night it ended, like sleep

    @property
    def numeric(self) -> bool:
        return self.kind in ("sum", "mean")

    @property
    def splits_at_midnight(self) -> bool:
        """Whether a sample that crosses midnight counts in both days, each with its part."""
        return self.kind == "sum" or self.equivalent_level

    @property
    def needs_value(self) -> bool:
        """Whether the value counts. If only the times do, the iPhone may send no value."""
        return self.kind not in ("minutes", "count")

    def convert(self, value: float, unit: str | None) -> float:
        """`value` in `self.unit`. An unknown unit leaves the value as it came."""
        if self.unit == "°C" and unit in ("degF", "°F"):
            value -= 32
        return value * self.factors.get(unit or self.unit, 1.0)

    def knows(self, unit: str | None) -> bool:
        """Whether `convert` can read `unit`: the type's own, one in `factors`, or none given.

        Readings in any other unit must stay out of the day's numbers. Only numbers have a
        unit, so a category never has an unknown one.
        """
        return not self.numeric or not unit or unit == self.unit or unit in self.factors


# What each unit is worth in the unit the tools report. The names are HealthKit's, plus a
# few common spellings. A type knows its own unit and the ones in its table, no others.
_ENERGY = {"kcal": 1.0, "Cal": 1.0, "kJ": 1 / 4.184, "J": 1 / 4184, "cal": 0.001}
_KM = {"km": 1.0, "m": 0.001, "mi": 1.609344, "ft": 0.0003048}
_MIN = {"min": 1.0, "s": 1 / 60, "hr": 60.0, "h": 60.0}
_KG = {"kg": 1.0, "g": 0.001, "lb": 0.45359237, "st": 6.35029318}
_BPM = {"count/min": 1.0, "count/s": 60.0}
_DB = {"dBASPL": 1.0, "dBHL": 1.0, "dB": 1.0}
_PCT = {"%": 1.0}  # the iPhone sends 15.2 for 15.2%, though HealthKit itself keeps 0.152
_MPS = {"m/s": 1.0, "km/hr": 1 / 3.6, "km/h": 1 / 3.6, "mi/hr": 0.44704, "ft/s": 0.3048}
_KMH = {"km/hr": 1.0, "km/h": 1.0, "m/s": 3.6, "mi/hr": 1.609344}
_CM = {"cm": 1.0, "m": 100.0, "mm": 0.1, "in": 2.54, "ft": 30.48}
_METERS = {"m": 1.0, "km": 1000.0, "ft": 0.3048, "mi": 1609.344}
_CELSIUS = {"degC": 1.0, "degF": 5 / 9, "°F": 5 / 9}  # after `convert` takes 32 off °F
# The type's own unit, under HealthKit's name for it.
_VO2 = {"mL/min·kg": 1.0}
_BMI = {"count": 1.0}
_MET = {"kcal/hr·kg": 1.0}

_ALL = (
    Metric("steps", "Steps", "sum", "count", "steps", integer=True),
    Metric(
        "distance", "Walking + Running Distance", "sum", "km", "walking + running distance", _KM
    ),
    Metric(
        "flights",
        "Flights Climbed",
        "sum",
        "count",
        "flights of stairs climbed",
        integer=True,
    ),
    Metric("active_energy", "Active Calories", "sum", "kcal", "active energy burned", _ENERGY),
    Metric("basal_energy", "Resting Calories", "sum", "kcal", "resting energy burned", _ENERGY),
    Metric("exercise_min", "Exercise Time", "sum", "min", "Apple exercise minutes", _MIN),
    Metric("stand_min", "Stand Time", "sum", "min", "minutes standing", _MIN),
    Metric("stand_hours", "Stand Hour", "stand", "hours", "hours with at least 1 min standing"),
    Metric("daylight_min", None, "sum", "min", "time in daylight", _MIN),
    Metric("mindful_min", "Mindful Session", "minutes", "min", "mindful minutes"),
    Metric(
        "heart_rate",
        "Heart Rate",
        "mean",
        "bpm",
        "heart rate readings",
        _BPM,
        time_weighted=True,
    ),
    Metric(
        "resting_hr",
        "Resting Heart Rate",
        "mean",
        "bpm",
        "resting heart rate",
        _BPM,
        versioned=True,
    ),
    Metric(
        "walking_hr",
        "Walking Heart Rate Average",
        "mean",
        "bpm",
        "average heart rate while walking",
        _BPM,
        versioned=True,
    ),
    Metric("hrv", "Heart Rate Variability", "mean", "ms", "heart rate variability (SDNN)"),
    Metric("respiratory_rate", "Respiratory Rate", "mean", "breaths/min", "respiratory rate", _BPM),
    Metric("oxygen", "Oxygen Saturation", "mean", "%", "blood oxygen saturation", _PCT),
    Metric(
        "wrist_temp",
        "Sleep Wrist Temperature",
        "mean",
        "°C",
        "wrist temperature during sleep",
        _CELSIUS,
        nightly=True,
    ),
    Metric("vo2max", "VO2 Max", "mean", "mL/kg/min", "cardio fitness (VO2 max)", _VO2),
    Metric(
        "breathing_disturbances",
        None,
        "mean",
        "count",
        "breathing disturbances during sleep",
        nightly=True,
    ),
    Metric("weight", "Weight", "mean", "kg", "body weight", _KG),
    Metric("body_fat", "Body Fat Percentage", "mean", "%", "body fat percentage", _PCT),
    Metric("bmi", "Body Mass Index", "mean", "kg/m2", "body mass index", _BMI),
    Metric("lean_mass", "Lean Body Mass", "mean", "kg", "lean body mass", _KG),
    Metric(
        "env_audio",
        "Environmental Audio Exposure",
        "mean",
        "dBA",
        "environmental sound",
        _DB,
        equivalent_level=True,
    ),
    Metric(
        "sound_reduction",
        None,
        "mean",
        "dBA",
        "sound reduction by headphones",
        _DB,
        equivalent_level=True,
    ),
    Metric(
        "headphone_audio",
        "Headphone Audio Exposure",
        "mean",
        "dBA",
        "headphone audio",
        _DB,
        equivalent_level=True,
    ),
    Metric("noise_events", None, "count", "count", "loud environment alerts"),
    Metric(
        "high_hr_events",
        "High Heart Rate",
        "count",
        "count",
        "high heart rate alerts",
    ),
    Metric("hypertension_events", None, "count", "count", "possible hypertension alerts"),
    # The value of each is the result, in the words of the iPhone.
    Metric("ecg", None, "count", "count", "ECG recordings (get_samples has each result)"),
    Metric("walking_steadiness", "Walking Steadiness", "mean", "%", "walking steadiness", _PCT),
    Metric("walking_asymmetry", "Walking Asymmetry", "mean", "%", "walking asymmetry", _PCT),
    Metric("double_support", "Double Support Time", "mean", "%", "double support time", _PCT),
    Metric("walking_speed", "Walking Speed", "mean", "km/h", "walking speed", _KMH),
    Metric("step_length", "Step Length", "mean", "cm", "walking step length", _CM),
    Metric("six_minute_walk", "Six-Minute Walk", "mean", "m", "six-minute walk distance", _METERS),
    Metric("stair_up_speed", "Stair Speed: Up", "mean", "m/s", "stair ascent speed", _MPS),
    Metric("stair_down_speed", "Stair Speed: Down", "mean", "m/s", "stair descent speed", _MPS),
    Metric("physical_effort", None, "mean", "MET", "physical effort", _MET),
    Metric("sleep", "Sleep", "sleep", "min", "sleep", nightly=True),
)
METRICS: Mapping[str, Metric] = MappingProxyType({m.key: m for m in _ALL})

if set(METRICS) != set(get_args(MetricKey)):
    raise RuntimeError("metrics.METRICS and metrics.MetricKey are out of step")
