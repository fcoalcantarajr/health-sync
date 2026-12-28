"""Say whether the sync is healthy, and what is not proven. It only reads.

    MCP_TOKEN=... uv run health-sync doctor --url https://host

Each line is one question with a state, the least evidence that supports it and what to do.
"Inconclusive" is a real answer: the server alone cannot prove what is installed on the
iPhone, which upload brought which group, or that a number is the Health app's. The last two
take proof from outside: the server's request log, and a reference made from the Health app.

The only request it makes is a call to one of the read-only MCP tools in `TOOLS`. It never
prints a token, an address, an answer of the server or a health value. See docs/doctor.md.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import subprocess
import zipfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, get_args
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from health_sync.apple_export import (
    IDENTIFIERS,
    Export,
    bodies,
    open_xml,
    service_address,
    top_elements,
)
from health_sync.metrics import METRICS, MetricKey
from health_sync.models import IngestPayload
from health_sync.service import FORECAST_STALE, MAX_RANGE_DAYS, HealthService
from health_sync.shortcut import GROUPS, RECENT_MINUTES, SKIP_FILE, VERSION, read_skips
from health_sync.store import MemoryStore

State = Literal["ok", "atenção", "inconclusivo"]
Ask = Callable[[str, Mapping[str, Any]], Any]  # a tool's name and arguments, to its answer
TOOLS = frozenset({"get_health_overview", "get_trend"})

STALE = timedelta(hours=24)  # a sync runs many times a day, so a day without one is a fault
RUN_GAP = timedelta(minutes=10)  # no upload takes this long, so a longer pause splits two runs
CLOCK_SLACK = timedelta(seconds=1)  # between the proxy that logs a request and the service

# How far a day may be from the Health app: 2% or the floor, whichever is larger.
SHARE = 0.02
FLOORS = {
    "steps": 10.0,
    "distance": 0.1,
    "active_energy": 5.0,
    "basal_energy": 5.0,
    "exercise_min": 1.0,
    "stand_min": 1.0,
    "daylight_min": 1.0,
    "mindful_min": 1.0,
    "heart_rate": 1.0,
    "resting_hr": 1.0,
    "walking_hr": 1.0,
    "hrv": 1.0,
    "env_audio": 1.0,
    "headphone_audio": 1.0,
    "sound_reduction": 1.0,
    "step_length": 1.0,
    "oxygen": 1.0,
    "body_fat": 1.0,
    "walking_steadiness": 1.0,
    "walking_asymmetry": 1.0,
    "double_support": 1.0,
}
OTHER_FLOOR = 0.1
# These take no percentage. The rare ones must be equal, but for the digits a tool shows.
EXACT = {
    "flights": 1.0,
    "stand_hours": 0.0,
    "noise_events": 0.0,
    "high_hr_events": 0.0,
    "hypertension_events": 0.0,
    "ecg": 0.0,
    "sleep": 5 / 60,  # the trend of sleep is in hours
    "weight": 0.05,
    "vo2max": 0.05,
    "six_minute_walk": 0.5,
}
ROUNDING = 0.0051  # sleep comes in hundredths of an hour


@dataclass(frozen=True)
class Finding:
    item: str
    state: State
    evidence: str
    action: str = ""


class NoAccess(Exception):
    """The server could not be read. The text is safe to show."""


class BadFile(Exception):
    """A file given as proof cannot be used. The text is safe to show."""


# ---- reading the server -------------------------------------------------------------


def mcp_client(url: str, token: str) -> Ask:
    """Calls the read-only tools over MCP."""

    def ask(tool: str, arguments: Mapping[str, Any]) -> Any:
        if tool not in TOOLS:
            raise ValueError(f"the doctor does not call {tool}")
        call = {"name": tool, "arguments": dict(arguments)}
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        request = Request(f"{url}/mcp", json.dumps(body).encode(), headers)
        # Unlike the other headers, it does not follow a redirect to who knows where.
        request.add_unredirected_header("Authorization", f"Bearer {token}")
        try:
            with urlopen(request, timeout=120) as answer:
                result = json.load(answer)["result"]
                if result.get("isError"):
                    raise NoAccess(f"a ferramenta {tool} respondeu com erro")
                return result["structuredContent"]
        # `from None`: the cause may quote the address or the answer.
        except HTTPError as error:
            why = "token recusado" if error.code in (401, 403) else "erro do servidor"
            raise NoAccess(f"{why} (HTTP {error.code})") from None
        except (URLError, TimeoutError, ConnectionError):
            raise NoAccess("o servidor não respondeu") from None
        except (ValueError, KeyError, TypeError, AttributeError):
            raise NoAccess("a resposta não é a do health-sync") from None

    return ask


def _moment(text: object) -> datetime:
    """A time with its offset. Without one, two clocks could not be compared."""
    moment = datetime.fromisoformat(text) if isinstance(text, str) else None
    if moment is None or moment.tzinfo is None:
        raise ValueError("a time needs an offset")
    return moment


def _load(path: Path) -> Any:
    try:
        return json.loads(path.expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise BadFile("não deu para ler o arquivo como JSON") from None


def saved_answers(path: Path) -> Ask:
    """Answers kept from the tools, for whoever reads the server through another client."""
    saved = _load(path)
    try:
        answers = [(x["tool"], x["arguments"], x["answer"]) for x in saved]
    except (KeyError, TypeError):
        raise BadFile("as respostas salvas não estão no formato esperado") from None

    def days(arguments: Mapping[str, Any]) -> tuple[date, date]:
        last = date.fromisoformat(arguments["end_date"])
        return last - timedelta(days=arguments["days"] - 1), last

    def ask(tool: str, arguments: Mapping[str, Any]) -> Any:
        for name, given, answer in answers:
            if name != tool:
                continue
            if tool != "get_trend":
                return answer
            if given["metric"] != arguments["metric"] or given.get("stat", "value") != "value":
                continue
            (low, high), (first, last) = days(given), days(arguments)
            if low <= first and last <= high:
                rows = [x for x in answer["series"] if f"{first}" <= x["date"] <= f"{last}"]
                return {"series": rows}
        raise NoAccess(f"falta uma resposta salva de {tool} que cubra o período")

    return ask


# ---- versions, receipts and groups --------------------------------------------------


def _ago(moment: datetime, now: datetime) -> str:
    minutes = round((now - moment).total_seconds() / 60)
    if minutes < 120:
        return f"há {minutes} min"
    return f"há {minutes // 60} h" if minutes < 48 * 60 else f"há {minutes // 1440} dias"


def check_versions(status: Mapping[str, Any]) -> Iterator[Finding]:
    reported = status.get("shortcut_version")
    item = "Última versão informada"
    if not reported:
        yield Finding(item, "inconclusivo", "nenhum envio informou a versão", "rode o atalho")
    elif reported == VERSION:
        yield Finding(item, "ok", f"{reported}, a mesma deste gerador")
    else:
        yield Finding(
            item,
            "atenção",
            f"{reported}; este gerador é o {VERSION}",
            "confira a versão no iPhone e importe o atalho de novo se for a antiga",
        )
    yield Finding(
        "Versão instalada no iPhone",
        "inconclusivo",
        "o servidor só sabe a versão do último envio concluído",
        "veja a versão no comentário que abre o atalho, no iPhone",
    )


def check_times(status: Mapping[str, Any], now: datetime) -> Iterator[Finding]:
    received, finished = (
        _moment(status[key]) if status.get(key) else None
        for key in ("last_ingest_at", "last_full_sync_at")
    )
    for item, moment in (("Último recebimento", received), ("Última conclusão", finished)):
        if moment is None:
            yield Finding(item, "atenção", "nunca", "rode o atalho com o iPhone desbloqueado")
            continue
        when = f"{moment.astimezone(now.tzinfo):%d/%m %H:%M}, {_ago(moment, now)}"
        if now - moment > STALE:
            yield Finding(item, "atenção", when, "rode o atalho com o iPhone desbloqueado")
        elif moment is finished and received and received > finished:
            yield Finding(
                item,
                "inconclusivo",
                f"{when}; depois dela chegaram dados sem conclusão",
                "se não há envio em andamento, o último parou no meio: rode o atalho",
            )
        else:
            yield Finding(item, "ok", when)


@dataclass(frozen=True)
class Hit:
    """One request to /ingest or /ingest/recent, as the proxy logged it."""

    start: datetime
    end: datetime
    upload: bool
    status: int
    size: int  # bytes of the answer

    def covers(self, moment: datetime) -> bool:
        return self.start - CLOCK_SLACK <= moment <= self.end + CLOCK_SLACK

    @property
    def recent(self) -> bool:
        return not self.upload and self.size == len("recent")

    @property
    def reused(self) -> int:
        """How many groups it told the Shortcut to skip: each one adds ` [n]` to `due`."""
        return 0 if self.upload or self.recent else max(0, self.size - len("due")) // len(" [1]")


@dataclass(frozen=True)
class RequestLog:
    since: datetime
    until: datetime
    hits: tuple[Hit, ...]


def read_requests(path: Path) -> RequestLog:
    """The requests, exported from the host's log: see docs/doctor.md for the format."""
    data = _load(path)
    hits = []
    try:
        for row in data["requests"]:
            if row["path"] not in ("/ingest", "/ingest/recent"):
                continue
            if str(row.get("client_ua", "")).startswith("Python"):
                continue  # the importer of exports, not the iPhone
            end = _moment(row["timestamp"])
            start = end - timedelta(milliseconds=float(row["total_duration"]))
            upload = row["path"] == "/ingest"
            hits.append(Hit(start, end, upload, int(row["http_status"]), int(row["tx_bytes"])))
        hits.sort(key=lambda hit: hit.end)
        return RequestLog(_moment(data["since"]), _moment(data["until"]), tuple(hits))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise BadFile("o registro de requisições não está no formato esperado") from None


