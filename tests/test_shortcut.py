"""The generated Shortcut is a plist iOS never validates on import, so check its wiring here.

The last part runs it on a make-believe iPhone against the real service. All data is synthetic.
"""

import json
import plistlib
import subprocess
from collections.abc import Iterator
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from starlette.testclient import TestClient

from health_sync import service, shortcut
from health_sync.app import Settings, build_app
from health_sync.metrics import METRICS
from health_sync.shortcut import (
    GROUPS,
    KEY_NAME,
    MAX_UPLOAD,
    OBJECT,
    VERSION,
    build,
    build_key,
    main,
    output_of,
    read_skips,
    text_of,
)
from health_sync.store import MemoryStore

URL = "https://example.com"
TOKEN = "ingest-secret"
NAMES = {k: m.health_name for k, m in METRICS.items() if m.health_name}  # what Shortcuts reads


def refs(node: Any) -> Iterator[str]:
    """Every action output the plist refers to."""
    if isinstance(node, dict):
        if node.get("Type") == "ActionOutput":
            yield node["OutputUUID"]
        for value in node.values():
            yield from refs(value)
    elif isinstance(node, list):
        for value in node:
            yield from refs(value)


def actions(kind: str, plist: dict[str, Any]) -> list[dict[str, Any]]:
    name = f"is.workflow.actions.{kind}"
    return [
        a["WFWorkflowActionParameters"]
        for a in plist["WFWorkflowActions"]
        if a["WFWorkflowActionIdentifier"] == name
    ]


