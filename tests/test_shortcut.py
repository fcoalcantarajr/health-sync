"""The generated Shortcut is a plist iOS never validates on import, so check its wiring here.

The last part runs it on a make-believe iPhone against the real service. All data is synthetic.
"""

import json
import plistlib
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from health_sync import shortcut
from health_sync.app import Settings, build_app
from health_sync.metrics import METRICS
from health_sync.shortcut import (
    GROUPS,
    LIMIT,
    OBJECT,
    VERSION,
    build,
    main,
    output_of,
    read_skips,
    text_of,
)
from health_sync.store import MemoryStore

URL = "https://example.com"
TOKEN = "ingest-secret"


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


def test_every_health_type_is_searched_once_for_its_newest_samples(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(shortcut.LIMITS, "heart_rate", 800)
    plist = build(URL).plist()
    searches = searched(plist)
    assert set(searches) == {m.health_name for m in METRICS.values()}
    assert len(actions("filter.health.quantity", plist)) == len(METRICS)
    for name, search in searches.items():
        window = search["WFContentItemFilter"]["Value"]["WFActionParameterFilterTemplates"][1]
        assert (window["Property"], window["Operator"]) == ("Start Date", 1001)  # is in the last
        assert window["Values"] == {"Number": "3650", "Unit": 16}  # days
        assert search["WFContentItemSortProperty"] == "Start Date"
        assert search["WFContentItemSortOrder"] == "Latest First"
        assert search["WFContentItemLimitEnabled"] is True
        limit = 800 if name == "Heart Rate" else LIMIT
        assert search["WFContentItemLimitNumber"] == limit


def test_each_upload_sends_five_columns_per_type_and_says_they_are_complete() -> None:
    *groups, last = uploads(build(URL).plist())
    fields = ("start", "end", "value", "unit", "source", "complete")
    assert [list(x) for x in groups] == [
        [f"{k}_{f}" for k in group for f in fields] for group in GROUPS
    ]
    for sent in groups:
        for field, value in sent.items():
            assert value == ("true" if field.endswith("_complete") else OBJECT)
    assert last == {"sync_finished": "true", "shortcut_version": VERSION}


def test_token_is_asked_for_and_never_written() -> None:
    plist = build(f"{URL}/").plist()
    (question,) = plist["WFWorkflowImportQuestions"]
    asked = plist["WFWorkflowActions"][question["ActionIndex"]]["WFWorkflowActionParameters"]
    assert asked[question["ParameterKey"]]["Value"]["string"] == "COLE_AQUI"
    headers = [p["WFHTTPHeaders"]["Value"] for p in actions("downloadurl", plist)]
    token = {"Type": "Variable", "VariableName": "Token"}
    for header in headers:
        auth = header["WFDictionaryFieldValueItems"][0]["WFValue"]["Value"]
        assert auth == {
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
    assert set(searched(plist)) == {m.health_name for k, m in METRICS.items() if k not in skip}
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

    everything = {m.health_name for m in METRICS.values()}
    assert types() == everything  # without a local file, nothing is left out
    shortcut.SKIP_FILE.parent.mkdir()
    shortcut.SKIP_FILE.write_text("bmi\n")
    assert types() == everything - {"Body Mass Index"}
    other = tmp_path / "other.txt"
    other.write_text("weight\n")
    assert types("--skip-file", str(other)) == everything - {"Weight"}
    assert [x[:4] for x in signed] == [["shortcuts", "sign", "--mode", "anyone"]] * 3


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

    As on the iPhone, a search that finds nothing ends the run, a refused request does not,
    and a variable that never got a value has none.
    """

    def __init__(self, client: TestClient, health: dict[str, dict[str, str]]) -> None:
        self.client = client
        self.health = health  # one sample per type, by its name in Health
        self.searched: list[str] = []
        self.notices: list[str] = []

    def run(self, plist: dict[str, Any], given: str = "") -> None:
        results: dict[str, Any] = {}
        variables: dict[str, Any] = {}
        branches: list[bool] = []  # for each open If, whether the current branch runs

        def read(ref: dict[str, Any]) -> Any:
            if ref["Type"] == "ExtensionInput":
                return given
            if ref["Type"] == "Variable":
                return variables.get(ref["VariableName"])
            value = results[ref["OutputUUID"]]
            for detail in ref.get("Aggrandizements", []):
                if "PropertyName" in detail:
                    value = [sample[detail["PropertyName"]] for sample in value]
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

        for action in plist["WFWorkflowActions"]:
            kind = action["WFWorkflowActionIdentifier"].removeprefix("is.workflow.actions.")
            params = action["WFWorkflowActionParameters"]
            result: Any = None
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
                        return
                    result = [self.health[name]]
                case "text.combine":
                    result = "\n".join(read(params["text"]["Value"]))
                case "downloadurl":
                    body = params.get("WFJSONValues")
                    result = self.client.request(
                        params["WFHTTPMethod"],
                        text(params["WFURL"]),
                        headers=fields(params["WFHTTPHeaders"]),
                        json=None if body is None else fields(body),
                    ).text
                case "notification":
                    self.notices.append(text(params["WFNotificationActionBody"]))
                case "exit":
                    return
                case _:
                    raise AssertionError(f"the phone does not know {kind}")
            results[params["UUID"]] = result


@pytest.fixture
def store() -> MemoryStore:
    return MemoryStore()


@pytest.fixture
def phone(store: MemoryStore) -> Iterator[Phone]:
    health = {
        m.health_name: {
            "Start Date": "2026-12-14T08:00:00-03:00",
            "End Date": "2026-12-14T08:05:00-03:00",
            "Value": "1,5" if m.numeric else "Essencial",
            "Unit": "",
            "Source": "Watch",
        }
        for m in METRICS.values()
    }
    with TestClient(build_app(Settings(TOKEN, "mcp-secret"), store)) as client:
        yield Phone(client, health)


def status(store: MemoryStore) -> dict[str, Any]:
    return json.loads(store.objects["meta/status.json"])


def test_a_run_that_works_sends_every_type_and_stays_silent(
    phone: Phone, store: MemoryStore
) -> None:
    phone.run(build(URL, token=TOKEN).plist())
    assert phone.notices == []
    assert set(status(store)["by_type"]) == set(METRICS)
    assert status(store)["shortcut_version"] == VERSION
    assert "last_full_sync_at" in status(store)


def test_refused_groups_come_in_one_notice_and_the_sync_does_not_count(
    phone: Phone, store: MemoryStore
) -> None:
    for name in ("Steps", "Heart Rate"):
        phone.health[name]["Start Date"] = "yesterday"
    phone.run(build(URL, token=TOKEN).plist())
    assert phone.notices == [f"{', '.join(GROUPS[0])}\nheart_rate"]
    assert set(status(store)["by_type"]) == set(METRICS) - {*GROUPS[0], "heart_rate"}
    assert not {"last_full_sync_at", "shortcut_version"} & set(status(store))


def test_a_refused_ending_is_a_failure_too(
    phone: Phone, store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shortcut, "VERSION", "longer than the service takes")
    phone.run(build(URL, token=TOKEN).plist())
    assert phone.notices == ["confirmação final"]
    assert "last_full_sync_at" not in status(store)


def test_leaving_a_type_out_lets_the_run_finish_without_it(
    phone: Phone, store: MemoryStore
) -> None:
    del phone.health["Weight"]  # searching it would stop the run there
    phone.run(build(URL, skip={"weight"}, token=TOKEN).plist())
    assert phone.notices == []
    assert set(status(store)["by_type"]) == set(METRICS) - {"weight"}
    assert "last_full_sync_at" in status(store)


def test_an_automatic_run_soon_after_a_full_sync_reads_nothing(phone: Phone) -> None:
    plist = build(URL, token=TOKEN).plist()
    phone.run(plist, given="auto")  # nothing was sent yet, so this one goes ahead
    assert len(phone.searched) == len(METRICS)
    phone.run(plist, given="auto")
    assert len(phone.searched) == len(METRICS)
    phone.run(plist)  # by hand, it always goes ahead
    assert len(phone.searched) == 2 * len(METRICS)
    assert phone.notices == []


def test_cannot_mark_an_empty_selection_as_synced() -> None:
    with pytest.raises(ValueError, match="at least one"):
        build(URL, skip=set(METRICS))