@dataclass(frozen=True)
class Run:
    """One time the Shortcut ran: the question that opened it, if any, and its uploads."""

    asked: Hit | None
    uploads: tuple[Hit, ...]
    closing: Hit | None

    @property
    def start(self) -> datetime:
        return (self.asked or self.uploads[0]).start


def last_run(log: RequestLog, finished: datetime | None) -> Run | None:
    """The newest run in the log, or None if the log cannot show where it begins."""

    def closes(hit: Hit) -> bool:
        return finished is not None and hit.status == 200 and hit.covers(finished)

    uploads: list[Hit] = []
    asked: Hit | None = None
    closing: Hit | None = None
    for hit in reversed(log.hits):
        if not uploads:
            if hit.upload:
                uploads.append(hit)
                closing = hit if closes(hit) else None
            continue
        if hit.recent or uploads[-1].start - hit.end > RUN_GAP:
            break
        if not hit.upload:
            asked = hit
            break
        if closes(hit) and closing is None:
            break  # it closed the run before this one
        uploads.append(hit)
    if not uploads or (asked is None and uploads[-1].start - log.since <= RUN_GAP):
        return None
    if closing:
        uploads.remove(closing)
    return Run(asked, tuple(reversed(uploads)), closing) if uploads else None


def check_groups(
    status: Mapping[str, Any], skip: frozenset[str] | None, log: RequestLog | None
) -> Iterator[Finding]:
    """One line for each group of types the Shortcut should have sent, or reused."""
    groups = {
        f"Grupo {number}": kinds
        for number, group in enumerate(GROUPS, 1)
        if (kinds := [kind for kind in group if kind not in (skip or ())])
    }

    def unproven(why: str, action: str) -> Iterator[Finding]:
        return (Finding(name, "inconclusivo", why, action) for name in groups)

    if status.get("shortcut_version") != VERSION:
        why = "a versão informada não é a deste gerador: os grupos esperados podem ser outros"
        yield from unproven(why, f"rode o doctor do commit dessa versão ou instale a {VERSION}")
        return
    if log is None:
        why = "sem o registro de requisições não dá para ligar o recebimento a uma execução"
        yield from unproven(why, "passe o registro com --requests")
        return
    finished = status.get("last_full_sync_at")
    run = last_run(log, _moment(finished) if finished else None)
    if run is None:
        why = "o registro não mostra uma execução inteira"
        yield from unproven(why, "exporte um período que comece antes do envio")
        return
    received = status.get("last_ingest_at")
    if run.start < log.since or (received and _moment(received) > log.until):
        why = "o registro não cobre o último envio inteiro"
        yield from unproven(why, "exporte um período maior, até agora")
        return
    by_type = status.get("by_type") or {}
    times = {
        name: {_moment(by_type[kind]["at"]) if kind in by_type else None for kind in kinds}
        for name, kinds in groups.items()
    }
    # One upload is one time on the server, so a group is proven by the one that holds it.
    found: dict[str, Hit] = {}
    for name, moments in times.items():
        moment = next(iter(moments))
        if len(moments) == 1 and moment is not None:
            holding = [hit for hit in run.uploads if hit.status == 200 and hit.covers(moment)]
            if len(holding) == 1:
                found[name] = holding[0]
    if len(set(found.values())) < len(found) or len(run.uploads) > len(groups):
        why = "há mais de uma leitura possível dos envios desta execução"
        yield from unproven(why, "repita com uma execução isolada, sem outro envio por perto")
        return
    window = timedelta(minutes=RECENT_MINUTES)
    reusable = {
        name
        for name, moments in times.items()
        if name not in found and all(at and run.start - window <= at < run.start for at in moments)
    }
    told = run.asked.reused if run.asked else 0
    missing = [name for name in groups if name not in found and name not in reusable]
    unclaimed = len(run.uploads) - len(found)
    for name, kinds in groups.items():
        if name in found:
            yield Finding(name, "ok", f"{len(kinds)} tipos recebidos nesta execução")
        elif name in reusable and told == len(reusable):
            yield Finding(name, "ok", "reaproveitado: chegou inteiro menos de uma hora antes")
        elif name in reusable and told:
            why = "pode ter sido reaproveitado, mas a resposta do servidor não fecha com a conta"
            yield Finding(name, "inconclusivo", why, "repita com uma execução isolada")
        elif any(at and at > run.uploads[-1].end + CLOCK_SLACK for at in times[name]):
            why = "outro envio atualizou tipos dele depois desta execução"
            yield Finding(name, "inconclusivo", why, "repita com uma execução isolada")
        elif run.closing is None and log.until - run.uploads[-1].end <= RUN_GAP:
            why = "ainda não chegou, e o envio pode estar em andamento"
            yield Finding(name, "inconclusivo", why, "exporte o registro de novo em 10 minutos")
        elif unclaimed == 0:
            why = "nenhum envio dele chegou ao servidor na última execução"
            yield Finding(name, "atenção", why, "rode o atalho com o iPhone desbloqueado")
        elif skip is None:
            why = "houve envio, mas nem todos os tipos esperados constam"
            yield Finding(name, "inconclusivo", why, "passe a lista de exclusões com --skip-file")
        elif unclaimed == len(missing) + len(reusable):
            why = "houve envio, mas o servidor não registrou todos os tipos dele"
            yield Finding(name, "atenção", why, "veja o status HTTP desse envio no registro")
        else:
            why = "houve envio sem registro, e não dá para dizer de qual grupo"
            yield Finding(name, "inconclusivo", why, "repita com uma execução isolada")


