"""Payload models for data sent by the iOS Shortcut.

The Shortcut builds JSON by text templating, so numbers may arrive as strings
formatted with the phone's locale (pt-BR: "72,5", "8.432"). The validators here
normalise those before anything else sees them.
"""

from __future__ import annotations

import csv
import re
from collections import defaultdict
from collections.abc import Callable, Mapping
from datetime import date, datetime
from itertools import pairwise
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)

from health_sync.metrics import METRICS, MetricKey

_THOUSANDS = re.compile(r"^\d{1,3}([.,]\d{3})+$")


def parse_number(raw: float | int | str, *, integer: bool = False) -> float:
    """Parse a number that may use pt-BR or en-US separators.

    With ``integer=True`` (step counts), a lone separator followed by exactly
    three digits ("8.432", "8,432") is read as a thousands separator.
    """
    if isinstance(raw, bool):
        raise ValueError("boolean is not a number")
    if isinstance(raw, int | float):
        return float(raw)
    text = raw.strip().replace(" ", "").replace(" ", "")
    if not text:
        raise ValueError("empty number")
    if integer and _THOUSANDS.match(text):
        return float(re.sub(r"[.,]", "", text))
    if "," in text and "." in text:
        decimal = "," if text.rfind(",") > text.rfind(".") else "."
        thousands = "." if decimal == "," else ","
        text = text.replace(thousands, "").replace(decimal, ".")
    else:
        text = text.replace(",", ".")
    return float(text)


