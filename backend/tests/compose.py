"""The services of infra/compose.local.yml, read as data."""

from pathlib import Path
from typing import Any

import yaml

COMPOSE = Path(__file__).resolve().parents[2] / "infra" / "compose.local.yml"


def compose_services() -> dict[str, Any]:
    document: dict[str, Any] = yaml.safe_load(COMPOSE.read_text())
    services: dict[str, Any] = document["services"]
    return services


def worker_queues() -> dict[str, list[str]]:
    """The -Q list of every Celery worker service."""
    queues = {}
    for name, service in compose_services().items():
        command = service.get("command", [])
        if command[:1] == ["celery"] and "worker" in command:
            queues[name] = command[command.index("-Q") + 1].split(",")
    return queues
