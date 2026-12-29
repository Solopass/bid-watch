"""Polite HTTP fetches: honest User-Agent, robots.txt, per-host delay."""

from __future__ import annotations

import http.cookiejar
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPCookieProcessor, Request, build_opener

from scraper.robots import RobotsPolicy, parse_robots

DEFAULT_UA = (
    "bid-watch/1.0 (personal municipal bid tracker; "
    "+https://github.com/solopass/bid-watch)"
)
MIN_INTERVAL_SECONDS = 10
MAX_BYTES = 5_000_000
TIMEOUT = 45


class FetchError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class HumanCheck(FetchError):
    """The host answered with a captcha, Cloudflare challenge, or similar check."""


class RobotsDisallowed(FetchError):
    pass


class PoliteFetcher:
    def __init__(self, user_agent: str = DEFAULT_UA, min_interval: int = MIN_INTERVAL_SECONDS):
        self.user_agent = user_agent
        # The floor is 10 seconds. A config file cannot lower it.
        self.min_interval = max(MIN_INTERVAL_SECONDS, int(min_interval))
        # Each host has its own cookie jar. A public form post (COMMBUYS,
        # legal notices) keeps its session, and two hosts can be in flight
        # at once. The per-host lock covers the wait and the request.
        self._openers: dict = {}
        self._locks_guard = threading.Lock()
        self._host_locks: dict[str, threading.Lock] = {}
        self._last: dict[str, float] = {}
        self._robots: dict[str, RobotsPolicy] = {}
        self._delay: dict[str, int] = {}

    def get(self, url: str) -> str:
        _status, body, content_type, _final = self._read(url, data=None)
        return _decode(body, content_type)

    def get_page(self, url: str) -> tuple[str, str]:
        """Return the decoded body and the final URL after redirects."""
        _status, body, content_type, final = self._read(url, data=None)
        return _decode(body, content_type), final

    def get_bytes(self, url: str) -> tuple[bytes, str]:
        _status, body, _content_type, final = self._read(
            url,
            data=None,
            accept="application/pdf,*/*;q=0.8",
        )
        return body, final

    def post_form(self, url: str, fields: dict[str, str]) -> tuple[int, str, str]:
        status, text, content_type, _final = self.post_form_result(url, fields)
        return status, text, content_type

    def post_form_result(self, url: str, fields: dict[str, str]) -> tuple[int, str, str, str]:
        from urllib.parse import urlencode

        payload = urlencode(fields).encode("utf-8")
        status, body, content_type, final = self._read(
            url,
            data=payload,
            extra_headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        return status, _decode(body, content_type), content_type, final

    def _read(
        self,
        url: str,
        data: bytes | None,
        extra_headers: dict | None = None,
        accept: str | None = None,
    ):
        key = _host_key(url)
        with self._lock_for(key):
            self._ensure_robots(url)
            policy = self._robots[key]
            if not policy.can_fetch(self.user_agent, url):
                raise RobotsDisallowed(f"robots.txt disallows {url}")
            self._wait(url)
            request = Request(url, data=data, method="POST" if data is not None else "GET")
            request.add_header("User-Agent", self.user_agent)
            request.add_header(
                "Accept",
                accept or "text/html,application/xhtml+xml,text/csv;q=0.9,*/*;q=0.8",
            )
            request.add_header("Accept-Language", "en-US,en;q=0.9")
            for header, value in (extra_headers or {}).items():
                request.add_header(header, value)
            print(f"{'POST' if data is not None else 'GET'} {url}", flush=True)
            try:
                with self._opener_for(key).open(request, timeout=TIMEOUT) as response:
                    status = getattr(response, "status", 200)
                    final_url = response.geturl()
                    headers = response.headers
                    content_type = headers.get("Content-Type", "")
                    body = response.read(MAX_BYTES + 1)
            except HTTPError as exc:
                self._last[key] = time.monotonic()
                detail_bytes = exc.read(8_000) if exc.fp else b""
                detail = detail_bytes.decode("utf-8", "replace")
                if _looks_like_human_check(exc.code, exc.headers, detail):
                    raise HumanCheck(
                        f"HTTP {exc.code} for {url} asked for a human check; not attempted",
                        exc.code,
                    ) from exc
                raise FetchError(
                    f"HTTP {exc.code} for {url} {detail[:180]}".strip(), exc.code
                ) from exc
            except URLError as exc:
                self._last[key] = time.monotonic()
                raise FetchError(f"could not fetch {url}: {exc.reason}") from exc
            self._last[key] = time.monotonic()
            if not policy.can_fetch(self.user_agent, final_url):
                raise RobotsDisallowed(f"robots.txt disallows redirect target {final_url}")
            if len(body) > MAX_BYTES:
                raise FetchError(f"response from {url} exceeded {MAX_BYTES} bytes")
            decoded = _decode(body, content_type)
            if _looks_like_human_check(status, headers, decoded):
                raise HumanCheck(
                    f"{url} asked for a human check; not attempted",
                    status,
                )
            if status >= 400:
                raise FetchError(f"HTTP {status} for {url}", status)
            return status, body, content_type, final_url

    def _lock_for(self, key: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._host_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._host_locks[key] = lock
            return lock

    def _opener_for(self, key: str):
        with self._locks_guard:
            opener = self._openers.get(key)
            if opener is None:
                jar = http.cookiejar.CookieJar()
                opener = build_opener(HTTPCookieProcessor(jar))
                self._openers[key] = opener
            return opener

    def _ensure_robots(self, url: str) -> None:
        parts = urlsplit(url)
        key = _host_key(url)
        if key in self._robots:
            return
        robots_url = f"{parts.scheme}://{parts.netloc}/robots.txt"
        policy = self._fetch_robots(robots_url, key)
        self._robots[key] = policy
        delay = policy.crawl_delay(self.user_agent) or 0
        self._delay[key] = max(self.min_interval, delay)

    def _fetch_robots(self, robots_url: str, key: str) -> RobotsPolicy:
        # robots.txt is the first contact with a host. It is not gated on
        # itself, and it starts the per-host clock.
        request = Request(robots_url, method="GET")
        request.add_header("User-Agent", self.user_agent)
        request.add_header("Accept", "text/plain,*/*;q=0.8")
        print(f"GET {robots_url}", flush=True)
        try:
            with self._opener_for(key).open(request, timeout=TIMEOUT) as response:
                status = getattr(response, "status", 200)
                final = urlsplit(response.geturl())
                body = response.read(200_000)
        except HTTPError as exc:
            self._last[key] = time.monotonic()
            if exc.code in (401, 403):
                return RobotsPolicy.deny_everything()
            if 400 <= exc.code < 500:
                return RobotsPolicy.allow_everything()
            raise FetchError(f"robots.txt returned HTTP {exc.code} for {robots_url}", exc.code) from exc
        except URLError as exc:
            self._last[key] = time.monotonic()
            raise FetchError(f"could not read robots.txt {robots_url}: {exc.reason}") from exc
        self._last[key] = time.monotonic()
        if _host_key_from_netloc(final.netloc) != key:
            # A redirect onto another site is not this host's robots file.
            print(f"robots.txt for {key} redirected off-host; public pages allowed", flush=True)
            return RobotsPolicy.allow_everything()
        if status >= 500:
            raise FetchError(f"robots.txt returned HTTP {status} for {robots_url}", status)
        text = body.decode("utf-8", "replace")
        return parse_robots(text)

    def _wait(self, url: str) -> None:
        key = _host_key(url)
        delay = self._delay.get(key, self.min_interval)
        last = self._last.get(key)
        if last is None:
            return
        remaining = delay - (time.monotonic() - last)
        if remaining > 0:
            print(f"waiting {remaining:.0f}s before the next request to {key}", flush=True)
            time.sleep(remaining)


def _looks_like_human_check(status: int | None, headers, body: str) -> bool:
    mitigated = ""
    if headers is not None:
        mitigated = str(headers.get("cf-mitigated") or headers.get("Cf-Mitigated") or "")
    if mitigated.lower() == "challenge":
        return True
    if status not in (None, 200, 403, 503) and status < 400:
        return False
    return _body_is_challenge(body)


def _body_is_challenge(body: str) -> bool:
    import re

    text = body or ""
    match = re.search(r"(?is)<title>(.*?)</title>", text)
    if match:
        title = re.sub(r"\s+", " ", match.group(1)).strip().lower()
        phrases = (
            "just a moment",
            "attention required",
            "human verification",
            "access denied",
            "are you a robot",
        )
        if any(phrase in title for phrase in phrases):
            return True
    lowered = text[:4000].lower()
    return "cf-browser-verification" in lowered or "challenge-platform" in lowered or (
        "cdn-cgi/challenge" in lowered
    )


def _decode(body: bytes, content_type: str) -> str:
    charset = "utf-8"
    match = None
    lowered = content_type.lower()
    if "charset=" in lowered:
        match = lowered.split("charset=", 1)[1].split(";", 1)[0].strip()
    if match:
        charset = match
    try:
        return body.decode(charset, "replace")
    except LookupError:
        return body.decode("utf-8", "replace")


def _host_key(url: str) -> str:
    return _host_key_from_netloc(urlsplit(url).netloc)


def _host_key_from_netloc(netloc: str) -> str:
    host = netloc.lower().split("@")[-1].split(":")[0]
    if host.startswith("www."):
        host = host[4:]
    return host
