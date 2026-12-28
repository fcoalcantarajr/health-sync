"""HTTP app: POST /ingest for the Shortcut, /mcp for MCP clients, GET /health."""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import ValidationError
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from health_sync.embalo import Embalo
from health_sync.metrics import MetricKey
from health_sync.models import IngestPayload
from health_sync.service import HealthService, TrendStat
from health_sync.store import S3Store, Store

MAX_INGEST_BYTES = 5 * 1024 * 1024
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)


@dataclass(frozen=True)
class Settings:
    ingest_token: str
    mcp_token: str
    timezone: str = "America/Fortaleza"
    embalo_url: str | None = None
    embalo_key: str | None = None

    @classmethod
    def from_env(cls) -> Settings:
        missing = [n for n in ("INGEST_TOKEN", "MCP_TOKEN") if not os.environ.get(n)]
        if missing:
            raise RuntimeError(f"missing environment variables: {', '.join(missing)}")
        embalo_url, embalo_key = (os.environ.get(n) or None for n in ("EMBALO_URL", "EMBALO_KEY"))
        if bool(embalo_url) != bool(embalo_key):
            raise RuntimeError("EMBALO_URL and EMBALO_KEY must be set together")
        return cls(
            ingest_token=os.environ["INGEST_TOKEN"],
            mcp_token=os.environ["MCP_TOKEN"],
            timezone=os.environ.get("TZ_NAME", "America/Fortaleza"),
            embalo_url=embalo_url,
            embalo_key=embalo_key,
        )


def store_from_env() -> S3Store:
    return S3Store(
        bucket=os.environ["BUCKET"],
        endpoint=os.environ["ENDPOINT"],
        access_key_id=os.environ["ACCESS_KEY_ID"],
        secret_access_key=os.environ["SECRET_ACCESS_KEY"],
        region=os.environ.get("REGION", "auto"),
    )


def _bearer_ok(header: str | None, token: str) -> bool:
    if not header or not header.lower().startswith("bearer "):
        return False
    return hmac.compare_digest(header[7:].strip().encode(), token.encode())


def secret_path(token: str) -> str:
    """The secret part of `/mcp/<secret>`, for a client that cannot send a header.

    ChatGPT only connects with OAuth or with no authentication at all, so it gets an
    address that is itself the password. It comes from MCP_TOKEN one way: whoever has
    the address cannot learn the token, and a new token makes a new address.
    """
    digest = hmac.new(token.encode(), b"health-sync: MCP address without a header", hashlib.sha256)
    return digest.hexdigest()[:32]


_SECRET_IN_PATH = re.compile(r"/mcp/[^/?#\s\"]+")


def hide_secret_paths(text: str) -> str:
    return _SECRET_IN_PATH.sub("/mcp/<hidden>", text)


class HideSecretPaths(logging.Filter):
    """Keeps the secret address out of the access log."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                hide_secret_paths(arg) if isinstance(arg, str) else arg for arg in record.args
            )
        return True


class McpAuth:
    """Guards /mcp with `Authorization: Bearer <MCP_TOKEN>`, or with the secret address."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self._app = app
        self._token = token
        self._secret = secret_path(token).encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].startswith("/mcp"):
            headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
            if not _bearer_ok(headers.get("authorization"), self._token):
                rest = scope["path"].removeprefix("/mcp/")
                given = rest.split("/", 1)[0] if rest != scope["path"] else ""
                if not given or not hmac.compare_digest(given.encode(), self._secret):
                    await JSONResponse({"error": "unauthorized"}, 401)(scope, receive, send)
                    return
                scope = {**scope, "path": "/mcp", "raw_path": b"/mcp"}
        await self._app(scope, receive, send)


class PayloadTooLarge(Exception):
    pass


