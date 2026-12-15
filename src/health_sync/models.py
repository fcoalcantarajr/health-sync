"""Payload models for data sent by the iOS Shortcut.

The Shortcut builds JSON by text templating, so numbers may arrive as strings
formatted with the phone's locale (pt-BR: "72,5", "8.432"). The validators here
normalise those before anything else sees them.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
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

    @model_validator(mode="after")
    def _normalise(self) -> Sample:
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


class Workout(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    activity: str
    start: datetime
    end: datetime
    duration_min: float | None = None
    energy_kcal: float | None = None
    distance_km: float | None = None
    source: str | None = None

    @field_validator("duration_min", "energy_kcal", "distance_km", mode="before")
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
        if self.duration_min is None:
            minutes = (self.end - self.start).total_seconds() / 60
            object.__setattr__(self, "duration_min", round(minutes, 1))
        return self

    def key(self) -> str:
        return f"{self.start.isoformat()}|{self.activity}|{self.source or ''}"


COLUMN_FIELDS = ("start", "end", "value", "unit", "source")


def _column(raw: object) -> list[str]:
    """One column sent by the Shortcut: list items joined by newlines."""
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(item).strip() for item in raw]
    lines = str(raw).replace("\r\n", "\n").split("\n")
    return [line.strip() for line in lines] if any(x.strip() for x in lines) else []


def columns_to_samples(data: dict[str, object]) -> list[dict[str, object]]:
    """Turn flat columns (`steps_start`, `steps_value`, ...) into sample dicts.

    The Shortcut sends each Health field as one list joined by newlines, so it
    needs no per-sample loop (loops in Shortcuts take minutes for a few hundred
    samples). Row i of every column of a type is one sample.
    """
    samples: list[dict[str, object]] = []
    for kind in METRICS:
        cols = {f: _column(data.get(f"{kind}_{f}")) for f in COLUMN_FIELDS}
        rows = len(cols["start"])
        if rows == 0:
            continue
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
                    "start": cols["start"][i],
                    "end": cols["end"][i],
                    "value": cols["value"][i],
                    "unit": cols["unit"][i] if cols["unit"] else None,
                    "source": cols["source"][i] if cols["source"] else None,
                }
            )
    return samples


def complete_types(data: dict[str, object]) -> frozenset[str]:
    """Types sent with `<type>_complete` set to true."""
    found = set()
    for kind in METRICS:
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


class IngestPayload(BaseModel):
    """Accepts `samples` (one object per sample) and/or flat columns per type.

    `<type>_complete` says the samples of that type are an unbroken run, as any search
    sorted by start date gives: every sample the iPhone has between the first and the last
    one sent is in the upload. Stored ones in between that are not were replaced or
    deleted in Health. A load grouped by day is not such a run and must not send it.
    """

    model_config = ConfigDict(extra="ignore")

    samples: list[Sample] = Field(default_factory=list)
    workouts: list[Workout] = Field(default_factory=list)
    complete: frozenset[str] = frozenset()
    # Daily activity goals, in kcal, minutes and hours. Missing or blank changes nothing.
    goal_active_energy: Goal = None
    goal_exercise_min: Goal = None
    goal_stand_hours: Goal = None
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
        extra = columns_to_samples(data)
        if extra:
            given = data.get("samples") or []
            if not isinstance(given, list):
                raise ValueError("samples must be a list")
            merged["samples"] = [*given, *extra]
        merged["complete"] = complete_types(data)
        return merged

    @property
    def goals(self) -> dict[MetricKey, float]:
        """The goals in this upload, by the metric each one is about."""
        sent: dict[MetricKey, float | None] = {
            "active_energy": self.goal_active_energy,
            "exercise_min": self.goal_exercise_min,
            "stand_hours": self.goal_stand_hours,
        }
        return {key: goal for key, goal in sent.items() if goal is not None}
