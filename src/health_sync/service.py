"""Ingestion and read-side aggregation.

Layout in the bucket (one JSON object per metric per local day):

    samples/<type>/<YYYY-MM-DD>.json   {sample_key: sample}
    workouts/<YYYY-MM-DD>.json         {workout_key: workout}
    meta/status.json                   last ingest info

Samples are upserted by key, so the Shortcut can resend overlapping windows
without double counting. Sleep samples are filed under the night they ended (a
sample ending at 18:00 or later belongs to the next day's night); reads regroup
them into sessions so a session crossing 18:00 counts whole in the later night,
as the Health app does.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Iterable
from datetime import date, datetime, timedelta
from statistics import mean
from typing import Any, Literal
from zoneinfo import ZoneInfo

from health_sync.models import IngestPayload, Sample, Workout
from health_sync.store import IO_CONCURRENCY, Store

MAX_RANGE_DAYS = 366
SESSION_GAP = timedelta(hours=1)
TrendMetric = Literal["steps", "resting_hr", "hrv", "sleep"]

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


async def _gather[T](calls: Iterable[Awaitable[T]], limit: int = IO_CONCURRENCY) -> list[T]:
    """Await all calls, at most `limit` at a time, keeping their order.

    A year of history is hundreds of bucket objects; one at a time that takes minutes.
    Every call runs to the end even when another fails, and only then is the first
    error raised, so no write is still in flight when the caller moves on.
    """
    gate = asyncio.Semaphore(limit)

    async def run(call: Awaitable[T]) -> T:
        async with gate:
            return await call

    results = await asyncio.gather(*(run(c) for c in calls), return_exceptions=True)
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


class HealthService:
    def __init__(self, store: Store, tz: ZoneInfo) -> None:
        self._store = store
        self._tz = tz
        self._lock = asyncio.Lock()

    def today(self) -> date:
        return datetime.now(self._tz).date()

    def parse_date(self, value: str | None) -> date:
        return self.today() if not value else date.fromisoformat(value)

    # ---- write side -------------------------------------------------------

    def _sample_day(self, sample: Sample) -> date:
        if sample.type == "sleep":
            return night_of(sample.end, self._tz)
        return sample.start.astimezone(self._tz).date()

    async def _upsert(self, key: str, items: dict[str, dict[str, Any]]) -> None:
        current = await self._store.get_json(key) or {}
        current.update(items)
        await self._store.put_json(key, current)

    async def ingest(self, payload: IngestPayload) -> dict[str, int]:
        grouped: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        for sample in payload.samples:
            day = self._sample_day(sample).isoformat()
            grouped[f"samples/{sample.type}/{day}.json"][sample.key()] = sample.model_dump(
                mode="json"
            )
        for workout in payload.workouts:
            day = workout.start.astimezone(self._tz).date().isoformat()
            grouped[f"workouts/{day}.json"][workout.key()] = workout.model_dump(mode="json")

        async with self._lock:
            # Shielded so that cancelling the request (a client hanging up) does not
            # release the lock while upserts are still writing.
            writes = asyncio.ensure_future(
                _gather(self._upsert(key, items) for key, items in grouped.items())
            )
            try:
                await asyncio.shield(writes)
            except asyncio.CancelledError:
                await asyncio.wait([writes])
                if not writes.cancelled():
                    writes.exception()  # retrieved: the cancellation is what propagates
                raise
            await self._store.put_json(
                "meta/status.json",
                {
                    "last_ingest_at": datetime.now(self._tz).isoformat(),
                    "last_ingest_samples": len(payload.samples),
                    "last_ingest_workouts": len(payload.workouts),
                },
            )
        return {
            "samples": len(payload.samples),
            "workouts": len(payload.workouts),
            "objects_written": len(grouped),
        }

    # ---- read side --------------------------------------------------------

    async def _samples(self, kind: str, day: date) -> list[Sample]:
        raw = await self._store.get_json(f"samples/{kind}/{day.isoformat()}.json") or {}
        return [Sample.model_validate(item) for item in raw.values()]

    async def _workouts(self, day: date) -> list[Workout]:
        raw = await self._store.get_json(f"workouts/{day.isoformat()}.json") or {}
        items = [Workout.model_validate(item) for item in raw.values()]
        return sorted(items, key=lambda w: w.start)

    async def _sleep_by_night(self, first: date, last: date) -> dict[date, list[Sample]]:
        """Sleep samples per night from `first` to `last`, whole sessions in the night they ended.

        Storage files each sample under its own end, so a session crossing 18:00 is split
        across two nights there. The neighbouring nights are read too, so sessions at the
        edges of the range are seen whole.
        """
        days = _date_range(first - timedelta(days=1), last + timedelta(days=1), limit=None)
        unique: dict[str, Sample] = {}
        for samples in await _gather(self._samples("sleep", day) for day in days):
            for sample in samples:
                unique[sample.key()] = sample
        nights: dict[date, list[Sample]] = defaultdict(list)
        for session in sleep_sessions(unique.values()):
            night = night_of(max(x.end for x in session), self._tz)
            if first <= night <= last:
                nights[night].extend(session)
        return nights

    async def _metric(self, metric: str, day: date) -> float | None:
        samples = await self._samples(metric, day)
        if metric == "resting_hr":
            samples = latest_versions(samples)
        values = [float(s.value) for s in samples]
        if not values:
            return None
        if metric == "steps":
            return float(round(sum(values)))
        return round(mean(values), 1)

    def _workout_out(self, w: Workout) -> dict[str, Any]:
        return {
            "activity": w.activity,
            "start": w.start.astimezone(self._tz).isoformat(),
            "end": w.end.astimezone(self._tz).isoformat(),
            "duration_min": w.duration_min,
            "energy_kcal": w.energy_kcal,
            "distance_km": w.distance_km,
            "source": w.source,
        }

    async def daily_summary(self, day: date) -> dict[str, Any]:
        nights = await self._sleep_by_night(day, day)
        sleep = summarize_sleep(nights.get(day, []), self._tz)
        return {
            "date": day.isoformat(),
            "steps": await self._metric("steps", day),
            "resting_hr_bpm": await self._metric("resting_hr", day),
            "hrv_sdnn_ms": await self._metric("hrv", day),
            "sleep": sleep,
            "workouts": [self._workout_out(w) for w in await self._workouts(day)],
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

    async def workouts(self, start: date, end: date) -> list[dict[str, Any]]:
        per_day = await _gather(self._workouts(day) for day in _date_range(start, end))
        return [self._workout_out(w) for day in per_day for w in day]

    async def trend(self, metric: TrendMetric, end: date, days: int) -> dict[str, Any]:
        if days < 1:
            raise ValueError("days must be at least 1")
        series: list[dict[str, Any]] = []
        values: list[float] = []
        span = _date_range(end - timedelta(days=days - 1), end)
        daily: list[float | None]
        if metric == "sleep":
            nights = await self._sleep_by_night(span[0], span[-1])
            summaries = [summarize_sleep(nights.get(day, []), self._tz) for day in span]
            daily = [None if x is None else round(x["asleep_min"] / 60, 2) for x in summaries]
        else:
            daily = await _gather(self._metric(metric, day) for day in span)
        for day, value in zip(span, daily, strict=True):
            if value is not None:
                series.append({"date": day.isoformat(), "value": value})
                values.append(value)
        unit = {"steps": "count", "resting_hr": "bpm", "hrv": "ms", "sleep": "hours asleep"}
        return {
            "metric": metric,
            "unit": unit[metric],
            "days_requested": days,
            "days_with_data": len(values),
            "average": round(mean(values), 1) if values else None,
            "min": min(values) if values else None,
            "max": max(values) if values else None,
            "series": series,
        }

    async def overview(self) -> dict[str, Any]:
        coverage: dict[str, Any] = {}
        for kind in ("steps", "resting_hr", "hrv", "sleep"):
            keys = await self._store.list_keys(f"samples/{kind}/")
            coverage[kind] = _coverage(keys)
        coverage["workouts"] = _coverage(await self._store.list_keys("workouts/"))
        return {
            "timezone": str(self._tz),
            "today": self.today().isoformat(),
            "status": await self._store.get_json("meta/status.json"),
            "coverage": coverage,
        }


def _coverage(keys: list[str]) -> dict[str, Any] | None:
    days = sorted(k.rsplit("/", 1)[-1].removesuffix(".json") for k in keys)
    if not days:
        return None
    return {"first_day": days[0], "last_day": days[-1], "days": len(days)}