def searched(plist: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Each Health type the shortcut looks for, with the parameters of its search."""
    return {
        p["WFContentItemFilter"]["Value"]["WFActionParameterFilterTemplates"][0]["Values"][
            "Enumeration"
        ]["Value"]: p
        for p in actions("filter.health.quantity", plist)
    }


def uploads(plist: dict[str, Any]) -> list[dict[str, str]]:
    """The fields of each upload, in order, with variables left as a placeholder."""
    return [
        {
            x["WFKey"]["Value"]["string"]: x["WFValue"]["Value"]["string"]
            for x in p["WFJSONValues"]["Value"]["WFDictionaryFieldValueItems"]
        }
        for p in actions("downloadurl", plist)
        if "WFJSONValues" in p
    ]


def test_every_type_shortcuts_can_read_is_searched_once_for_its_newest_samples() -> None:
    plist = build(URL).plist()
    searches = searched(plist)
    assert len(actions("filter.health.quantity", plist)) == len(searches)
    assert set(searches) == set(NAMES.values())
    for group in GROUPS:
        for key, (days, limit) in group.items():
            search = searches[NAMES[key]]
            window = search["WFContentItemFilter"]["Value"]["WFActionParameterFilterTemplates"][1]
            assert (window["Property"], window["Operator"]) == ("Start Date", 1001)  # in the last
            assert window["Values"] == {"Number": str(days), "Unit": 16}  # days
            assert search["WFContentItemSortProperty"] == "Start Date"
            assert search["WFContentItemSortOrder"] == "Latest First"
            assert search["WFContentItemLimitEnabled"] is True
            assert search["WFContentItemLimitNumber"] == limit


def test_no_upload_takes_more_than_the_iphone_can_send() -> None:
    assert MAX_UPLOAD == 2500
    for group in GROUPS:
        assert sum(limit for _, limit in group.values()) <= MAX_UPLOAD, group


def test_each_upload_sends_the_columns_each_type_has() -> None:
    *groups, last = uploads(build(URL).plist())
    for group, sent in zip(GROUPS, groups, strict=True):
        expected = {
            f"{key}_{field}"
            for key in group
            for field in ("start", "end", "value", "unit", "source", "complete")
            # These two are counted by their times, and Shortcuts has no value for them.
            if field != "value" or key not in ("mindful_min", "high_hr_events")
        }
        assert set(sent) == expected
        for field, value in sent.items():
            assert value == ("true" if field.endswith("_complete") else OBJECT)
    assert last == {"sync_finished": "true", "shortcut_version": VERSION}


def test_only_the_key_shortcut_asks_for_the_token() -> None:
    key = build_key().plist()
    (question,) = key["WFWorkflowImportQuestions"]
    asked = key["WFWorkflowActions"][question["ActionIndex"]]["WFWorkflowActionParameters"]
    assert asked[question["ParameterKey"]]["Value"]["string"] == ""

    plist = build(f"{URL}/").plist()
    assert plist["WFWorkflowImportQuestions"] == []
    token = {"Type": "Variable", "VariableName": "Token"}
    for request in actions("downloadurl", plist):
        auth = request["WFHTTPHeaders"]["Value"]["WFDictionaryFieldValueItems"][0]["WFValue"]
        assert auth["Value"] == {
            "string": "Bearer \N{OBJECT REPLACEMENT CHARACTER}",
            "attachmentsByRange": {"{7, 1}": token},
        }
    assert "https://example.com" in str(plist) and "example.com//" not in str(plist)


def test_wiring_only_uses_earlier_results_and_ifs_are_closed() -> None:
    plist = build(URL).plist()
    known: set[str] = set()
    open_ifs: list[str] = []
    for action in plist["WFWorkflowActions"]:
        params = action["WFWorkflowActionParameters"]
        assert set(refs(params)) <= known, params
        known.add(params["UUID"])
        if action["WFWorkflowActionIdentifier"].endswith("conditional"):
            if params["WFControlFlowMode"] == 0:
                open_ifs.append(params["GroupingIdentifier"])
            elif params["WFControlFlowMode"] == 1:  # Otherwise
                assert open_ifs[-1] == params["GroupingIdentifier"]
            else:
                assert open_ifs.pop() == params["GroupingIdentifier"]
    assert not open_ifs


def test_variable_positions_count_utf16_units() -> None:
    value = text_of("é😀", output_of("U", "Text"), "!")["Value"]
    assert list(value["attachmentsByRange"]) == ["{3, 1}"]  # an emoji is two units


# ---- types left out ----------------------------------------------------------------


def test_types_left_out_are_not_searched_and_empty_groups_vanish() -> None:
    skip = {"weight", *GROUPS[0]}
    plist = build(URL, skip=skip).plist()
    assert set(searched(plist)) == {name for key, name in NAMES.items() if key not in skip}
    assert len(uploads(plist)) == len(GROUPS) - 1 + 1  # minus the empty group, plus the ending
    assert not [k for sent in uploads(plist) for k in sent if k.startswith(("weight_", "steps_"))]


def test_skip_file_takes_one_key_per_line(tmp_path: Path) -> None:
    path = tmp_path / "skip.txt"
    path.write_text("# made up\nbmi\n\n  vo2max  # so is this\n")
    assert read_skips(path) == {"bmi", "vo2max"}
    path.write_text("bmi\nBody Mass Index\n")
    with pytest.raises(ValueError, match=r"skip\.txt: unknown type 'Body Mass Index'.*bmi"):
        read_skips(path)


@pytest.fixture
def signed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[list[str]]:
    """Stands in for `shortcuts sign`, and for the real folder of the person's choices."""
    commands: list[list[str]] = []

    def sign(command: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
        commands.append(command)
        source, target = (command[command.index(x) + 1] for x in ("--input", "--output"))
        Path(target).write_bytes(Path(source).read_bytes())
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(shortcut.subprocess, "run", sign)
    monkeypatch.setattr(shortcut, "SKIP_FILE", tmp_path / "local" / "skip-types.txt")
    return commands


def test_command_builds_and_signs(signed: list[list[str]], tmp_path: Path) -> None:
    def types(*extra: str) -> set[str]:
        main(["--url", URL, "--out", str(tmp_path), *extra])
        return set(searched(plistlib.loads((tmp_path / "Health Sync.shortcut").read_bytes())))

    everything = set(NAMES.values())
    assert types() == everything  # without a local file, nothing is left out
    shortcut.SKIP_FILE.parent.mkdir()
    shortcut.SKIP_FILE.write_text("bmi\n")
    assert types() == everything - {"Body Mass Index"}
    other = tmp_path / "other.txt"
    other.write_text("weight\n")
    assert types("--skip-file", str(other)) == everything - {"Weight"}
    assert [x[:4] for x in signed] == [["shortcuts", "sign", "--mode", "anyone"]] * 6
    key = plistlib.loads((tmp_path / "Health Sync chave.shortcut").read_bytes())
    assert len(key["WFWorkflowImportQuestions"]) == 1


@pytest.mark.parametrize("content", ["heart\n", None])  # a key that does not exist, or no file
def test_command_refuses_a_bad_skip_file(
    signed: list[list[str]], tmp_path: Path, capsys: pytest.CaptureFixture[str], content: str | None
) -> None:
    path = tmp_path / "bad.txt"
    if content is not None:
        path.write_text(content)
    with pytest.raises(SystemExit):
        main(["--url", URL, "--out", str(tmp_path), "--skip-file", str(path)])
    assert "bad.txt" in capsys.readouterr().err
    assert signed == []


# ---- a whole run, against the real service ------------------------------------------


class Phone:
    """Follows the generated actions as iOS does, knowing only the ones the generator uses.

    As on the iPhone, a search that finds nothing ends the run, and so does a request that
    does not get through. A refused one does not. A variable that never got a value has none.
    """

    def install(self, shortcut: shortcut.Shortcut, *answers: str) -> None:
        """Add a shortcut, answering what it asks on import."""
        plist = shortcut.plist()
        for question, answer in zip(plist["WFWorkflowImportQuestions"], answers, strict=True):
            asked = plist["WFWorkflowActions"][question["ActionIndex"]]
            asked["WFWorkflowActionParameters"][question["ParameterKey"]] = text_of(answer)
        self.installed[shortcut.name] = plist

    def __init__(self, client: TestClient, health: dict[str, dict[str, str]]) -> None:
        self.client = client
        self.health = health  # one sample per type, by its name in Shortcuts
        self.installed: dict[str, dict[str, Any]] = {}
        self.searched: list[str] = []
        self.notices: list[str] = []
        self.requests: list[str] = []  # what got through, as "POST /ingest"
        self.lose_connection_after: int | None = None  # requests of a run that get through
        self.has_actions_app = True
        self.workouts: list[dict[str, str]] = []  # what the Actions app finds, newest first
        self.files: dict[str, str] = {}  # iCloud Drive > Shortcuts, by name

    def run(self, plist: dict[str, Any], given: str = "") -> str | None:
        """Return what the shortcut outputs, if anything."""
        results: dict[str, Any] = {}
        variables: dict[str, Any] = {}
        branches: list[bool] = []  # for each open If, whether the current branch runs
        requests = 0

        def read(ref: dict[str, Any]) -> Any:
            if ref["Type"] == "ExtensionInput":
                return given
            if ref["Type"] == "Variable":
                value = variables.get(ref["VariableName"])
            else:
                value = results[ref["OutputUUID"]]
            for detail in ref.get("Aggrandizements", []):
                if "PropertyName" in detail:
                    name = detail["PropertyName"]
                    if isinstance(value, dict):  # one item: a field it lacks is blank
                        value = value.get(name, "")
                    else:  # a list: an item that lacks it is skipped
                        value = [sample[name] for sample in value if name in sample]
            return value

        def text(token: dict[str, Any]) -> str:
            string: str = token["Value"]["string"]
            for ref in token["Value"].get("attachmentsByRange", {}).values():
                string = string.replace(OBJECT, read(ref), 1)
            return string

        def fields(token: dict[str, Any]) -> dict[str, str]:
            items = token["Value"]["WFDictionaryFieldValueItems"]
            return {text(x["WFKey"]): text(x["WFValue"]) for x in items}

        def holds(params: dict[str, Any]) -> bool:
            value = read(params["WFInput"]["Variable"]["Value"])
            if params["WFCondition"] == 100:  # has any value
                return value is not None
            contains = params["WFConditionalActionString"] in value
            return {99: contains, 999: not contains}[params["WFCondition"]]

        steps = plist["WFWorkflowActions"]
        loops: list[dict[str, Any]] = []  # open Repeat with Each, innermost last
        last: Any = None  # what the latest action gave, the result of a repeat's round
        at = -1
        while (at := at + 1) < len(steps):
            action = steps[at]
            kind = action["WFWorkflowActionIdentifier"].removeprefix("is.workflow.actions.")
            params = action["WFWorkflowActionParameters"]
            result: Any = None
            if kind == "repeat.each" and all(branches):
                if params["WFControlFlowMode"] == 0:
                    items = list(read(params["WFInput"]["Value"]) or [])
                    group = params["GroupingIdentifier"]
                    if not items:  # straight to its end, with no results
                        at = next(
                            n
                            for n, a in enumerate(steps)
                            if a["WFWorkflowActionParameters"].get("GroupingIdentifier") == group
                            and a["WFWorkflowActionParameters"]["WFControlFlowMode"] == 2
                        )
                        results[steps[at]["WFWorkflowActionParameters"]["UUID"]] = []
                        continue
                    loops.append({"start": at, "items": items, "done": []})
                    variables["Repeat Item"] = items[0]
                    continue
                loop = loops[-1]
                loop["done"].append(last)
                if len(loop["done"]) < len(loop["items"]):
                    variables["Repeat Item"] = loop["items"][len(loop["done"])]
                    at = loop["start"]
                    continue
                loops.pop()
                results[params["UUID"]] = loop["done"]
                continue
            if kind == "conditional":
                if params["WFControlFlowMode"] == 0:
                    branches.append(all(branches) and holds(params))
                elif params["WFControlFlowMode"] == 1:  # Otherwise
                    branches[-1] = not branches[-1]
                else:
                    branches.pop()
                continue
            if not all(branches):
                continue
            match kind:
                case "comment":
                    pass
                case "gettext":
                    result = text(params["WFTextActionText"])
                case "setvariable":
                    variables[params["WFVariableName"]] = read(params["WFInput"]["Value"])
                case "appendvariable":
                    items = variables.setdefault(params["WFVariableName"], [])
                    items.append(read(params["WFInput"]["Value"]))
                case "filter.health.quantity":
                    templates = params["WFContentItemFilter"]["Value"]
                    kind_filter = templates["WFActionParameterFilterTemplates"][0]
                    name = kind_filter["Values"]["Enumeration"]["Value"]
                    self.searched.append(name)
                    if name not in self.health:
                        self.notices.append("Nenhuma Amostra Encontrada")
                        return None
                    result = [self.health[name]]
                case "com.sindresorhus.Actions.WorkoutAppEntity":
                    if not self.has_actions_app:
                        self.notices.append("Actions não está instalado")
                        return None
                    result = self.workouts[: params["WFContentItemLimitNumber"]]
                case "documentpicker.open":
                    assert params["WFFile"]["fileLocation"]["WFFileLocationType"] == "Shortcuts"
                    name = params["WFGetFilePath"]
                    if name not in self.files and params["WFFileErrorIfNotFound"]:
                        self.notices.append("Arquivo não encontrado")
                        return None
                    result = self.files.get(name)
                case "detect.text":
                    result = read(params["WFInput"]["Value"])
                case "text.combine":
                    result = "\n".join(read(params["text"]["Value"]))
                case "downloadurl":
                    if requests == self.lose_connection_after:
                        return None
                    requests += 1
                    method, url = params["WFHTTPMethod"], text(params["WFURL"])
                    self.requests.append(f"{method} {urlsplit(url).path}")
                    body = params.get("WFJSONValues")
                    result = self.client.request(
                        method,
                        url,
                        headers=fields(params["WFHTTPHeaders"]),
                        json=None if body is None else fields(body),
                    ).text
                case "notification":
                    self.notices.append(text(params["WFNotificationActionBody"]))
                case "runworkflow":
                    result = self.run(self.installed[params["WFWorkflowName"]])
                case "output":
                    return text(params["WFOutput"])
                case "exit":
                    return None
                case _:
                    raise AssertionError(f"the phone does not know {kind}")
            results[params["UUID"]] = last = result
        return None


@pytest.fixture
def store() -> MemoryStore:
    return MemoryStore()


@pytest.fixture
def phone(store: MemoryStore) -> Iterator[Phone]:
    health: dict[str, dict[str, str]] = {}
    for key, name in NAMES.items():
        metric = METRICS[key]
        health[name] = {
            "Start Date": "2026-12-14T08:00:00-03:00",
            "End Date": "2026-12-14T08:05:00-03:00",
        }
        if metric.needs_value:
            health[name]["Value"] = "1,5" if metric.numeric else "Essencial"
        if metric.numeric:  # a category has no unit and no source in Shortcuts
            health[name] |= {"Unit": metric.unit, "Source": "Watch"}
    with TestClient(build_app(Settings(TOKEN, "mcp-secret"), store)) as client:
        phone = Phone(client, health)
        phone.install(build_key(), TOKEN)
        yield phone


def status(store: MemoryStore) -> dict[str, Any]:
    return json.loads(store.objects["meta/status.json"])


def test_a_run_that_works_sends_every_type_and_stays_silent(
    phone: Phone, store: MemoryStore
) -> None:
    phone.run(build(URL).plist())
    assert phone.notices == []
    assert set(status(store)["by_type"]) == set(NAMES)
    assert status(store)["shortcut_version"] == VERSION
    assert "last_full_sync_at" in status(store)


def test_refused_groups_come_in_one_notice_and_the_sync_does_not_count(
    phone: Phone, store: MemoryStore
) -> None:
    for name in ("Steps", "Heart Rate"):
        phone.health[name]["Start Date"] = "yesterday"
    phone.run(build(URL).plist())
    assert phone.notices == [f"{', '.join(GROUPS[0])}\nheart_rate"]
    assert set(status(store)["by_type"]) == set(NAMES) - {*GROUPS[0], "heart_rate"}
    assert not {"last_full_sync_at", "shortcut_version"} & set(status(store))


def test_a_refused_ending_is_a_failure_too(
    phone: Phone, store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shortcut, "VERSION", "longer than the service takes")
    phone.run(build(URL).plist())
    assert phone.notices == ["confirmação final"]
    assert "last_full_sync_at" not in status(store)


def test_leaving_a_type_out_lets_the_run_finish_without_it(
    phone: Phone, store: MemoryStore
) -> None:
    del phone.health[NAMES["weight"]]  # searching it would stop the run there
    phone.run(build(URL, skip={"weight"}).plist())
    assert phone.notices == []
    assert set(status(store)["by_type"]) == set(NAMES) - {"weight"}
    assert "last_full_sync_at" in status(store)


def test_without_a_token_it_says_so_and_stops(phone: Phone, store: MemoryStore) -> None:
    phone.install(build_key(), "")
    phone.run(build(URL).plist())
    assert phone.notices == [f"Abra o atalho {KEY_NAME} e cole o INGEST_TOKEN."]
    assert phone.searched == [] and store.objects == {}


def test_an_automatic_run_soon_after_a_full_sync_reads_nothing(phone: Phone) -> None:
    plist = build(URL).plist()
    phone.run(plist, given="auto")  # nothing was sent yet, so this one goes ahead
    assert len(phone.searched) == len(NAMES)
    phone.run(plist, given="auto")
    assert len(phone.searched) == len(NAMES)
    phone.run(plist)  # by hand, it always goes ahead
    assert len(phone.searched) == 2 * len(NAMES)
    assert phone.notices == []


def test_an_automatic_run_goes_on_from_where_the_last_one_was_cut(
    phone: Phone, store: MemoryStore
) -> None:
    def read_by(given: str) -> set[str]:
        phone.searched.clear()
        phone.run(plist, given)
        return set(phone.searched)

    def names(*groups: dict[str, tuple[int, int]]) -> set[str]:
        return {NAMES[key] for group in groups for key in group}

    plist = build(URL).plist()
    phone.lose_connection_after = 3  # the question and two uploads
    assert read_by("auto") == names(*GROUPS[:3])  # the third was read and never arrived
    assert set(status(store)["by_type"]) == {*GROUPS[0], *GROUPS[1]}

    phone.lose_connection_after = 2  # the question and one upload
    assert read_by("auto") == names(*GROUPS[2:4])
    assert "last_full_sync_at" not in status(store)

    phone.lose_connection_after = None
    assert read_by("auto") == names(*GROUPS[3:])  # what was lost is read again
    assert set(status(store)["by_type"]) == set(NAMES)
    assert "last_full_sync_at" in status(store)
    assert read_by("auto") == set()
    assert phone.notices == []


class Clock:
    """The service's clock, moved by hand."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = self
        self.start = self.time = datetime.fromisoformat("2026-12-14T10:00:00-03:00")

        class Clocked(datetime):
            @classmethod
            def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
                return clock.time.astimezone(tz)

        monkeypatch.setattr(service, "datetime", Clocked)

    def at(self, minutes: int) -> str:
        """Move to `minutes` after the start, and say how the service writes that time."""
        self.time = self.start + timedelta(minutes=minutes)
        return self.time.isoformat()


def test_a_whole_cycle_of_cuts_resumes_and_expiry_loses_nothing(
    phone: Phone, store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    ask, send = "GET /ingest/recent", "POST /ingest"
    plist = build(URL).plist()
    clock = Clock(monkeypatch)

    def run(given: str, cut_after: int | None = None) -> tuple[list[str], set[str]]:
        """The requests that got through and the types read."""
        phone.requests.clear()
        phone.searched.clear()
        phone.lose_connection_after = cut_after
        phone.run(plist, given)
        return list(phone.requests), set(phone.searched)

    def names(*groups: dict[str, tuple[int, int]]) -> set[str]:
        return {NAMES[key] for group in groups for key in group}

    def walk(hour: int, name: str) -> str:
        """One more reading on the iPhone. Returns its start."""
        start = f"2026-12-14T{hour:02}:00:00-03:00"
        end = f"2026-12-14T{hour:02}:05:00-03:00"
        phone.health[name] = phone.health[name] | {"Start Date": start, "End Date": end}
        return start

    def stored(kind: str) -> set[str]:
        objects = [
            json.loads(v) for k, v in store.objects.items() if k.startswith(f"samples/{kind}/")
        ]
        return {sample["start"] for day in objects for sample in day.values()}

    # The connection drops: two groups arrive and nothing says the sync finished.
    first = clock.at(0)
    assert run("auto", cut_after=3) == ([ask, send, send], names(*GROUPS[:3]))
    assert set(status(store)["by_type"]) == {*GROUPS[0], *GROUPS[1]}
    assert "last_full_sync_at" not in status(store)

    # A new reading of a type that already arrived. The next run leaves that group for later.
    late_steps = walk(9, "Steps")
    second = clock.at(40)
    assert run("auto", cut_after=2) == ([ask, send], names(*GROUPS[2:4]))
    assert {status(store)["by_type"][key]["at"] for key in GROUPS[0]} == {first}
    assert late_steps not in stored("steps")
    assert "last_full_sync_at" not in status(store)

    # The first two groups are now over an hour old: they go again, with the new reading.
    # The third, sent 25 minutes ago, does not. The sync finishes.
    finished = clock.at(65)
    assert run("auto") == ([ask, *[send] * 6], names(*GROUPS[:2], *GROUPS[3:]))
    assert late_steps in stored("steps")
    assert {status(store)["by_type"][key]["at"] for key in GROUPS[2]} == {second}
    assert status(store)["last_full_sync_at"] == finished

    # The third group is over an hour old as well, and has a new reading, but the sync
    # finished 40 minutes ago: opening the app again does not even try to send.
    late_hrv = walk(11, NAMES["hrv"])
    clock.at(105)
    assert run("auto") == ([ask], set())
    assert status(store)["last_full_sync_at"] == finished
    assert late_hrv not in stored("hrv")

    # By hand it sends everything, still within the hour, and brings the reading left behind.
    by_hand = clock.at(110)
    assert run("") == ([*[send] * 7], set(NAMES.values()))
    assert late_hrv in stored("hrv")
    assert {last["at"] for last in status(store)["by_type"].values()} == {by_hand}
    assert status(store)["last_full_sync_at"] == by_hand
    assert phone.notices == []


def test_the_reading_a_resumed_sync_left_behind_comes_in_the_next_automatic_one(
    phone: Phone, store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    plist = build(URL).plist()
    clock = Clock(monkeypatch)
    clock.at(0)
    phone.lose_connection_after = 2
    phone.run(plist, given="auto")
    phone.lose_connection_after = None
    phone.health["Steps"] |= {
        "Start Date": "2026-12-14T09:00:00-03:00",
        "End Date": "2026-12-14T09:05:00-03:00",
    }
    clock.at(59)
    phone.run(plist, given="auto")  # finishes without reading the first group again
    assert "T09:00" not in store.objects["samples/steps/2026-12-14.json"]
    clock.at(59 + 60)
    phone.run(plist, given="auto")
    assert "T09:00" in store.objects["samples/steps/2026-12-14.json"]


def test_a_run_by_hand_sends_everything_after_one_that_was_cut(phone: Phone) -> None:
    plist = build(URL).plist()
    phone.lose_connection_after = 3
    phone.run(plist, given="auto")
    phone.lose_connection_after = None
    phone.searched.clear()
    phone.run(plist)
    assert len(phone.searched) == len(NAMES)


def test_an_automatic_run_sends_only_the_group_that_was_refused(
    phone: Phone, store: MemoryStore
) -> None:
    plist = build(URL).plist()
    good = phone.health["Heart Rate"]
    phone.health["Heart Rate"] = good | {"Start Date": "yesterday"}
    phone.run(plist, given="auto")
    assert phone.notices == ["heart_rate"]
    phone.health["Heart Rate"] = good
    phone.searched.clear()
    phone.run(plist, given="auto")
    assert phone.searched == ["Heart Rate"]
    assert "last_full_sync_at" in status(store)


def test_groups_are_counted_after_leaving_types_out(phone: Phone) -> None:
    plist = build(URL, skip={"weight", *GROUPS[0]}).plist()
    phone.lose_connection_after = 2  # the question and what is now the first upload
    phone.run(plist, given="auto")
    phone.lose_connection_after = None
    phone.searched.clear()
    phone.run(plist, given="auto")
    assert set(phone.searched) == {NAMES[key] for group in GROUPS[2:] for key in group}


def test_cannot_mark_an_empty_selection_as_synced() -> None:
    with pytest.raises(ValueError, match="at least one"):
        build(URL, skip=set(METRICS))


# ---- workouts, through the Actions app ----------------------------------------------


def walk(start: str, end: str, **more: str) -> dict[str, str]:
    """A workout as the Actions app gives it. A field it does not have is left out."""
    return {"startDate": start, "endDate": end, "workoutType": "Walking", **more}


def test_without_the_option_nothing_needs_the_actions_app() -> None:
    plain = json.dumps(build(URL).plist())
    assert "sindresorhus" not in plain and "workout" not in plain
    with_workouts = build(URL, workouts=True).plist()
    (find,) = [
        a["WFWorkflowActionParameters"]
        for a in with_workouts["WFWorkflowActions"]
        if a["WFWorkflowActionIdentifier"].startswith("com.sindresorhus.Actions.")
    ]
    # Without "Library" the iPhone asks which workout, and a list given to it is a picker.
    assert find["WFContentItemInputParameter"] == "Library"
    assert find["AppIntentDescriptor"]["ActionRequiresAppInstallation"] is True
    assert "workout_complete" not in json.dumps(with_workouts)  # it would erase the rest


def test_the_newest_workouts_go_last_and_blank_fields_stay_in_place(
    phone: Phone, store: MemoryStore
) -> None:
    phone.workouts = [
        walk(
            "2026-12-14T18:00:00-03:00",
            "2026-12-14T18:30:00-03:00",
            sourceName="Watch",
            activeCalories="52,3170492838116",
            totalDistance="2.746,215 m",
        ),
        # No source, energy or distance: the next fields must not slide into their place.
        walk("2026-12-14T07:00:00-03:00", "2026-12-14T07:20:00-03:00"),
    ]
    phone.run(build(URL, workouts=True).plist())
    assert phone.notices == []
    assert phone.requests[-2:] == ["POST /ingest", "POST /ingest"]  # workouts, then the end
    day = json.loads(store.objects["workouts/2026-12-14.json"])
    found = sorted(
        (w["start"], w["source"], w["energy_kcal"], w["distance_km"]) for w in day.values()
    )
    assert found == [
        ("2026-12-14T07:00:00-03:00", None, None, None),
        ("2026-12-14T18:00:00-03:00", "Watch", 52.317, 2.746),
    ]
    assert "last_full_sync_at" in status(store)


def test_no_workouts_is_not_a_failure(phone: Phone, store: MemoryStore) -> None:
    phone.run(build(URL, workouts=True).plist())
    assert phone.notices == []
    assert "last_full_sync_at" in status(store)


def test_an_automatic_run_skips_workouts_that_came_in_whole(phone: Phone) -> None:
    phone.workouts = [walk("2026-12-14T18:00:00-03:00", "2026-12-14T18:30:00-03:00")]
    plist = build(URL, workouts=True).plist()
    phone.run(plist)
    sent = len(phone.requests)
    phone.run(plist, given="auto")
    assert phone.requests[sent:] == ["GET /ingest/recent"]


def test_command_adds_workouts_only_when_asked(signed: list[list[str]], tmp_path: Path) -> None:
    def finds_workouts(*extra: str) -> bool:
        main(["--url", URL, "--out", str(tmp_path), *extra])
        return b"sindresorhus" in (tmp_path / "Health Sync.shortcut").read_bytes()

    assert not finds_workouts()
    assert finds_workouts("--workouts")


# ---- circadian windows, from a file in iCloud Drive ------------------------------------

WINDOWS_CSV = (
    "collected_at,activity,optimal_start\n"
    '2026-12-14T06:00:00-03:00,"Study",2026-12-14T10:00:00-03:00\n'
    '2026-12-14T06:00:00-03:00,"Nap",2026-12-14T14:00:00-03:00\n'
)


def test_without_a_file_name_no_file_is_read() -> None:
    assert "documentpicker" not in json.dumps(build(URL).plist())


def test_the_windows_file_goes_last_and_whole(phone: Phone, store: MemoryStore) -> None:
    phone.files["janelas.csv"] = WINDOWS_CSV
    phone.run(build(URL, windows_file="janelas.csv").plist())
    assert phone.notices == []
    day = json.loads(store.objects["windows/2026-12-14.json"])
    assert sorted(w["activity"] for w in day.values()) == ["Nap", "Study"]
    assert status(store)["by_type"]["windows"]["samples"] == 2
    assert "last_full_sync_at" in status(store)


def test_a_missing_windows_file_is_skipped_quietly(phone: Phone, store: MemoryStore) -> None:
    phone.run(build(URL, windows_file="janelas.csv").plist())
    assert phone.notices == []
    assert not any(key.startswith("windows/") for key in store.objects)
    assert "last_full_sync_at" in status(store)


def test_an_automatic_run_skips_windows_that_came_in_whole(phone: Phone) -> None:
    phone.files["janelas.csv"] = WINDOWS_CSV
    plist = build(URL, workouts=True, windows_file="janelas.csv").plist()
    phone.workouts = [walk("2026-12-14T18:00:00-03:00", "2026-12-14T18:30:00-03:00")]
    phone.run(plist)
    sent = len(phone.requests)
    phone.run(plist, given="auto")
    assert phone.requests[sent:] == ["GET /ingest/recent"]


def test_command_reads_the_windows_file_only_when_asked(
    signed: list[list[str]], tmp_path: Path
) -> None:
    def reads_file(*extra: str) -> bool:
        main(["--url", URL, "--out", str(tmp_path), *extra])
        return b"janelas.csv" in (tmp_path / "Health Sync.shortcut").read_bytes()

    assert not reads_file()
    assert reads_file("--windows-file", "janelas.csv")
