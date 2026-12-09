"""Rate limiting: "at most N requests per time window" for sensitive endpoints.

Why: without it, an attacker can try thousands of passwords a minute, or make
us send thousands of emails (which costs money and gets our sender blocked).

How it works (sliding window): for each key (e.g. "login:<client IP>") we keep
the times of recent requests. If there are already N inside the window, the
request is refused with 429 Too Many Requests and a Retry-After header.

Limitation, on purpose: counts live in this process's memory. That is correct
for ONE server instance (our Render free plan). With several instances you
would move the counts to Redis so all instances share them. Per-account limits
that must survive restarts (e.g. emails per hour) are counted in the database
instead (see app/services/auth.py).
"""

import math
import threading
import time
from collections import deque
from dataclasses import dataclass

from fastapi import Request

from app.core.config import get_settings
from app.core.errors import AppError


class SlidingWindowLimiter:
    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()  # endpoints run in a thread pool, so guard the dict

    def hit(self, key: str, limit: int, window_seconds: int) -> int | None:
        """Record a request. Returns None if allowed, or seconds to wait if over the limit."""
        now = time.monotonic()
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and hits[0] <= now - window_seconds:
                hits.popleft()
            if len(hits) >= limit:
                return max(1, math.ceil(hits[0] + window_seconds - now))
            hits.append(now)
            return None

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


limiter = SlidingWindowLimiter()


def client_ip(request: Request) -> str:
    header = get_settings().client_ip_header
    if header and request.headers.get(header):
        return request.headers[header].strip()[:45]
    # uvicorn --proxy-headers (see render.yaml) puts the address from X-Forwarded-For here.
    return request.client.host if request.client else "unknown"


@dataclass(frozen=True)
class RateLimit:
    """FastAPI dependency. Example: Depends(RateLimit("login", limit=10, window_seconds=60))."""

    name: str
    limit: int
    window_seconds: int

    def __call__(self, request: Request) -> None:
        if not get_settings().rate_limit_enabled:
            return
        retry_after = limiter.hit(f"{self.name}:{client_ip(request)}", self.limit, self.window_seconds)
        if retry_after is not None:
            raise AppError(
                "rate_limited",
                "Too many requests. Please wait and try again.",
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
