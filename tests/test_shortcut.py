"""The generated Shortcut is a plist iOS never validates on import, so check its wiring here."""

from collections.abc import Iterator
from typing import Any

from health_sync.metrics import METRICS
from health_sync.shortcut import DAYS, GROUPS, RARE, RARE_DAYS, build, output_of, text_of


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


def test_every_health_type_is_searched_once_with_its_window() -> None:
    plist = build("https://example.com").plist()
    found = {}
    for params in actions("filter.health.quantity", plist):
        kind, window = params["WFContentItemFilter"]["Value"]["WFActionParameterFilterTemplates"]
        found[kind["Values"]["Enumeration"]["Value"]] = int(window["Values"]["Number"])
    assert found == {
        METRICS[k].health_name: RARE_DAYS if k in RARE else DAYS for group in GROUPS for k in group
    }
    assert len(found) == len(METRICS)


def test_each_upload_sends_five_columns_and_the_window_per_type() -> None:
    plist = build("https://example.com").plist()
    bodies = [
        [
            x["WFKey"]["Value"]["string"]
            for x in p["WFJSONValues"]["Value"]["WFDictionaryFieldValueItems"]
        ]
        for p in actions("downloadurl", plist)
        if "WFJSONValues" in p
    ]
    *groups, last = bodies
    fields = ("start", "end", "value", "unit", "source", "days")
    assert groups == [[f"{k}_{f}" for k in group for f in fields] for group in GROUPS]
    assert last == ["sync_finished"]


def test_token_is_asked_for_and_never_written() -> None:
    plist = build("https://example.com/").plist()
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
    plist = build("https://example.com").plist()
    known: set[str] = set()
    open_ifs: list[str] = []
    for action in plist["WFWorkflowActions"]:
        params = action["WFWorkflowActionParameters"]
        assert set(refs(params)) <= known, params
        known.add(params["UUID"])
        if action["WFWorkflowActionIdentifier"].endswith("conditional"):
            if params["WFControlFlowMode"] == 0:
                open_ifs.append(params["GroupingIdentifier"])
            else:
                assert open_ifs.pop() == params["GroupingIdentifier"]
    assert not open_ifs


def test_variable_positions_count_utf16_units() -> None:
    value = text_of("é😀", output_of("U", "Text"), "!")["Value"]
    assert list(value["attachmentsByRange"]) == ["{3, 1}"]  # an emoji is two units
