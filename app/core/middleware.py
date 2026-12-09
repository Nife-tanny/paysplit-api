"""Request ID + access log middleware.

Every request gets a unique ID. It is returned in the X-Request-ID response
header, included in error bodies and attached to every log line written while
handling that request. When something goes wrong, one ID links the user's
error message to the exact log lines.

It also writes one "request" log line per request (method, path, status,
duration). We use this INSTEAD of uvicorn's access log (started with
--no-access-log) because uvicorn logs the full URL including the query string,
and the email-verification link carries its token in the query string.
Tokens must never reach the logs, so we log the path only.
"""

import time
import uuid
from collections.abc import Awaitable, Callable

import structlog
from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.logging import get_logger

REQUEST_ID_HEADER = "X-Request-ID"
logger = get_logger("app.access")


class RequestIdMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        incoming = request.headers.get(REQUEST_ID_HEADER, "")
        # Accept a client-supplied ID only if it is short and simple (avoids log injection).
        request_id = incoming if 0 < len(incoming) <= 64 and incoming.replace("-", "").isalnum() else uuid.uuid4().hex
        request.state.request_id = request_id
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=request_id)
        started = time.perf_counter()
        response = await call_next(request)
        response.headers[REQUEST_ID_HEADER] = request_id
        logger.info(
            "request",
            method=request.method,
            path=request.url.path,  # path only, never the query string
            status=response.status_code,
            duration_ms=round((time.perf_counter() - started) * 1000, 1),
        )
        return response
