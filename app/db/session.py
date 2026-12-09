"""Database connection and per-request sessions.

- The engine is the connection pool, created once per process.
- A Session is one unit of work (usually one HTTP request). get_db() opens one,
  hands it to the endpoint, and always closes it afterwards.
"""

from collections.abc import Iterator
from functools import lru_cache

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings


def to_sqlalchemy_url(url: str) -> str:
    """Neon gives `postgresql://...`; tell SQLAlchemy to use the psycopg 3 driver."""
    for prefix in ("postgresql+psycopg://", "postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    return url


@lru_cache
def get_engine() -> Engine:
    settings = get_settings()
    secret = settings.database_url_pooled or settings.database_url
    if secret is None:
        raise RuntimeError("DATABASE_URL (or DATABASE_URL_POOLED) is not set.")
    return create_engine(
        to_sqlalchemy_url(secret.get_secret_value()),
        pool_pre_ping=True,  # Neon closes idle connections; check before use instead of failing a request
        pool_size=5,
        max_overflow=5,
        # Neon's pooler (PgBouncer) shares server connections between clients, so
        # server-side prepared statements can't be relied on. Turn them off.
        connect_args={"prepare_threshold": None},
    )


@lru_cache
def get_sessionmaker() -> sessionmaker[Session]:
    # expire_on_commit=False: objects stay readable after commit (we return them in responses).
    return sessionmaker(bind=get_engine(), expire_on_commit=False)


def get_db() -> Iterator[Session]:
    """FastAPI dependency: one database session per request."""
    db = get_sessionmaker()()
    try:
        yield db
    finally:
        db.close()