async def read_limited(request: Request, limit: int) -> bytes:
    """Read the body in chunks, aborting as soon as it exceeds `limit` bytes."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise PayloadTooLarge
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise PayloadTooLarge
        chunks.append(chunk)
    return b"".join(chunks)


@contextmanager
def explained() -> Iterator[None]:
    """Let whoever calls a tool read what was wrong with the request, such as a limit.

    The MCP library keeps the text of any other exception to itself and answers only "Error
    executing tool". A ValidationError is no fault of the request: it is about stored data.
    """
    try:
        yield
    except ValidationError:
        raise
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def build_app(settings: Settings, store: Store) -> ASGIApp:
    tz = ZoneInfo(settings.timezone)
    service = HealthService(store, tz)
    embalo = None
    if settings.embalo_url and settings.embalo_key:
        embalo = Embalo(settings.embalo_url, settings.embalo_key, tz)
    server = MCPServer(
        name="health-sync",
        instructions=(
            "Read-only Apple Health data for one person, pushed from their iPhone by a "
            "Shortcut: activity, heart, sleep, body, hearing, mobility and workouts. Dates "
            "are local (YYYY-MM-DD) in the reported timezone. A night of sleep belongs to "
            "the morning it ended; wrist temperature and breathing disturbances follow the "
            "same rule. Ranges and trends cover up to 366 days per call. Data is only as "
            "fresh as the last Shortcut run and only goes back as far as "
            "get_health_overview's coverage, which also lists every metric with its unit: "
            "check it when freshness, history or the right metric matters. "
            "get_circadian_windows is not Health data: it holds a circadian app's forecasts "
            "of the best time to start each activity."
        ),
    )

    @server.tool(annotations=READ_ONLY)
    async def get_health_overview() -> dict[str, Any]:
        """Last sync time, Shortcut version, timezone, and each metric's unit and coverage.

        `unknown_units` lists the metrics with readings in a unit this service cannot convert.
        Those readings are left out of the daily numbers; get_samples shows them as they came.
        `heartbeats` is the coverage of get_heartbeats, null without any.
        `circadian_forecasts` says when get_circadian_windows got its newest forecast, null
        without any. When `stale`, no forecast came in the last 24 hours: tell the user.
        """
        return await service.overview()

    @server.tool(annotations=READ_ONLY)
    async def get_daily_summary(date: str | None = None) -> dict[str, Any]:
        """Everything recorded on one day: every metric, last night's sleep and workouts.

        Totals such as steps come as one value; readings such as heart rate also carry
        their minimum, maximum and how many there were. `goals` compares the day with the
        activity goals in force on it: a null `met` means no data, not a miss. Without
        `goals`, none was known for that day.

        Args:
            date: Local date YYYY-MM-DD. Defaults to today.
        """
        return await service.daily_summary(service.parse_date(date))

    @server.tool(annotations=READ_ONLY)
    async def get_weekly_summary(
        end_date: str | None = None, weeks: int = 1
    ) -> list[dict[str, Any]]:
        """Weeks (Monday to Sunday) with daily averages, totals, sleep and workouts.

        `goals` says on how many of the days with data each activity goal was met.

        Args:
            end_date: Any day of the last week, YYYY-MM-DD. Defaults to today.
            weeks: How many weeks, oldest first (1-12). Defaults to 1.
        """
        return await service.weekly_summary(service.parse_date(end_date), weeks)

    @server.tool(annotations=READ_ONLY)
    async def get_sleep(start_date: str, end_date: str | None = None) -> list[dict[str, Any]]:
        """Sleep per night (asleep, in bed, awake, stages, bedtime, wake time).

        Args:
            start_date: First night (date the night ended), YYYY-MM-DD.
            end_date: Last night, YYYY-MM-DD. Defaults to today. Max range 366 days.
        """
        return await service.sleep(service.parse_date(start_date), service.parse_date(end_date))

    @server.tool(annotations=READ_ONLY)
    async def get_workouts(start_date: str, end_date: str | None = None) -> list[dict[str, Any]]:
        """Workouts with activity, duration, energy, distance and heart rate in bpm.

        Args:
            start_date: First day, YYYY-MM-DD.
            end_date: Last day, YYYY-MM-DD. Defaults to today. Max range 366 days.
        """
        return await service.workouts(service.parse_date(start_date), service.parse_date(end_date))

    @server.tool(annotations=READ_ONLY)
    async def get_workout_heart_rate(
        start_date: str, end_date: str | None = None
    ) -> list[dict[str, Any]]:
        """Heart rate during each workout: average, minimum, maximum and a series over time.

        The average, minimum and maximum are the ones Health keeps with the workout, if it
        sent them. The maximum may be above the whole series: of some workouts, Health only
        has readings that average several minutes.

        Args:
            start_date: First day, YYYY-MM-DD.
            end_date: Last day, YYYY-MM-DD. Defaults to today. Max range 31 days.
        """
        return await service.workout_heart_rate(
            service.parse_date(start_date), service.parse_date(end_date)
        )

    @server.tool(annotations=READ_ONLY)
    async def get_trend(
        metric: MetricKey,
        days: int = 30,
        end_date: str | None = None,
        stat: TrendStat = "value",
    ) -> dict[str, Any]:
        """Daily series with average, min and max for one metric.

        The daily value is the day's total for activity metrics (steps, energy, minutes),
        the average for readings (heart rate, HRV, weight), and hours asleep for sleep.

        Args:
            metric: One metric; get_health_overview lists each one with its unit.
            days: Number of days ending at end_date (1-366). Defaults to 30.
            end_date: Last day, YYYY-MM-DD. Defaults to today.
            stat: For readings, "min" or "max" gives each day's lowest or highest
                instead of its average. Defaults to "value".
        """
        return await service.trend(metric, service.parse_date(end_date), days, stat)

    @server.tool(annotations=READ_ONLY)
    async def get_samples(
        metric: MetricKey, start_date: str, end_date: str | None = None, limit: int = 1000
    ) -> dict[str, Any]:
        """Individual samples of one metric, in time order: start, end, value, unit and source.

        A reading in a unit this service cannot convert keeps the value and unit it came with.

        Args:
            metric: One metric; get_health_overview lists each one with its unit.
            start_date: First day, YYYY-MM-DD.
            end_date: Last day, YYYY-MM-DD. Defaults to today. Max range 31 days.
            limit: Most samples to return (1-5000). Defaults to 1000.
        """
        return await service.samples(
            metric, service.parse_date(start_date), service.parse_date(end_date), limit
        )

    @server.tool(annotations=READ_ONLY)
    async def get_latest(metric: MetricKey | None = None) -> list[dict[str, Any]]:
        """The most recent reading, or the last day's total, of one metric or of all.

        A reading in a unit this service cannot convert keeps the value and unit it came with.

        Args:
            metric: One metric. Defaults to every metric with data.
        """
        return await service.latest(metric)

    @server.tool(annotations=READ_ONLY)
    async def get_circadian_windows(start_date: str, end_date: str | None = None) -> dict[str, Any]:
        """Best times to start each activity, by day, as a circadian rhythm app forecast them.

        These are the app's predictions, not anything Health measured. The app
        may revise a forecast during the day: `forecast_at` says when it gave each one, and
        `latest` marks the newest for that activity. Only days with forecasts come.
        `last_forecast_at` is the newest forecast of all, whatever the days asked for. When it
        is over 24 hours old, `stale` is true and a `warning` comes: tell the user.

        Args:
            start_date: First day, YYYY-MM-DD.
            end_date: Last day, YYYY-MM-DD. Defaults to today. Max range 366 days.
        """
        return await service.circadian_windows(
            service.parse_date(start_date), service.parse_date(end_date)
        )

    @server.tool(annotations=READ_ONLY)
    async def get_heartbeats(
        start_date: str, end_date: str | None = None, limit: int = 50
    ) -> dict[str, Any]:
        """Time between single heartbeats, about a minute of them for each HRV reading.

        Only for questions about beat-to-beat (RR) intervals, such as RMSSD or an uneven
        rhythm. For HRV or heart rate over time, get_trend and get_samples are much shorter.

        A run is a stretch with no beat lost by the recording: `first_beat_s` is the time of
        its first beat, in seconds after the series' start, and `intervals_ms` are the
        intervals from there on. Never take an interval from one run to the next.
        `hrv_sdnn_ms` is the HRV that Apple computed from the same beats, null if that reading
        is not on the server. If `truncated`, there are `total` series and only the oldest
        `limit` came: ask for fewer days to see the others.

        Args:
            start_date: First day, YYYY-MM-DD.
            end_date: Last day, YYYY-MM-DD. Defaults to today. Max range 7 days.
            limit: Most series to return, oldest first (1-100). Defaults to 50.
        """
        with explained():
            return await service.heartbeats(
                service.parse_date(start_date), service.parse_date(end_date), limit
            )

    @server.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    @server.custom_route("/ingest", methods=["POST"])
    async def ingest(request: Request) -> Response:
        if not _bearer_ok(request.headers.get("authorization"), settings.ingest_token):
            return JSONResponse({"error": "unauthorized"}, 401)
        try:
            body = await read_limited(request, MAX_INGEST_BYTES)
        except PayloadTooLarge:
            return JSONResponse({"error": "payload too large"}, 413)
        try:
            payload = IngestPayload.model_validate_json(body)
        except ValidationError as exc:
            errors = exc.errors(include_url=False, include_context=False, include_input=False)
            return JSONResponse({"error": "invalid payload", "details": errors[:20]}, 422)
        result = await service.ingest(payload)
        # The Shortcut can test a plain word more reliably than a field of a JSON answer.
        if request.query_params.get("reply") == "text":
            response: Response = PlainTextResponse("accepted")
        else:
            response = JSONResponse({"ok": True, **result})
        if embalo and payload.workouts:
            # After the answer: the Shortcut does not wait for Embalo, nor fail with it.
            response.background = BackgroundTask(embalo.notify, payload.workouts)
        return response

    @server.custom_route("/ingest/recent", methods=["GET"])
    async def recent_sync(request: Request) -> Response:
        """`recent` when every type synced within `minutes`, else `due`.

        An automation may fire many times an hour; the Shortcut asks before sending it all.
        It also says what it sends in each upload, as one `group=steps,distance` per upload.
        A `due` then names the uploads that did arrive within `minutes`, as in `due [1] [2]`:
        a run the iPhone cut short goes on from there, instead of starting over.
        """
        if not _bearer_ok(request.headers.get("authorization"), settings.ingest_token):
            return JSONResponse({"error": "unauthorized"}, 401)
        try:
            within = float(request.query_params.get("minutes", "60"))
        except ValueError:
            return JSONResponse({"error": "minutes must be a number"}, 422)
        since = await service.minutes_since_full_sync()
        if since is not None and since < within:
            return PlainTextResponse("recent")
        groups = [group.split(",") for group in request.query_params.getlist("group")]
        received = await service.groups_received(groups, within)
        return PlainTextResponse(" ".join(["due", *(f"[{number}]" for number in received)]))

    app = server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        host="0.0.0.0",
    )
    return McpAuth(app, settings.mcp_token)


def create_app() -> ASGIApp:
    return build_app(Settings.from_env(), store_from_env())
