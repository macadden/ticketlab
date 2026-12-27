"""A new Alembic revision passes the backend's ruff check and format (make lint)."""

import os
import subprocess
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

BACKEND_DIR = Path(__file__).resolve().parents[2]


def test_generated_revision_is_lint_clean(tmp_path: Path) -> None:
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    default_versions = BACKEND_DIR / "app" / "infrastructure" / "db" / "alembic" / "versions"
    # alembic.ini sets path_separator = os, so locations are joined with os.pathsep.
    config.set_main_option(
        "version_locations", os.pathsep.join([str(default_versions), str(tmp_path)])
    )
    [head] = ScriptDirectory.from_config(config).get_heads()
    command.revision(config, message="probe revision", version_path=str(tmp_path))
    [revision] = list(tmp_path.glob("*.py"))
    ruff = BACKEND_DIR / ".venv" / "bin" / "ruff"
    check = subprocess.run(
        [str(ruff), "check", "--config", str(BACKEND_DIR / "pyproject.toml"), str(revision)],
        capture_output=True,
        text=True,
    )
    assert check.returncode == 0, check.stdout
    fmt = subprocess.run(
        [
            str(ruff),
            "format",
            "--check",
            "--config",
            str(BACKEND_DIR / "pyproject.toml"),
            str(revision),
        ],
        capture_output=True,
        text=True,
    )
    assert fmt.returncode == 0, fmt.stdout
    assert f"Revises: {head}" in revision.read_text()
