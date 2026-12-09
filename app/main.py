"""FastAPI application entry point.

`uvicorn app.main:app` starts the server. create_app() builds the app so tests
can create a fresh instance too.
"""

import sentry_sdk
from fastapi import FastAPI

from app import __version__
from app.api import health, webhooks
from app.core.config import get_settings
from app.core.errors import ErrorResponse, register_error_handlers
from app.core.logging import configure_logging, get_logger
from app.core.middleware import RequestIdMiddleware

API_DESCRIPTION = """
PaySplit routes a user's **confirmed** salary into savings wallets and external
beneficiaries, following rules the user sets.

**Money** is always an integer number of kobo (1 NGN = 100 kobo), with the
currency stated explicitly. Floats are never used for money.

**Errors** always use the same shape: `{"error": {"code", "message", "details", "request_id"}}`.
"""


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)

    if settings.sentry_dsn:
        # send_default_pii=False: Sentry must not receive user emails, IPs or request bodies.
        sentry_sdk.init(
            dsn=settings.sentry_dsn.get_secret_value(),
            environment=settings.environment,
            release=__version__,
            send_default_pii=False,
            traces_sample_rate=0.0,
        )

    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        description=API_DESCRIPTION,
        # Every endpoint documents the shared error shape.
        responses={422: {"model": ErrorResponse, "description": "Validation error"}},
    )
    app.add_middleware(RequestIdMiddleware)
    register_error_handlers(app)
    app.include_router(health.router)
    app.include_router(webhooks.router)

    get_logger(__name__).info("app_started", environment=settings.environment, version=__version__)
    return app


app = create_app()