def check_forecasts(overview: Mapping[str, Any], now: datetime) -> Iterator[Finding]:
    """How old the newest circadian forecast is. Nothing without any: they are optional."""
    forecasts = overview.get("circadian_forecasts")
    if not forecasts:
        return
    moment = _moment(forecasts["last_forecast_at"])
    when = f"{moment.astimezone(now.tzinfo):%d/%m %H:%M}, {_ago(moment, now)}"
    if now - moment > FORECAST_STALE:
        action = "veja se a automação roda o atalho atual e se a coleta do outro app continua"
        yield Finding("Última previsão circadiana", "atenção", when, action)
    else:
        yield Finding("Última previsão circadiana", "ok", when)


def check_contents(overview: Mapping[str, Any], skip: frozenset[str] | None) -> Iterator[Finding]:
    """Types the Shortcut sends that the server does not have, or cannot read."""
    sent = {kind for group in GROUPS for kind in group} - (skip or frozenset())
    empty = sorted(sent & set(overview["no_data"]))
    if not empty:
        yield Finding("Tipos sem dado", "ok", "todo tipo do atalho tem algum dado")
    elif skip is None:
        why = f"{len(empty)} tipo(s) do atalho sem dado, e falta a lista de exclusões"
        yield Finding("Tipos sem dado", "inconclusivo", why, "passe a lista com --skip-file")
    else:
        yield Finding("Tipos sem dado", "atenção", ", ".join(empty), "confira a permissão no Saúde")
    unknown = sorted(overview["unknown_units"])
    if unknown:
        action = "ensine a unidade em metrics.py"
        yield Finding("Unidades desconhecidas", "atenção", ", ".join(unknown), action)
    else:
        yield Finding("Unidades desconhecidas", "ok", "nenhuma")


