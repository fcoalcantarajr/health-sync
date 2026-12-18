"""Build and sign the iOS Shortcuts that send Apple Health data to health-sync.

    uv run python -m health_sync.shortcut --url https://<service> --out ~/Downloads

There are two files. "Health Sync chave" only keeps the INGEST_TOKEN: iOS asks for it when the
shortcut is added, once. "Health Sync" uploads the newest samples of every Health type that
Shortcuts can read. It carries no secret and asks the other one for the token, so a new
version of it needs no pasting.

A search that finds nothing stops the whole shortcut on the iPhone, so a type the person has
no data of must stay out. Those go in local/skip-types.txt, one key of metrics.py per line.
Git ignores that folder and the generated files, because both tell what the person has.

Signing uses the macOS `shortcuts` command.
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
from health_sync.models import WORKOUT, WORKOUT_ROW_FIELDS

NAME = "Health Sync"
KEY_NAME = "Health Sync chave"  # "Health Sync" finds it by this name
VERSION = "12"  # shown by get_health_overview: raise it with every change the iPhone must get
SKIP_FILE = Path(__file__).resolve().parents[2] / "local" / "skip-types.txt"
RECENT_MINUTES = 60  # skip a run started by the automation this soon after a full sync
ISO = "yyyy-MM-dd'T'HH:mm:ssXXXXX"

# The uploads, in order: for each type, the days to search and the most samples to take.
#
# The iPhone reads the whole window before it cuts at the limit, so the window is what makes a
# search slow: ten years of steps take over 20 seconds, even for 75 samples. But a search that
# finds nothing stops the shortcut there, with nothing after it sent. So the window of a type
# is as long as it can be and still be quick, and the uploads least likely to find nothing
# come first: what the iPhone records by itself, what stays there for years, what needs the
# Watch by day and, last, what needs it by night.
#
# The limits cover about three days of the types measured all the time, in case the shortcut
# goes that long without running.
GROUPS: tuple[dict[str, tuple[int, int]], ...] = (
    {
        "steps": (7, 400),
        "distance": (7, 500),
        "flights": (365, 100),
        "walking_speed": (30, 100),
        "step_length": (30, 100),
        "double_support": (30, 100),
        "walking_asymmetry": (30, 100),
    },
    {
        "weight": (3650, 100),
        "body_fat": (3650, 100),
        "bmi": (3650, 100),
        "lean_mass": (3650, 100),
        "vo2max": (3650, 100),
        "oxygen": (3650, 100),
        "six_minute_walk": (3650, 100),
        "walking_steadiness": (3650, 100),
        "stair_up_speed": (3650, 100),
        "stair_down_speed": (3650, 100),
        "mindful_min": (3650, 100),
        "high_hr_events": (3650, 100),
        "headphone_audio": (365, 100),
    },
    {
        "resting_hr": (365, 100),
        "walking_hr": (365, 100),
        "hrv": (30, 100),
        "exercise_min": (30, 200),
        "stand_min": (30, 200),
        "stand_hours": (30, 200),
        "env_audio": (30, 200),
    },
    {"heart_rate": (14, 1000)},
    {"active_energy": (14, 1000), "basal_energy": (14, 800)},
    {"sleep": (30, 200), "respiratory_rate": (30, 200), "wrist_temp": (365, 100)},
)
# A little over this has gone through in one upload. Tens of thousands stop the iPhone.
MAX_UPLOAD = 2500
assert sorted(k for g in GROUPS for k in g) == sorted(
    k for k, m in METRICS.items() if m.health_name
), "every metric Shortcuts can read in one group"

# Workouts: the Shortcuts app has no action that reads them, but the free Actions app does (Find
# Workout). Its newest workouts come first; the server keeps the figures this leaves blank.
FIND_WORKOUT = {
    "TeamIdentifier": "YG56YK5RN5",
    "BundleIdentifier": "com.sindresorhus.Actions",
    "Name": "Actions",
    "AppIntentIdentifier": "WorkoutAppEntity",
    "ActionRequiresAppInstallation": True,
}
WORKOUT_LIMIT = 30
# Each field of `workout_rows`, by its name in the Actions app.
WORKOUT_PROPERTIES = {
    "start": "startDate",
    "end": "endDate",
    "activity": "workoutType",
    "source": "sourceName",
    "energy": "activeCalories",
    "distance": "totalDistance",
}
assert tuple(WORKOUT_PROPERTIES) == WORKOUT_ROW_FIELDS, "the fields in the server's order"
WORKOUTS = "workouts"  # the group's name for /ingest/recent, as get_health_overview counts them

# Circadian windows: a file that another shortcut, one asking a circadian rhythm app, keeps in
# iCloud Drive > Shortcuts. It goes whole, and the server keeps each line once.
WINDOWS = "windows"  # the group's name, as for workouts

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


def entity_prop(name: str) -> dict[str, Any]:
    """A property of something another app finds, as the Actions app's workouts."""
    return {
        **prop(name),
        "PropertyUserInfo": {"WFLinkEntityContentPropertyUserInfoPropertyIdentifier": name},
    }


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
        return self.add_from(f"is.workflow.actions.{action}", **params)

    def add_from(self, identifier: str, **params: Any) -> str:
        """An action by its full identifier, which for another app's starts with that app's."""
        uid = str(uuid.uuid4()).upper()
        self.actions.append(
            {
                "WFWorkflowActionIdentifier": identifier,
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
        ref = self.text("")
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

    def output(self, ref: Ref) -> None:
        """End here, handing a text to the shortcut that ran this one."""
        self.add("output", WFOutput=text_of(ref))

    def run_shortcut(self, name: str) -> Ref:
        """Run another shortcut, found by its name, and return its output as text."""
        workflow = {"workflowIdentifier": "", "isSelf": False, "workflowName": name}
        uid = self.add(
            "runworkflow", WFWorkflowName=name, WFWorkflow=workflow, WFShowWorkflow=False
        )
        return self.text(output_of(uid, "Shortcut Result"))

    def notify(self, title: str, *body: Part) -> None:
        self.add(
            "notification",
            WFNotificationActionTitle=title,
            WFNotificationActionBody=text_of(*body),
            WFNotificationActionSound=False,
        )

    def find_health(self, health_name: str, days: int, limit: int) -> Ref:
        """The newest `limit` samples of one type in the last `days`."""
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
                "Values": {"Number": str(days), "Unit": 16},  # days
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

    def read_file(self, path: str) -> Ref:
        """The text of a file in iCloud Drive > Shortcuts. A missing one gives no value."""
        uid = self.add(
            "documentpicker.open",
            WFFile={
                "displayName": "Shortcuts",
                "fileLocation": {"WFFileLocationType": "Shortcuts", "relativeSubpath": ""},
                "filename": "Documents",
            },
            WFGetFilePath=path,
            WFFileErrorIfNotFound=False,  # else a missing file stops the whole shortcut
            WFShowFilePicker=False,
        )
        return output_of(self.add("detect.text", WFInput=attach(output_of(uid, "File"))), "Text")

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


Columns = Callable[[Shortcut, str, int, int], dict[str, dict[str, Any]]]


def health_columns(s: Shortcut, key: str, days: int, limit: int) -> dict[str, dict[str, Any]]:
    """The newest samples of one type, one column per field; row i of each is one sample."""
    metric = METRICS[key]
    assert metric.health_name, f"Shortcuts cannot read {key}"
    found = s.find_health(metric.health_name, days, limit)

    def column(*aggrandizements: dict[str, Any]) -> dict[str, Any]:
        uid, name = found["OutputUUID"], found["OutputName"]
        return text_of(s.joined(output_of(uid, name, *aggrandizements)))

    columns = {
        f"{key}_start": column(prop("Start Date"), date_as(ISO)),
        f"{key}_end": column(prop("End Date"), date_as(ISO)),
        f"{key}_unit": column(prop("Unit")),
        f"{key}_source": column(prop("Source")),
        # Sorted by date, the search leaves no gap between its first and its last sample.
        f"{key}_complete": text_of("true"),
    }
    if metric.needs_value:
        columns[f"{key}_value"] = column(prop("Value"))
    return columns


def workout_rows(s: Shortcut) -> dict[str, dict[str, Any]]:
    """The newest workouts, one per line, their fields split by tabs.

    A column per field would be quicker, but a property read from a list may skip the blank
    ones, and then the rows would not line up. A repeat writes every field, blank or not.
    """
    found = s.add_from(
        f"{FIND_WORKOUT['BundleIdentifier']}.{FIND_WORKOUT['AppIntentIdentifier']}",
        AppIntentDescriptor=FIND_WORKOUT,
        WFContentItemInputParameter="Library",  # all of them: else the iPhone asks which
        WFContentItemFilter={
            "Value": {
                "WFActionParameterFilterPrefix": 1,
                "WFActionParameterFilterTemplates": [],
                "WFContentPredicateBoundedDate": False,
            },
            "WFSerializationType": "WFContentPredicateTableTemplate",
        },
        WFContentItemLimitEnabled=True,
        WFContentItemLimitNumber=WORKOUT_LIMIT,
    )
    group = str(uuid.uuid4()).upper()
    s.add(
        "repeat.each",
        GroupingIdentifier=group,
        WFControlFlowMode=0,
        WFInput=attach(output_of(found, "Workouts")),
    )
    item = variable("Repeat Item")
    parts: list[Part] = []
    for field, name in WORKOUT_PROPERTIES.items():
        dates = [date_as(ISO)] if field in ("start", "end") else []
        parts += ["\t", {**item, "Aggrandizements": [entity_prop(name), *dates]}]
    s.text(*parts[1:])
    end = s.add("repeat.each", GroupingIdentifier=group, WFControlFlowMode=2)
    return {f"{WORKOUT}_rows": text_of(s.joined(output_of(end, "Repeat Results")))}


def build_key() -> Shortcut:
    """The shortcut that keeps the token, the only one that iOS asks about."""
    s = Shortcut(KEY_NAME)
    s.comment(
        f"Guarda o INGEST_TOKEN e o entrega ao atalho {NAME}, que o procura por este nome: não "
        "renomeie nem compartilhe. Para trocar o token, troque o texto abaixo."
    )
    s.output(s.ask_on_import("Cole o INGEST_TOKEN do health-sync"))
    return s


def build(
    url: str,
    name: str = NAME,
    *,
    skip: Collection[str] = (),
    columns: Columns = health_columns,
    groups: tuple[dict[str, tuple[int, int]], ...] = GROUPS,
    workouts: bool = False,
    windows_file: str | None = None,
) -> Shortcut:
    """The sync shortcut, without the types in `skip`. `columns` and `groups` are for tests.

    With `workouts`, it also sends the newest workouts: it needs the Actions app. With
    `windows_file`, last, that file of circadian windows in iCloud Drive > Shortcuts, if it is
    there.
    """
    selected = [
        {key: search for key, search in group.items() if key not in skip} for group in groups
    ]
    sends = [group for group in selected if group]
    if not sends:
        raise ValueError("select at least one health type")
    s = Shortcut(name, takes_input=True)
    s.comment(
        f"Versão {VERSION}. Lê do Saúde as amostras mais recentes de cada tipo e envia ao "
        f"health-sync, com o token que está no atalho {KEY_NAME}. Gerado por "
        "health_sync.shortcut: em vez de editar, gere de novo."
    )
    base = s.set_variable("URL", s.text(url.rstrip("/")))
    key = s.set_variable("Token", s.run_shortcut(KEY_NAME))
    # An empty text still "has a value", so look at what is left between the brackets.
    missing = s.when(s.text("[", key, "]"), 99, "[]")
    s.notify("Health Sync: falta o token", f"Abra o atalho {KEY_NAME} e cole o INGEST_TOKEN.")
    s.stop()
    missing()
    # An automation that passes "auto" skips a run soon after a full sync: opening an app
    # many times an hour should not resend everything. If the last run was cut short, the
    # answer numbers the uploads that did arrive, and this one sends the others. A run by
    # hand always sends them all.
    s.set_variable("Recebidos", s.text("-"))
    automatic = s.when(s.text(SHORTCUT_INPUT), 99, "auto")
    names = [list(group) for group in sends] + ([[WORKOUTS]] if workouts else [])
    names += [[WINDOWS]] if windows_file else []
    asked = "".join(f"&group={','.join(group)}" for group in names)
    answer = s.request("GET", [base, f"/ingest/recent?minutes={RECENT_MINUTES}{asked}"], key)
    recent = s.when(answer, 99, "recent")
    s.stop()
    recent()
    received = s.set_variable("Recebidos", answer)
    automatic()

    def upload(fields: dict[str, dict[str, Any]], what: str) -> None:
        answer = s.request("POST", [base, "/ingest?reply=text"], key, fields)
        refused = s.when(answer, 999, "accepted")
        s.append_to_variable("Falhas", s.text(what))
        refused()

    for number, group in enumerate(sends, 1):
        pending = s.when(received, 999, f"[{number}]")
        fields: dict[str, dict[str, Any]] = {}
        for metric, (days, limit) in group.items():
            fields |= columns(s, metric, days, limit)
        upload(fields, ", ".join(group))
        pending()
    if workouts:
        pending = s.when(received, 999, f"[{len(sends) + 1}]")
        upload(workout_rows(s), "treinos (app Actions)")
        pending()
    if windows_file:
        pending = s.when(received, 999, f"[{len(names)}]")
        found = s.set_variable("Janelas", s.read_file(windows_file))
        there = s.when(found, 100)
        upload({f"{WINDOWS}_csv": text_of(found)}, "janelas do ritmo circadiano")
        there()
        pending()

    # Only when nothing is missing is it a full sync; otherwise the next run sends the rest.
    complete = s.unless(variable("Falhas"), 100)
    upload(
        {"sync_finished": text_of("true"), "shortcut_version": text_of(VERSION)},
        "confirmação final",
    )
    complete()
    # Only when something failed: a run that works says nothing.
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
    parser = argparse.ArgumentParser(description="Build and sign the Health Sync shortcuts.")
    parser.add_argument("--url", required=True, help="the service, such as https://host")
    parser.add_argument("--name", default=NAME, help=f"the shortcut's name (default: {NAME})")
    parser.add_argument("--out", type=Path, default=Path("."), help="folder for the files")
    parser.add_argument(
        "--skip-file",
        type=Path,
        help="types to leave out, one key per line (default: local/skip-types.txt, if it exists)",
    )
    parser.add_argument(
        "--workouts",
        action="store_true",
        help="also send the newest workouts: the iPhone needs the free Actions app",
    )
    parser.add_argument(
        "--windows-file",
        metavar="NAME",
        help="also send this CSV of circadian windows, from iCloud Drive > Shortcuts",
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
    extras = ", with workouts" if args.workouts else ""
    extras += ", with circadian windows" if args.windows_file else ""
    print(f"Version {VERSION}, {content}{extras}")
    sync = build(
        args.url, args.name, skip=skip, workouts=args.workouts, windows_file=args.windows_file
    )
    for shortcut in (build_key(), sync):
        print(shortcut.save(folder))


if __name__ == "__main__":
    main()
