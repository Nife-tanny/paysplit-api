"""Health check.

Render calls this to decide whether a new deploy is healthy, and the GitHub
Actions keep-alive job calls it so the free instance doesn't fall asleep.
It must be cheap and must never expose configuration or secrets.
"""

from datetime import UTC, datetime

from fastapi import APIRouter
from pydantic import BaseModel

from app import __version__
from app.core.config import get_settings

router = APIRouter(tags=["Health"])


class HealthResponse(BaseModel):
    status: str
    version: str
    environment: str
    time: datetime


@router.get("/health", response_model=HealthResponse, summary="Liveness check")
def health() -> HealthResponse:
    """Returns 200 when the API process is up. Does not touch the database or providers."""
    return HealthResponse(
        status="ok",
        version=__version__,
        environment=get_settings().environment,
        time=datetime.now(UTC),
    )