# ---- parity with the Health app ------------------------------------------------------


@dataclass(frozen=True)
class Covered:
    """The days of one type that the reference vouches for, whether or not they have data."""

    first: date
    last: date
    days: Mapping[date, float]


@dataclass(frozen=True)
class Reference:
    proves: str  # what a match means, said on every line it supports
    timezone: str
    kinds: Mapping[str, Covered]


def read_reference(path: Path) -> Reference:
    """Days copied from the Health app: see docs/doctor.md for the format."""
    data = _load(path)
    try:
        collected = _moment(data["collected_at"])
        zone = ZoneInfo(data["timezone"])
        if not str(data["source"]).strip():
            raise ValueError("no source")
        kinds = {}
        for kind, entry in data["types"].items():
            first, last = date.fromisoformat(entry["first"]), date.fromisoformat(entry["last"])
            days = {date.fromisoformat(day): float(x) for day, x in entry["days"].items()}
            # The day of the collection was not over, so it proves nothing.
            over = last < collected.astimezone(zone).date()
            if kind not in METRICS or not over or any(not first <= day <= last for day in days):
                raise ValueError("bad coverage")
            kinds[kind] = Covered(first, last, days)
    except (KeyError, TypeError, ValueError, AttributeError, OSError):
        why = "a referência precisa de origem, coleta, fuso e cobertura de cada tipo"
        raise BadFile(why) from None
    return Reference("referência do app Saúde", str(zone), kinds)


