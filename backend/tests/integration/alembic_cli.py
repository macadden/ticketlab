"""Runs the Alembic CLI in a subprocess configured only by TICKETLAB_* variables."""

import os
import subprocess
import sys
from pathlib import Path

from app.infrastructure.settings import Settings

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
            "TICKETLAB_IDENTITY_PEPPER": settings.identity_pepper.get_secret_value(),
        }
    )
    return env


def run_alembic(
    settings: Settings, *args: str, migrator: bool = True
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND_DIR,
        env=_env(settings, migrator=migrator),
        capture_output=True,
        text=True,
        timeout=120,
    )
