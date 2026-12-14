"""Unauthenticated GETs only. Keep Store credentials out of this transport."""
from __future__ import annotations

import email.utils
import http.client
import json
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque

ITUNES = "itunes.apple.com"
_JSON_LIMIT = 4 * 1024 * 1024


class RateLimited(urllib.error.URLError):
    """The server or our shared request budget asked us to wait."""


class RequestBudget:
    """A sliding window shared by catalog, prices, names, regions and artwork metadata."""

    def __init__(self, *, limit=18, window=60.0, clock=time.monotonic):
        self.limit = limit
        self.window = window
        self.clock = clock
        self._lock = threading.Lock()
        self._sent: deque[float] = deque()
        self._blocked = 0.0

    def acquire(self):
        # Never leave old searches queued for a minute after the user has left.
        with self._lock:
            now = self.clock()
            while self._sent and self._sent[0] <= now - self.window:
                self._sent.popleft()
            if now < self._blocked or len(self._sent) >= self.limit:
                raise RateLimited("catalog temporarily rate limited")
            self._sent.append(now)

    def pause(self, value: str):
        try:
            delay = int(value) if value.strip().isascii() and value.strip().isdigit() else (
                email.utils.parsedate_to_datetime(value).timestamp() - time.time()
            )
            delay = min(max(delay, 1), 86400)
        except (AttributeError, OSError, TypeError, ValueError, OverflowError):
            delay = self.window
        with self._lock:
            self._blocked = max(self._blocked, self.clock() + delay)


budget = RequestBudget()


def checked_host(url: str, hosts: tuple[str, ...]) -> str:
    if not url or len(url) > 8192 or any(ord(ch) <= 32 or ch in "\\\x7f" for ch in url):
        raise ValueError("invalid public URL")
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname
    if (parts.scheme != "https" or not host or parts.username is not None or
            parts.port not in (None, 443) or parts.fragment or
            not any(host == h or (h.startswith(".") and host.endswith(h)) for h in hosts)):
        raise ValueError("untrusted public URL")
    return host


class _ManualRedirects(urllib.request.HTTPRedirectHandler):
    # The default implementation drains potentially unbounded redirect bodies.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def open_public(request: urllib.request.Request, *, timeout: float, hosts: tuple[str, ...]):
    url = request.full_url
    if request.get_method() != "GET" or request.data is not None:
        raise ValueError("public transport only supports GET")
    headers = dict(request.header_items())
    if any(name.lower() not in ("user-agent", "accept") for name in headers):
        raise ValueError("unexpected public request header")
    opener = urllib.request.build_opener(_ManualRedirects())
    opener.addheaders = []
    deadline = time.monotonic() + timeout
    for hop in range(4):
        host = checked_host(url, hosts)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("public request timed out")
        if host == ITUNES:
            budget.acquire()
        try:
            # Reconstruct each request without inheriting proxy or origin headers.
            response = opener.open(urllib.request.Request(url, headers=headers), timeout=remaining)
        except urllib.error.HTTPError as exc:
            exc.close()
            location = (exc.headers or {}).get("Location")
            if exc.code in (301, 302, 303, 307, 308) and location and hop < 3:
                url = urllib.parse.urljoin(url, location)
                continue
            if host == ITUNES and exc.code in (429, 503):
                budget.pause((exc.headers or {}).get("Retry-After", ""))
            raise
        except http.client.HTTPException as exc:
            raise urllib.error.URLError("invalid HTTP response") from exc
        try:
            checked_host(response.geturl(), hosts)
            if response.status != 200:
                raise urllib.error.URLError("unexpected HTTP status")
        except Exception:
            response.close()
            raise
        return response
    raise urllib.error.URLError("redirect limit exceeded")


def _unique_fields(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON field")
        obj[key] = value
    return obj


def parse_json(payload: bytes | str):
    """Do not accept ambiguous fields, non-finite JSON or noisy tool output."""
    def reject(value):
        raise ValueError("invalid JSON constant")
    def number(text):
        value = float(text)
        mantissa = text.lower().split("e")[0]
        if not math.isfinite(value) or (value == 0 and any(c in "123456789" for c in mantissa)):
            raise ValueError("JSON number outside supported range")
        return value
    try:
        return json.loads(payload, object_pairs_hook=_unique_fields, parse_constant=reject, parse_float=number)
    except RecursionError:
        raise ValueError("JSON nesting limit exceeded") from None


def result_rows(data: object) -> list[dict]:
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise ValueError("invalid lookup response")
    rows = data["results"]
    count = data.get("resultCount", len(rows))
    if type(count) is not int or count != len(rows) or any(not isinstance(r, dict) for r in rows):
        raise ValueError("inconsistent lookup response")
    return rows


def read_limited(response, max_bytes=_JSON_LIMIT) -> bytes:
    length = getattr(response, "headers", {}).get("Content-Length")
    if length and not 0 <= int(length) <= max_bytes:
        raise ValueError("invalid HTTP length")
    try:
        raw = response.read(max_bytes + 1)
    except http.client.HTTPException as exc:
        raise urllib.error.URLError("incomplete response") from exc
    if len(raw) > max_bytes or (length and len(raw) != int(length)):
        raise ValueError("invalid response size")
    return raw


def price(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        v = float(value)
    except OverflowError:
        return None
    return v if math.isfinite(v) and v >= 0 else None
