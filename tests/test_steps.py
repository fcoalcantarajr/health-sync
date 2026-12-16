"""Totals that the iPhone and the Watch both record. All data is synthetic."""

from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from health_sync.metrics import METRICS
from health_sync.models import IngestPayload, Sample
from health_sync.service import HealthService, day_stats
from health_sync.store import MemoryStore

TZ = ZoneInfo("America/Fortaleza")
DAY, EVE = date(2026, 3, 10), date(2026, 3, 9)
WATCH, IPHONE, APP = "Watch de Teste", "iPhone de Teste", "Contador"

# (source, start, end, value), with times as minutes after the midnight that starts DAY
Row = tuple[str | None, float, float, float]


def minute(m: float) -> datetime:
    return datetime(2026, 3, 10, tzinfo=TZ) + timedelta(minutes=m)


@pytest.fixture(params=["steps", "distance", "flights"])
def kind(request: pytest.FixtureRequest) -> Any:
    return request.param


def rows(kind: str, *items: Row) -> list[dict[str, Any]]:
    return [
        {
            "type": kind,
            "start": minute(start).isoformat(),
            "end": minute(end).isoformat(),
            "value": value,
            "source": source,
        }
        for source, start, end, value in items
    ]


def total(kind: str, *items: Row) -> float:
    stats = day_stats(METRICS[kind], [Sample.model_validate(x) for x in rows(kind, *items)])
    assert stats is not None
    return stats.value


class ReadLog(MemoryStore):
    """Memory store that remembers which objects were read."""

    def __init__(self) -> None:
        super().__init__()
        self.reads: list[str] = []

    async def get_json(self, key: str) -> Any | None:
        self.reads.append(key)
        return await super().get_json(key)


@pytest.fixture
def store() -> ReadLog:
    return ReadLog()


@pytest.fixture
def service(store: ReadLog) -> HealthService:
    return HealthService(store, TZ)


async def upload(service: HealthService, kind: str, *items: Row) -> None:
    await service.ingest(IngestPayload.model_validate({"samples": rows(kind, *items)}))


async def day_value(service: HealthService, kind: str, day: date) -> float:
    return (await service.daily_summary(day))["metrics"][kind]["value"]


@pytest.mark.parametrize(
    ("items", "expected"),
    [
        # 600 is 10:00, so the quarter-hours start at 600, 615, 630...
        pytest.param([(WATCH, 601, 606, 100), (IPHONE, 602, 607, 130)], 100, id="overlapping"),
        pytest.param([(WATCH, 601, 602, 10), (IPHONE, 610, 612, 90)], 10, id="same quarter-hour"),
        pytest.param([(WATCH, 601, 602, 10), (IPHONE, 616, 618, 90)], 100, id="apart"),
        pytest.param([(WATCH, 601, 602, 10), (IPHONE, 610, 620, 90)], 55, id="iPhone runs past it"),
        pytest.param([(WATCH, 610, 615.1, 51), (IPHONE, 620, 622, 90)], 51, id="barely touched"),
        pytest.param([(WATCH, 610, 615, 50), (IPHONE, 620, 622, 90)], 140, id="ends on the edge"),
        pytest.param([(WATCH, 615, 615, 5), (IPHONE, 620, 622, 90)], 5, id="no duration"),
        pytest.param([(IPHONE, 601, 606, 100), (APP, 602, 607, 300)], 100, id="iPhone, no Watch"),
        pytest.param(
            [(APP, 601, 602, 300), (IPHONE, 603, 604, 90), (WATCH, 605, 606, 10)], 10, id="three"
        ),
    ],
)
def test_one_source_counts_in_each_quarter_hour(
    kind: str, items: list[Row], expected: float
) -> None:
    assert total(kind, *items) == expected
    assert total(kind, *reversed(items)) == expected


@pytest.mark.parametrize("source", [WATCH, IPHONE, APP])
def test_one_source_alone_is_the_exact_sum(kind: str, source: str) -> None:
    # Even when its own samples overlap, or run through several quarter-hours.
    own = [(source, 601, 605, 100), (source, 603, 607, 41), (source, 610, 650, 333)]
    assert total(kind, *own) == 474
    # The two parts of this one add up to 49.99999999999999.
    assert total(kind, (source, 614, 617, 50)) == 50


def test_decimals_are_cut_not_rounded() -> None:
    # As the Health app shows them. Splitting a sample is what leaves a fraction in a count.
    items = [(WATCH, 601, 602, 10), (IPHONE, 610, 620, 91)]
    assert total("steps", *items) == 55
    assert total("flights", *items) == 55
    assert total("distance", *items) == 55.5
    assert total("distance", (WATCH, 601, 602, 0.5), (IPHONE, 616, 618, 0.119)) == 0.61


def test_day_without_source_keeps_its_total(kind: str) -> None:
    daily = (None, 20, 1400, 8432)
    assert total(kind, daily) == 8432
    # Nothing says who recorded the total, so nothing is left out either.
    assert total(kind, daily, (WATCH, 601, 606, 100), (IPHONE, 601, 606, 130)) == 8662


