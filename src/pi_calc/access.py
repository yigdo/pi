"""HTTP Basic credentials and bounded, process-local token-bucket limits."""
from __future__ import annotations

import base64
import binascii
import math
import os
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

from starlette.responses import JSONResponse

CHALLENGE = 'Basic realm="pi-calc", charset="UTF-8"'
CONTROL_PATHS = {"/start", "/stop", "/v1/start", "/v1/stop"}
SCAN_PATHS = {"/v1/search", "/v1/search/count", "/v1/stats"}


@dataclass(frozen=True)
class AccessConfig:
    username: str
    password: str = field(repr=False)
    requests_per_minute: int = 120
    scans_per_minute: int = 12
    controls_per_minute: int = 12
    downloads_per_minute: int = 3
    failed_auth_per_minute: int = 10
    stream_concurrency: int = 2
    download_concurrency: int = 1

    def __post_init__(self):
        if (not self.username or ":" in self.username or
            not self.username.isascii() or not self.username.isprintable()):
            raise ValueError("PI_AUTH_USER must be printable ASCII without a colon")
        if (not self.password.isascii() or not self.password.isprintable() or
            len(self.password) < 16 or len(self.password) > 512):
            raise ValueError("Set a strong printable ASCII PI_AUTH_PASSWORD (16–512 characters)")
        if len(self.username) > 128:
            raise ValueError("PI_AUTH_USER too long")
        limits = (self.requests_per_minute, self.scans_per_minute, self.controls_per_minute,
                  self.downloads_per_minute, self.failed_auth_per_minute,
                  self.stream_concurrency, self.download_concurrency)
        if any(value < 1 for value in limits):
            raise ValueError("Rate and concurrency limits must be positive")

    @classmethod
    def from_env(cls):
        password = os.getenv("PI_AUTH_PASSWORD", "")
        password_file = os.getenv("PI_AUTH_PASSWORD_FILE", "")
        if password_file:
            if password:
                raise ValueError("Set only one of PI_AUTH_PASSWORD and PI_AUTH_PASSWORD_FILE")
            password = Path(password_file).read_text().rstrip("\r\n")
        return cls(
            username=os.getenv("PI_AUTH_USER", "admin"), password=password,
            requests_per_minute=int(os.getenv("PI_RATE_REQUESTS", "120")),
            scans_per_minute=int(os.getenv("PI_RATE_SCANS", "12")),
            controls_per_minute=int(os.getenv("PI_RATE_CONTROLS", "12")),
            downloads_per_minute=int(os.getenv("PI_RATE_DOWNLOADS", "3")),
            failed_auth_per_minute=int(os.getenv("PI_RATE_FAILED_AUTH", "10")),
            stream_concurrency=int(os.getenv("PI_STREAM_CONCURRENCY", "2")),
            download_concurrency=int(os.getenv("PI_DOWNLOAD_CONCURRENCY", "1")),
        )

    def valid(self, headers):
        values = [value for key, value in headers if key.lower() == b"authorization"]
        if len(values) != 1 or len(values[0]) > 2048:
            return False
        try:
            scheme, blob = values[0].split(None, 1)
            if scheme.lower() != b"basic":
                return False
            user, password = base64.b64decode(blob, validate=True).split(b":", 1)
        except (ValueError, binascii.Error):
            return False
        return bool(secrets.compare_digest(user, self.username.encode("ascii")) &
                    secrets.compare_digest(password, self.password.encode("ascii")))


class TokenBuckets:
    """One-minute bursts, continuous refill, bounded LRU for client IPs."""
    def __init__(self, max_keys=4096, clock=time.monotonic):
        self.max_keys = max_keys
        self.clock = clock
        self.buckets = OrderedDict()
        self.lock = threading.Lock()

    def retry_if_empty(self, key, capacity):
        """Gate further guesses even if a subsequent guess would be correct."""
        with self.lock:
            previous = self.buckets.get(key)
            if previous is None:
                return 0
            tokens, at = previous
            tokens = min(float(capacity), tokens+max(0, self.clock()-at)*capacity/60)
            return 0 if tokens >= 1 else max(1, math.ceil((1-tokens)*60/capacity))

    def consume(self, key, capacity):
        """Return zero on success or seconds before another token is available."""
        with self.lock:
            now = self.clock()
            tokens, previous = self.buckets.pop(key, (float(capacity), now))
            tokens = min(float(capacity), tokens+max(0, now-previous)*capacity/60)
            if tokens >= 1:
                tokens -= 1
                retry = 0
            else:
                retry = max(1, math.ceil((1-tokens)*60/capacity))
            self.buckets[key] = (tokens, now)
            while len(self.buckets) > self.max_keys:
                self.buckets.popitem(last=False)
            return retry


class AccessMiddleware:
    """ASGI middleware; does not buffer SSE or file downloads."""
    def __init__(self, app):
        self.app = app
        self.auth_failures = TokenBuckets()
        self.authorized = TokenBuckets(max_keys=8)
        self.streams = 0
        self.downloads = 0

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"].rstrip("/") or "/"
        if path == "/health":
            return await self.app(scope, receive, send)
        config = scope["app"].state.access

        async def deny(status, detail, headers=None):
            response = JSONResponse({"detail": detail}, status_code=status,
                                    headers={"Cache-Control": "no-store", **(headers or {})})
            await response(scope, receive, send)

        # Use peer IP; never trust attacker-supplied forwarded headers. Once
        # exhausted, reject further attempts before checking credentials.
        ip = (scope.get("client") or ("unknown", 0))[0]
        retry = self.auth_failures.retry_if_empty(ip, config.failed_auth_per_minute)
        if retry:
            return await deny(429, "Too many authentication failures",
                              {"Retry-After": str(retry)})
        if not config.valid(scope["headers"]):
            self.auth_failures.consume(ip, config.failed_auth_per_minute)
            return await deny(401, "Valid HTTP Basic credentials required",
                              {"WWW-Authenticate": CHALLENGE})

        retry = self.authorized.consume("all", config.requests_per_minute)
        if not retry:
            if path in SCAN_PATHS:
                retry = self.authorized.consume("scans", config.scans_per_minute)
            elif path in CONTROL_PATHS:
                retry = self.authorized.consume("controls", config.controls_per_minute)
            elif path == "/v1/download":
                retry = self.authorized.consume("downloads", config.downloads_per_minute)
        if retry:
            return await deny(429, "Rate limit exceeded", {"Retry-After": str(retry)})

        # Protect long-lived or very large responses, not just their request rate.
        stream = path == "/v1/progress/stream"
        download = path == "/v1/download"
        if stream and self.streams >= config.stream_concurrency:
            return await deny(429, "Too many progress streams", {"Retry-After": "2"})
        if download and self.downloads >= config.download_concurrency:
            return await deny(429, "Download capacity busy", {"Retry-After": "5"})
        self.streams += int(stream)
        self.downloads += int(download)

        async def send_no_cache(message):
            if message["type"] == "http.response.start":
                # Never cache authenticated content, including behind a proxy.
                headers = [(k,v) for k,v in message.get("headers", []) if k.lower() != b"cache-control"]
                message = {**message, "headers": headers+[(b"cache-control", b"no-store")]}
            await send(message)
        try:
            await self.app(scope, receive, send_no_cache)
        finally:
            self.streams -= int(stream)
            self.downloads -= int(download)
