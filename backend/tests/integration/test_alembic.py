"""Alembic runs through the async env.py on asyncpg as ticketlab_migrator (ADR 0011, S-11)."""

import os
import subprocess
import sys
from pathlib import Path

from app.infrastructure.settings import Settings
from tests.integration.conftest import Stack

BACKEND_DIR = Path(__file__).resolve().parents[2]


def _env(settings: Settings, *, migrator: bool = True) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("TICKETLAB_")}
    if migrator and settings.db_migrator_password is not None:
        env["TICKETLAB_DB_MIGRATOR_PASSWORD"] = settings.db_migrator_password.get_secret_value()
    env.update(
        {
            "TICKETLAB_RUNTIME": "local",
            "TICKETLAB_DB_HOST": settings.db_host,
            "TICKETLAB_DB_PORT": str(settings.db_port),
            "TICKETLAB_DB_APP_PASSWORD": settings.db_app_password.get_secret_value(),
            "TICKETLAB_REDIS_HOST": settings.redis_host,
            "TICKETLAB_REDIS_PORT": str(settings.redis_port),
            "TICKETLAB_REDIS_PASSWORD": settings.redis_password.get_secret_value(),
            "TICKETLAB_RABBITMQ_HOST": settings.rabbitmq_host,
            "TICKETLAB_RABBITMQ_PORT": str(settings.rabbitmq_port),
            "TICKETLAB_RABBITMQ_PASSWORD": settings.rabbitmq_password.get_secret_value(),
        }
    )
    return env


def _alembic(stack: Stack, *args: str, migrator: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND_DIR,
        env=_env(stack.settings, migrator=migrator),
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_upgrade_head_runs_on_the_async_env(stack: Stack) -> None:
    result = _alembic(stack, "upgrade", "head")
    assert result.returncode == 0, result.stderr[-2000:]


def _revision_ids(output: str) -> set[str]:
    return {line.split()[0] for line in output.splitlines() if line.strip()}


def test_current_equals_heads_after_upgrade(stack: Stack) -> None:
    assert _alembic(stack, "upgrade", "head").returncode == 0
    heads = _alembic(stack, "heads")
    current = _alembic(stack, "current")
    assert heads.returncode == 0 and current.returncode == 0, current.stderr[-2000:]
    # Holds with no revisions (Day 1B) and after every later one: one head, and it is applied.
    assert len(_revision_ids(heads.stdout)) <= 1
    assert _revision_ids(current.stdout) == _revision_ids(heads.stdout)


def test_alembic_without_the_migrator_password_fails_closed(stack: Stack) -> None:
    result = _alembic(stack, "upgrade", "head", migrator=False)
    assert result.returncode != 0
    assert "ConfigurationError" in result.stderr
    for name, value in stack.passwords.items():
        assert value not in result.stderr + result.stdout, name
