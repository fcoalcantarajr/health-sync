"""Payload models for data sent by the iOS Shortcut.

The Shortcut builds JSON by text templating, so numbers may arrive as strings
formatted with the phone's locale (pt-BR: "72,5", "8.432"). The validators here
normalise those before anything else sees them.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SampleType = Literal["steps", "resting_hr", "hrv", "sleep"]
NUMERIC_TYPES: frozenset[str] = frozenset({"steps", "resting_hr", "hrv"})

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

    type: SampleType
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
        if self.type in NUMERIC_TYPES:
            number = parse_number(self.value, integer=self.type == "steps")
            object.__setattr__(self, "value", number)
        else:
            object.__setattr__(self, "value", str(self.value).strip())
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
SAMPLE_TYPES: tuple[str, ...] = ("steps", "resting_hr", "hrv", "sleep")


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
    for kind in SAMPLE_TYPES:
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


class IngestPayload(BaseModel):
    """Accepts `samples` (one object per sample) and/or flat columns per type."""

    model_config = ConfigDict(extra="ignore")

    samples: list[Sample] = Field(default_factory=list)
    workouts: list[Workout] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _merge_columns(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        extra = columns_to_samples(data)
        if not extra:
            return data
        merged = dict(data)
        merged["samples"] = list(data.get("samples") or []) + extra
        return merged
