"""Ingestion and read-side aggregation.

Layout in the bucket (one JSON object per metric per local day):

    samples/<type>/<YYYY-MM-DD>.json   {sample_key: sample}
    workouts/<YYYY-MM-DD>.json         {workout_key: workout}
    heartbeats/<YYYY-MM-DD>.json       {key of the HRV sample: its beats}
    windows/<YYYY-MM-DD>.json          {activity|start: a circadian app's forecast}
    meta/status.json                   last ingest info, objects with an unknown unit
    meta/goals.json                    {metric: {local date it took effect: goal}}
                                       plus the imported days; see GoalHistory

Samples are upserted by key, so the Shortcut can resend overlapping windows
without double counting. Samples of one upload that share a key are all kept, the
second under "<key>||2" and so on. Sleep and other nightly samples are filed under the night
they ended (a sample ending at 18:00 or later belongs to the next day's night);
reads regroup sleep into sessions so a session crossing 18:00 counts whole in the
later night, as the Health app does.
"""

from __future__ import annotations

import asyncio
import math
import re
from collections import Counter, defaultdict
from collections.abc import Awaitable, Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import pairwise
from statistics import fmean, mean
from typing import Any, Literal
from zoneinfo import ZoneInfo

from health_sync.metrics import METRICS, Metric, MetricKey
from health_sync.models import (
    HEARTBEATS,
    WORKOUT,
    HeartbeatSeries,
    IngestPayload,
    Sample,
    Window,
    Workout,
)
from health_sync.store import IO_CONCURRENCY, Store

MAX_RANGE_DAYS = 366
MAX_SAMPLE_DAYS = 31
MAX_SAMPLES = 5000
MAX_WEEKS = 12
MAX_HR_POINTS = 120
MAX_HEARTBEAT_DAYS = 7
MAX_HEARTBEAT_SERIES = 100
SESSION_GAP = timedelta(hours=1)
FORECAST_STALE = timedelta(hours=24)  # a circadian app forecasts several times a day
MERGE_WINDOW = 15 * 60  # seconds; see merged_sum
HEART_GAP = 45.0  # seconds; see _time_weighted
TrendStat = Literal["value", "min", "max"]
# The goals of one metric over time. The key is the local date a goal took effect, to hold
# until the next, or "first/last", the days an import lists: it speaks for those days only.
# A None in an import marks days it lists without this goal.
GoalHistory = dict[str, float | None]

# What the weekly summary covers: the daily picture, not the gait details.
WEEKLY_METRICS: tuple[MetricKey, ...] = (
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
    "breathing_disturbances",
    "weight",
    "vo2max",
)

_SLEEP_ALIASES: dict[str, str] = {
    "0": "in_bed",
    "1": "asleep",
    "2": "awake",
    "3": "core",
    "4": "deep",
    "5": "rem",
    "in bed": "in_bed",
    "inbed": "in_bed",
    "na cama": "in_bed",
    "awake": "awake",
    "acordado": "awake",
    "sem dormir": "awake",
    "core": "core",
    "essencial": "core",
    "deep": "deep",
    "profundo": "deep",
    "rem": "rem",
    "asleep": "asleep",
    "unspecified": "asleep",
    "dormindo": "asleep",
    "não especificado": "asleep",
    "nao especificado": "asleep",
}
_STAGES = ("core", "deep", "rem")
# The labels of an hour standing; any other label is an hour without. In Portuguese the iPhone
# sends "Ficou em pé" or "Ocioso".
_STOOD = frozenset({"stood", "ficou em pé", "em pé", "0"})


def _first_copy(key: str) -> str:
    """The key that samples alike in start, end and source share; see HealthService.ingest."""
    return re.sub(r"\|\|\d+$", "", key)


def sleep_stage(value: str) -> str:
    text = value.strip().lower()
    for prefix in ("asleep ", "sono ", "dormindo "):
        if text.startswith(prefix) and text != prefix.strip():
            text = text.removeprefix(prefix)
    text = text.strip("() ")
    return _SLEEP_ALIASES.get(text, "unknown")


def night_of(end: datetime, tz: ZoneInfo) -> date:
    local = end.astimezone(tz)
    return local.date() + timedelta(days=1) if local.hour >= 18 else local.date()


def latest_versions(samples: Iterable[Sample]) -> list[Sample]:
    """Keep one sample per start and source: the one that ends last.

    The Watch rewrites the day's resting heart rate with the same start and a later end.
    The upsert key includes the end, so the bucket keeps every version; the Health app
    shows only the newest.
    """
    latest: dict[tuple[datetime, str | None], Sample] = {}
    for sample in samples:
        key = (sample.start, sample.source)
        if key not in latest or sample.end > latest[key].end:
            latest[key] = sample
    return list(latest.values())


def _source_rank(source: str) -> tuple[int, str]:
    """Priority of a source, lowest first.

    The Shortcut does not send the order set in the Health app, so this assumes the usual
    one: the Watch, then the iPhone, then everything else. A reading without source is last.
    """
    name = source.lower()
    return (0 if "watch" in name else 1 if "iphone" in name else 2 if name else 3), name


