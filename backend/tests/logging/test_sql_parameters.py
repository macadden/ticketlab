"""Bound SQL values never reach a stack trace (S-26, S-28)."""

import ast
import traceback
from pathlib import Path

import asyncpg
import pytest
import sqlalchemy.exc

from app.infrastructure.db.engine import create_app_engine
from app.infrastructure.logging.processors import Redact
from tests.factories import make_settings

pytestmark = pytest.mark.logging


async def test_database_errors_hide_the_bound_values() -> None:
    engine = create_app_engine(make_settings("local"))
    try:
        assert engine.sync_engine.hide_parameters is True
        error = sqlalchemy.exc.DBAPIError.instance(
            "INSERT INTO users VALUES ($1, $2)",
            ("subject-1234", "josé@exámple.com"),
            RuntimeError("deadlock detected"),
            Exception,
            hide_parameters=engine.sync_engine.hide_parameters,
        )
    finally:
        await engine.dispose()
    rendered = "".join(traceback.format_exception(error))
    assert "subject-1234" not in rendered and "josé" not in rendered


def test_postgres_detail_is_redacted_even_over_several_lines() -> None:
    driver = asyncpg.NotNullViolationError("null value in column")
    driver.detail = (
        "Failing row contains (subject-1234, josé@exámple.com, first line\nsecond line)."
    )
    try:
        try:
            raise driver
        except asyncpg.PostgresError as exc:
            raise sqlalchemy.exc.IntegrityError(
                "INSERT INTO users", None, exc, hide_parameters=True
            ) from exc
    except sqlalchemy.exc.IntegrityError as exc:
        raw = "".join(traceback.format_exception(exc))
    assert raw.count("subject-1234") == 2, "the error no longer carries DETAIL: test is void"
    rendered = Redact().text(raw)
    for leaked in ("subject-1234", "josé", "first line", "second line"):
        assert leaked not in rendered
    assert "null value in column" in rendered and "[SQL: INSERT INTO users]" in rendered


def test_the_alembic_engine_hides_them_too() -> None:
    # env.py runs migrations when imported, so its source is checked.
    env = Path(__file__).resolve().parents[2] / "app/infrastructure/db/alembic/env.py"
    [call] = [
        node
        for node in ast.walk(ast.parse(env.read_text()))
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "create_async_engine"
    ]
    options = {k.arg: k.value.value for k in call.keywords if isinstance(k.value, ast.Constant)}
    assert options.get("hide_parameters") is True
