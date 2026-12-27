"""upgrade -> downgrade -> upgrade, only ever in its own throwaway container.

The container is created here and destroyed at the end; the settings come from its mapped port, so
the downgrade can never reach the compose database or the shared test stack.
"""

import asyncio
import secrets
from collections.abc import Iterator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from app.infrastructure.db.base import Base
from app.infrastructure.db.engine import database_url
from app.infrastructure.settings import Settings
from tests.factories import make_settings
from tests.integration.alembic_cli import run_alembic
from tests.integration.conftest import (
    REPO_DIR,
    _retry,
    _select_one,
    compose_images,
    docker_unavailable_reason,
)

SCHEMA = """
SELECT 'column', table_name || '.' || column_name || ' ' || data_type || ' ' || is_nullable
       || ' ' || coalesce(column_default, '') || ' ' || coalesce(character_maximum_length, 0)
  FROM information_schema.columns WHERE table_schema = 'public' AND table_name <> 'alembic_version'
UNION ALL SELECT 'index', indexdef FROM pg_indexes
  WHERE schemaname = 'public' AND tablename <> 'alembic_version'
UNION ALL SELECT 'constraint', conrelid::regclass || ' ' || conname || ' '
       || pg_get_constraintdef(oid) FROM pg_constraint
  WHERE connamespace = 'public'::regnamespace AND conrelid <> 'alembic_version'::regclass
UNION ALL SELECT 'grant', table_name || ' ' || privilege_type
  FROM information_schema.role_table_grants WHERE grantee = 'ticketlab_app'
"""


@pytest.fixture
def throwaway() -> Iterator[Settings]:
    reason = docker_unavailable_reason()
    if reason is not None:
        pytest.skip(reason)
    app_password, migrator_password = secrets.token_hex(16), secrets.token_hex(16)
    postgres = (
        DockerContainer(compose_images()["postgres"])
        .with_env("POSTGRES_USER", "postgres")
        .with_env("POSTGRES_PASSWORD", secrets.token_hex(16))
        .with_env("POSTGRES_DB", "ticketlab")
        .with_env("TICKETLAB_DB_APP_PASSWORD", app_password)
        .with_env("TICKETLAB_DB_MIGRATOR_PASSWORD", migrator_password)
        .with_volume_mapping(
            str(REPO_DIR / "infra" / "postgres" / "initdb"), "/docker-entrypoint-initdb.d", "ro"
        )
        .with_volume_mapping(str(REPO_DIR / "scripts"), "/ticketlab-scripts", "ro")
        .with_exposed_ports(5432)
        .waiting_for(LogMessageWaitStrategy("init process complete"))
    )
    with postgres:
        settings = make_settings(
            "local",
            db_host=postgres.get_container_host_ip(),
            db_port=int(postgres.get_exposed_port(5432)),
            db_app_password=app_password,
            db_migrator_password=migrator_password,
        )
        _retry(lambda: _select_one(settings), "throwaway PostgreSQL")
        yield settings


def _rows(settings: Settings, sql: str) -> set[tuple[str, ...]]:
    async def query() -> set[tuple[str, ...]]:
        engine = create_async_engine(database_url(settings, migrator=True))
        try:
            async with engine.connect() as connection:
                return {tuple(row) for row in await connection.execute(text(sql))}
        finally:
            await engine.dispose()

    return asyncio.run(query())


def _run(settings: Settings, *args: str) -> None:
    result = run_alembic(settings, *args)
    assert result.returncode == 0, result.stderr[-2000:]


def test_the_schema_survives_a_round_trip(throwaway: Settings) -> None:
    _run(throwaway, "upgrade", "head")
    before = _rows(throwaway, SCHEMA)
    assert len(before) > len(Base.metadata.tables)
    _run(throwaway, "downgrade", "base")
    tables = _rows(throwaway, "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    assert tables == {("alembic_version",)}
    _run(throwaway, "upgrade", "head")
    assert _rows(throwaway, SCHEMA) == before