def _merge_windows(sample: Sample) -> dict[int, float]:
    """The clock quarter-hours a sample touches, with the share of its time in each.

    They are numbered from the epoch. Time zones are whole quarter-hours away from UTC, so
    the edges are also those of the local clock.
    """
    start, end = sample.start.timestamp(), sample.end.timestamp()
    first = int(start // MERGE_WINDOW)
    if start == end:
        return {first: 1.0}
    return {
        n: (min(end, (n + 1) * MERGE_WINDOW) - max(start, n * MERGE_WINDOW)) / (end - start)
        for n in range(first, math.ceil(end / MERGE_WINDOW))
    }


def _readings(metric: Metric, samples: Iterable[Sample]) -> list[Sample] | None:
    """The readings of a day that shares with its neighbours what crosses midnight, or None.

    Those are the totals, which also add up one source at a time, and the sound levels.

    Nothing else decides what a day is, so both sides of a midnight agree on who counts a
    sample that crosses it. A total loaded by day tells neither who recorded it nor when, and
    keeps its day whole. Units nobody can read have no say.
    """
    readable = [x for x in samples if metric.knows(x.unit)]
    if not metric.splits_at_midnight or any(x.daily_aggregate for x in readable):
        return None
    return readable


def merged_sum(metric: Metric, samples: Iterable[Sample]) -> float:
    """The total of a day, as the Health app counts it, though two devices may record at once.

    In each clock quarter-hour only one source counts: the one with the highest priority
    among those with a sample there. It does not matter whether the samples overlap or which
    device recorded more. A sample that runs past the quarter-hour is split by time.
    """
    windows: dict[int, dict[tuple[int, str], float]] = defaultdict(lambda: defaultdict(float))
    for x in samples:
        value, rank = metric.convert(float(x.value), x.unit), _source_rank(x.source or "")
        for window, share in _merge_windows(x).items():
            windows[window][rank] += value * share
    return sum(by_source[min(by_source)] for by_source in windows.values())


def _part(metric: Metric, sample: Sample, start: datetime, end: datetime) -> Sample:
    """What a sample recorded between `start` and `end`: a total splits by time, a level stays."""
    low, high = max(sample.start, start), min(sample.end, end)
    if (low, high) == (sample.start, sample.end):
        return sample
    if metric.kind != "sum":
        return sample.model_copy(update={"start": low, "end": high})
    share = (high - low) / (sample.end - sample.start)
    return sample.model_copy(
        update={"start": low, "end": high, "value": float(sample.value) * share}
    )


def sleep_sessions(samples: Iterable[Sample], gap: timedelta = SESSION_GAP) -> list[list[Sample]]:
    """Split sleep samples into sessions: runs with no break longer than `gap`."""
    sessions: list[list[Sample]] = []
    session_end: datetime | None = None
    for sample in sorted(samples, key=lambda x: (x.start, x.end)):
        if session_end is None or sample.start - session_end > gap:
            sessions.append([])
            session_end = sample.end
        sessions[-1].append(sample)
        session_end = max(session_end, sample.end)
    return sessions


def _union_minutes(intervals: Iterable[tuple[datetime, datetime]]) -> float:
    total = 0.0
    cur_start: datetime | None = None
    cur_end: datetime | None = None
    for start, end in sorted(intervals):
        if cur_end is None or start > cur_end:
            if cur_start is not None and cur_end is not None:
                total += (cur_end - cur_start).total_seconds()
            cur_start, cur_end = start, end
        elif end > cur_end:
            cur_end = end
    if cur_start is not None and cur_end is not None:
        total += (cur_end - cur_start).total_seconds()
    return round(total / 60, 1)


def summarize_sleep(samples: Iterable[Sample], tz: ZoneInfo) -> dict[str, Any] | None:
    by_stage: dict[str, list[tuple[datetime, datetime]]] = defaultdict(list)
    for sample in samples:
        by_stage[sleep_stage(str(sample.value))].append((sample.start, sample.end))
    if not by_stage:
        return None
    staged = any(by_stage[s] for s in _STAGES)
    asleep = [i for s in _STAGES for i in by_stage[s]] if staged else by_stage["asleep"]
    everything = [i for intervals in by_stage.values() for i in intervals]
    # The Health app's "in bed" is only the in-bed samples; without any, fall back to the span.
    in_bed = by_stage["in_bed"] or everything
    return {
        "asleep_min": _union_minutes(asleep),
        "in_bed_min": _union_minutes(in_bed),
        "awake_min": _union_minutes(by_stage["awake"]),
        "stages_min": {s: _union_minutes(by_stage[s]) for s in _STAGES} if staged else None,
        "bedtime": min(i[0] for i in everything).astimezone(tz).isoformat(),
        "wake_time": max(i[1] for i in everything).astimezone(tz).isoformat(),
    }


@dataclass(frozen=True)
class DayStats:
    """One metric on one day. Readings also carry their lowest and highest value."""

    value: float
    low: float | None = None
    high: float | None = None
    samples: int = 0


def _round(value: float, integer: bool = False, cut: bool = False) -> float:
    """`value` with the digits the tools show; `cut` drops the others instead of rounding."""
    digits = 0 if integer else 2 if abs(value) < 10 else 1
    if cut:
        return math.floor(round(value * 10**digits, 6)) / 10**digits
    return float(round(value, digits))


def stood(value: str) -> bool:
    return value.strip().lower() in _STOOD


def _equivalent_level(levels: list[float], readings: list[Sample]) -> float:
    """The steady level that carries the same sound energy as these readings (Leq).

    Decibels are logarithmic: an hour at 60 dB and an hour at 80 dB average 77 dB, not 70.
    Each reading weighs the time it lasted; one without a duration counts as 1 second.
    """
    seconds = [(x.end - x.start).total_seconds() or 1.0 for x in readings]
    # Relative to the loudest: exact for a lone reading, and no power of ten overflows.
    loudest = max(levels)
    energies = [10 ** ((level - loudest) / 10) for level in levels]
    return loudest + 10 * math.log10(fmean(energies, weights=seconds))


def _time_weighted(values: list[float], readings: list[Sample]) -> float:
    """The average heart rate as HealthKit counts it, each reading by the time it stands for.

    That is how long it lasted plus half the gap to each neighbour, with a gap counting for at
    most 45 s. During a workout the Watch reads every few seconds, so a plain average would
    give those minutes far more weight than the rest of the day.
    """
    ordered = sorted(zip(readings, values, strict=True), key=lambda x: (x[0].start, x[0].end))
    gaps = [
        min(max((b.start - a.end).total_seconds(), 0.0), HEART_GAP)
        for (a, _), (b, _) in pairwise(ordered)
    ]
    # Nothing comes before the first reading or after the last: both count as a full gap.
    sides = zip([HEART_GAP, *gaps], [*gaps, HEART_GAP], strict=True)
    weights = [
        (x.end - x.start).total_seconds() + (before + after) / 2
        for (x, _), (before, after) in zip(ordered, sides, strict=True)
    ]
    return fmean([value for _, value in ordered], weights=weights)


def _average(metric: Metric, values: list[float], readings: list[Sample]) -> float:
    if metric.equivalent_level:
        return _equivalent_level(values, readings)
    if metric.time_weighted:
        return _time_weighted(values, readings)
    return mean(values)


def day_stats(metric: Metric, samples: Iterable[Sample]) -> DayStats | None:
    """The samples of one day (or night) as one number, by the metric's rule.

    Readings in a unit the type does not know are left out; a day with no others has no value.
    """
    items = latest_versions(samples) if metric.versioned else list(samples)
    # After the versions: the newest one replaced the others even if its unit is unknown.
    items = [x for x in items if metric.knows(x.unit)]
    if not items:
        return None
    if metric.kind == "minutes":
        return DayStats(_union_minutes((x.start, x.end) for x in items), samples=len(items))
    if metric.kind == "count":
        return DayStats(float(len(items)), samples=len(items))
    if metric.kind == "stand":
        # By clock hour: two devices may record the same hour with different starts.
        hours = {
            x.start.replace(minute=0, second=0, microsecond=0) for x in items if stood(str(x.value))
        }
        return DayStats(float(len(hours)), samples=len(items))
    if metric.kind == "sum" and _readings(metric, items) is not None:
        # The Health app shows 55.5 steps as 55 and 0.619 km as 0.61.
        total = _round(merged_sum(metric, items), metric.integer, cut=True)
        return DayStats(total, samples=len(items))
    values = [metric.convert(float(x.value), x.unit) for x in items]
    if metric.kind == "sum":
        return DayStats(_round(sum(values), metric.integer), samples=len(values))
    average = _round(_average(metric, values, items))
    return DayStats(average, _round(min(values)), _round(max(values)), len(values))


def workout_heart(w: Workout, readings: list[Sample]) -> dict[str, float | None] | None:
    """The average, lowest and highest heart rate of a workout, for every tool that shows it.

    What Health keeps with the workout wins over the readings: it may have merged many minutes
    of them into one, with their average, and then the peak is no longer there.
    """
    if own := w.heart_rate():
        average, low, high = map(_round, own)
        return {"average": average, "min": low, "max": high}
    stats = day_stats(METRICS["heart_rate"], readings)
    if stats is None:
        return None
    return {"average": stats.value, "min": stats.low, "max": stats.high}


def stats_out(metric: Metric, stats: DayStats) -> dict[str, Any]:
    out: dict[str, Any] = {"value": stats.value, "unit": metric.unit}
    if stats.low is not None and stats.samples > 1:
        out |= {"min": stats.low, "max": stats.high, "readings": stats.samples}
    return out


def _daily_aggregate(row: dict[str, Any]) -> bool:
    if "daily_aggregate" in row:
        return bool(row["daily_aggregate"])
    # Only the legacy grouped imports of steps and HRV predate this flag.
    return row.get("type") in {"steps", "hrv"} and not row.get("source")


def unknown_units(stored: Iterable[dict[str, Any]]) -> list[str]:
    """The units in these stored samples that their type does not know. Workouts have none."""
    units = {(x["type"], x["unit"]) for x in stored if x.get("unit")}
    return sorted(unit for kind, unit in units if not METRICS[kind].knows(unit))


def reading_out(metric: Metric, sample: Sample, digits: int) -> dict[str, Any]:
    """One reading and its unit; with a unit the type does not know, both as they came."""
    value = float(sample.value)
    if not metric.knows(sample.unit):
        return {"value": value, "unit": sample.unit}
    return {"value": round(metric.convert(value, sample.unit), digits), "unit": metric.unit}


async def _gather[T](calls: Iterable[Awaitable[T]]) -> list[T]:
    """Await all calls and keep their order.

    Every call runs to the end even when another fails, and only then is the first
    error raised, so no write is still in flight when the caller moves on.
    """
    results = await asyncio.gather(*calls, return_exceptions=True)
    out: list[T] = []
    for result in results:
        if isinstance(result, BaseException):
            raise result
        out.append(result)
    return out


def _date_range(start: date, end: date, limit: int | None = MAX_RANGE_DAYS) -> list[date]:
    if end < start:
        raise ValueError("end_date is before start_date")
    days = (end - start).days + 1
    if limit is not None and days > limit:
        raise ValueError(f"range too long: {days} days (max {limit})")
    return [start + timedelta(days=i) for i in range(days)]


def goal_on(history: GoalHistory, day: date) -> float | None:
    """The goal in force on `day`.

    An import rules on the days it lists. Where it lists one without this goal, the last
    goal known by then still holds. On any other day the import changes nothing.
    """
    at = day.isoformat()
    listed = [x for x in history if "/" in x and x[:10] <= at <= x[-10:]]
    if listed and (goal := history[listed[0]]) is not None:
        return goal
    # The last ten characters are the latest date an entry speaks for.
    known = [
        x
        for x, goal in history.items()
        if goal is not None and x[-10:] <= at and (listed or "/" not in x)
    ]
    return history[max(known, key=lambda x: (x[-10:], "/" in x))] if known else None


def _without_imports(history: GoalHistory) -> GoalHistory:
    return {x: goal for x, goal in history.items() if "/" not in x}


def _imported_days(history: GoalHistory) -> dict[date, float | None]:
    days: dict[date, float | None] = {}
    for x, goal in history.items():
        if "/" in x:
            first, last = map(date.fromisoformat, x.split("/"))
            days |= dict.fromkeys(_date_range(first, last, limit=None), goal)
    return days


def _as_runs(days: dict[date, float | None]) -> GoalHistory:
    """Consecutive days with the same goal as one entry, so that only changes are stored."""
    runs: list[tuple[date, date, float | None]] = []
    for day in sorted(days):
        if runs and runs[-1][1] + timedelta(days=1) == day and runs[-1][2] == days[day]:
            runs[-1] = (runs[-1][0], day, days[day])
        else:
            runs.append((day, day, days[day]))
    return {f"{first}/{last}": goal for first, last, goal in runs}


def with_goal(history: GoalHistory, day: date, goal: float) -> GoalHistory:
    """`history` with `goal` in force from `day` on, whatever an import said of those days."""
    since = _without_imports(history)
    if goal_on(since, day) != goal:
        since[day.isoformat()] = goal
    return since | _as_runs({d: x for d, x in _imported_days(history).items() if d < day})


def with_days(history: GoalHistory, days: dict[date, float | None]) -> GoalHistory:
    """`history` with an import of `days`. A day without a goal never erases a stored one.

    Each day stands alone, so the order of the imports, or sending one again, is no matter.
    """
    stored = _imported_days(history)
    new = {day: goal for day, goal in days.items() if goal is not None or day not in stored}
    return _without_imports(history) | _as_runs(stored | new)


def goal_out(metric: Metric, goal: float, value: float | None) -> dict[str, Any]:
    met = None if value is None else value >= goal  # no data is not a miss
    return {"goal": goal, "value": value, "unit": metric.unit, "met": met}


# What only the export of the Health app brings: the Shortcut sends a workout without them.
_WORKOUT_FIGURES = (
    *("duration_min", "energy_kcal", "distance_km"),
    *("hr_average_bpm", "hr_min_bpm", "hr_max_bpm"),
)


def _kept_figures(sent: dict[str, Any], stored: dict[str, Any] | None) -> dict[str, Any]:
    """A workout sent again keeps the figures stored for it that this upload left blank.

    The Shortcut reads no heart rate, nor Health's duration, and some apps leave the distance
    out of what it reads. The heart rate comes as all three or none, on both sides.
    """
    if not stored:
        return sent
    blank = {f: stored[f] for f in _WORKOUT_FIGURES if sent.get(f) is None and f in stored}
    return sent | blank


class HealthService:
    def __init__(self, store: Store, tz: ZoneInfo) -> None:
        self._store = store
        self._tz = tz
        self._lock = asyncio.Lock()
        self._gate = asyncio.Semaphore(IO_CONCURRENCY)

    def today(self) -> date:
        return datetime.now(self._tz).date()

    def parse_date(self, value: str | None) -> date:
        return self.today() if not value else date.fromisoformat(value)

    # ---- bucket access: every call takes the gate, so reads can fan out freely ---

    async def _get(self, key: str) -> Any | None:
        async with self._gate:
            return await self._store.get_json(key)

    async def _list(self, prefix: str) -> list[str]:
        async with self._gate:
            return await self._store.list_keys(prefix)

    # ---- write side -------------------------------------------------------

    def _day_of(self, kind: str, start: datetime, end: datetime) -> date:
        if METRICS[kind].nightly:
            return night_of(end, self._tz)
        return start.astimezone(self._tz).date()

    async def _save(
        self,
        key: str,
        items: dict[str, dict[str, Any]],
        run: tuple[datetime, datetime] | None,
    ) -> tuple[int, int, list[str]]:
        """Upsert `items` into one object.

        Return (objects written, stale items removed, unknown units the object now holds).

        With `run`, the first and last start of an unbroken upload, stored items that start
        strictly between them and are not in `items` go away: the iPhone replaced or
        deleted them. The ends stay, since a search may stop among equal starts. So where the
        upload has fewer samples of one key than are left here, it was cut between them and
        cannot tell which it brought: the stored ones stay as they are.
        """
        current: dict[str, dict[str, Any]] = await self._get(key) or {}
        kept = current
        if run is not None:
            first, last = run
            kept = {
                k: v
                for k, v in current.items()
                if k in items or not first < datetime.fromisoformat(v["start"]) < last
            }
        if key.startswith("workouts/"):
            items = {k: _kept_figures(v, current.get(k)) for k, v in items.items()}
        if key.startswith("windows/"):  # when the app first said it is what counts
            items = {k: current.get(k) or v for k, v in items.items()}
        cut = {_first_copy(k) for k in kept.keys() - items.keys()}
        items = {k: v for k, v in items.items() if _first_copy(k) not in cut}
        merged = {**kept, **items}
        # Also when nothing changed: the upload that stored this may have died before it could
        # save the status, and sending it again must put that right.
        unknown = unknown_units(merged.values())
        if merged == current:
            return 0, 0, unknown
        async with self._gate:
            if merged:
                await self._store.put_json(key, merged)
            else:
                await self._store.delete(key)
        return 1, len(current) - len(kept), unknown

    async def _runs(self, payload: IngestPayload) -> dict[str, tuple[datetime, datetime]]:
        """Each object an unbroken upload covers, with the run's first and last start."""
        runs: dict[str, tuple[datetime, datetime]] = {}
        others = {
            WORKOUT: ("workouts/", [x.start for x in payload.workouts]),
            HEARTBEATS: ("heartbeats/", [x.start for x in payload.heartbeats]),
        }
        for kind in payload.complete:
            if kind in others:
                prefix, starts = others[kind]
                if starts:
                    first, last = min(starts), max(starts)
                    low = first.astimezone(self._tz).date()
                    high = last.astimezone(self._tz).date()
                    for day in _days_on_file(await self._list(prefix)):
                        if low <= day <= high:
                            runs[f"{prefix}{day}.json"] = (first, last)
                continue
            sent = [x for x in payload.samples if x.type == kind]
            if not sent:
                continue
            first, last = min(x.start for x in sent), max(x.start for x in sent)
            # Samples are filed by start, or by the night they end for nightly types. A
            # stored one that starts inside the run may then sit up to one night later.
            nightly = timedelta(days=1 if METRICS[kind].nightly else 0)
            days = _date_range(
                self._day_of(kind, first, first),
                self._day_of(kind, last, last) + nightly,
                limit=None,
            )
            prefix = f"samples/{kind}/"
            on_file = set(_days_on_file(await self._list(prefix)))
            for day in days:
                if day in on_file:
                    runs[f"{prefix}{day}.json"] = (first, last)
        return runs

    async def _kept_aggregates(
        self, kinds: Iterable[str], files: dict[str, dict[str, dict[str, Any]]]
    ) -> list[str]:
        """The files to leave as they are: an upload's first day, when it is an aggregate.

        A load grouped by day leaves one sample per day, without source: the day's total or
        average. An unbroken upload may begin in the middle of a day, so on its first one
        nobody can tell whether the morning came, and next to the aggregate its samples
        would count twice. Every later day came whole, and there `_save` drops the
        aggregate. A stored sample that the upload brings back is a reading, not an
        aggregate, even without source.
        """
        sent = [[k for k in files if k.startswith(f"samples/{kind}/")] for kind in kinds]
        first_days = [min(keys) for keys in sent if keys]
        stored = await _gather(self._get(key) for key in first_days)
        return [
            key
            for key, day in zip(first_days, stored, strict=True)
            if day
            and len(day) == 1
            and day.keys().isdisjoint(files[key])
            and _daily_aggregate(next(iter(day.values())))
        ]

    async def ingest(self, payload: IngestPayload) -> dict[str, int]:
        now = datetime.now(self._tz)
        files: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        copies: Counter[tuple[str, str]] = Counter()
        for sample in payload.samples:
            day = self._day_of(sample.type, sample.start, sample.end)
            # A search brings each sample once, so two with the same key are two samples: the
            # Watch sometimes records a walk twice, and HealthKit counts both.
            key = sample.key()
            copies[sample.type, key] += 1
            if (n := copies[sample.type, key]) > 1:
                key = f"{key}||{n}"
            files[f"samples/{sample.type}/{day}.json"][key] = sample.model_dump(mode="json")
        for workout in payload.workouts:
            day = workout.start.astimezone(self._tz).date()
            files[f"workouts/{day}.json"][workout.key()] = workout.stored()
        for series in payload.heartbeats:
            day = series.start.astimezone(self._tz).date()
            files[f"heartbeats/{day}.json"][series.key()] = series.model_dump(mode="json")
        for window in payload.windows:
            day = window.start.astimezone(self._tz).date()
            # The file only grows, and each line in it is new: the first of a key is kept.
            files[f"windows/{day}.json"].setdefault(window.key(), window.model_dump(mode="json"))

        async with self._lock:
            # Asked while `files` holds only days with samples: `runs` adds others.
            kept = await self._kept_aggregates(payload.complete, files)
            runs = await self._runs(payload)
            for key in runs:
                files.setdefault(key, {})
            if payload.goals or payload.goals_from_today:
                # Saved like the samples: under the lock and the shield, and only if changed.
                stored = await self._goals()
                today = self.today()
                goals: dict[str, GoalHistory] = {
                    metric: with_days(stored.get(metric, {}), days)
                    for metric, days in payload.goals_by_day.items()
                }
                for metric, goal in payload.goals_from_today.items():
                    goals[metric] = with_goal(
                        goals.get(metric) or stored.get(metric, {}), today, goal
                    )
                files["meta/goals.json"] = goals
            for key in kept:
                del files[key]
            # Shielded so that cancelling the request (a client hanging up) does not
            # release the lock while upserts are still writing.
            writes = asyncio.ensure_future(
                _gather(self._save(key, items, runs.get(key)) for key, items in files.items())
            )
            try:
                results = await asyncio.shield(writes)
            except asyncio.CancelledError:
                await asyncio.wait([writes])
                if not writes.cancelled():
                    writes.exception()  # retrieved: the cancellation is what propagates
                raise
            removed = sum(r for _, r, _ in results)
            unknown = {key: units for key, (_, _, units) in zip(files, results, strict=True)}
            await self._save_status(payload, now, removed, unknown)
        return {
            "samples": len(payload.samples),
            "workouts": len(payload.workouts),
            "windows": len(payload.windows),
            "objects_written": sum(w for w, _, _ in results),
            "stale_removed": removed,
        }

    async def _save_status(
        self, payload: IngestPayload, now: datetime, removed: int, unknown: dict[str, list[str]]
    ) -> None:
        counts = Counter(sample.type for sample in payload.samples)
        if payload.workouts:
            counts["workouts"] = len(payload.workouts)
        if payload.heartbeats:
            counts["heartbeats"] = len(payload.heartbeats)
        if payload.windows:
            counts["windows"] = len(payload.windows)
        at = now.isoformat()
        status = await self._get("meta/status.json") or {}
        if counts:
            status |= {
                "last_ingest_at": at,
                "last_ingest_samples": len(payload.samples),
                "last_ingest_workouts": len(payload.workouts),
                "last_ingest_removed": removed,
                "by_type": (status.get("by_type") or {})
                | {kind: {"at": at, "samples": n} for kind, n in counts.items()},
            }
        if payload.sync_finished:
            status["last_full_sync_at"] = at
        if payload.shortcut_version:
            status["shortcut_version"] = payload.shortcut_version
        # Per object, so that an upload only speaks for the days it touched.
        flagged = status.get("unknown_units", {}) | unknown
        status["unknown_units"] = {key: units for key, units in flagged.items() if units}
        async with self._gate:
            await self._store.put_json("meta/status.json", status)

    async def minutes_since_full_sync(self) -> float | None:
        status = await self._get("meta/status.json") or {}
        last = status.get("last_full_sync_at")
        return None if last is None else round(self._minutes_since(last), 1)

    async def groups_received(self, groups: Sequence[Collection[str]], within: float) -> list[int]:
        """The groups of types, counted from 1, that arrived whole in the last `within` minutes."""
        status = await self._get("meta/status.json") or {}
        fresh = {
            kind
            for kind, last in (status.get("by_type") or {}).items()
            if self._minutes_since(last["at"]) < within
        }
        return [n for n, group in enumerate(groups, 1) if group and fresh.issuperset(group)]

    def _minutes_since(self, at: str) -> float:
        return (datetime.now(self._tz) - datetime.fromisoformat(at)).total_seconds() / 60

    # ---- read side --------------------------------------------------------

    async def _goals(self) -> dict[MetricKey, GoalHistory]:
        return await self._get("meta/goals.json") or {}

    async def _samples(self, kind: str, day: date) -> list[Sample]:
        raw = await self._get(f"samples/{kind}/{day.isoformat()}.json") or {}
        # Totals loaded by day before the mark existed get it here, and look like the others.
        return [
            Sample.model_validate({**x, "daily_aggregate": _daily_aggregate(x)})
            for x in raw.values()
        ]

    async def _workouts(self, day: date) -> list[Workout]:
        raw = await self._get(f"workouts/{day.isoformat()}.json") or {}
        items = [Workout.model_validate(item) for item in raw.values()]
        return sorted(items, key=lambda w: w.start)

    async def _stats(self, metric: Metric, day: date) -> DayStats | None:
        samples = await self._samples(metric.key, day)
        return day_stats(metric, await self._split_at_midnight(metric, day, samples))

    async def _split_at_midnight(
        self, metric: Metric, day: date, samples: list[Sample]
    ) -> list[Sample]:
        """The samples filed under `day`, cut to what the Health app counts in that day.

        A sample is filed whole under the day it starts, and the Health app splits one that
        crosses midnight. Here that takes readings on both sides: next to a day that counts
        whole, it stays where it started. So the day before is read too, even if no sample
        starts today, and the day after only when a sample runs into it.
        """
        today = _readings(metric, samples)
        if today is None or day in (date.min, date.max):
            return samples
        start = datetime(day.year, day.month, day.day, tzinfo=self._tz)
        end = start + timedelta(days=1)
        eve = _readings(metric, await self._samples(metric.key, day - timedelta(days=1)))
        crossing = [x for x in eve or [] if x.end > start]
        if any(x.end > end for x in today):
            after = await self._samples(metric.key, day + timedelta(days=1))
            if _readings(metric, after) is None:
                end = max(x.end for x in today)
        # The day that takes the rest of a sample takes all of it: no later day looks this far back.
        return [_part(metric, x, start, x.end) for x in crossing] + [
            _part(metric, x, x.start, end) for x in today
        ]

    async def _series(self, metric: Metric, span: list[date]) -> dict[date, DayStats]:
        """The stats of each day in `span` that has data, reading only days on file."""
        on_file = set(_days_on_file(await self._list(f"samples/{metric.key}/")))
        days = [
            day
            for day in span
            if day in on_file
            or (metric.splits_at_midnight and day > date.min and day - timedelta(days=1) in on_file)
        ]
        stats = await _gather(self._stats(metric, day) for day in days)
        return {day: x for day, x in zip(days, stats, strict=True) if x is not None}

    async def _sleep_by_night(self, first: date, last: date) -> dict[date, list[Sample]]:
        """Sleep samples per night from `first` to `last`, whole sessions in the night they ended.

        Storage files each sample under its own end, so a session crossing 18:00 is split
        across two nights there. The neighbouring nights are read too, so sessions at the
        edges of the range are seen whole.
        """
        days = _date_range(first - timedelta(days=1), last + timedelta(days=1), limit=None)
        unique: dict[tuple[str, float | str], Sample] = {}
        for samples in await _gather(self._samples("sleep", day) for day in days):
            for sample in samples:
                unique[sample.key(), sample.value] = sample
        nights: dict[date, list[Sample]] = defaultdict(list)
        for session in sleep_sessions(unique.values()):
            night = night_of(max(x.end for x in session), self._tz)
            if first <= night <= last:
                nights[night].extend(session)
        return nights

    def _local(self, moment: datetime) -> str:
        return moment.astimezone(self._tz).isoformat()

    async def _workout_readings(self, w: Workout) -> list[Sample]:
        """The heart rate readings that start during a workout, in time order."""
        days = _date_range(
            w.start.astimezone(self._tz).date(), w.end.astimezone(self._tz).date(), limit=None
        )
        per_day = await _gather(self._samples("heart_rate", day) for day in days)
        return sorted(
            (
                x
                for day in per_day
                for x in day
                if w.start <= x.start <= w.end and METRICS["heart_rate"].knows(x.unit)
            ),
            key=lambda x: x.start,
        )

    async def _workout_out(
        self, w: Workout, readings: list[Sample] | None = None
    ) -> dict[str, Any]:
        """A workout as the tools show it. Its readings are only fetched if they are needed."""
        if readings is None:
            readings = [] if w.heart_rate() else await self._workout_readings(w)
        return {
            "activity": w.activity,
            "start": self._local(w.start),
            "end": self._local(w.end),
            "duration_min": w.duration_min,
            "energy_kcal": w.energy_kcal,
            "distance_km": w.distance_km,
            "source": w.source,
            "heart_rate": workout_heart(w, readings),
        }

    async def daily_summary(self, day: date) -> dict[str, Any]:
        numbers = [m for m in METRICS.values() if m.kind != "sleep"]
        stats = await _gather(self._stats(m, day) for m in numbers)
        metrics = {
            m.key: stats_out(m, x) for m, x in zip(numbers, stats, strict=True) if x is not None
        }
        nights = await self._sleep_by_night(day, day)

        def value(key: MetricKey) -> float | None:
            found = metrics.get(key)
            return None if found is None else found["value"]

        goals = {
            key: goal_out(METRICS[key], goal, value(key))
            for key, history in (await self._goals()).items()
            if (goal := goal_on(history, day)) is not None
        }
        return {
            "date": day.isoformat(),
            "steps": value("steps"),
            "resting_hr_bpm": value("resting_hr"),
            "hrv_sdnn_ms": value("hrv"),
            "sleep": summarize_sleep(nights.get(day, []), self._tz),
            "workouts": await _gather(self._workout_out(w) for w in await self._workouts(day)),
            "metrics": metrics,
            **({"goals": goals} if goals else {}),
        }

    async def sleep(self, start: date, end: date) -> list[dict[str, Any]]:
        days = _date_range(start, end)
        by_night = await self._sleep_by_night(start, end)
        nights = []
        for day in days:
            summary = summarize_sleep(by_night.get(day, []), self._tz)
            if summary is not None:
                nights.append({"night_ending": day.isoformat(), **summary})
        return nights

    async def _workouts_between(self, days: list[date]) -> list[Workout]:
        return [w for found in await _gather(self._workouts(day) for day in days) for w in found]

    async def workouts(self, start: date, end: date) -> list[dict[str, Any]]:
        workouts = await self._workouts_between(_date_range(start, end))
        return await _gather(self._workout_out(w) for w in workouts)

    async def workout_heart_rate(self, start: date, end: date) -> list[dict[str, Any]]:
        workouts = await self._workouts_between(_date_range(start, end, limit=MAX_SAMPLE_DAYS))
        return await _gather(self._workout_heart_rate(w) for w in workouts)

    async def _workout_heart_rate(self, w: Workout) -> dict[str, Any]:
        readings = await self._workout_readings(w)
        out = await self._workout_out(w, readings)
        if out["heart_rate"] is None:
            return out
        metric = METRICS["heart_rate"]
        minutes = (w.end - w.start).total_seconds() / 60
        step = max(1, math.ceil(minutes / MAX_HR_POINTS))  # minutes per point
        points: dict[int, list[float]] = defaultdict(list)
        for x in readings:
            minute = int((x.start - w.start).total_seconds() // 60)
            points[minute // step * step].append(metric.convert(float(x.value), x.unit))
        out["heart_rate"] |= {
            "readings": len(readings),
            "minutes_per_point": step,
            "series": [{"minute": m, "bpm": _round(mean(v))} for m, v in sorted(points.items())],
        }
        return out

    async def trend(
        self, key: MetricKey, end: date, days: int, stat: TrendStat = "value"
    ) -> dict[str, Any]:
        if days < 1:
            raise ValueError("days must be at least 1")
        metric = METRICS[key]
        if stat != "value" and metric.kind != "mean":
            raise ValueError(f"{key} has no daily {stat}: use stat 'value'")
        span = _date_range(end - timedelta(days=days - 1), end)
        unit = metric.unit
        values: dict[date, float] = {}
        if metric.kind == "sleep":
            unit = "hours asleep"
            nights = await self._sleep_by_night(span[0], span[-1])
            for day in span:
                summary = summarize_sleep(nights.get(day, []), self._tz)
                if summary is not None:
                    values[day] = round(summary["asleep_min"] / 60, 2)
        else:
            pick = {"value": "value", "min": "low", "max": "high"}[stat]
            values = {d: getattr(x, pick) for d, x in (await self._series(metric, span)).items()}
        numbers = list(values.values())
        return {
            "metric": key,
            "label": metric.label,
            "stat": stat,
            "unit": unit,
            "days_requested": days,
            "days_with_data": len(numbers),
            "average": _round(mean(numbers)) if numbers else None,
            "min": min(numbers) if numbers else None,
            "max": max(numbers) if numbers else None,
            "series": [{"date": d.isoformat(), "value": v} for d, v in sorted(values.items())],
        }

    async def samples(
        self, key: MetricKey, start: date, end: date, limit: int = 1000
    ) -> dict[str, Any]:
        if not 1 <= limit <= MAX_SAMPLES:
            raise ValueError(f"limit must be 1 to {MAX_SAMPLES}")
        metric = METRICS[key]
        days = _date_range(start, end, limit=MAX_SAMPLE_DAYS)
        if metric.kind == "sleep":
            nights = await self._sleep_by_night(start, end)
            found = [x for day in days for x in nights.get(day, [])]
        else:
            per_day = await _gather(self._samples(key, day) for day in days)
            found = [
                x for day in per_day for x in (latest_versions(day) if metric.versioned else day)
            ]
        found.sort(key=lambda x: (x.start, x.end))
        return {
            "metric": key,
            "label": metric.label,
            "unit": metric.unit,
            "total": len(found),
            "truncated": len(found) > limit,
            "samples": [self._sample_out(metric, x) for x in found[:limit]],
        }

    def _sample_out(self, metric: Metric, sample: Sample) -> dict[str, Any]:
        if metric.numeric:
            reading = reading_out(metric, sample, 3)
        elif metric.kind == "sleep":
            reading = {"value": sleep_stage(str(sample.value))}
        else:
            reading = {"value": str(sample.value)}
        return {
            "start": self._local(sample.start),
            "end": self._local(sample.end),
            **reading,
            "source": sample.source,
        }

    async def latest(self, key: MetricKey | None = None) -> list[dict[str, Any]]:
        metrics = [METRICS[key]] if key else list(METRICS.values())
        return [x for x in await _gather(self._latest(m) for m in metrics) if x is not None]

    async def _latest(self, metric: Metric) -> dict[str, Any] | None:
        days = _days_on_file(await self._list(f"samples/{metric.key}/"))
        if not days:
            return None
        day = max(days)
        head = {"metric": metric.key, "label": metric.label, "day": day.isoformat()}
        if metric.kind == "sleep":
            summary = summarize_sleep((await self._sleep_by_night(day, day)).get(day, []), self._tz)
            return None if summary is None else {**head, **summary}
        samples = await self._samples(metric.key, day)
        if not samples:
            return None
        stats = day_stats(metric, await self._split_at_midnight(metric, day, samples))
        newest = max(samples, key=lambda x: x.end)
        # With every unit unknown the day has no total: the newest sample goes as it came.
        if metric.kind == "mean" or stats is None or not metric.knows(newest.unit):
            return {**head, **reading_out(metric, newest, 2), "at": self._local(newest.end)}
        return {
            **head,
            "day_total": stats.value,
            "unit": metric.unit,
            "last_sample_at": self._local(newest.end),
        }

    async def weekly_summary(self, end: date, weeks: int = 1) -> list[dict[str, Any]]:
        if not 1 <= weeks <= MAX_WEEKS:
            raise ValueError(f"weeks must be 1 to {MAX_WEEKS}")
        last = end - timedelta(days=end.weekday())
        mondays = [last - timedelta(weeks=i) for i in reversed(range(weeks))]
        span = _date_range(mondays[0], last + timedelta(days=6), limit=None)
        metrics = [METRICS[key] for key in WEEKLY_METRICS]
        series = await _gather(self._series(m, span) for m in metrics)
        nights = await self._sleep_by_night(span[0], span[-1])
        workouts = await self._workouts_between(span)
        goals = await self._goals()
        return [
            self._week(
                monday, dict(zip(WEEKLY_METRICS, series, strict=True)), nights, workouts, goals
            )
            for monday in mondays
        ]

    def _week(
        self,
        monday: date,
        series: dict[MetricKey, dict[date, DayStats]],
        nights: dict[date, list[Sample]],
        workouts: list[Workout],
        goals: dict[MetricKey, GoalHistory],
    ) -> dict[str, Any]:
        days = [monday + timedelta(days=i) for i in range(7)]
        metrics: dict[str, Any] = {}
        for key, by_day in series.items():
            metric = METRICS[key]
            found = [by_day[day] for day in days if day in by_day]
            if not found:
                continue
            values = [x.value for x in found]
            entry: dict[str, Any] = {
                "unit": metric.unit,
                "days": len(found),
                "daily_average": _round(mean(values), metric.integer),
            }
            if metric.kind == "mean":
                entry["min"] = min(x.low for x in found if x.low is not None)
                entry["max"] = max(x.high for x in found if x.high is not None)
            else:
                entry["total"] = _round(sum(values), metric.integer)
            metrics[metric.key] = entry
        asleep = [
            summary["asleep_min"]
            for day in days
            if (summary := summarize_sleep(nights.get(day, []), self._tz)) is not None
        ]
        done = [w for w in workouts if w.start.astimezone(self._tz).date() in days]
        goals_met: dict[str, Any] = {}
        for key, history in goals.items():
            # Each day by the goal it had. A day without data is neither met nor missed.
            met = [
                series[key][day].value >= goal
                for day in days
                if day in series[key] and (goal := goal_on(history, day)) is not None
            ]
            if met:
                goals_met[key] = {"days": len(met), "days_met": sum(met)}
        return {
            "week_start": monday.isoformat(),
            "week_end": days[-1].isoformat(),
            "sleep": {
                "nights": len(asleep),
                "average_hours_asleep": round(mean(asleep) / 60, 2) if asleep else None,
            },
            "workouts": {
                "count": len(done),
                "minutes": round(sum(w.duration_min or 0 for w in done), 1),
                "energy_kcal": round(sum(w.energy_kcal or 0 for w in done), 1),
                "activities": sorted({w.activity for w in done}),
            },
            "metrics": metrics,
            **({"goals": goals_met} if goals_met else {}),
        }

    async def overview(self) -> dict[str, Any]:
        metrics = list(METRICS.values())
        listed = await _gather(self._list(f"samples/{m.key}/") for m in metrics)
        status = await self._get("meta/status.json")
        flagged = status.pop("unknown_units", {}) if status else {}
        coverage: dict[str, Any] = {}
        unknown: dict[str, list[str]] = {}
        for metric, keys in zip(metrics, listed, strict=True):
            # Judged again here: the type may have learned the unit since it was stored.
            units = {u for key in keys for u in flagged.get(key, []) if not metric.knows(u)}
            if units:
                unknown[metric.key] = sorted(units)
            if days := _days_on_file(keys):
                coverage[metric.key] = {
                    "label": metric.label,
                    "unit": metric.unit,
                    **_coverage(days),
                }
        if days := _days_on_file(await self._list("workouts/")):
            coverage["workouts"] = _coverage(days)
        beats = _days_on_file(await self._list("heartbeats/"))
        if days := _days_on_file(await self._list("windows/")):
            coverage["circadian_windows"] = _coverage(days)
        return {
            "timezone": str(self._tz),
            "today": self.today().isoformat(),
            "status": status,
            "coverage": coverage,
            "heartbeats": _coverage(beats) if beats else None,
            "circadian_forecasts": await self._forecast_age(),
            "no_data": [m.key for m in metrics if m.key not in coverage],
            "unknown_units": unknown,
        }

    # ---- circadian windows -------------------------------------------------

    async def _forecast_age(self) -> dict[str, Any] | None:
        """When the newest forecast was given, and whether that is too long ago."""
        # A forecast is for a day from the one before it was given to two days after, so the
        # newest one is in the last four files, though not always in the very last.
        days = _days_on_file(await self._list("windows/"))[-4:]
        stored = await _gather(self._get(f"windows/{day}.json") for day in days)
        given = [
            Window.model_validate(x).collected_at for raw in stored for x in (raw or {}).values()
        ]
        if not given:
            return None
        last = max(given)
        age: dict[str, Any] = {
            "last_forecast_at": self._local(last),
            "stale": datetime.now(self._tz) - last > FORECAST_STALE,
        }
        if age["stale"]:
            age["warning"] = (
                "No forecast newer than 24 hours: tell the user. Either the app's own shortcut "
                "stopped collecting, or the automation runs a Health Sync shortcut that does "
                "not send the forecasts."
            )
        return age

    async def circadian_windows(self, start: date, end: date) -> dict[str, Any]:
        """The forecasts of each day, after how old the newest of all is, whatever the days."""
        days = _date_range(start, end)
        stored = await _gather(self._get(f"windows/{day}.json") for day in days)
        out: list[dict[str, Any]] = []
        for day, raw in zip(days, stored, strict=True):
            if not raw:
                continue
            found = sorted(
                (Window.model_validate(x) for x in raw.values()),
                key=lambda w: (w.start, w.activity),
            )
            newest: dict[str, datetime] = {}
            for w in found:
                newest[w.activity] = max(newest.get(w.activity, w.collected_at), w.collected_at)
            out.append(
                {
                    "date": day.isoformat(),
                    "windows": [
                        {
                            "activity": w.activity,
                            "start": self._local(w.start),
                            "forecast_at": self._local(w.collected_at),
                            "latest": w.collected_at == newest[w.activity],
                        }
                        for w in found
                    ],
                }
            )
        age = await self._forecast_age() or {"last_forecast_at": None, "stale": False}
        return {**age, "days": out}

    # ---- heartbeats ------------------------------------------------------

    async def heartbeats(self, start: date, end: date, limit: int = 50) -> dict[str, Any]:
        if not 1 <= limit <= MAX_HEARTBEAT_SERIES:
            raise ValueError(f"limit must be 1 to {MAX_HEARTBEAT_SERIES}")
        days = _date_range(start, end, limit=MAX_HEARTBEAT_DAYS)
        stored = await _gather(self._get(f"heartbeats/{day}.json") for day in days)
        found = [HeartbeatSeries.model_validate(x) for day in stored for x in (day or {}).values()]
        found.sort(key=lambda x: (x.start, x.end))
        readings = await _gather(self._samples("hrv", day) for day in days)
        hrv = {
            (x.start, x.end, x.source or ""): round(float(x.value), 1)
            for day in readings
            for x in day
            if METRICS["hrv"].knows(x.unit)  # it only knows ms
        }
        return {
            "total": len(found),
            "limit": limit,
            "truncated": len(found) > limit,
            "series": [
                {
                    "start": self._local(x.start),
                    "end": self._local(x.end),
                    "source": x.source,
                    "hrv_sdnn_ms": hrv.get((x.start, x.end, x.source or "")),
                    "beats": len(x.beats),
                    "runs": beat_runs(x.beats),
                }
                for x in found[:limit]
            ],
        }


def beat_runs(beats: Iterable[tuple[float, float]]) -> list[dict[str, Any]]:
    """Beats as runs without a lost one: when the first came and the intervals after it.

    A beat's bpm comes from the interval that really preceded it. If the beat before is not
    the one listed, the time between the two is at least twice what the bpm says. An interval
    across such a hole would pass for a huge swing in heart rate.
    """
    runs: list[dict[str, Any]] = []
    previous = -math.inf
    for time, bpm in beats:
        if not runs or time - previous > 1.5 * 60 / bpm:
            runs.append({"first_beat_s": time, "intervals_ms": []})
        else:
            runs[-1]["intervals_ms"].append(round((time - previous) * 1000))
        previous = time
    return runs


def _days_on_file(keys: Iterable[str]) -> list[date]:
    return sorted(date.fromisoformat(k.rsplit("/", 1)[-1].removesuffix(".json")) for k in keys)


def _coverage(days: list[date]) -> dict[str, Any]:
    return {
        "first_day": days[0].isoformat(),
        "last_day": days[-1].isoformat(),
        "days": len(days),
    }