def read_export(path: Path, timezone: str, window: int) -> Reference:
    """The last days of an export, by this code. It proves the data, not the rules."""
    zone = ZoneInfo(timezone)
    try:
        with zipfile.ZipFile(path.expanduser()) as archive:
            with open_xml(archive) as xml:
                tags = (x for x in top_elements(xml) if x.tag == "ExportDate")
                text = next(tags).get("value", "")
            exported = datetime.strptime(text, "%Y-%m-%d %H:%M:%S %z").astimezone(zone).date()
            # The day of the export was not over in it, so the day before is the last one.
            last, first = exported - timedelta(days=1), exported - timedelta(days=window)
            # A night or a walk of the first day may have begun the day before.
            export = Export(zone, since=first - timedelta(days=2), until=last, types=IDENTIFIERS)
            with open_xml(archive) as xml:
                export.read(xml)
            export.read_ecgs(archive)
    except (OSError, ValueError, StopIteration, zipfile.BadZipFile, ElementTree.ParseError):
        raise BadFile("não deu para ler a exportação") from None

    async def load() -> dict[str, Covered]:
        service = HealthService(MemoryStore(), zone)
        for _, body in bodies(export):
            await service.ingest(IngestPayload.model_validate_json(body))
        kinds = {}
        # The export has every type, so one without samples had none.
        for kind in IDENTIFIERS:
            trend = await service.trend(_key(kind), last, window)
            days = {date.fromisoformat(x["date"]): x["value"] for x in trend["series"]}
            kinds[kind] = Covered(first, last, days)
        return kinds

    try:
        kinds = asyncio.run(load())
    except ValueError:  # pydantic's too: the fault is in the file, not in the server's answer
        raise BadFile("a exportação tem dados que este código não aceita") from None
    return Reference("exportação, pela mesma regra do servidor", timezone, kinds)


def _key(kind: str) -> MetricKey:
    return next(key for key in get_args(MetricKey) if key == kind)


def close(kind: str, value: float, expected: float) -> bool:
    if kind in EXACT:
        allowed = EXACT[kind] + (ROUNDING if kind == "sleep" else 0)
    else:
        allowed = max(SHARE * abs(expected), FLOORS.get(kind, OTHER_FLOOR))
    return abs(value - expected) <= allowed + 1e-9


