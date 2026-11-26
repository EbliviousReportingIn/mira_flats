"""A polite HTTP client for agency websites: honours robots.txt (incl. Crawl-delay),
rate-limits per host, backs off on 429/503, and never tries to get around bot protection."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

log = logging.getLogger(__name__)


class BlockedByRobots(Exception):
    pass


class _Robots:
    ALLOW_ALL = "allow_all"
    DISALLOW_ALL = "disallow_all"

    def __init__(self, mode: str, parser: RobotFileParser | None = None):
        self.mode = mode
        self.parser = parser

    def can_fetch(self, ua: str, url: str) -> bool:
        if self.mode == self.ALLOW_ALL:
            return True
        if self.mode == self.DISALLOW_ALL:
            return False
        return self.parser.can_fetch(ua, url)

    def crawl_delay(self, ua: str) -> float | None:
        if self.parser is None:
            return None
        delay = self.parser.crawl_delay(ua)
        return float(delay) if delay is not None else None


class PoliteClient:
    def __init__(
        self,
        user_agent: str,
        *,
        min_interval: float = 3.0,
        respect_robots: bool = True,
        timeout: float = 20.0,
        max_retries: int = 3,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.user_agent = user_agent
        self.min_interval = min_interval
        self.respect_robots = respect_robots
        self.max_retries = max_retries
        self._client = httpx.AsyncClient(
            headers={
                "User-Agent": user_agent,
                "Accept-Language": "es-ES,es;q=0.9,ca;q=0.8,en;q=0.7",
            },
            timeout=timeout,
            follow_redirects=True,
            transport=transport,
        )
        self._robots: dict[str, _Robots] = {}
        self._last_request: dict[str, float] = {}
        self._host_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _robots_for(self, origin: str) -> _Robots:
        if origin in self._robots:
            return self._robots[origin]
        try:
            r = await self._client.get(f"{origin}/robots.txt")
            if r.status_code in (401, 403) or r.status_code >= 500:
                robots = _Robots(_Robots.DISALLOW_ALL)  # RFC 9309: unreachable -> assume disallowed
            elif r.status_code >= 400:
                robots = _Robots(_Robots.ALLOW_ALL)  # no robots.txt
            else:
                parser = RobotFileParser()
                parser.parse(r.text.splitlines())
                robots = _Robots("parsed", parser)
        except httpx.HTTPError as exc:
            log.warning("robots.txt for %s unreachable (%s); skipping host", origin, exc)
            robots = _Robots(_Robots.DISALLOW_ALL)
        self._robots[origin] = robots
        return robots

    async def get_text(self, url: str) -> str:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        interval = self.min_interval
        if self.respect_robots:
            robots = await self._robots_for(origin)
            if not robots.can_fetch(self.user_agent, url):
                raise BlockedByRobots(url)
            interval = max(interval, robots.crawl_delay(self.user_agent) or 0)

        async with self._host_locks[parts.netloc]:
            response: httpx.Response | None = None
            for attempt in range(self.max_retries):
                wait = self._last_request.get(parts.netloc, 0) + interval - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                response = await self._client.get(url)
                self._last_request[parts.netloc] = time.monotonic()
                if response.status_code in (429, 503) and attempt < self.max_retries - 1:
                    retry_after = response.headers.get("Retry-After", "")
                    backoff = float(retry_after) if retry_after.isdigit() else 5 * 2**attempt
                    log.info("%s returned %s, backing off %.0fs", url, response.status_code, backoff)
                    await asyncio.sleep(min(backoff, 120))
                    continue
                break
            assert response is not None
            response.raise_for_status()
            return response.text