def test_distance_merges_after_converting_the_units() -> None:
    watch, phone, later = rows(
        "distance", (WATCH, 601, 606, 500), (IPHONE, 602, 607, 0.7), (IPHONE, 616, 618, 0.25)
    )
    samples = [watch | {"unit": "m"}, phone | {"unit": "km"}, later | {"unit": "km"}]
    stats = day_stats(METRICS["distance"], [Sample.model_validate(x) for x in samples])
    assert stats is not None and stats.value == 0.75


def test_energy_still_adds_up() -> None:
    assert total("active_energy", (WATCH, 601, 606, 1), (IPHONE, 601, 606, 2)) == 3


async def test_every_total_merges_and_raw_samples_stay(service: HealthService, kind: Any) -> None:
    walk = [(WATCH, 601, 606, 100), (IPHONE, 602, 607, 130), (IPHONE, 700, 702, 40)]
    await upload(service, kind, *walk)
    assert await day_value(service, kind, DAY) == 140
    assert (await service.trend(kind, DAY, 1))["series"][0]["value"] == 140
    assert (await service.weekly_summary(DAY))[0]["metrics"][kind]["total"] == 140
    assert (await service.latest(kind))[0]["day_total"] == 140
    raw = await service.samples(kind, DAY, DAY)
    assert [x["value"] for x in raw["samples"]] == [100, 130, 40]


async def test_sample_across_midnight_is_split_between_the_days(
    service: HealthService, kind: Any
) -> None:
    await upload(
        service,
        kind,
        (WATCH, -4, 6, 100),  # 23:56 to 00:06: 40 before midnight, 60 after
        (IPHONE, 10, 11, 50),  # the Watch was the one counting in this quarter-hour
        (IPHONE, 16, 17, 7),
    )
    days = {x["date"]: x["value"] for x in (await service.trend(kind, DAY, 2))["series"]}
    assert days == {EVE.isoformat(): 40, DAY.isoformat(): 67}
    assert await day_value(service, kind, DAY) == 67
    latest = (await service.latest(kind))[0]
    assert (latest["day_total"], latest["last_sample_at"]) == (67, "2026-03-10T00:17:00-03:00")


async def test_last_steps_before_bed_keep_their_real_end(service: HealthService) -> None:
    await upload(service, "steps", (WATCH, -4, 6, 100))
    latest = (await service.latest("steps"))[0]
    assert (latest["day"], latest["day_total"]) == (EVE.isoformat(), 40)
    assert latest["last_sample_at"] == "2026-03-10T00:06:00-03:00"


async def test_day_before_is_read_only_when_it_can_matter(
    service: HealthService, store: ReadLog
) -> None:
    # A daily total names no source. Even if its last sample ran past midnight, it stays
    # whole in its own day and nothing of it reaches the next one.
    await upload(service, "steps", (None, -1000, 5, 8000), (WATCH, 601, 606, 100))
    store.reads.clear()
    assert (await service.trend("steps", EVE, 1))["series"][0]["value"] == 8000
    assert store.reads == [f"samples/steps/{EVE}.json"]
    store.reads.clear()
    assert (await service.trend("steps", DAY, 1))["series"][0]["value"] == 100
    assert store.reads == [f"samples/steps/{DAY}.json", f"samples/steps/{EVE}.json"]


async def test_midnight_tail_without_new_samples(service: HealthService, kind: Any) -> None:
    await upload(service, kind, (WATCH, -4, 6, 100))
    assert await day_value(service, kind, DAY) == 60
    assert (await service.trend(kind, DAY, 1))["series"][0]["value"] == 60
    assert (await service.weekly_summary(DAY))[0]["metrics"][kind]["total"] == 100


@pytest.mark.parametrize("stray_day", [EVE, DAY])
async def test_unreadable_unit_does_not_undo_the_midnight_split(
    service: HealthService, stray_day: date
) -> None:
    # A reading nobody can convert is left out of the day. Without a source, it must not make
    # the day look like an old daily total either, on whichever side of midnight it falls.
    walk, late = rows("distance", (WATCH, -4, 6, 1), (IPHONE, 10, 11, 0.5))
    stray = rows("distance", (None, 600, 601, 9))[0] | {"unit": "furlong"}
    if stray_day == EVE:
        stray |= {k: (minute(m - 1440)).isoformat() for k, m in (("start", 600), ("end", 601))}
    payload = {"samples": [walk, late, stray]}
    await service.ingest(IngestPayload.model_validate(payload))
    days = {x["date"]: x["value"] for x in (await service.trend("distance", DAY, 2))["series"]}
    assert days == {EVE.isoformat(): 0.4, DAY.isoformat(): 0.6}
    assert await day_value(service, "distance", DAY) == 0.6


async def test_day_before_that_stays_whole_lends_nothing(service: HealthService, kind: Any) -> None:
    await upload(service, kind, (None, -1000, -900, 80), (WATCH, -4, 6, 100), (WATCH, 601, 606, 50))
    days = {x["date"]: x["value"] for x in (await service.trend(kind, DAY, 2))["series"]}
    assert days == {EVE.isoformat(): 180, DAY.isoformat(): 50}
