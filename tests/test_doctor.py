"""The doctor: what it may claim, and what it must leave open. All data is made up."""

import json
import zipfile
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from zoneinfo import ZoneInfo

import pytest
from starlette.testclient import TestClient

from health_sync import doctor
from health_sync.app import Settings, build_app
from health_sync.doctor import Finding, examine, main, report
from health_sync.shortcut import GROUPS, VERSION
from health_sync.store import MemoryStore

TZ = ZoneInfo("America/Fortaleza")
NOW = datetime(2026, 12, 17, 8, 0, tzinfo=TZ)
RUN = datetime(2026, 12, 17, 7, 0, tzinfo=TZ)  # when the Shortcut asked the server
URL, TOKEN = "https://private-host.example", "very-secret-token"
KINDS = [kind for group in GROUPS for kind in group]


def at(seconds: float) -> datetime:
    return RUN + timedelta(seconds=seconds)


def hit(end: float, *, path: str = "/ingest", status: int = 200, size: int = 90) -> dict[str, Any]:
    """A request that took 8 s, as the host logs it: in UTC, by the time it ended."""
    return {
        "timestamp": at(end).astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "method": "POST" if path == "/ingest" else "GET",
        "path": path,
        "http_status": status,
        "total_duration": 8000,
        "tx_bytes": size,
    }


ASKED = hit(0, path="/ingest/recent", size=3)  # "due"


def whole_run() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The server's status and the log after a run that sent every group, 10 s apart."""
    by_type = {
        kind: {"at": at(10 * number - 2).isoformat(), "samples": 3}
        for number, group in enumerate(GROUPS, 1)
        for kind in group
    }
    status = {
        "last_ingest_at": at(10 * len(GROUPS) - 2).isoformat(),
        "last_full_sync_at": at(10 * len(GROUPS) + 8).isoformat(),
        "shortcut_version": VERSION,
        "by_type": by_type,
    }
    return status, [ASKED, *(hit(10 * number) for number in range(1, len(GROUPS) + 2))]


def overview(status: dict[str, Any], **changes: Any) -> dict[str, Any]:
    covered = {"first": "2026-12-01", "last": "2026-12-17", "days": 17}
    return {
        "timezone": "America/Fortaleza",
        "today": "2026-12-17",
        "status": status,
        "coverage": {"steps": covered},
        "heartbeats": None,
        "no_data": [],
        "unknown_units": {},
        **changes,
    }


def answering(seen: dict[str, Any], **trends: dict[str, float]) -> doctor.Ask:
    def ask(tool: str, arguments: Mapping[str, Any]) -> Any:
        if tool == "get_health_overview":
            return seen
        assert tool == "get_trend"
        last = date.fromisoformat(arguments["end_date"])
        first = last - timedelta(days=arguments["days"] - 1)
        days = trends.get(arguments["metric"], {}).items()
        series = [{"date": d, "value": v} for d, v in days if f"{first}" <= d <= f"{last}"]
        return {"series": series}

    return ask


def save(path: Path, content: object) -> Path:
    path.write_text(json.dumps(content))
    return path


def look(
    tmp_path: Path, status: dict[str, Any], hits: list[dict[str, Any]], **options: Any
) -> dict[str, Finding]:
    log = {"since": at(-3600).isoformat(), "until": NOW.isoformat(), "requests": hits}
    options = {"skip": frozenset(), "requests": save(tmp_path / "log.json", log), **options}
    return by_item(examine(answering(overview(status)), now=NOW, **options))


def by_item(findings: list[Finding]) -> dict[str, Finding]:
    return {finding.item: finding for finding in findings}


def groups(found: dict[str, Finding]) -> list[str]:
    return [finding.state for item, finding in found.items() if item.startswith("Grupo")]


# ---- versions and times -------------------------------------------------------------


def test_a_healthy_run_links_every_group_and_still_does_not_vouch_for_the_iphone(tmp_path) -> None:
    found = look(tmp_path, *whole_run())
    assert groups(found) == ["ok"] * len(GROUPS)
    for item in ("Última versão informada", "Último recebimento", "Última conclusão"):
        assert found[item].state == "ok", item
    assert found["Versão instalada no iPhone"].state == "inconclusivo"
    assert found["Paridade"].state == "inconclusivo"  # the server alone proves no number


