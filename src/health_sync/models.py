"""Payload models for data sent by the iOS Shortcut.

The Shortcut builds JSON by text templating, so numbers may arrive as strings
formatted with the phone's locale (pt-BR: "72,5", "8.432"). The validators here
normalise those before anything else sees them.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from health_sync.metrics import METRICS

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
# A sync resends a few days; a longer window is a mistake that could delete history.
MAX_WINDOW_DAYS = 35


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


def column_windows(data: dict[str, object], now: datetime) -> dict[str, datetime]:
    """Where each type's window starts, from the `<type>_days` fields that are filled in.

    The Shortcut searches "the last N days"; counting back from `now`, a moment later,
    can only start the window later than the search did, never earlier.
    """
    windows: dict[str, datetime] = {}
    for kind in METRICS:
        raw = str(data.get(f"{kind}_days") or "").strip()
        if not raw:
            continue
        days = parse_number(raw, integer=True)
        if not 1 <= days <= MAX_WINDOW_DAYS:
            raise ValueError(f"{kind}_days must be 1 to {MAX_WINDOW_DAYS}")
        windows[kind] = now - timedelta(days=days)
    return windows


class IngestPayload(BaseModel):
    """Accepts `samples` (one object per sample) and/or flat columns per type.

    `<type>_days` says the upload holds every sample of that type the iPhone has from the
    last N days, so stored ones it lacks were replaced or deleted in Health. Uploads that
    cover only part of a period (a history load) must not send it.
    """

    model_config = ConfigDict(extra="ignore")

    samples: list[Sample] = Field(default_factory=list)
    workouts: list[Workout] = Field(default_factory=list)
    windows: dict[str, AwareDatetime] = Field(default_factory=dict)
    # Sent once every type went through, so the Shortcut can skip a run too soon after.
    sync_finished: bool = False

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
        merged["windows"] = column_windows(data, datetime.now(UTC))
        return merged
