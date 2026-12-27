"""Alembic runs through the async env.py on asyncpg as ticketlab_migrator (ADR 0011, S-11)."""

from tests.integration.alembic_cli import run_alembic
from tests.integration.conftest import Stack


def test_upgrade_head_runs_on_the_async_env(stack: Stack) -> None:
    result = run_alembic(stack.settings, "upgrade", "head")
    assert result.returncode == 0, result.stderr[-2000:]


def _revision_ids(output: str) -> set[str]:
    return {line.split()[0] for line in output.splitlines() if line.strip()}


def test_current_equals_heads_after_upgrade(stack: Stack) -> None:
    assert run_alembic(stack.settings, "upgrade", "head").returncode == 0
    heads = run_alembic(stack.settings, "heads")
    current = run_alembic(stack.settings, "current")
    assert heads.returncode == 0 and current.returncode == 0, current.stderr[-2000:]
    assert len(_revision_ids(heads.stdout)) == 1
    assert _revision_ids(current.stdout) == _revision_ids(heads.stdout)


def test_alembic_without_the_migrator_password_fails_closed(stack: Stack) -> None:
    result = run_alembic(stack.settings, "upgrade", "head", migrator=False)
    assert result.returncode != 0
    assert "ConfigurationError" in result.stderr
    for name, value in stack.passwords.items():
        assert value not in result.stderr + result.stdout, name


def test_models_and_migrations_do_not_drift(migrated_stack: Stack) -> None:
    # Also proves env.py loads the models: with an empty metadata every table would be a drop.
    result = run_alembic(migrated_stack.settings, "check")
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
