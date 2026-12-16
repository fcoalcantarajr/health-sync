"""Import an Apple Health export into health-sync, from a Mac.

On the iPhone, the Health app exports everything it has as one zip: also the types that the
Shortcuts app cannot read, and the years of samples that are too many for it.

    uv run python -m health_sync.apple_export export.zip --dry-run
    uv run python -m health_sync.apple_export export.zip --url https://<service>

The INGEST_TOKEN comes from the environment and nowhere else. docs/historico.md has the steps.

Importing again changes nothing. The server knows a sample by its start, end and source, so
those go out exactly as the Shortcut sends them, and so do units and labels.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import struct
import time
import unicodedata
import zipfile
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Iterator, Sequence
from datetime import date, datetime, timedelta
from functools import cache
from itertools import chain, pairwise
from pathlib import Path
from typing import IO, Any, cast
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from health_sync.metrics import METRICS

XML_NAMES = ("exportar.xml", "export.xml")  # as an iPhone in Portuguese and in English says
MAX_BYTES = 4_000_000  # of one upload; the server takes 5 MB

# The text HealthKit gives each type, read from the framework itself. It is not always the
# name in Apple's documentation: see noise_events.
IDENTIFIERS = {
    "steps": "HKQuantityTypeIdentifierStepCount",
    "distance": "HKQuantityTypeIdentifierDistanceWalkingRunning",
    "flights": "HKQuantityTypeIdentifierFlightsClimbed",
    "active_energy": "HKQuantityTypeIdentifierActiveEnergyBurned",
    "basal_energy": "HKQuantityTypeIdentifierBasalEnergyBurned",
    "exercise_min": "HKQuantityTypeIdentifierAppleExerciseTime",
    "stand_min": "HKQuantityTypeIdentifierAppleStandTime",
    "stand_hours": "HKCategoryTypeIdentifierAppleStandHour",
    "daylight_min": "HKQuantityTypeIdentifierTimeInDaylight",
    "mindful_min": "HKCategoryTypeIdentifierMindfulSession",
    "heart_rate": "HKQuantityTypeIdentifierHeartRate",
    "resting_hr": "HKQuantityTypeIdentifierRestingHeartRate",
    "walking_hr": "HKQuantityTypeIdentifierWalkingHeartRateAverage",
    "hrv": "HKQuantityTypeIdentifierHeartRateVariabilitySDNN",
    "respiratory_rate": "HKQuantityTypeIdentifierRespiratoryRate",
    "oxygen": "HKQuantityTypeIdentifierOxygenSaturation",
    "wrist_temp": "HKQuantityTypeIdentifierAppleSleepingWristTemperature",
    "vo2max": "HKQuantityTypeIdentifierVO2Max",
    "breathing_disturbances": "HKQuantityTypeIdentifierAppleSleepingBreathingDisturbances",
    "weight": "HKQuantityTypeIdentifierBodyMass",
    "body_fat": "HKQuantityTypeIdentifierBodyFatPercentage",
    "bmi": "HKQuantityTypeIdentifierBodyMassIndex",
    "lean_mass": "HKQuantityTypeIdentifierLeanBodyMass",
    "env_audio": "HKQuantityTypeIdentifierEnvironmentalAudioExposure",
    "sound_reduction": "HKQuantityTypeIdentifierEnvironmentalSoundReduction",
    "headphone_audio": "HKQuantityTypeIdentifierHeadphoneAudioExposure",
    # Documented as ...EnvironmentalAudioExposureEvent; the text kept the older name.
    "noise_events": "HKCategoryTypeIdentifierAudioExposureEvent",
    "high_hr_events": "HKCategoryTypeIdentifierHighHeartRateEvent",
    "walking_steadiness": "HKQuantityTypeIdentifierAppleWalkingSteadiness",
    "walking_asymmetry": "HKQuantityTypeIdentifierWalkingAsymmetryPercentage",
    "double_support": "HKQuantityTypeIdentifierWalkingDoubleSupportPercentage",
    "walking_speed": "HKQuantityTypeIdentifierWalkingSpeed",
    "step_length": "HKQuantityTypeIdentifierWalkingStepLength",
    "six_minute_walk": "HKQuantityTypeIdentifierSixMinuteWalkTestDistance",
    "stair_up_speed": "HKQuantityTypeIdentifierStairAscentSpeed",
    "stair_down_speed": "HKQuantityTypeIdentifierStairDescentSpeed",
    "physical_effort": "HKQuantityTypeIdentifierPhysicalEffort",
    "sleep": "HKCategoryTypeIdentifierSleepAnalysis",
}
assert IDENTIFIERS.keys() == METRICS.keys(), "every metric has its identifier"
KEYS = {identifier: key for key, identifier in IDENTIFIERS.items()}

# What the Shortcut sends for each value on an iPhone in Portuguese. In this order, when two
# records of the same time differ, a sleep stage wins over just being in bed.
LABELS = {
    "HKCategoryValueSleepAnalysisInBed": "Na Cama",
    "HKCategoryValueSleepAnalysisAsleep": "Dormindo",  # before iOS 16
    "HKCategoryValueSleepAnalysisAsleepUnspecified": "Dormindo",
    "HKCategoryValueSleepAnalysisAwake": "Sem Dormir",
    "HKCategoryValueSleepAnalysisAsleepCore": "Essencial",
    "HKCategoryValueSleepAnalysisAsleepDeep": "Profundo",
    "HKCategoryValueSleepAnalysisAsleepREM": "REM",
    "HKCategoryValueAppleStandHourIdle": "Ocioso",
    "HKCategoryValueAppleStandHourStood": "Ficou em pé",
}

_DOCTYPE = re.compile(rb"<!DOCTYPE[^\[>]*(?:\[.*?\]\s*)?>", re.DOTALL)
# Start, end, source, value and unit. Big-endian, so that the packed rows sort by start.
_ROW = struct.Struct(">qqHdH")
_KEY = 18  # the bytes of a row that make its key: start, end and source


# ---- reading the file --------------------------------------------------------------


def open_xml(archive: zipfile.ZipFile) -> IO[bytes]:
    """The file with the records. The zip also has a clinical copy, routes and ECGs."""
    for name in archive.namelist():
        if name.rsplit("/", 1)[-1] in XML_NAMES:
            return archive.open(name)
    raise ValueError(f"no {' or '.join(XML_NAMES)} in the zip")


def top_elements(xml: IO[bytes]) -> Iterator[ElementTree.Element]:
    """Each child of the root, whole, and forgotten right after: the file may have gigabytes.

    The DOCTYPE never reaches the parser. Some iOS versions wrote a broken one, and without it
    the file cannot declare entities, much less have them fetched.
    """
    head = _DOCTYPE.sub(b"", xml.read(1 << 20), count=1)
    if b"<!DOCTYPE" in head:
        raise ValueError("cannot tell where the DOCTYPE of the export ends")
    parser: ElementTree.XMLPullParser[Any] = ElementTree.XMLPullParser(("start", "end"))
    root: ElementTree.Element | None = None
    depth = 0
    for chunk in chain((head,), iter(lambda: xml.read(1 << 20), b"")):
        parser.feed(chunk)
        for event, element in cast(Iterator[tuple[str, ElementTree.Element]], parser.read_events()):
            root = element if root is None else root
            depth += 1 if event == "start" else -1
            if event == "end" and depth == 1:
                yield element
                root.clear()
    parser.close()


def _timestamp(text: str) -> int:
    """Seconds since 1970 of "2026-12-14 08:00:00 -0300"."""
    return int(datetime.fromisoformat(text[:19] + text[20:]).timestamp())


@cache
def _source(text: str) -> str:
    """A source as the Shortcut sends it: "Apple Watch" comes with a no-break space here."""
    return " ".join(unicodedata.normalize("NFC", text).split())


class Export:
    """The samples of an export, under the server's keys.

    There may be millions, so each one is a few packed bytes and every text is kept once.
    """

    def __init__(
        self,
        tz: ZoneInfo,
        *,
        since: date | None = None,
        until: date | None = None,
        types: Collection[str] = tuple(METRICS),
    ) -> None:
        self._tz = tz
        self._types = frozenset(types)
        self._low = float("-inf") if since is None else self._midnight(since)
        self._high = None if until is None else self._midnight(until + timedelta(days=1))
        self._rows: dict[str, list[bytes]] = defaultdict(list)
        self._texts = {text: i for i, text in enumerate(dict.fromkeys(["", *LABELS.values()]))}
        self.ignored: Counter[str] = Counter()  # types the server does not have
        self.beats = 0
        self.beat_series = 0

    def _midnight(self, day: date) -> float:
        return datetime(day.year, day.month, day.day, tzinfo=self._tz).timestamp()

    def read(self, xml: IO[bytes]) -> None:
        for element in top_elements(xml):
            if element.tag == "Record":
                self._record(element)
            elif element.tag == "ExportDate" and self._high is None:
                # The day of the export is not over in it, and the Shortcut covers that day.
                # A later one could even lose what the Watch had yet to hand to the iPhone.
                exported = datetime.fromtimestamp(_timestamp(element.get("value", "")), self._tz)
                self._high = self._midnight(exported.date())

    def _record(self, element: ElementTree.Element) -> None:
        kind = KEYS.get(element.get("type", ""))
        if kind is None:
            self.ignored[element.get("type", "")] += 1
            return
        start, end = (_timestamp(element.get(x, "")) for x in ("startDate", "endDate"))
        late = self._high is not None and start >= self._high
        if kind not in self._types or start < self._low or late:
            return
        if (beats := element.find("HeartRateVariabilityMetadataList")) is not None:
            self.beat_series += 1
            self.beats += len(beats)
        metric, text = METRICS[kind], element.get("value", "")
        value, unit, source = 0.0, "", ""
        if metric.numeric:
            value, unit = float(text), element.get("unit", "")
            source = _source(element.get("sourceName", ""))
            if unit == "%":  # 0.152 here, 15.2 on the server
                value = round(value * 100, 10)
        elif metric.kind in ("sleep", "stand"):
            value = self._text(LABELS.get(text, text))
        # The Shortcut sends no source with a category, nor a value where only time counts.
        row = _ROW.pack(start, end, self._text(source), value, self._text(unit))
        self._rows[kind].append(row)

    def _text(self, text: str) -> int:
        return self._texts.setdefault(text, len(self._texts))

    def kinds(self) -> list[str]:
        """The types with samples, in the order of metrics.py."""
        return [kind for kind in METRICS if self._rows.get(kind)]

    def rows(self, kind: str) -> Iterator[tuple[int, int, str, float | str, str]]:
        """Start, end, source, value and unit of each sample, by start, one per key."""
        texts = list(self._texts)
        numeric = METRICS[kind].numeric
        self._rows[kind].sort()
        for row, following in pairwise(chain(self._rows[kind], (b"",))):
            if row[:_KEY] != following[:_KEY]:
                start, end, source, number, unit = _ROW.unpack(row)
                value = number if numeric else texts[int(number)]
                yield start, end, texts[source], value, texts[unit]

    def samples(self, kind: str) -> Iterator[tuple[int, bytes]]:
        """The start of each sample and the sample as JSON, as the server takes it."""
        for start, end, source, value, unit in self.rows(kind):
            sample = {
                "type": kind,
                "start": datetime.fromtimestamp(start, self._tz).isoformat(),
                "end": datetime.fromtimestamp(end, self._tz).isoformat(),
                "value": value,
                "unit": unit or None,
                "source": source or None,
            }
            yield start, json.dumps(sample, ensure_ascii=False).encode()

    def describe(self) -> Iterator[str]:
        """What the file has, for a person to check before sending."""
        for kind in self.kinds():
            found = [(start, unit) for start, _, _, _, unit in self.rows(kind)]
            first, last = (datetime.fromtimestamp(found[i][0], self._tz).date() for i in (0, -1))
            notes = [
                unit if METRICS[kind].knows(unit) else f"{unit} (unknown to the server)"
                for unit in sorted({unit for _, unit in found if unit})
            ]
            yield f"{kind:<24}{len(found):>9}  {first} to {last}  {', '.join(notes) or '-'}"
        if self.beat_series:
            yield f"beat to beat (not sent): {self.beats} beats in {self.beat_series} hrv samples"
        if self.ignored:
            names = ", ".join(f"{name} ({n})" for name, n in self.ignored.most_common())
            yield f"types the server does not have: {names}"


# ---- sending it --------------------------------------------------------------------


def batches(samples: Iterable[tuple[int, bytes]], limit: int = MAX_BYTES) -> Iterator[list[bytes]]:
    """Split samples sorted by start into uploads of up to `limit` bytes.

    An upload marked complete clears what the server has strictly between its first and last
    start, and leaves the old daily total, if any, of its first day. So each upload goes back
    to the last two starts of the one before: no moment, and no day, is ever just an edge.
    """
    batch: list[tuple[int, bytes]] = []
    size = 0
    for start, sample in samples:
        if batch and size + len(sample) + 1 > limit:
            yield [x for _, x in batch]
            starts = sorted({s for s, _ in batch})
            batch = [x for x in batch if x[0] >= starts[-2]] if len(starts) > 2 else []
            size = sum(len(x) + 1 for _, x in batch)
        batch.append((start, sample))
        size += len(sample) + 1
    if batch:
        yield [x for _, x in batch]


def bodies(export: Export, limit: int = MAX_BYTES) -> Iterator[tuple[str, bytes]]:
    """What to send, in order, each upload with a few words on it."""
    for kind in export.kinds():
        for batch in batches(export.samples(kind), limit):
            body = b'{"samples":[%b],"%b_complete":"true"}' % (b",".join(batch), kind.encode())
            yield f"{kind}: {len(batch)} samples", body


def upload(url: str, token: str, body: bytes) -> dict[str, Any]:
    """Send one body. What may be a passing failure is tried again: resending is harmless."""
    request = Request(f"{url}/ingest", body, {"Content-Type": "application/json"})
    # Unlike the other headers, it does not follow a redirect to who knows where.
    request.add_unredirected_header("Authorization", f"Bearer {token}")
    waits = [2, 8, 30]
    while True:
        try:
            with urlopen(request, timeout=300) as answer:
                result: dict[str, Any] = json.load(answer)
                return result
        except HTTPError as error:
            problem = f"HTTP {error.code}: {error.read(2000).decode(errors='replace')}"
            if error.code < 500 or not waits:
                raise RuntimeError(problem) from None
        except (URLError, TimeoutError, ConnectionError) as error:
            if not waits:
                raise RuntimeError(f"no answer from the server: {error}") from None
        time.sleep(waits.pop(0))


# ---- command line ------------------------------------------------------------------


def _types(text: str) -> tuple[str, ...]:
    names = tuple(filter(None, (name.strip() for name in text.split(","))))
    if unknown := sorted(set(names) - METRICS.keys()):
        raise argparse.ArgumentTypeError(
            f"unknown type {', '.join(unknown)}. The keys are: {', '.join(METRICS)}"
        )
    return names


def _service(text: str) -> str:
    """The address of the service. Only a local one may do without encryption."""
    if not re.match(r"https://|http://(localhost|127\.0\.0\.1)(:|/|$)", text):
        raise argparse.ArgumentTypeError("must start with https://, for the token goes with it")
    return text.rstrip("/")


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Import an Apple Health export.")
    parser.add_argument("zip", type=Path, help="the file the Health app exported")
    parser.add_argument("--url", type=_service, help="the service, such as https://host")
    parser.add_argument("--since", type=date.fromisoformat, help="first day, YYYY-MM-DD")
    parser.add_argument(
        "--until",
        type=date.fromisoformat,
        help="last day, YYYY-MM-DD (default: the day before the export)",
    )
    parser.add_argument(
        "--types",
        type=_types,
        default=tuple(METRICS),
        help="keys of metrics.py, separated by commas (default: all)",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="only show what would go, without sending it"
    )
    args = parser.parse_args(argv)
    token = os.environ.get("INGEST_TOKEN", "")
    if not args.dry_run and not (args.url and token):
        parser.error("to send, give --url and put INGEST_TOKEN in the environment")
    tz = ZoneInfo(os.environ.get("TZ_NAME", "America/Fortaleza"))
    export = Export(tz, since=args.since, until=args.until, types=args.types)
    try:
        with zipfile.ZipFile(args.zip.expanduser()) as archive, open_xml(archive) as xml:
            export.read(xml)
    except (OSError, ValueError, zipfile.BadZipFile, ElementTree.ParseError) as error:
        parser.error(f"cannot read {args.zip}: {error}")
    for line in export.describe():
        print(line)
    if args.dry_run:
        return
    for what, body in bodies(export):
        try:
            result = upload(args.url, token, body)
        except (RuntimeError, ValueError) as error:
            raise SystemExit(f"{what}: {error}\nRunning it again is safe.") from None
        changed, removed = result["objects_written"], result["stale_removed"]
        print(f"{what}, {changed} days changed, {removed} removed")


if __name__ == "__main__":
    main()
