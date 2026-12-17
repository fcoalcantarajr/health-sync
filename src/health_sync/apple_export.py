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
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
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
    "hypertension_events": "HKCategoryTypeIdentifierHypertensionEvent",
    "ecg": "HKDataTypeIdentifierElectrocardiogram",  # in files of its own: see read_ecgs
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

# What the Shortcut sends for each value on an iPhone in Portuguese.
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

# Each activity goal: its field on the server and its attribute in an ActivitySummary.
GOALS = {
    "goal_active_energy": "activeEnergyBurnedGoal",
    "goal_exercise_min": "appleExerciseTimeGoal",
    "goal_stand_hours": "appleStandHoursGoal",
}
# What an ECG file calls the two lines that go, on an iPhone in Portuguese and in English.
ECG_START = ("Data do Registro", "Recorded Date")
ECG_RESULT = ("Classificação", "Classification")
EVERYTHING = (*METRICS, "heartbeats", "workouts", "goals")

_DOCTYPE = re.compile(rb"<!DOCTYPE[^\[>]*(?:\[.*?\]\s*)?>", re.DOTALL)
# Start, end, source, value and unit. Big-endian, so that the packed rows sort by start.
_ROW = struct.Struct(">qqHdH")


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


def _clock(text: str) -> float:
    """Seconds since midnight, or noon, of "08:00:01,20" or "8:00:01.20 AM"."""
    hours, minutes, seconds = re.findall(r"\d+(?:[.,]\d+)?", text)[:3]
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds.replace(",", "."))


@cache
def _source(text: str) -> str:
    """A source as the Shortcut sends it: "Apple Watch" comes with a no-break space here."""
    return " ".join(unicodedata.normalize("NFC", text).split())


def _amounts(workout: ElementTree.Element, kind: str) -> str:
    """The totals of a workout whose type has `kind` in its name, such as "5.2000 km".

    The server adds up several, as a triathlon has. Four decimals, because it reads a number
    with three as either thousands or decimals.
    """
    return ", ".join(
        f"{float(x.get('sum', 0)):.4f} {x.get('unit')}"
        for x in workout.findall("WorkoutStatistics")
        if kind in x.get("type", "") and x.get("sum")
    )


def _total(workout: ElementTree.Element, name: str) -> str:
    """A total kept on the workout itself, as exports did before there were statistics.

    There a zero says nothing: strength training came with a distance of 0 km.
    """
    total = float(workout.get(name) or 0)
    return f"{total:.4f} {workout.get(f'{name}Unit')}" if total else ""


def _heart_rate(workout: ElementTree.Element) -> dict[str, str]:
    """The average, minimum and maximum heart rate of a workout, in bpm, or blanks.

    The readings in the file cannot replace them. Of some workouts it has a single reading for
    many minutes, with their average, and the peak is only here.
    """
    metric = METRICS["heart_rate"]
    found = workout.find(f"WorkoutStatistics[@type='{IDENTIFIERS['heart_rate']}']")
    names = {"hr_average": "average", "hr_min": "minimum", "hr_max": "maximum"}
    if found is None or not metric.knows(unit := found.get("unit")):
        return dict.fromkeys(names, "")
    values = {field: float(found.get(x) or 0) for field, x in names.items()}
    if not all(values.values()):  # the server takes all three or none
        return dict.fromkeys(names, "")
    return {field: f"{metric.convert(value, unit):.4f}" for field, value in values.items()}