def check_parity(
    ask: Ask, overview: Mapping[str, Any], reference: Reference, window: int
) -> Iterator[Finding]:
    """Each type the server or the reference has, over the days that both can speak for."""
    if reference.timezone != overview["timezone"]:
        why = "a referência está em outro fuso, e os dias não são os mesmos"
        yield Finding("Paridade", "inconclusivo", why, "refaça a referência no fuso do servidor")
        return
    coverage = overview["coverage"]
    for kind in METRICS:
        covered = reference.kinds.get(kind)
        if covered is None:
            if kind in coverage:
                why = "o servidor tem dados, mas a referência não traz este tipo"
                yield Finding(f"Paridade: {kind}", "inconclusivo", why, "complete a referência")
            continue
        length = min(window, MAX_RANGE_DAYS, (covered.last - covered.first).days + 1)
        first = covered.last - timedelta(days=length - 1)
        asked = {"metric": kind, "end_date": covered.last.isoformat(), "days": length}
        try:
            series = ask("get_trend", asked)["series"]
        except NoAccess as error:
            yield Finding(f"Paridade: {kind}", "inconclusivo", str(error), "repita a leitura")
            continue
        theirs = {date.fromisoformat(x["date"]): float(x["value"]) for x in series}
        ours = {day: value for day, value in covered.days.items() if day >= first}
        yield _compared(kind, ours, theirs, f"de {first} a {covered.last}; {reference.proves}")
    beyond = [name for name in ("workouts",) if name in coverage]
    if beyond or overview.get("heartbeats"):
        why = "o doctor não compara treinos nem batimentos"
        yield Finding("Paridade: treinos e batimentos", "inconclusivo", why, "confira à parte")


def _compared(
    kind: str, expected: Mapping[date, float], found: Mapping[date, float], period: str
) -> Finding:
    item = f"Paridade: {kind}"
    if not expected and not found:
        why = f"nenhum dado dos dois lados {period}"
        return Finding(item, "inconclusivo", why, "compare um período com dado, com --days")
    both = expected.keys() & found.keys()
    problems = {
        "fora da tolerância": sum(not close(kind, found[day], expected[day]) for day in both),
        "a menos": len(expected.keys() - found.keys()),
        "a mais": len(found.keys() - expected.keys()),
    }
    if any(problems.values()):
        counts = ", ".join(f"{n} dia(s) {name}" for name, n in problems.items() if n)
        return Finding(item, "atenção", f"{counts}, {period}", "compare esses dias no app Saúde")
    return Finding(item, "ok", f"{len(both)} dia(s) iguais {period}")


# ---- command line -------------------------------------------------------------------


def examine(
    ask: Ask,
    *,
    now: datetime | None = None,
    skip: frozenset[str] | None = None,
    requests: Path | None = None,
    reference: Path | None = None,
    export: Path | None = None,
    window: int = 30,
    saved: bool = False,
) -> list[Finding]:
    """Everything the doctor can say with what it was given."""
    try:
        overview = ask("get_health_overview", {})
        zone = ZoneInfo(overview["timezone"])
        status = overview["status"] or {}
        access = Finding("Acesso ao servidor", "ok", "respondeu pelo MCP, só leitura")
        if saved:
            why = "respostas salvas: valem para a hora em que foram lidas"
            access = Finding("Acesso ao servidor", "inconclusivo", why, "use --url para a de agora")
        findings = [access]
        findings += check_versions(status)
        moment = (now or datetime.now(zone)).astimezone(zone)
        findings += check_times(status, moment)
        findings += check_forecasts(overview, moment)
        contents = list(check_contents(overview, skip))
    except NoAccess as error:
        action = "confira o endereço, MCP_TOKEN e a rede; nada mais foi verificado"
        return [Finding("Acesso ao servidor", "inconclusivo", str(error), action)]
    except (KeyError, TypeError, ValueError, AttributeError):
        why = "a resposta não é a do health-sync"
        return [Finding("Acesso ao servidor", "inconclusivo", why, "confira o endereço")]
    log = None
    if requests:
        try:
            log = read_requests(requests)
        except BadFile as error:
            findings.append(Finding("Registro de requisições", "inconclusivo", str(error)))
    findings += check_groups(status, skip, log)
    findings += contents
    if reference is None and export is None:
        why = "o servidor sozinho não prova que os números são os do app Saúde"
        action = "passe --export ou --reference"
        return [*findings, Finding("Paridade", "inconclusivo", why, action)]
    try:
        truth = (
            read_reference(reference)
            if reference
            else read_export(export or Path(), str(zone), window)
        )
        findings += check_parity(ask, overview, truth, window)
    except (BadFile, NoAccess) as error:
        findings.append(Finding("Paridade", "inconclusivo", str(error)))
    except (KeyError, TypeError, ValueError):
        findings.append(Finding("Paridade", "inconclusivo", "resposta inesperada do servidor"))
    return findings


