"""Polite HTTP client: clear User-Agent, robots.txt enforcement, random 1-3 s delay between network
requests, on-disk response cache, and backoff that RESPECTS 429/Retry-After (never bypasses limits)."""
from __future__ import annotations

import hashlib
import json
import logging
import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import requests

from .robots import Robots

log = logging.getLogger(__name__)

RETRY_STATUSES = {429, 500, 502, 503, 504}


class RobotsDisallowed(Exception):
    pass


@dataclass
class Response:
    url: str
    status: int
    text: str
    from_cache: bool = False

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def json(self) -> Any:
        return json.loads(self.text)


class PoliteSession:
    def __init__(
        self,
        user_agent: str,
        delay_range: tuple[float, float] = (1.0, 3.0),
        cache_dir: Path | None = None,
        cache_ttl_hours: float = 12,
        respect_robots: bool = True,
        timeout: float = 30,
        max_retries: int = 2,
        sleep: Callable[[float], None] = time.sleep,
        use_cache: bool = True,
    ):
        self.user_agent = user_agent
        self.delay_range = delay_range
        self.cache_dir = cache_dir
        self.cache_ttl = cache_ttl_hours * 3600
        self.respect_robots = respect_robots
        self.timeout = timeout
        self.max_retries = max_retries
        self.sleep = sleep
        self.use_cache = use_cache and cache_dir is not None
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"})
        self._robots: dict[str, Robots] = {}
        # URL prefix -> reason. Explicit, user-approved exceptions to robots.txt for DOCUMENTED public APIs
        # only (see src/sources/remotive.py). Nothing else may be added here without the user's OK.
        self.robots_exceptions: dict[str, str] = {}
        self._made_request = False
        self.network_requests = 0
        self.cache_hits = 0
        if self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)

    # ---------- cache ----------
    def _cache_path(self, url: str) -> Path:
        return self.cache_dir / (hashlib.sha1(url.encode()).hexdigest() + ".json")  # type: ignore[operator]

    def _cache_get(self, url: str, ttl: float) -> Response | None:
        if not self.use_cache:
            return None
        p = self._cache_path(url)
        if not p.is_file():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if time.time() - data.get("t", 0) > ttl:
            return None
        self.cache_hits += 1
        return Response(url, data["status"], data["text"], from_cache=True)

    def _cache_put(self, url: str, resp: Response) -> None:
        if not self.use_cache or not resp.ok:
            return
        try:
            self._cache_path(url).write_text(
                json.dumps({"t": time.time(), "url": url, "status": resp.status, "text": resp.text}),
                encoding="utf-8",
            )
        except OSError as e:
            log.debug("cache write failed: %s", e)

    # ---------- robots ----------
    def robots_for(self, url: str) -> Robots:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._robots:
            robots_url = origin + "/robots.txt"
            try:
                r = self._fetch(robots_url, ttl=24 * 3600, check_robots=False)
                if r.status in (401, 403):
                    rb = Robots(None, disallow_all=True)
                elif 400 <= r.status < 500:
                    rb = Robots(None, allow_all=True)  # no robots.txt => allowed
                elif r.ok:
                    rb = Robots(r.text)
                else:
                    rb = Robots(None, disallow_all=True)  # server error => be conservative
            except requests.RequestException as e:
                log.warning("robots.txt unreachable for %s (%s); treating as disallowed", origin, e)
                rb = Robots(None, disallow_all=True)
            self._robots[origin] = rb
        return self._robots[origin]

    def allowed(self, url: str) -> bool:
        if self.robots_for(url).can_fetch(self.user_agent, url):
            return True
        for prefix, reason in self.robots_exceptions.items():
            if url.startswith(prefix):
                log.info("robots.txt disallows %s; allowed by documented-API exception: %s", prefix, reason)
                return True
        return False

    # ---------- fetching ----------
    def _polite_pause(self) -> None:
        if self._made_request:
            self.sleep(random.uniform(*self.delay_range))
        self._made_request = True

    def _fetch(self, url: str, ttl: float, check_robots: bool) -> Response:
        cached = self._cache_get(url, ttl)
        if cached:
            return cached
        if check_robots and self.respect_robots and not self.allowed(url):
            raise RobotsDisallowed(url)
        attempt = 0
        while True:
            self._polite_pause()
            self.network_requests += 1
            r = self._session.get(url, timeout=self.timeout)
            resp = Response(r.url, r.status_code, r.text)
            if r.status_code in RETRY_STATUSES and attempt < self.max_retries:
                attempt += 1
                retry_after = r.headers.get("Retry-After", "")
                wait = float(retry_after) if retry_after.isdigit() else 5.0 * (2**attempt)
                wait = min(wait, 120.0)
                log.warning("HTTP %s from %s; waiting %.0fs (attempt %d)", r.status_code, url, wait, attempt)
                self.sleep(wait)
                continue
            self._cache_put(url, resp)
            return resp

    def get_bytes(self, url: str, max_bytes: int = 50_000_000) -> bytes:
        """Binary download (e.g. a repo tarball). Robots-checked and polite, but not cached on disk."""
        if self.respect_robots and not self.allowed(url):
            raise RobotsDisallowed(url)
        self._polite_pause()
        self.network_requests += 1
        with self._session.get(url, timeout=self.timeout * 4, stream=True) as r:
            r.raise_for_status()
            chunks, size = [], 0
            for chunk in r.iter_content(65536):
                size += len(chunk)
                if size > max_bytes:
                    raise ValueError(f"download larger than {max_bytes} bytes: {url}")
                chunks.append(chunk)
        return b"".join(chunks)

    def get(self, url: str, params: dict[str, Any] | None = None, ttl_hours: float | None = None) -> Response:
        full = requests.Request("GET", url, params=params).prepare().url or url
        ttl = self.cache_ttl if ttl_hours is None else ttl_hours * 3600
        return self._fetch(full, ttl=ttl, check_robots=True)