class Export:
    """What an export has for the server, under the server's keys.

    There may be millions, so each one is a few packed bytes and every text is kept once.
    """

    def __init__(
        self,
        tz: ZoneInfo,
        *,
        since: date | None = None,
        until: date | None = None,
        types: Collection[str] = EVERYTHING,
    ) -> None:
        self.tz = tz
        self._types = frozenset(types)
        self._low = float("-inf") if since is None else self._midnight(since)
        self._high = float("inf") if until is None else self._midnight(until + timedelta(days=1))
        self._samples_high = self._high
        self._rows: dict[str, list[bytes]] = defaultdict(list)
        self._texts = {text: i for i, text in enumerate(dict.fromkeys(["", *LABELS.values()]))}
        self.workouts: list[dict[str, str]] = []  # the columns the server takes, one row each
        self.goals: dict[date, dict[str, float]] = {}
        self.ignored: Counter[str] = Counter()  # types the server does not have
        # How many beats and the JSON of each series, by start, end and source.
        self.heartbeats: dict[tuple[int, int, str], tuple[int, bytes]] = {}

    def _midnight(self, day: date) -> float:
        return datetime(day.year, day.month, day.day, tzinfo=self.tz).timestamp()

    def _local(self, timestamp: int) -> datetime:
        return datetime.fromtimestamp(timestamp, self.tz)

    def read(self, xml: IO[bytes]) -> None:
        for element in top_elements(xml):
            if element.tag == "Record":
                self._record(element)
            elif element.tag == "Workout" and "workouts" in self._types:
                self._workout(element)
            elif element.tag == "ActivitySummary" and "goals" in self._types:
                self._goals(element)
            elif element.tag == "ExportDate" and self._high == float("inf"):
                # The day of the export is not over in it, and the Shortcut covers that day.
                # A later one could even lose what the Watch had yet to hand to the iPhone.
                # Heartbeats, workouts and goals go on: nothing else sends them.
                exported = self._local(_timestamp(element.get("value", "")))
                self._samples_high = self._midnight(exported.date())

    def read_ecgs(self, archive: zipfile.ZipFile) -> None:
        """When each ECG was taken and its result. The waveform stays in the file.

        So do the name and the date of birth, which are in its first lines: no error may
        quote a line of it.
        """
        if "ecg" not in self._types:
            return
        for name in archive.namelist():
            if not re.search(r"(^|/)electrocardiograms/[^/]+\.csv$", name):
                continue
            with archive.open(name) as file:
                head = file.read(4096).decode("utf-8-sig", errors="ignore")
            lines = unicodedata.normalize("NFC", head).splitlines()
            pairs = (line.partition(",") for line in lines)
            fields = {label.strip(): value.strip(' "') for label, _, value in pairs}
            found = [next(filter(None, map(fields.get, x)), "") for x in (ECG_START, ECG_RESULT)]
            try:
                start, result = _timestamp(found[0]), found[1]
            except ValueError:
                result = ""
            if not result:
                raise ValueError(f"no date and result where expected in {name}")
            # Like the workouts, it goes even on the day of the export: nothing else sends it.
            if self._low <= start < self._high:
                row = _ROW.pack(start, start, self._text(""), self._text(result), self._text(""))
                self._rows["ecg"].append(row)

    def _workout(self, element: ElementTree.Element) -> None:
        start, end = (_timestamp(element.get(x, "")) for x in ("startDate", "endDate"))
        if not self._low <= start < self._high:
            return
        name = element.get("workoutActivityType", "").removeprefix("HKWorkoutActivityType")
        duration = f"{float(element.get('duration', 0)):.4f} {element.get('durationUnit')}"
        self.workouts.append(
            {
                "start": self._local(start).isoformat(),
                "end": self._local(end).isoformat(),
                # "Traditional Strength Training". It is part of the key, so it must not change.
                "activity": re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name),
                "duration": duration if element.get("duration") else "",
                "energy": _amounts(element, "ActiveEnergyBurned")
                or _total(element, "totalEnergyBurned"),
                "distance": _amounts(element, "Distance") or _total(element, "totalDistance"),
                "source": _source(element.get("sourceName", "")),
                **_heart_rate(element),
            }
        )

    def _goals(self, element: ElementTree.Element) -> None:
        day = date.fromisoformat(element.get("dateComponents", ""))
        if not self._low <= self._midnight(day) < self._high:
            return
        goals = {field: float(element.get(x) or 0) for field, x in GOALS.items()}
        unit = element.get("activeEnergyBurnedUnit")
        energy = METRICS["active_energy"].convert(goals["goal_active_energy"], unit)
        goals["goal_active_energy"] = round(energy, 1)
        # Zero is how the file says there was no goal, and the server refuses it.
        self.goals[day] = {field: goal for field, goal in goals.items() if goal > 0}

    def _record(self, element: ElementTree.Element) -> None:
        kind = KEYS.get(element.get("type", ""))
        if kind is None:
            self.ignored[element.get("type", "")] += 1
            return
        start, end = (_timestamp(element.get(x, "")) for x in ("startDate", "endDate"))
        if kind == "hrv" and "heartbeats" in self._types and self._low <= start < self._high:
            self._heartbeats(element, start, end)
        if kind not in self._types or not self._low <= start < self._samples_high:
            return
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

    def _heartbeats(self, element: ElementTree.Element, start: int, end: int) -> None:
        """The beats inside an HRV record, which older ones do not have."""
        clock = _clock(element.get("startDate", "")[11:])
        beats = [
            # A beat has a time of day but no date, and it may be on a 12-hour clock. As the
            # series lasts a minute or so, what is left of half a day is right in any case.
            (round((_clock(x.get("time", "")) - clock) % (12 * 3600), 2), float(x.get("bpm", "")))
            for x in element.iter("InstantaneousBeatsPerMinute")
        ]
        if beats:
            source = _source(element.get("sourceName", ""))
            series = {
                "start": self._local(start).isoformat(),
                "end": self._local(end).isoformat(),
                "source": source or None,
                "beats": beats,
            }
            # The same reading twice goes once, and the same one whatever the order in the file.
            key = (start, end, source)
            self.heartbeats[key] = max(
                self.heartbeats.get(key, (0, b"")), (len(beats), _json(series))
            )

    def _text(self, text: str) -> int:
        return self._texts.setdefault(text, len(self._texts))

    def kinds(self) -> list[str]:
        """The types with samples, in the order of metrics.py."""
        return [kind for kind in METRICS if self._rows.get(kind)]

    def rows(self, kind: str) -> Iterator[tuple[int, int, str, float | str, str]]:
        """Start, end, source, value and unit of each sample, by start.

        Two records may be alike to the last field: the Watch sometimes records a walk twice.
        Both go, because the Health app counts both.
        """
        texts = list(self._texts)
        numeric = METRICS[kind].numeric
        self._rows[kind].sort()
        for row in self._rows[kind]:
            start, end, source, number, unit = _ROW.unpack(row)
            value = number if numeric else texts[int(number)]
            yield start, end, texts[source], value, texts[unit]

    def samples(self, kind: str) -> Iterator[tuple[int, bytes]]:
        """The start of each sample and the sample as JSON, as the server takes it."""
        for start, end, source, value, unit in self.rows(kind):
            sample = {
                "type": kind,
                "start": self._local(start).isoformat(),
                "end": self._local(end).isoformat(),
                "value": value,
                "unit": unit or None,
                "source": source or None,
            }
            yield start, _json(sample)

    def describe(self) -> Iterator[str]:
        """What the file has, for a person to check before sending."""
        for kind in self.kinds():
            found = [(start, unit) for start, _, _, _, unit in self.rows(kind)]
            first, last = (self._local(found[i][0]).date() for i in (0, -1))
            notes = [
                unit if METRICS[kind].knows(unit) else f"{unit} (unknown to the server)"
                for unit in sorted({unit for _, unit in found if unit})
            ]
            yield f"{kind:<24}{len(found):>9}  {first} to {last}  {', '.join(notes) or '-'}"
        if self.heartbeats:
            first, last = (self._local(x(self.heartbeats)[0]).date() for x in (min, max))
            beats = sum(count for count, _ in self.heartbeats.values())
            yield f"{'heartbeats':<24}{len(self.heartbeats):>9}  {first} to {last}  {beats} beats"
        if self.workouts:
            days = sorted(x["start"][:10] for x in self.workouts)
            yield f"{'workouts':<24}{len(days):>9}  {days[0]} to {days[-1]}  -"
        if self.goals:
            rows = [self.goals[day] for day in sorted(self.goals)]
            changes = sum(x != y for x, y in pairwise(rows))
            span = f"{min(self.goals)} to {max(self.goals)}"
            yield f"{'goals':<24}{len(rows):>9}  {span}  {changes} changes"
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


