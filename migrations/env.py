"""Alembic environment: connects to the database and runs migrations.

Uses DATABASE_URL (the DIRECT Neon connection, not the pooled one): migrations
take schema locks and run DDL, which should not go through a connection pooler.
"""

from alembic import context
from sqlalchemy import create_engine, pool

import app.models  # noqa: F401 - registers every table on Base.metadata
from app.core.config import get_settings
from app.db.base import Base
from app.db.session import to_sqlalchemy_url

target_metadata = Base.metadata


def _database_url() -> str:
    settings = get_settings()
    secret = settings.database_url or settings.database_url_pooled
    if secret is None:
        raise RuntimeError("Set DATABASE_URL before running migrations.")
    return to_sqlalchemy_url(secret.get_secret_value())


def run_migrations_offline() -> None:
    """`alembic upgrade head --sql`: print the SQL instead of running it."""
    context.configure(url=_database_url(), target_metadata=target_metadata, literal_binds=True, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_database_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
