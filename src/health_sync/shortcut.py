"""Build and sign the iOS Shortcut that sends Apple Health data to health-sync.

"Health Sync" uploads the newest samples of every Health type. The file carries no secret:
iOS asks for the INGEST_TOKEN when the shortcut is added, and from then on it lives only in
the person's Shortcuts.

    uv run python -m health_sync.shortcut --url https://<service> --out ~/Downloads

A search that finds nothing stops the whole shortcut on the iPhone, so a type the person has
no data of must stay out. Those go in local/skip-types.txt, one key of metrics.py per line.
Git ignores that folder and the generated file, because both tell what the person has.

Signing uses the macOS `shortcuts` command. Open the file on the Mac or the iPhone to add
it, paste the token, and allow the Health types when the first run asks.
"""

from __future__ import annotations

import argparse
import plistlib
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Collection, Sequence
from pathlib import Path
from typing import Any

from health_sync.metrics import METRICS

NAME = "Health Sync"
VERSION = "8"  # shown by get_health_overview: raise it with every change the iPhone must get
SKIP_FILE = Path(__file__).resolve().parents[2] / "local" / "skip-types.txt"
RECENT_MINUTES = 60  # skip a run started by the automation this soon after a full sync
ISO = "yyyy-MM-dd'T'HH:mm:ssXXXXX"

# Each search takes the newest samples of ten years, so that a type with a few readings a
# year is not an empty search. Searches well above 1,800 samples have stopped the iPhone; a
# type that still stops it gets its own, smaller limit in LIMITS.
WINDOW_DAYS = 3650
LIMIT = 1500
LIMITS: dict[str, int] = {}
assert LIMITS.keys() <= METRICS.keys(), "every limit is of a metric"
# Each group is one upload. If a search fails, the Shortcut stops there and the groups
# already sent stay sent, so the ones with the most samples come last.
GROUPS: tuple[tuple[str, ...], ...] = (
    ("steps", "distance", "flights", "exercise_min", "stand_min", "stand_hours"),
    ("resting_hr", "walking_hr", "hrv", "sleep", "wrist_temp", "breathing_disturbances"),
    ("respiratory_rate", "oxygen", "vo2max", "weight", "body_fat", "bmi", "lean_mass"),
    ("daylight_min", "mindful_min", "env_audio", "sound_reduction", "headphone_audio"),
    ("noise_events", "high_hr_events", "walking_steadiness", "six_minute_walk"),
    ("walking_asymmetry", "double_support", "walking_speed", "step_length"),
    ("stair_up_speed", "stair_down_speed", "physical_effort"),
    ("heart_rate",),
    ("basal_energy",),
    ("active_energy",),
)
assert sorted(k for g in GROUPS for k in g) == sorted(METRICS), "every metric in one group"

OBJECT = "\N{OBJECT REPLACEMENT CHARACTER}"
INPUT_CLASSES = ("WFStringContentItem", "WFAppContentItem", "WFDictionaryContentItem")
Ref = dict[str, Any]
Part = str | Ref


# ---- values in the Shortcuts plist format ----------------------------------------


def output_of(uid: str, name: str, *aggrandizements: dict[str, Any]) -> Ref:
    """The result of an earlier action, optionally one of its properties."""
    ref: Ref = {"OutputName": name, "OutputUUID": uid, "Type": "ActionOutput"}
    if aggrandizements:
        ref["Aggrandizements"] = list(aggrandizements)
    return ref


def variable(name: str) -> Ref:
    return {"Type": "Variable", "VariableName": name}


SHORTCUT_INPUT: Ref = {"Type": "ExtensionInput"}


def prop(name: str) -> dict[str, Any]:
    return {"Type": "WFPropertyVariableAggrandizement", "PropertyName": name}


def date_as(fmt: str) -> dict[str, Any]:
    return {
        "Type": "WFDateFormatVariableAggrandizement",
        "WFDateFormat": fmt,
        "WFDateFormatStyle": "Custom",
    }


def attach(ref: Ref) -> dict[str, Any]:
    return {"Value": ref, "WFSerializationType": "WFTextTokenAttachment"}


