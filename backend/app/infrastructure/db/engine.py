"""Async SQLAlchemy engines on asyncpg (no psycopg; ADR 0011).

The API and each worker process build their own engine when their resources start, never at
import time. The app connects as ticketlab_app; Alembic as ticketlab_migrator (S-11).
"""

from sqlalchemy import URL
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.infrastructure.errors import ConfigurationError
from app.infrastructure.settings import DB_APP_USER, DB_MIGRATOR_USER, Settings

# Small pools: the API and every worker child hold their own (ADR 0011, RDS db.t4g.micro limits).
POOL_SIZE = 2
MAX_OVERFLOW = 2


def database_url(settings: Settings, *, migrator: bool = False) -> URL:
    user = DB_MIGRATOR_USER if migrator else DB_APP_USER
    password = settings.db_migrator_password if migrator else settings.db_app_password
    if password is None:
        # Only Alembic asks for the migrator; without its password it must not start.
        raise ConfigurationError(log_context={"reason": "db_migrator_password_missing"})
    return URL.create(
        "postgresql+asyncpg",
        username=user,
        password=password.get_secret_value(),
        host=settings.db_host,
        port=settings.db_port,
        database=settings.db_name,
    )


def connect_args(settings: Settings) -> dict[str, str]:
    # asyncpg takes libpq-style sslmode names; "verify-full" is enforced in aws (TB3).
    return {"ssl": settings.db_sslmode}


def create_app_engine(settings: Settings) -> AsyncEngine:
    return create_async_engine(
        database_url(settings),
        connect_args=connect_args(settings),
        # Bound values (emails, subjects, titles) never enter an exception or a stack trace (S-26).
        hide_parameters=True,
        pool_size=POOL_SIZE,
        max_overflow=MAX_OVERFLOW,
        pool_pre_ping=True,
    )
