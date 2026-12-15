"""Steps that the iPhone and the Watch both record. All data is synthetic."""

from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from health_sync.metrics import METRICS
from health_sync.models import IngestPayload, Sample
from health_sync.service import HealthService, day_stats
from health_sync.store import MemoryStore

TZ = ZoneInfo("America/Fortaleza")
DAY = date(2026, 3, 10)
WATCH, IPHONE, APP = "Watch de Teste", "iPhone de Teste", "Contador"

# (source, start, end, steps), with times as minutes after the midnight that starts DAY
Row = tuple[str | None, float, float, float]


def minute(m: float) -> datetime:
    return datetime(2026, 3, 10, tzinfo=TZ) + timedelta(minutes=m)


def rows(*items: Row, kind: str = "steps") -> list[dict[str, Any]]:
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


def total(*items: Row, kind: str = "steps") -> float:
    stats = day_stats(METRICS[kind], [Sample.model_validate(x) for x in rows(*items, kind=kind)])
    assert stats is not None
    return stats.value


@pytest.fixture
def service() -> HealthService:
    return HealthService(MemoryStore(), TZ)


async def upload(service: HealthService, *items: Row) -> None:
    await service.ingest(IngestPayload.model_validate({"samples": rows(*items)}))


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
def test_one_source_counts_in_each_quarter_hour(items: list[Row], expected: float) -> None:
    assert total(*items) == expected
    assert total(*reversed(items)) == expected


@pytest.mark.parametrize("source", [WATCH, IPHONE, APP])
def test_one_source_alone_is_the_exact_sum(source: str) -> None:
    # Even when its own samples overlap, or run through several quarter-hours.
    assert total((source, 601, 605, 100), (source, 603, 607, 41), (source, 610, 650, 333)) == 474


def test_day_without_source_keeps_its_total() -> None:
    assert total((None, 20, 1400, 8432)) == 8432
    # Nothing says who recorded the total, so nothing is left out either.
    assert total((None, 20, 1400, 8432), (WATCH, 601, 606, 100), (IPHONE, 601, 606, 130)) == 8662


def test_only_steps_merge_sources() -> None:
    assert total((WATCH, 601, 606, 1), (IPHONE, 601, 606, 2), kind="distance") == 3


async def test_every_total_merges_and_raw_samples_stay(service: HealthService) -> None:
    await upload(service, (WATCH, 601, 606, 100), (IPHONE, 602, 607, 130), (IPHONE, 700, 702, 40))
    assert (await service.daily_summary(DAY))["steps"] == 140
    assert (await service.trend("steps", DAY, 1))["series"][0]["value"] == 140
    assert (await service.weekly_summary(DAY))[0]["metrics"]["steps"]["total"] == 140
    assert (await service.latest("steps"))[0]["day_total"] == 140
    raw = await service.samples("steps", DAY, DAY)
    assert [x["value"] for x in raw["samples"]] == [100, 130, 40]
