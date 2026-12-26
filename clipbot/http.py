"""Polite HTTP client: retries with backoff, honours Retry-After, per-host minimum spacing, robots.txt."""
from __future__ import annotations

import logging
import threading
import time
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

log = logging.getLogger(__name__)
USER_AGENT = "ClipBot/1.0 (personal clipping assistant)"


class RobotsDisallowed(Exception):
    pass


class HttpClient:
    def __init__(self, timeout: float = 30.0, retries: int = 3):
        self.client = httpx.Client(timeout=timeout, headers={"User-Agent": USER_AGENT},
                                   follow_redirects=True)
        self.retries = retries
        self._last_hit: dict[str, float] = {}
        self._robots: dict[str, tuple[float, RobotFileParser]] = {}
        self._lock = threading.Lock()

    def _space(self, host: str, min_gap: float) -> None:
        if min_gap <= 0:
            return
        with self._lock:
            wait = self._last_hit.get(host, 0) + min_gap - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_hit[host] = time.monotonic()

    def robots_allows(self, url: str) -> bool:
        parts = urlsplit(url)
        base = f"{parts.scheme}://{parts.netloc}"
        cached = self._robots.get(base)
        if not cached or time.time() - cached[0] > 24 * 3600:
            rp = RobotFileParser()
            try:
                r = self.client.get(base + "/robots.txt")
                rp.parse(r.text.splitlines() if r.status_code == 200 else [])
            except httpx.HTTPError as e:
                # Can't read robots.txt -> be conservative and don't fetch this time.
                log.warning("robots.txt fetch failed for %s: %s", base, e)
                return False
            self._robots[base] = (time.time(), rp)
            cached = self._robots[base]
        return cached[1].can_fetch(USER_AGENT, url)

    def request(self, method: str, url: str, *, min_gap: float = 0.0, check_robots: bool = False,
                **kwargs) -> httpx.Response:
        if check_robots and not self.robots_allows(url):
            raise RobotsDisallowed(url)
        host = urlsplit(url).netloc
        delay = 2.0
        for attempt in range(1, self.retries + 1):
            self._space(host, min_gap)
            try:
                r = self.client.request(method, url, **kwargs)
            except httpx.TransportError as e:
                if attempt == self.retries:
                    raise
                log.warning("%s %s failed (%s), retry %d in %.0fs", method, host, e, attempt, delay)
                time.sleep(delay)
                delay *= 2
                continue
            if r.status_code == 429 or r.status_code >= 500:
                if attempt == self.retries:
                    return r
                wait = _retry_after(r) or delay
                log.warning("%s %s -> %d, retry in %.0fs", method, host, r.status_code, wait)
                time.sleep(min(wait, 120))
                delay *= 2
                continue
            return r
        raise RuntimeError("unreachable")

    def get(self, url: str, **kw) -> httpx.Response:
        return self.request("GET", url, **kw)

    def post(self, url: str, **kw) -> httpx.Response:
        return self.request("POST", url, **kw)


def _retry_after(r: httpx.Response) -> float | None:
    for h in ("Retry-After", "retry-after"):
        if h in r.headers:
            try:
                return float(r.headers[h])
            except ValueError:
                return None
    try:
        body = r.json()
        if isinstance(body, dict) and "retry_after" in body:  # Discord
            return float(body["retry_after"])
    except Exception:
        pass
    return None