class Sample(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    type: str
    start: datetime
    end: datetime
    value: float | str
    unit: str | None = None
    source: str | None = None
    daily_aggregate: bool = False

    @model_validator(mode="after")
    def _normalise(self) -> Sample:
        if self.daily_aggregate and (self.source or self.type not in {"steps", "hrv"}):
            raise ValueError("daily aggregates must be unsourced steps or hrv")
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError("start and end must carry a UTC offset")
        if self.end < self.start:
            raise ValueError("end is before start")
        metric = METRICS.get(self.type)
        if metric is None:
            raise ValueError(f"unknown sample type: {self.type}")
        if metric.numeric:
            number = parse_number(self.value, integer=metric.integer)
            object.__setattr__(self, "value", number)
        else:
            # A category sent as a number arrives as 3.0; its code is "3".
            value = self.value
            text = f"{value:g}" if isinstance(value, float) else str(value).strip()
            object.__setattr__(self, "value", text)
        return self

    def key(self) -> str:
        return f"{self.start.isoformat()}|{self.end.isoformat()}|{self.source or ''}"


Bpm = Annotated[float | None, Field(gt=0, allow_inf_nan=False)]


class Workout(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    activity: str
    start: datetime
    end: datetime
    duration_min: float | None = None
    energy_kcal: float | None = None
    distance_km: float | None = None
    source: str | None = None
    # What Health itself keeps with the workout: all three, or none.
    hr_average_bpm: Bpm = None
    hr_min_bpm: Bpm = None
    hr_max_bpm: Bpm = None
    # Health's own duration leaves out the pauses; one worked out from the start and end does not.
    _duration_sent: bool = PrivateAttr(default=False)

    @field_validator(
        "duration_min",
        "energy_kcal",
        "distance_km",
        "hr_average_bpm",
        "hr_min_bpm",
        "hr_max_bpm",
        mode="before",
    )
    @classmethod
    def _number(cls, raw: object) -> float | None:
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return None
        if isinstance(raw, int | float | str):
            return parse_number(raw)
        raise ValueError("not a number")

    @model_validator(mode="after")
    def _check(self) -> Workout:
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError("start and end must carry a UTC offset")
        self._duration_sent = self.duration_min is not None
        if self.duration_min is None:
            minutes = (self.end - self.start).total_seconds() / 60
            object.__setattr__(self, "duration_min", round(minutes, 1))
        if heart := self.heart_rate():
            average, low, high = heart
            if not low <= average <= high:
                raise ValueError("the average heart rate is not between the minimum and maximum")
        elif self.hr_average_bpm or self.hr_min_bpm or self.hr_max_bpm:
            raise ValueError("the average, minimum and maximum heart rate must come together")
        return self

    def heart_rate(self) -> tuple[float, float, float] | None:
        """The average, minimum and maximum that came with the workout."""
        if self.hr_average_bpm is None or self.hr_min_bpm is None or self.hr_max_bpm is None:
            return None
        return self.hr_average_bpm, self.hr_min_bpm, self.hr_max_bpm

    def key(self) -> str:
        return f"{self.start.isoformat()}|{self.activity}|{self.source or ''}"

    def stored(self) -> dict[str, Any]:
        """The workout as the bucket keeps it: a figure not sent is blank, not worked out."""
        data = self.model_dump(mode="json")
        if not self._duration_sent:
            data["duration_min"] = None
        return data


class HeartbeatSeries(BaseModel):
    """Every beat behind one HRV reading, the sample with the same start, end and source.

    A beat is its time, in seconds after the start, and its bpm. HealthKit takes the bpm from
    the beat that really came before, so it also tells where the recording lost some: see
    service.beat_runs.
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    start: datetime
    end: datetime
    source: str | None = None
    # Strict, or a stray `true` would be a beat of 1 bpm.
    beats: list[
        tuple[
            Annotated[float, Field(ge=0, allow_inf_nan=False, strict=True)],
            Annotated[float, Field(gt=0, allow_inf_nan=False, strict=True)],
        ]
    ] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> HeartbeatSeries:
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError("start and end must carry a UTC offset")
        if self.end < self.start:
            raise ValueError("end is before start")
        for (earlier, _), (later, _) in pairwise(self.beats):
            if later <= earlier:
                raise ValueError(
                    f"beats must be in time order: the one at {later:g} s comes after the one "
                    f"at {earlier:g} s"
                )
        last = self.beats[-1][0]
        # The end comes without its fraction of a second, which is always less than one.
        if last >= (self.end - self.start).total_seconds() + 1:
            raise ValueError(
                f"a beat at {last:g} s is after the end: count seconds after the start"
            )
        return self

    def key(self) -> str:
        return f"{self.start.isoformat()}|{self.end.isoformat()}|{self.source or ''}"


class Window(BaseModel):
    """When a circadian rhythm app says an activity is best to start.

    It is the app's forecast, not something Health measured. The app may change it during
    the day, so one activity can have several on one day: `collected_at` tells them apart.
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    activity: str = Field(min_length=1, max_length=80)
    start: datetime
    collected_at: datetime

    @model_validator(mode="after")
    def _check(self) -> Window:
        if self.start.tzinfo is None or self.collected_at.tzinfo is None:
            raise ValueError("start and collected_at must carry a UTC offset")
        return self

    def key(self) -> str:
        return f"{self.activity}|{self.start.isoformat()}"


# `windows_csv`: the file such an app's shortcut keeps, sent whole. Its first line is this.
WINDOWS_HEADER = ("collected_at", "activity", "optimal_start")


def windows_from_csv(text: str) -> list[dict[str, str]]:
    """The rows of `windows_csv`, blank lines left out. An error names the line, never what
    is on it: the file is the person's."""
    lines = csv.reader(text.lstrip("\ufeff").splitlines())
    header = next(lines, None)
    if header is None or tuple(x.strip() for x in header) != WINDOWS_HEADER:
        raise ValueError(f"windows_csv must start with the line {','.join(WINDOWS_HEADER)}")
    windows: list[dict[str, str]] = []
    for number, row in enumerate(lines, 2):
        if not any(x.strip() for x in row):
            continue
        if len(row) != len(WINDOWS_HEADER):
            raise ValueError(f"windows_csv line {number} has {len(row)} fields, not 3")
        collected, activity, start = (x.strip() for x in row)
        windows.append({"collected_at": collected, "activity": activity, "start": start})
    return windows


COLUMN_FIELDS = ("start", "end", "value", "unit", "source")


def _column(raw: object) -> list[str]:
    """One column sent by the Shortcut: list items joined by newlines."""
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(item).strip() for item in raw]
    lines = str(raw).replace("\r\n", "\n").split("\n")
    return [line.strip() for line in lines] if any(x.strip() for x in lines) else []


def _rows(raw: object) -> list[str]:
    """The lines of `workout_rows`, without blank ones. Only spaces are trimmed: a tab counts."""
    lines = raw if isinstance(raw, list) else str(raw or "").replace("\r\n", "\n").split("\n")
    return [str(line).strip(" ") for line in lines if str(line).strip()]


def columns_to_samples(data: dict[str, object]) -> list[dict[str, object]]:
    """Turn flat columns (`steps_start`, `steps_value`, ...) into sample dicts.

    The Shortcut sends each Health field as one list joined by newlines, so it
    needs no per-sample loop (loops in Shortcuts take minutes for a few hundred
    samples). Row i of every column of a type is one sample.
    """
    samples: list[dict[str, object]] = []
    for kind, metric in METRICS.items():
        cols = {f: _column(data.get(f"{kind}_{f}")) for f in COLUMN_FIELDS}
        rows = len(cols["start"])
        if rows == 0:
            continue
        if not metric.needs_value and len(cols["value"]) != rows:
            cols["value"] = [""] * rows
        for field in ("end", "value"):
            if len(cols[field]) != rows:
                raise ValueError(f"{kind}_{field} has {len(cols[field])} rows, expected {rows}")
        for field in ("unit", "source"):
            if cols[field] and len(cols[field]) != rows:
                raise ValueError(f"{kind}_{field} has {len(cols[field])} rows, expected {rows}")
        for i in range(rows):
            samples.append(
                {
                    "type": kind,
                    "daily_aggregate": data.get(f"{kind}_daily_aggregate", False),
                    "start": cols["start"][i],
                    "end": cols["end"][i],
                    "value": cols["value"][i],
                    "unit": cols["unit"][i] if cols["unit"] else None,
                    "source": cols["source"][i] if cols["source"] else None,
                }
            )
    return samples


WORKOUT = "workout"  # the column prefix of workouts, as a metric's key is for samples
HEARTBEATS = "heartbeats"
WORKOUT_FIELDS = (
    *("start", "end", "activity", "duration", "energy", "distance", "source"),
    *("hr_average", "hr_min", "hr_max"),  # plain numbers, in bpm
)
_WORKOUT_REQUIRED = ("start", "end", "activity")
# `workout_rows`: one workout per line, these fields split by tabs. The Shortcut sends this,
# since a column read from a list of workouts may skip the blank ones and leave the rows apart.
WORKOUT_ROW_FIELDS = ("start", "end", "activity", "source", "energy", "distance")

# Units as iOS writes them in Portuguese and English, in lower case and in the singular.
_MINUTES = {
    **dict.fromkeys(("h", "hr", "hora", "hour"), 60.0),
    **dict.fromkeys(("m", "min", "minuto", "minute"), 1.0),
    **dict.fromkeys(("s", "seg", "sec", "segundo", "second"), 1 / 60),
}
_KCAL = {
    # "cal" too: in Portuguese, iOS writes a workout of 350 kcal as "350 cal".
    **dict.fromkeys(("kcal", "cal", "quilocaloria", "kilocalorie", "caloria", "calorie"), 1.0),
    **dict.fromkeys(("kj", "quilojoule", "kilojoule"), 1 / 4.184),
}
_KM = {
    **dict.fromkeys(("km", "quilômetro", "quilómetro", "kilometer", "kilometre"), 1.0),
    **dict.fromkeys(("m", "metro", "meter", "metre"), 0.001),
    **dict.fromkeys(("mi", "milha", "mile"), 1.609344),
    "yd": 0.0009144,
    "ft": 0.0003048,
}
# Beyond what anyone burns or covers per minute of a workout; `_amount` says what for.
_MAX_KCAL_PER_MINUTE = 50
_MAX_KM_PER_MINUTE = 2

_NUMBER_AND_UNIT = re.compile(r"(\d[\d.,]*)\s*([^\W\d_]*)")
_CLOCK = re.compile(r"(?:(\d+):)?(\d+):(\d\d)")


def _amount(text: str, units: Mapping[str, float], most: float) -> float:
    """Read "45", "5,2 km" or "1 h 5 min" as a total in the unit that counts as 1.

    The text does not say if "1.464" is a thousand and something, as in Brazil, or one and a
    half, as in the US, and iOS writes up to three decimals. The two are a thousand times
    apart, so a workout has room for only one: the larger, unless it goes over `most`.
    """
    parts = _NUMBER_AND_UNIT.findall(text.lower())
    if len(parts) == 1 and not parts[0][1]:
        units = {"": 1.0}  # a number alone is already in that unit
    names = [unit.removesuffix("s") or unit for _, unit in parts]
    between = _NUMBER_AND_UNIT.sub(" ", text.lower()).replace(",", " ").split()
    if not parts or not units.keys() >= set(names) or not {"e", "and"} >= set(between):
        raise ValueError(f"cannot read {text!r}")
    total = 0.0
    for (number, _), name in zip(parts, names, strict=True):
        value = parse_number(number, integer=not number.startswith("0"))
        if value * units[name] > most:
            value = parse_number(number)
        total += value * units[name]
    return round(total, 3)


def _minutes(text: str, most: float) -> float:
    """Read a duration: a clock, such as "1:05:00" or "45:12" (min:s), or an `_amount`."""
    if clock := _CLOCK.fullmatch(text):
        hours, minutes, seconds = clock.groups()
        if int(seconds) >= 60 or (hours and int(minutes) >= 60):
            raise ValueError(f"invalid clock {text!r}")
        return round(int(hours or 0) * 60 + int(minutes) + int(seconds) / 60, 3)
    return _amount(text, _MINUTES, most)


def _moment(text: str, earliest: datetime | None = None) -> datetime:
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        raise ValueError(f"{text!r} has no UTC offset")
    if earliest is not None and moment < earliest:
        raise ValueError(f"{text!r} is before the start")
    return moment


def columns_to_workouts(data: dict[str, object]) -> list[dict[str, object]]:
    """Turn the `workout_*` columns into workout dicts: row i of every column is one workout.

    Only the start, the end and the activity are required. The other columns may be missing
    or have blank lines, but not fewer lines: there is no telling which workouts they skip.
    """
    cols = {f: _column(data.get(f"{WORKOUT}_{f}")) for f in WORKOUT_FIELDS}
    if rows_sent := _rows(data.get(f"{WORKOUT}_rows")):
        if any(cols.values()):
            raise ValueError(f"send {WORKOUT}_rows or the {WORKOUT}_* columns, not both")
        cells = [line.split("\t") for line in rows_sent]
        if bad := [i + 1 for i, row in enumerate(cells) if len(row) != len(WORKOUT_ROW_FIELDS)]:
            raise ValueError(f"{WORKOUT}_rows line {bad[0]} does not have 6 fields")
        for n, field in enumerate(WORKOUT_ROW_FIELDS):
            cols[field] = [row[n].strip() for row in cells]
    rows = max(len(cols[f]) for f in _WORKOUT_REQUIRED)
    for field, col in cols.items():
        if len(col) != rows and (col or field in _WORKOUT_REQUIRED):
            raise ValueError(f"{WORKOUT}_{field} has {len(col)} rows, expected {rows}")
    problems: list[str] = []

    def read[T](field: str, i: int, reader: Callable[..., T], *args: object) -> T | None:
        """One cell. A problem is noted, not raised, so that one answer shows them all."""
        text = cols[field][i] if cols[field] else ""
        try:
            if text:
                return reader(text, *args)
            if field in _WORKOUT_REQUIRED:
                raise ValueError("is blank")
        except ValueError as exc:
            problems.append(f"{WORKOUT}_{field} row {i + 1}: {exc}")
        return None

    workouts: list[dict[str, object]] = []
    for i in range(rows):
        start = read("start", i, _moment)
        end = read("end", i, _moment, start)
        length = 1.0  # minutes; one to spare, since the upload cuts the fraction of a second
        if start is not None and end is not None:
            length += (end - start).total_seconds() / 60
        workouts.append(
            {
                "start": start,
                "end": end,
                "activity": read("activity", i, str),
                "duration_min": read("duration", i, _minutes, length),
                "energy_kcal": read("energy", i, _amount, _KCAL, length * _MAX_KCAL_PER_MINUTE),
                "distance_km": read("distance", i, _amount, _KM, length * _MAX_KM_PER_MINUTE),
                "source": read("source", i, str),
                "hr_average_bpm": read("hr_average", i, parse_number),
                "hr_min_bpm": read("hr_min", i, parse_number),
                "hr_max_bpm": read("hr_max", i, parse_number),
            }
        )
    if problems:
        raise ValueError("; ".join(problems[:10]))
    return workouts


def complete_types(data: dict[str, object]) -> frozenset[str]:
    """Types sent with `<type>_complete` set to true. Workouts and heartbeats count as types."""
    found = set()
    for kind in (*METRICS, WORKOUT, HEARTBEATS):
        raw = str(data.get(f"{kind}_complete") or "").strip().lower()
        if raw not in ("", "true", "false"):
            raise ValueError(f"{kind}_complete must be true or false")
        if raw == "true":
            found.add(kind)
    return frozenset(found)


def _goal_number(raw: object) -> object:
    """Read text as a number and blank text as no goal; the field checks the result."""
    if not isinstance(raw, str):
        return raw
    return parse_number(raw, integer=True) if raw.strip() else None


# Strict because the text was already read: a stray `true` is an error, not a goal of 1.
Goal = Annotated[
    float | None,
    Field(gt=0, allow_inf_nan=False, strict=True),
    BeforeValidator(_goal_number),
]


class ActivityGoals(BaseModel):
    """The daily activity goals, in kcal, minutes and hours. Missing or blank says nothing."""

    goal_active_energy: Goal = None
    goal_exercise_min: Goal = None
    goal_stand_hours: Goal = None

    def by_metric(self) -> dict[MetricKey, float | None]:
        return {
            "active_energy": self.goal_active_energy,
            "exercise_min": self.goal_exercise_min,
            "stand_hours": self.goal_stand_hours,
        }


def _iso_date(raw: object) -> date:
    if not isinstance(raw, str):
        raise ValueError("must be text such as 2026-07-05")
    return date.fromisoformat(raw)


class DayGoals(ActivityGoals):
    """The goals of one day, as the Health export lists them."""

    model_config = ConfigDict(extra="ignore")

    day: Annotated[date, Field(alias="date"), BeforeValidator(_iso_date)]


class IngestPayload(ActivityGoals):
    """Accepts `samples` (one object per sample) and/or flat columns per type.

    The same goes for `workouts` and the `workout_*` columns, and for `windows` and the
    `windows_csv` text.

    `<type>_complete` says the samples of that type are an unbroken run, as any search
    sorted by start date gives: every sample the iPhone has between the first and the last
    one sent is in the upload. Stored ones in between that are not were replaced or
    deleted in Health. A load grouped by day is not such a run and must not send it.
    """

    model_config = ConfigDict(extra="ignore")

    samples: list[Sample] = Field(default_factory=list)
    workouts: list[Workout] = Field(default_factory=list)
    heartbeats: list[HeartbeatSeries] = Field(default_factory=list)
    windows: list[Window] = Field(default_factory=list)
    complete: frozenset[str] = frozenset()
    # Goals of past days. The `goal_*` fields outside the list hold from today on.
    goals: list[DayGoals] = Field(default_factory=list)
    # Sent once every type went through, so the Shortcut can skip a run too soon after.
    sync_finished: bool = False
    # Which Shortcut sent it. An old copy may stay on the phone after a new one is out.
    shortcut_version: str | None = Field(default=None, max_length=20)

    @model_validator(mode="before")
    @classmethod
    def _merge_columns(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        merged = dict(data)
        columns: dict[str, list[Any]] = {
            "samples": columns_to_samples(data),
            "workouts": columns_to_workouts(data),
            "windows": windows_from_csv(str(data["windows_csv"])) if "windows_csv" in data else [],
        }
        for field, extra in columns.items():
            if extra:
                given = data.get(field) or []
                if not isinstance(given, list):
                    raise ValueError(f"{field} must be a list")
                merged[field] = [*given, *extra]
        merged["complete"] = complete_types(data)
        return merged

    @field_validator("goals")
    @classmethod
    def _one_goal_per_day(cls, rows: list[DayGoals]) -> list[DayGoals]:
        seen: dict[tuple[date, MetricKey], float] = {}
        for row in rows:
            for key, goal in row.by_metric().items():
                if goal is not None and seen.setdefault((row.day, key), goal) != goal:
                    raise ValueError(f"{row.day} comes twice, with different goals for {key}")
        return rows

    @property
    def goals_from_today(self) -> dict[MetricKey, float]:
        return {key: goal for key, goal in self.by_metric().items() if goal is not None}

    @property
    def goals_by_day(self) -> dict[MetricKey, dict[date, float | None]]:
        """The `goals` list, by metric. None is a listed day that came without that goal."""
        days: dict[MetricKey, dict[date, float | None]] = defaultdict(dict)
        for row in self.goals:
            for key, goal in row.by_metric().items():
                if goal is not None or row.day not in days[key]:
                    days[key][row.day] = goal
        return days