def workouts_body(workouts: Sequence[Mapping[str, str]]) -> dict[str, Any]:
    """All the workouts, one column per field: an export has every one there is."""
    columns = {f"workout_{x}": "\n".join(w[x] for w in workouts) for x in workouts[0]}
    return {**columns, "workout_complete": "true"}


def goals_body(goals: Mapping[date, Mapping[str, float]], today: date) -> dict[str, Any]:
    """The goals of each day, and the newest ones to hold from today on if the file is recent.

    The server keeps the list to the days in it. In an older file the newest goals may have
    changed since.
    """
    days = sorted(goals)
    body: dict[str, Any] = {"goals": [{"date": day.isoformat(), **goals[day]} for day in days]}
    if (today - days[-1]).days <= 2:
        for day in days:
            body |= goals[day]
    return body


def bodies(
    export: Export, limit: int = MAX_BYTES, today: date | None = None
) -> Iterator[tuple[str, bytes]]:
    """What to send, in order, each upload with a few words on it."""
    for kind in export.kinds():
        for batch in batches(export.samples(kind), limit):
            body = b'{"samples":[%b],"%b_complete":"true"}' % (b",".join(batch), kind.encode())
            yield f"{kind}: {len(batch)} samples", body
    series = ((key[0], body) for key, (_, body) in sorted(export.heartbeats.items()))
    for batch in batches(series, limit):
        body = b'{"heartbeats":[%b],"heartbeats_complete":"true"}' % b",".join(batch)
        yield f"heartbeats: {len(batch)} series", body
    if export.workouts:
        yield f"workouts: {len(export.workouts)}", _json(workouts_body(export.workouts))
    if export.goals:
        day = today or datetime.now(export.tz).date()
        yield f"goals: {len(export.goals)} days", _json(goals_body(export.goals, day))


def _json(body: object) -> bytes:
    return json.dumps(body, ensure_ascii=False).encode()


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
    if unknown := sorted(set(names) - set(EVERYTHING)):
        raise argparse.ArgumentTypeError(
            f"unknown type {', '.join(unknown)}. The keys are: {', '.join(EVERYTHING)}"
        )
    return names


def service_address(text: str) -> str:
    """The address of the service. Only a local one may do without encryption."""
    if not re.match(r"https://|http://(localhost|127\.0\.0\.1)(:|/|$)", text):
        raise argparse.ArgumentTypeError("must start with https://, for the token goes with it")
    return text.rstrip("/")


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Import an Apple Health export.")
    parser.add_argument("zip", type=Path, help="the file the Health app exported")
    parser.add_argument("--url", type=service_address, help="the service, such as https://host")
    parser.add_argument("--since", type=date.fromisoformat, help="first day, YYYY-MM-DD")
    parser.add_argument(
        "--until",
        type=date.fromisoformat,
        help="last day, YYYY-MM-DD (default: the day before the export)",
    )
    parser.add_argument(
        "--types",
        type=_types,
        default=EVERYTHING,
        help="keys of metrics.py, heartbeats, workouts or goals, with commas (default: all)",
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
            export.read_ecgs(archive)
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