def text_of(*parts: Part) -> dict[str, Any]:
    """Text with variables in it. Positions count UTF-16 units, as NSString does."""
    string, ranges = "", {}
    for part in parts:
        if isinstance(part, str):
            string += part
        else:
            at = len(string.encode("utf-16-le")) // 2
            ranges[f"{{{at}, 1}}"] = part
            string += OBJECT
    value: dict[str, Any] = {"string": string}
    if ranges:
        value["attachmentsByRange"] = ranges
    return {"Value": value, "WFSerializationType": "WFTextTokenString"}


def fields_of(items: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Dictionary fields, every value a text."""
    return {
        "Value": {
            "WFDictionaryFieldValueItems": [
                {"WFItemType": 0, "WFKey": text_of(key), "WFValue": value}
                for key, value in items.items()
            ]
        },
        "WFSerializationType": "WFDictionaryFieldValue",
    }


# ---- the actions ------------------------------------------------------------------


class Shortcut:
    def __init__(self, name: str, *, takes_input: bool = False) -> None:
        self.name = name
        self.takes_input = takes_input
        self.actions: list[dict[str, Any]] = []
        self.questions: list[dict[str, Any]] = []

    def add(self, action: str, **params: Any) -> str:
        uid = str(uuid.uuid4()).upper()
        self.actions.append(
            {
                "WFWorkflowActionIdentifier": f"is.workflow.actions.{action}",
                "WFWorkflowActionParameters": {"UUID": uid, **params},
            }
        )
        return uid

    def comment(self, text: str) -> None:
        self.add("comment", WFCommentActionText=text)

    def text(self, *parts: Part) -> Ref:
        return output_of(self.add("gettext", WFTextActionText=text_of(*parts)), "Text")

    def ask_on_import(self, question: str) -> Ref:
        """A text the person fills in when adding the shortcut."""
        ref = self.text("COLE_AQUI")
        self.questions.append(
            {
                "ActionIndex": len(self.actions) - 1,
                "Category": "Parameter",
                "DefaultValue": "",
                "ParameterKey": "WFTextActionText",
                "Text": question,
            }
        )
        return ref

    def set_variable(self, name: str, ref: Ref) -> Ref:
        self.add("setvariable", WFInput=attach(ref), WFVariableName=name)
        return variable(name)

    def append_to_variable(self, name: str, ref: Ref) -> Ref:
        self.add("appendvariable", WFInput=attach(ref), WFVariableName=name)
        return variable(name)

    def when(self, ref: Ref, condition: int, value: str | None = None) -> Callable[[], None]:
        """Open an If; call the result to close it. Conditions: 4 is, 99 contains,
        999 does not contain, 100 has any value."""
        group = str(uuid.uuid4()).upper()
        params: dict[str, Any] = {
            "GroupingIdentifier": group,
            "WFControlFlowMode": 0,
            "WFCondition": condition,
            "WFInput": {"Type": "Variable", "Variable": attach(ref)},
        }
        if value is not None:
            params["WFConditionalActionString"] = value
        self.add("conditional", **params)

        def end() -> None:
            self.add("conditional", GroupingIdentifier=group, WFControlFlowMode=2)

        return end

    def unless(self, ref: Ref, condition: int, value: str | None = None) -> Callable[[], None]:
        """Like `when`, for actions that run if the condition is false: an empty If and its
        Otherwise."""
        end = self.when(ref, condition, value)
        group = self.actions[-1]["WFWorkflowActionParameters"]["GroupingIdentifier"]
        self.add("conditional", GroupingIdentifier=group, WFControlFlowMode=1)
        return end

    def request(
        self,
        method: str,
        url: list[Part],
        token: Ref,
        fields: dict[str, dict[str, Any]] | None = None,
    ) -> Ref:
        """Call the service and return its answer as text."""
        params: dict[str, Any] = {
            "WFURL": text_of(*url),
            "WFHTTPMethod": method,
            "WFHTTPHeaders": fields_of(
                {
                    "Authorization": text_of("Bearer ", token),
                    "Content-Type": text_of("application/json"),
                }
            ),
        }
        if fields is not None:
            params |= {"WFHTTPBodyType": "JSON", "WFJSONValues": fields_of(fields)}
        return self.text(output_of(self.add("downloadurl", **params), "Contents of URL"))

    def stop(self) -> None:
        self.add("exit")

    def notify(self, title: str, *body: Part) -> None:
        self.add(
            "notification",
            WFNotificationActionTitle=title,
            WFNotificationActionBody=text_of(*body),
            WFNotificationActionSound=False,
        )

    def find_health(self, health_name: str, limit: int) -> Ref:
        """The newest `limit` samples of one type."""
        filters = [
            {
                "Bounded": True,
                "Operator": 4,
                "Property": "Type",
                "Removable": False,
                "Values": {
                    "Enumeration": {
                        "Value": health_name,
                        "WFSerializationType": "WFStringSubstitutableState",
                    }
                },
            },
            {
                "Bounded": True,
                "Operator": 1001,  # is in the last
                "Property": "Start Date",
                "Removable": True,
                "Values": {"Number": str(WINDOW_DAYS), "Unit": 16},  # days
            },
        ]
        uid = self.add(
            "filter.health.quantity",
            WFContentItemFilter={
                "Value": {
                    "WFActionParameterFilterPrefix": 1,  # all of them
                    "WFActionParameterFilterTemplates": filters,
                    "WFContentPredicateBoundedDate": False,
                },
                "WFSerializationType": "WFContentPredicateTableTemplate",
            },
            WFContentItemSortProperty="Start Date",
            WFContentItemSortOrder="Latest First",
            WFContentItemLimitEnabled=True,
            WFContentItemLimitNumber=limit,
        )
        return output_of(uid, "Health Samples")

    def joined(self, ref: Ref) -> Ref:
        """A list as one text, one item per line."""
        uid = self.add("text.combine", WFTextSeparator="New Lines", text=attach(ref))
        return output_of(uid, "Combined Text")

    def plist(self) -> dict[str, Any]:
        classes = list(INPUT_CLASSES) if self.takes_input else []
        return {
            "WFQuickActionSurfaces": [],
            "WFWorkflowActions": self.actions,
            "WFWorkflowClientVersion": "5114.0.6.204",
            "WFWorkflowHasOutputFallback": False,
            "WFWorkflowHasShortcutInputVariables": self.takes_input,
            "WFWorkflowIcon": {
                "WFWorkflowIconGlyphNumber": 59511,
                "WFWorkflowIconStartColor": 4282601983,
            },
            "WFWorkflowImportQuestions": self.questions,
            "WFWorkflowInputContentItemClasses": classes,
            "WFWorkflowMinimumClientVersion": 900,
            "WFWorkflowMinimumClientVersionString": "900",
            "WFWorkflowOutputContentItemClasses": [],
            "WFWorkflowTypes": [],
        }

    def save(self, folder: Path, *, sign: bool = True) -> Path:
        target = folder / f"{self.name}.shortcut"
        with tempfile.TemporaryDirectory() as tmp:
            unsigned = Path(tmp) / target.name
            unsigned.write_bytes(plistlib.dumps(self.plist(), fmt=plistlib.FMT_BINARY))
            if not sign:
                target.write_bytes(unsigned.read_bytes())
                return target
            command = ["shortcuts", "sign", "--mode", "anyone", "--input", str(unsigned)]
            for attempt in range(3):  # signing asks a server and now and then fails once
                done = subprocess.run([*command, "--output", str(target)], capture_output=True)
                if done.returncode == 0:
                    return target
                time.sleep(2 * (attempt + 1))
            raise RuntimeError(f"could not sign {target.name}: {done.stderr.decode()[:300]}")


# ---- the shortcut --------------------------------------------------------------------


Columns = Callable[[Shortcut, str], dict[str, dict[str, Any]]]


def health_columns(s: Shortcut, key: str) -> dict[str, dict[str, Any]]:
    """The newest samples of one type, one column per field; row i of each is one sample."""
    found = s.find_health(METRICS[key].health_name, LIMITS.get(key, LIMIT))

    def column(*aggrandizements: dict[str, Any]) -> dict[str, Any]:
        uid, name = found["OutputUUID"], found["OutputName"]
        return text_of(s.joined(output_of(uid, name, *aggrandizements)))

    return {
        f"{key}_start": column(prop("Start Date"), date_as(ISO)),
        f"{key}_end": column(prop("End Date"), date_as(ISO)),
        f"{key}_value": column(prop("Value")),
        f"{key}_unit": column(prop("Unit")),
        f"{key}_source": column(prop("Source")),
        # Sorted by date, the search leaves no gap between its first and its last sample.
        f"{key}_complete": text_of("true"),
    }


def build(
    url: str,
    name: str = NAME,
    *,
    skip: Collection[str] = (),
    token: str | None = None,
    columns: Columns = health_columns,
    groups: tuple[tuple[str, ...], ...] = GROUPS,
) -> Shortcut:
    """The sync shortcut, without the types in `skip`. `token`, `columns` and `groups` are for
    tests; without `token`, iOS asks for it on import."""
    if not any(key not in skip for group in groups for key in group):
        raise ValueError("select at least one health type")
    s = Shortcut(name, takes_input=True)
    s.comment(
        f"Versão {VERSION}. Lê do Saúde as amostras mais recentes de cada tipo e envia ao "
        "health-sync. Gerado por health_sync.shortcut: em vez de editar, gere de novo. "
        "Contém o INGEST_TOKEN: não compartilhe."
    )
    base = s.set_variable("URL", s.text(url.rstrip("/")))
    key = s.set_variable(
        "Token",
        s.ask_on_import("Cole o INGEST_TOKEN do health-sync") if token is None else s.text(token),
    )
    # An automation that passes "auto" skips a run soon after a full sync: opening an app
    # many times an hour should not resend everything. A run by hand always goes ahead.
    automatic = s.when(s.text(SHORTCUT_INPUT), 99, "auto")
    recent = s.when(
        s.request("GET", [base, f"/ingest/recent?minutes={RECENT_MINUTES}"], key), 99, "recent"
    )
    s.stop()
    recent()
    automatic()

    def upload(fields: dict[str, dict[str, Any]], what: str) -> None:
        answer = s.request("POST", [base, "/ingest?reply=text"], key, fields)
        refused = s.when(answer, 999, "accepted")
        s.append_to_variable("Falhas", s.text(what))
        refused()

    for group in groups:
        sent = [metric for metric in group if metric not in skip]
        if not sent:
            continue
        fields: dict[str, dict[str, Any]] = {}
        for metric in sent:
            fields |= columns(s, metric)
        upload(fields, ", ".join(sent))

    # Only a complete run counts as a full sync, so a partial one is tried again next time.
    complete = s.unless(variable("Falhas"), 100)
    upload(
        {"sync_finished": text_of("true"), "shortcut_version": text_of(VERSION)},
        "confirmação final",
    )
    complete()
    # The only notice, and only when something failed: a run that works says nothing.
    failed = s.when(variable("Falhas"), 100)
    s.notify("Health Sync: o servidor recusou parte do envio", s.joined(variable("Falhas")))
    failed()
    return s


def read_skips(path: Path) -> frozenset[str]:
    """The types to leave out, one key per line; `#` starts a comment."""
    lines = path.read_text(encoding="utf-8").splitlines()
    keys = frozenset(filter(None, (line.partition("#")[0].strip() for line in lines)))
    if unknown := sorted(keys - METRICS.keys()):
        names = ", ".join(repr(key) for key in unknown)
        raise ValueError(f"{path}: unknown type {names}. The keys are: {', '.join(METRICS)}")
    return keys


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Build and sign the Health Sync shortcut.")
    parser.add_argument("--url", required=True, help="the service, such as https://host")
    parser.add_argument("--name", default=NAME, help=f"the shortcut's name (default: {NAME})")
    parser.add_argument("--out", type=Path, default=Path("."), help="folder for the file")
    parser.add_argument(
        "--skip-file",
        type=Path,
        help="types to leave out, one key per line (default: local/skip-types.txt, if it exists)",
    )
    args = parser.parse_args(argv)
    skip_file = args.skip_file or (SKIP_FILE if SKIP_FILE.exists() else None)
    try:
        skip = read_skips(skip_file.expanduser()) if skip_file else frozenset()
    except (OSError, ValueError) as error:
        parser.error(str(error))
    folder = args.out.expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    content = f"without the types in {skip_file}" if skip_file else "every type"
    print(f"Version {VERSION}, {content}")
    print(build(args.url, args.name, skip=skip).save(folder))


if __name__ == "__main__":
    main()
