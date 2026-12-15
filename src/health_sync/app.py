"""HTTP app: POST /ingest for the Shortcut, /mcp for MCP clients, GET /health."""

from __future__ import annotations

import hmac
import os
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from health_sync.models import IngestPayload
from health_sync.service import HealthService, TrendMetric
from health_sync.store import S3Store, Store

MAX_INGEST_BYTES = 5 * 1024 * 1024
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)


@dataclass(frozen=True)
class Settings:
    ingest_token: str
    mcp_token: str
    timezone: str = "America/Fortaleza"

    @classmethod
    def from_env(cls) -> Settings:
        missing = [n for n in ("INGEST_TOKEN", "MCP_TOKEN") if not os.environ.get(n)]
        if missing:
            raise RuntimeError(f"missing environment variables: {', '.join(missing)}")
        return cls(
            ingest_token=os.environ["INGEST_TOKEN"],
            mcp_token=os.environ["MCP_TOKEN"],
            timezone=os.environ.get("TZ_NAME", "America/Fortaleza"),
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


class McpAuth:
    """Guards /mcp with `Authorization: Bearer <MCP_TOKEN>`."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self._app = app
        self._token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].startswith("/mcp"):
            headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
            if not _bearer_ok(headers.get("authorization"), self._token):
                await JSONResponse({"error": "unauthorized"}, 401)(scope, receive, send)
                return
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


def build_app(settings: Settings, store: Store) -> ASGIApp:
    service = HealthService(store, ZoneInfo(settings.timezone))
    server = MCPServer(
        name="health-sync",
        instructions=(
            "Read-only Apple Health data for one person, pushed from their iPhone by a "
            "Shortcut. Dates are local (YYYY-MM-DD) in the reported timezone. A night of "
            "sleep belongs to the morning it ended. Ranges and trends cover up to 366 days "
            "per call. Data is only as fresh as the last Shortcut run and only goes back "
            "as far as get_health_overview's coverage: check it when freshness or history "
            "matters."
        ),
    )

    @server.tool(annotations=READ_ONLY)
    async def get_health_overview() -> dict[str, Any]:
        """Last sync time, timezone and which days have data for each metric."""
        return await service.overview()

    @server.tool(annotations=READ_ONLY)
    async def get_daily_summary(date: str | None = None) -> dict[str, Any]:
        """Steps, resting heart rate, HRV, last night's sleep and workouts for one day.

        Args:
            date: Local date YYYY-MM-DD. Defaults to today.
        """
        return await service.daily_summary(service.parse_date(date))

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
        """Workouts with activity, duration, energy and distance.

        Args:
            start_date: First day, YYYY-MM-DD.
            end_date: Last day, YYYY-MM-DD. Defaults to today. Max range 366 days.
        """
        return await service.workouts(service.parse_date(start_date), service.parse_date(end_date))

    @server.tool(annotations=READ_ONLY)
    async def get_trend(
        metric: TrendMetric, days: int = 30, end_date: str | None = None
    ) -> dict[str, Any]:
        """Daily series with average, min and max for one metric.

        Args:
            metric: steps, resting_hr (bpm), hrv (SDNN ms) or sleep (hours asleep).
            days: Number of days ending at end_date (1-366). Defaults to 30.
            end_date: Last day, YYYY-MM-DD. Defaults to today.
        """
        return await service.trend(metric, service.parse_date(end_date), days)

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
        return JSONResponse({"ok": True, **await service.ingest(payload)})

    app = server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        host="0.0.0.0",
    )
    return McpAuth(app, settings.mcp_token)


def create_app() -> ASGIApp:
    return build_app(Settings.from_env(), store_from_env())