def report(findings: Sequence[Finding]) -> str:
    lines = ["Privado: fala da sua saúde. Não publique."]
    for finding in findings:
        lines.append(f"[{finding.state}] {finding.item}: {finding.evidence}")
        if finding.action:
            lines.append(f"    próximo passo: {finding.action}")
    counts = (f"{sum(f.state == state for f in findings)} {state}" for state in get_args(State))
    return "\n".join([*lines, ", ".join(counts)])


def _days(text: str) -> int:
    days = int(text)
    if not 1 <= days <= MAX_RANGE_DAYS:
        raise argparse.ArgumentTypeError(f"must be from 1 to {MAX_RANGE_DAYS}")
    return days


def secret_address_works(url: str) -> int:
    """How many tools the secret address lists, with no header, as ChatGPT will ask."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    try:
        with urlopen(Request(url, json.dumps(body).encode(), headers), timeout=120) as answer:
            return len(json.load(answer)["result"]["tools"])
    # `from None`: the cause quotes the address, and the address is the password.
    except HTTPError as error:
        why = "o servidor recusou o endereço" if error.code in (401, 403) else "erro do servidor"
        hint = "o deploy com o endereço secreto já terminou?"
        raise NoAccess(f"{why} (HTTP {error.code}); {hint}") from None
    except (URLError, TimeoutError, ConnectionError):
        raise NoAccess("o servidor não respondeu") from None
    except (ValueError, KeyError, TypeError):
        raise NoAccess("a resposta não é a do health-sync") from None


def copy_secret_address(url: str, token: str, copy: Callable[[str], None]) -> str:
    """Checks the address for clients without headers and copies it; never shows it."""
    from health_sync.app import secret_path

    address = f"{url}/mcp/{secret_path(token)}"
    tools = secret_address_works(address)
    copy(address)
    return f"Endereço copiado. Ele responde sem senha e lista {tools} ferramentas: cole no ChatGPT."


def _pbcopy(text: str) -> None:
    subprocess.run(["pbcopy"], input=text.encode(), check=True)


def main(argv: Sequence[str] | None = None) -> None:
    """Exits with 0 if nothing needs attention, 1 if something does, 2 without access."""
    parser = argparse.ArgumentParser(prog="health-sync", description="Tools for the owner's Mac.")
    commands = parser.add_subparsers(dest="command", required=True)
    doctor = commands.add_parser("doctor", help="check the sync, without changing anything")
    server = doctor.add_mutually_exclusive_group(required=True)
    server.add_argument("--url", type=service_address, help="the service, such as https://host")
    server.add_argument("--answers", type=Path, help="JSON with saved answers, instead of --url")
    doctor.add_argument("--skip-file", type=Path, help="default: local/skip-types.txt, if any")
    doctor.add_argument("--requests", type=Path, help="JSON with the host's request log")
    doctor.add_argument("--days", type=_days, default=30, help="days to compare (default: 30)")
    proof = doctor.add_mutually_exclusive_group()
    proof.add_argument("--reference", type=Path, help="JSON with days copied from the Health app")
    proof.add_argument("--export", type=Path, help="the zip that the Health app exported")
    secret = commands.add_parser(
        "secret-url", help="copy the MCP address for clients that cannot send a header"
    )
    secret.add_argument("--url", type=service_address, required=True, help="https://host")
    args = parser.parse_args(argv)
    token = os.environ.get("MCP_TOKEN", "")
    if args.command == "secret-url":
        token = token or getpass.getpass("MCP_TOKEN (não aparece ao digitar): ")
        if not token:
            parser.error("falta o MCP_TOKEN")
        try:
            print(copy_secret_address(args.url, token, _pbcopy))
        except NoAccess as error:
            print(f"Não copiei: {error}")
            raise SystemExit(2) from None
        return
    if args.url and not token:
        parser.error("put MCP_TOKEN in the environment")
    skip_file = args.skip_file or (SKIP_FILE if SKIP_FILE.exists() else None)
    try:
        skip = read_skips(skip_file.expanduser()) if skip_file else None
        ask = mcp_client(args.url, token) if args.url else saved_answers(args.answers)
    except (OSError, ValueError, BadFile) as error:
        parser.error(str(error))
    findings = examine(
        ask,
        skip=skip,
        requests=args.requests,
        reference=args.reference,
        export=args.export,
        window=args.days,
        saved=args.url is None,
    )
    print(report(findings))
    if len(findings) == 1:  # only the line that says why there is no access
        raise SystemExit(2)
    raise SystemExit(int(any(finding.state == "atenção" for finding in findings)))
