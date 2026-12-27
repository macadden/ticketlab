"""Alembic environment: async, on asyncpg, as ticketlab_migrator (S-11, ADR 0011).

asyncio.run() here is Alembic's own entry point for one CLI invocation, not a per-task loop.
The API never runs Alembic; migrations run from a one-off command (08-aws.md).
"""

import asyncio

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from app.infrastructure.db import models  # noqa: F401 - registers every table on Base.metadata
from app.infrastructure.db.base import Base
from app.infrastructure.db.engine import connect_args, database_url
from app.infrastructure.settings import Settings, load_settings

target_metadata = Base.metadata


def run_migrations_offline(settings: Settings) -> None:
    # Offline mode only renders SQL; the URL never carries the password.
    context.configure(
        url=database_url(settings, migrator=True).render_as_string(hide_password=True),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection, target_metadata=target_metadata, compare_server_default=True
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online(settings: Settings) -> None:
    engine = create_async_engine(
        database_url(settings, migrator=True),
        connect_args=connect_args(settings),
        hide_parameters=True,  # S-26, as in the app engine
        poolclass=pool.NullPool,
    )
    try:
        async with engine.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await engine.dispose()


def main() -> None:
    settings = load_settings()
    if context.is_offline_mode():
        run_migrations_offline(settings)
    else:
        asyncio.run(run_migrations_online(settings))


main()