def test_an_old_version_or_an_old_sync_asks_for_attention(tmp_path) -> None:
    status, hits = whole_run()
    old = status | {"shortcut_version": "1"}
    found = look(tmp_path, old, hits)
    assert found["Última versão informada"].state == "atenção"
    assert groups(found) == ["inconclusivo"] * len(GROUPS)  # its groups may be others
    late = by_item(examine(answering(overview(status)), now=NOW + timedelta(days=2)))
    assert late["Último recebimento"].state == late["Última conclusão"].state == "atenção"
    never = by_item(examine(answering(overview({})), now=NOW))
    assert never["Última conclusão"].evidence == "nunca"


# ---- groups --------------------------------------------------------------------------


def test_without_a_log_a_receipt_and_a_conclusion_prove_no_group() -> None:
    status, _ = whole_run()
    found = by_item(examine(answering(overview(status)), now=NOW, skip=frozenset()))
    assert found["Último recebimento"].state == found["Última conclusão"].state == "ok"
    assert groups(found) == ["inconclusivo"] * len(GROUPS)


def cut_after(sent: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """A run that stopped after `sent` groups. The others arrived the day before."""
    status, hits = whole_run()
    for group in GROUPS[sent:]:
        for kind in group:
            status["by_type"][kind] = {"at": at(-90000).isoformat(), "samples": 3}
    status["last_ingest_at"] = at(10 * sent - 2).isoformat()
    status["last_full_sync_at"] = at(-89000).isoformat()
    return status, hits[: sent + 1]


def test_a_group_that_never_came_is_told_from_one_that_was_not_recorded(tmp_path) -> None:
    status, hits = cut_after(2)
    found = look(tmp_path, status, hits)
    assert groups(found) == ["ok"] * 2 + ["atenção"] * 4
    assert "nenhum envio" in found["Grupo 3"].evidence
    assert found["Última conclusão"].state == "atenção"
    # Seconds after its last upload, the run may still be going on.
    log = {"since": at(-3600).isoformat(), "until": at(80).isoformat(), "requests": hits}
    soon = look(tmp_path, status, hits, requests=save(tmp_path / "soon.json", log))
    assert groups(soon) == ["ok"] * 2 + ["inconclusivo"] * 4

    status, hits = whole_run()
    for kind in GROUPS[2]:
        status["by_type"][kind] = {"at": at(-90000).isoformat(), "samples": 3}
    hits[3]["http_status"] = 500
    found = look(tmp_path, status, hits)
    assert groups(found) == ["ok", "ok", "atenção", "ok", "ok", "ok"]
    assert "não registrou" in found["Grupo 3"].evidence

    # One failed upload and four groups missing: which of them was it?
    status, hits = cut_after(2)
    found = look(tmp_path, status, [*hits, hit(30, status=500)])
    assert groups(found) == ["ok"] * 2 + ["inconclusivo"] * 4


def test_a_type_left_out_is_only_a_fault_if_the_list_is_known(tmp_path) -> None:
    status, hits = whole_run()
    del status["by_type"]["vo2max"]
    assert look(tmp_path, status, hits)["Grupo 2"].state == "atenção"
    assert look(tmp_path, status, hits, skip=None)["Grupo 2"].state == "inconclusivo"
    assert look(tmp_path, status, hits, skip=frozenset({"vo2max"}))["Grupo 2"].state == "ok"


def test_a_group_is_reused_only_if_the_server_said_so(tmp_path) -> None:
    status, hits = whole_run()
    for kind in (*GROUPS[0], *GROUPS[1]):
        status["by_type"][kind] = {"at": at(-1800).isoformat(), "samples": 3}
    later = hits[3:]
    told = hit(0, path="/ingest/recent", size=len("due [1] [2]"))
    found = look(tmp_path, status, [told, *later])
    assert groups(found) == ["ok"] * len(GROUPS)
    assert "reaproveitado" in found["Grupo 1"].evidence
    # It named one group, and two could be it.
    one = hit(0, path="/ingest/recent", size=len("due [1]"))
    assert groups(look(tmp_path, status, [one, *later]))[:2] == ["inconclusivo"] * 2
    # It named none, so they should have come.
    assert groups(look(tmp_path, status, [ASKED, *later]))[:2] == ["atenção"] * 2


@pytest.mark.parametrize(
    "spoil",
    [
        lambda status, hits: hits[:0],
        lambda status, hits: [hits[0], *hits[1:], hit(65), hit(66)],  # two runs at once
        lambda status, hits: [hit(0, path="/ingest/recent", size=6)],  # only "recent"
    ],
)
def test_a_run_that_cannot_be_told_apart_proves_nothing(tmp_path, spoil: Callable) -> None:
    status, hits = whole_run()
    assert groups(look(tmp_path, status, spoil(status, hits))) == ["inconclusivo"] * len(GROUPS)


def test_the_log_must_cover_the_last_upload(tmp_path) -> None:
    status, hits = whole_run()
    for since, until in ((at(-3600), at(30)), (at(-2), NOW)):
        log = {"since": since.isoformat(), "until": until.isoformat(), "requests": hits}
        found = look(tmp_path, status, hits, requests=save(tmp_path / "short.json", log))
        assert groups(found) == ["inconclusivo"] * len(GROUPS)


def test_the_importer_is_not_taken_for_the_iphone(tmp_path) -> None:
    status, hits = whole_run()
    importer = hit(900) | {"client_ua": "Python-urllib/3.12"}
    for kind in GROUPS[3]:
        status["by_type"][kind] = {"at": at(895).isoformat(), "samples": 900}
    status["last_ingest_at"] = at(895).isoformat()
    found = look(tmp_path, status, [*hits, importer])
    assert groups(found) == ["ok", "ok", "ok", "inconclusivo", "ok", "ok"]
    assert found["Última conclusão"].state == "inconclusivo"


def test_a_reopening_and_the_run_before_do_not_confuse_the_last_one(tmp_path) -> None:
    status, hits = whole_run()
    before = [hit(-3000 + 10 * n) for n in range(7)]
    reopened = hit(400, path="/ingest/recent", size=6)
    assert groups(look(tmp_path, status, [*before, *hits, reopened])) == ["ok"] * len(GROUPS)
    # By hand, the Shortcut may not ask first: the pause before it marks where it begins.
    assert groups(look(tmp_path, status, [*before, *hits[1:]])) == ["ok"] * len(GROUPS)


def test_types_without_data_and_unknown_units() -> None:
    seen = overview({}, no_data=["vo2max", "daylight_min"], unknown_units={"weight": ["st"]})
    found = by_item(examine(answering(seen), now=NOW, skip=frozenset()))
    assert found["Tipos sem dado"].evidence == "vo2max"  # the Shortcut does not send daylight
    assert found["Unidades desconhecidas"].state == "atenção"
    known = by_item(examine(answering(seen), now=NOW, skip=frozenset({"vo2max"})))
    assert known["Tipos sem dado"].state == "ok"
    assert by_item(examine(answering(seen), now=NOW))["Tipos sem dado"].state == "inconclusivo"


# ---- parity --------------------------------------------------------------------------


def reference(**days: dict[str, float]) -> dict[str, Any]:
    types = {
        kind: {"first": "2026-12-10", "last": "2026-12-12", "days": values}
        for kind, values in days.items()
    }
    return {
        "source": "app Saúde",
        "collected_at": "2026-12-13T09:00:00-03:00",
        "timezone": "America/Fortaleza",
        "types": types,
    }


def parity(tmp_path: Path, truth: object, seen: dict | None = None, **trends) -> dict[str, Finding]:
    path = save(tmp_path / "reference.json", truth)
    ask = answering(seen or overview({}), **trends)
    return by_item(examine(ask, now=NOW, reference=path))


def test_parity_only_speaks_for_the_days_the_reference_covers(tmp_path) -> None:
    covered = {"last": "2026-12-12"}
    seen = overview({}, coverage={"steps": covered, "weight": covered, "workouts": covered})
    found = parity(
        tmp_path,
        reference(steps={"2026-12-10": 1000, "2026-12-11": 2000}),
        seen,
        steps={"2026-12-09": 5, "2026-12-10": 1020, "2026-12-11": 2000, "2026-12-13": 7},
    )
    assert found["Paridade: steps"].state == "ok"
    assert "2 dia(s) iguais de 2026-12-10 a 2026-12-12" in found["Paridade: steps"].evidence
    assert found["Paridade: weight"].state == "inconclusivo"  # on the server, not in the proof
    assert found["Paridade: treinos e batimentos"].state == "inconclusivo"


@pytest.mark.parametrize(
    ("server", "problem"),
    [
        ({"2026-12-10": 1021, "2026-12-11": 2000}, "1 dia(s) fora da tolerância"),
        ({"2026-12-10": 1000}, "1 dia(s) a menos"),
        ({"2026-12-10": 1000, "2026-12-11": 2000, "2026-12-12": 1}, "1 dia(s) a mais"),
        ({}, "2 dia(s) a menos"),
    ],
)
def test_a_deviation_either_way_asks_for_attention(tmp_path, server, problem) -> None:
    truth = reference(steps={"2026-12-10": 1000, "2026-12-11": 2000})
    finding = parity(tmp_path, truth, steps=server)["Paridade: steps"]
    assert (finding.state, problem in finding.evidence) == ("atenção", True)


def test_nothing_on_both_sides_is_not_a_match(tmp_path) -> None:
    assert parity(tmp_path, reference(steps={}))["Paridade: steps"].state == "inconclusivo"


@pytest.mark.parametrize(
    ("kind", "value", "expected", "same"),
    [
        ("steps", 10, 0, True),
        ("steps", 10.1, 0, False),
        ("heart_rate", 102, 100, True),
        ("flights", 101, 100, True),
        ("flights", 102, 100, False),
        ("stand_hours", 11, 12, False),
        ("sleep", 7.5, 7.5833, True),
        ("sleep", 7.4, 7.5, False),
        ("weight", 70.1, 70.14, True),
        ("weight", 70.1, 70.2, False),
        ("wrist_temp", 35.0, 35.8, False),
    ],
)
def test_tolerances(kind: str, value: float, expected: float, same: bool) -> None:
    assert doctor.close(kind, value, expected) is same


@pytest.mark.parametrize(
    "broken",
    [
        {"source": " "},
        {"collected_at": "2026-12-13T09:00:00"},
        {"collected_at": "2026-12-12T23:00:00-03:00"},  # its last day was not over
        {"timezone": "America/Sao_Paulo"},
        {"timezone": "../secret"},
        {"types": {"steps": {"days": {"2026-12-10": 1}}}},
        {"types": {"nope": {"first": "2026-12-10", "last": "2026-12-10", "days": {}}}},
    ],
)
def test_a_reference_that_cannot_be_trusted_proves_nothing(tmp_path, broken) -> None:
    found = parity(tmp_path, reference(steps={"2026-12-10": 1}) | broken, steps={"2026-12-10": 1})
    assert found["Paridade"].state == "inconclusivo"
    assert not [item for item in found if item.startswith("Paridade:")]


def export_file(path: Path) -> Path:
    from test_apple_export import document, ecg, record

    records = [
        record("steps", "14 08:00:00", "500", "count", "14 08:10:00"),
        record("steps", "19 08:00:00", "700", "count", "19 08:10:00"),
        record("steps", "20 08:00:00", "50", "count", "20 08:10:00"),  # the day of the export
    ]
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("apple_health_export/export.xml", document(*records).getvalue())
        archive.writestr("apple_health_export/electrocardiograms/ecg_2026-12-14.csv", ecg(14))
    return path


def test_an_export_proves_the_days_before_it(tmp_path) -> None:
    path = export_file(tmp_path / "export.zip")
    server = {"2026-12-14": 500, "2026-12-19": 700, "2026-12-20": 900}
    ask = answering(overview({}), steps=server, ecg={"2026-12-14": 1})
    found = by_item(examine(ask, now=NOW, export=path))
    assert found["Paridade: steps"].state == "ok"
    assert found["Paridade: ecg"].state == "ok"
    assert "pela mesma regra do servidor" in found["Paridade: steps"].evidence
    assert found["Paridade: weight"].state == "inconclusivo"
    short = by_item(examine(answering(overview({}), steps=server), now=NOW, export=path, window=2))
    assert "1 dia(s) iguais de 2026-12-18" in short["Paridade: steps"].evidence
    bad = by_item(examine(answering(overview({})), now=NOW, export=tmp_path / "no.zip"))
    assert bad["Paridade"].state == "inconclusivo"


def test_an_export_this_code_refuses_is_not_blamed_on_the_server(tmp_path, monkeypatch) -> None:
    path = export_file(tmp_path / "export.zip")
    monkeypatch.setattr(doctor, "bodies", lambda export: [("steps", '{"samples": "1234"}')])
    found = by_item(examine(answering(overview({})), now=NOW, export=path))["Paridade"]
    assert found.state == "inconclusivo"
    assert "a exportação" in found.evidence
    assert "1234" not in found.evidence


# ---- the command, against the real server -------------------------------------------


@pytest.fixture
def store() -> MemoryStore:
    return MemoryStore()


@pytest.fixture
def requests(store: MemoryStore, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    """Sends what urllib would send to a real server in memory, and keeps each request."""
    sent: list[Any] = []
    app = build_app(Settings(ingest_token="i", mcp_token=TOKEN), store)
    with TestClient(app) as client:
        sample = {
            "type": "steps",
            "start": "2026-12-10T08:00:00-03:00",
            "end": "2026-12-10T08:05:00-03:00",
            "value": "1234",
        }
        body = {"samples": [sample], "sync_finished": "true", "shortcut_version": VERSION}
        client.post("/ingest", json=body, headers={"Authorization": "Bearer i"})

        def urlopen(request: Any, timeout: float) -> BytesIO:
            sent.append(request)
            headers = request.headers | request.unredirected_hdrs
            path = request.full_url.removeprefix(URL)
            answer = client.request(
                request.get_method(), path, content=request.data, headers=headers
            )
            if answer.status_code != 200:
                raise HTTPError(request.full_url, answer.status_code, answer.text, {}, None)
            return BytesIO(answer.content)

        monkeypatch.setattr(doctor, "urlopen", urlopen)
        monkeypatch.setattr(doctor, "SKIP_FILE", Path("/nonexistent"))
        monkeypatch.setenv("MCP_TOKEN", TOKEN)
        yield sent


def run(capsys: pytest.CaptureFixture[str], *arguments: str) -> tuple[int, str]:
    with pytest.raises(SystemExit) as stopped:
        main(["doctor", "--url", URL, *arguments])
    out, err = capsys.readouterr()
    return int(stopped.value.code or 0), out + err


def test_the_command_reads_and_changes_nothing(tmp_path, store, requests, capsys) -> None:
    before = dict(store.objects)
    truth = save(tmp_path / "reference.json", reference(steps={"2026-12-10": 1234}))
    code, text = run(capsys, "--reference", str(truth))
    assert code == 0, text
    assert "[ok] Paridade: steps" in text
    assert store.objects == before
    assert {request.full_url for request in requests} == {f"{URL}/mcp"}
    called = [json.loads(request.data) for request in requests]
    assert {call["method"] for call in called} == {"tools/call"}
    assert {call["params"]["name"] for call in called} == doctor.TOOLS
    with pytest.raises(ValueError, match="does not call"):
        doctor.mcp_client(URL, TOKEN)("get_samples", {})


def test_a_deviation_ends_with_1_and_no_private_text(tmp_path, requests, capsys) -> None:
    truth = save(tmp_path / "reference.json", reference(steps={"2026-12-10": 4321}))
    code, text = run(capsys, "--reference", str(truth))
    assert code == 1, text
    assert text.startswith("Privado")
    for private in (TOKEN, "private-host", "1234", "4321", str(tmp_path)):
        assert private not in text, private


@pytest.mark.parametrize(
    "failure",
    [
        HTTPError(f"{URL}/mcp", 401, TOKEN, {}, None),  # type: ignore[arg-type]
        HTTPError(f"{URL}/mcp", 502, "1234", {}, None),  # type: ignore[arg-type]
        URLError(f"{URL} {TOKEN}"),
        TimeoutError(URL),
        b"<html>1234</html>",
        b'{"result": {"isError": true, "content": "1234"}}',
        b'{"result": {"structuredContent": {"steps": 1234}}}',
        b"[]",
    ],
)
def test_without_access_it_says_so_and_nothing_else(requests, monkeypatch, capsys, failure) -> None:
    def urlopen(request: Any, timeout: float) -> BytesIO:
        if isinstance(failure, bytes):
            return BytesIO(failure)
        raise failure

    monkeypatch.setattr(doctor, "urlopen", urlopen)
    code, text = run(capsys)
    assert code == 2
    assert "[inconclusivo] Acesso ao servidor" in text
    assert "Grupo" not in text
    for private in (TOKEN, "private-host", "1234", "Traceback"):
        assert private not in text, private


def test_it_needs_a_token_and_encryption(monkeypatch, capsys) -> None:
    monkeypatch.delenv("MCP_TOKEN", raising=False)
    assert run(capsys)[0] == 2
    monkeypatch.setenv("MCP_TOKEN", TOKEN)
    with pytest.raises(SystemExit):
        main(["doctor", "--url", "http://private-host.example"])
    assert TOKEN not in capsys.readouterr().err


def test_a_broken_log_is_one_line_and_not_the_end(tmp_path) -> None:
    status, _ = whole_run()
    found = look(tmp_path, status, [{"path": "/ingest"}])
    assert found["Registro de requisições"].state == "inconclusivo"
    assert groups(found) == ["inconclusivo"] * len(GROUPS)


def test_saved_answers_stand_in_for_the_server(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("MCP_TOKEN", raising=False)
    monkeypatch.setattr(doctor, "SKIP_FILE", Path("/nonexistent"))
    series = [{"date": f"2026-12-{day}", "value": 100} for day in ("09", "10", "11")]
    asked = {"metric": "steps", "days": 30, "end_date": "2026-12-12"}
    weights = {"metric": "weight", "days": 2, "end_date": "2026-12-12"}  # shorter than needed
    answers = [
        {"tool": "get_health_overview", "arguments": {}, "answer": overview(whole_run()[0])},
        {"tool": "get_trend", "arguments": weights, "answer": {"series": []}},
        {"tool": "get_trend", "arguments": asked, "answer": {"series": series}},
    ]
    days = {"2026-12-10": 100, "2026-12-11": 100}
    truth = save(tmp_path / "reference.json", reference(steps=days, weight={"2026-12-10": 70}))
    with pytest.raises(SystemExit) as stopped:
        path = save(tmp_path / "answers.json", answers)
        main(["doctor", "--answers", str(path), "--reference", str(truth)])
    text = capsys.readouterr().out
    assert stopped.value.code != 2
    assert "[inconclusivo] Acesso ao servidor: respostas salvas" in text
    assert "[ok] Paridade: steps: 2 dia(s)" in text
    assert "[inconclusivo] Paridade: weight: falta uma resposta salva" in text
    with pytest.raises(SystemExit):
        main(["doctor", "--answers", str(save(tmp_path / "bad.json", {"a": 1}))])


def test_the_report_counts_the_states() -> None:
    text = report([Finding("A", "ok", "x"), Finding("B", "atenção", "y", "z")])
    assert text.splitlines()[-1] == "1 ok, 1 atenção, 0 inconclusivo"
    assert "    próximo passo: z" in text


@pytest.mark.parametrize(("hours", "state"), [(24, "ok"), (25, "atenção")])
def test_an_old_circadian_forecast_needs_attention(hours: int, state: str) -> None:
    last = (NOW - timedelta(hours=hours)).isoformat()
    seen = overview({}, circadian_forecasts={"last_forecast_at": last, "stale": hours > 24})
    (found,) = [
        x for x in examine(answering(seen), now=NOW) if x.item == "Última previsão circadiana"
    ]
    assert found.state == state


def test_without_circadian_forecasts_the_doctor_says_nothing_of_them() -> None:
    items = {x.item for x in examine(answering(overview({})), now=NOW)}
    assert "Última previsão circadiana" not in items
