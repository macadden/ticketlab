"""S-11: scripts/bootstrap_db_roles.sql creates a DML-only app role and a DDL migrator role.

S-16: role passwords reach the server only as SCRAM verifiers computed on the client, so no
cleartext password ever appears in the server log (the container logs every statement).
"""

import pytest
import sqlalchemy.exc
from sqlalchemy import URL, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.infrastructure.db.engine import database_url
from tests.integration.conftest import Stack

ROLE_PASSWORDS = ("db_app_password", "db_migrator_password")


async def _run(url: URL, sql: str, *, scalar: bool = True, rows: bool = False) -> object:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as connection:
            result = await connection.execute(text(sql))
            if rows:
                return [tuple(row) for row in result]
            return result.scalar() if scalar else None
    finally:
        await engine.dispose()


def _app(stack: Stack) -> URL:
    return database_url(stack.settings)


def _migrator(stack: Stack) -> URL:
    return database_url(stack.settings, migrator=True)


def _superuser(stack: Stack) -> URL:
    return database_url(stack.settings).set(
        username="postgres", password=stack.passwords["postgres"]
    )


def _postgres_logs(stack: Stack) -> str:
    stdout, stderr = stack.postgres.get_logs()
    return (stdout + stderr).decode(errors="replace")


async def test_s11_app_role_has_the_spec_timeouts(stack: Stack) -> None:
    assert await _run(_app(stack), "SHOW statement_timeout") == "5s"
    assert await _run(_app(stack), "SHOW idle_in_transaction_session_timeout") == "30s"


async def test_s11_app_role_cannot_run_ddl(stack: Stack) -> None:
    with pytest.raises(sqlalchemy.exc.ProgrammingError, match="permission denied"):
        await _run(_app(stack), "CREATE TABLE s11_probe (id integer)", scalar=False)


async def test_s11_app_role_cannot_create_schemas_or_temp_tables(stack: Stack) -> None:
    with pytest.raises(sqlalchemy.exc.ProgrammingError, match="permission denied"):
        await _run(_app(stack), "CREATE SCHEMA s11_probe", scalar=False)
    with pytest.raises(sqlalchemy.exc.ProgrammingError, match="permission denied"):
        await _run(_app(stack), "CREATE TEMP TABLE s11_probe (id integer)", scalar=False)


async def test_s11_roles_have_no_elevated_attributes(stack: Stack) -> None:
    rows = await _run(
        _superuser(stack),
        "SELECT rolname, rolsuper, rolcreatedb, rolcreaterole FROM pg_roles"
        " WHERE rolname IN ('ticketlab_app', 'ticketlab_migrator') ORDER BY rolname",
        rows=True,
    )
    assert rows == [
        ("ticketlab_app", False, False, False),
        ("ticketlab_migrator", False, False, False),
    ]


async def test_s11_migrator_owns_the_public_schema_and_can_run_ddl(stack: Stack) -> None:
    owner = await _run(
        _app(stack), "SELECT nspowner::regrole::text FROM pg_namespace WHERE nspname = 'public'"
    )
    assert owner == "ticketlab_migrator"
    await _run(_migrator(stack), "CREATE TABLE s11_migrator_probe (id integer)", scalar=False)
    await _run(_migrator(stack), "DROP TABLE s11_migrator_probe", scalar=False)


async def test_s16_passwords_are_stored_as_scram_verifiers(stack: Stack) -> None:
    rows = await _run(
        _superuser(stack),
        "SELECT rolname, left(rolpassword, 14) FROM pg_authid"
        " WHERE rolname IN ('ticketlab_app', 'ticketlab_migrator') ORDER BY rolname",
        rows=True,
    )
    assert rows == [("ticketlab_app", "SCRAM-SHA-256$"), ("ticketlab_migrator", "SCRAM-SHA-256$")]


def test_s16_no_cleartext_role_password_reaches_the_server_log(stack: Stack) -> None:
    logs = _postgres_logs(stack)
    assert "ALTER ROLE ticketlab_app" in logs, "log_statement=all is not active"
    for name in ROLE_PASSWORDS:
        assert stack.passwords[name] not in logs


async def test_s11_bootstrap_is_idempotent(stack: Stack) -> None:
    # Re-run the same initdb hook (also the password-rotation path): it must succeed, keep the
    # roles working and still never send a cleartext password.
    code, output = stack.postgres.exec(["sh", "/docker-entrypoint-initdb.d/10-bootstrap-roles.sh"])
    assert code == 0, output.decode(errors="replace")
    assert await _run(_app(stack), "SELECT 1") == 1
    assert await _run(_migrator(stack), "SELECT 1") == 1
    logs = _postgres_logs(stack)
    for name in ROLE_PASSWORDS:
        assert stack.passwords[name] not in logs
