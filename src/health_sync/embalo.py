"""Tells Embalo, a habit tracker behind Vercel Authentication, which days had a workout."""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.request
from collections.abc import Iterable
from datetime import timedelta
from http.client import HTTPException
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from health_sync.models import Workout

logger = logging.getLogger("uvicorn.error")

MIN_MINUTES = 1  # a workout started by mistake and stopped at once is not one
MAX_AGE = timedelta(days=30)  # a load of the Health export brings years of workouts
TIMEOUT_S = 20


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A refused key is answered with a redirect to a login page, which must not get the key."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


class Embalo:
    """Sends only the days: no health data leaves this service.

    There is no queue. Every run of the Shortcut brings the latest workouts again, and Embalo
    ignores a day it already took, so the next run makes up for a notice that failed.
    """

    def __init__(self, url: str, key: str, tz: ZoneInfo) -> None:
        if urlsplit(url).scheme != "https":
            raise RuntimeError("EMBALO_URL must start with https://")
        self._url = url.rstrip("/") + "/api/workouts"
        self._key = key
        self._tz = tz
        self._opener = urllib.request.build_opener(_NoRedirect)

    def days(self, workouts: Iterable[Workout]) -> list[str]:
        found = list(workouts)
        if not found:
            return []
        oldest = max(w.start for w in found) - MAX_AGE
        return sorted(
            {
                w.start.astimezone(self._tz).date().isoformat()
                for w in found
                if (w.duration_min or 0) >= MIN_MINUTES and w.start >= oldest
            }
        )

    async def notify(self, workouts: Iterable[Workout]) -> None:
        """Never raises: the workouts are already stored, whatever happens to the notice."""
        if not (days := self.days(workouts)):
            return
        try:
            await asyncio.to_thread(self._post, days)
        except (OSError, HTTPException) as exc:
            # Only the kind of error and the status: the text could carry the address.
            logger.warning(
                "Embalo was not notified: %s %s", type(exc).__name__, getattr(exc, "code", "")
            )

    def _post(self, days: list[str]) -> None:
        request = urllib.request.Request(
            self._url,
            data=json.dumps({"format": "embalo-workouts-1", "days": days}).encode(),
            headers={
                "Content-Type": "application/json",
                "x-vercel-protection-bypass": self._key,
            },
            method="POST",
        )
        with self._opener.open(request, timeout=TIMEOUT_S):
            pass
