"""S-12: in the local stack only loopback ports are published, and Redis and AMQP never are."""

from pathlib import Path
from typing import Any

import yaml

COMPOSE = Path(__file__).resolve().parents[3] / "infra" / "compose.local.yml"
NEVER_PUBLISHED = {"redis", "rabbitmq:5672"}


def _services() -> dict[str, Any]:
    document: dict[str, Any] = yaml.safe_load(COMPOSE.read_text())
    services: dict[str, Any] = document["services"]
    return services


def test_s12_every_published_port_binds_to_loopback() -> None:
    for name, service in _services().items():
        for mapping in service.get("ports", []):
            assert str(mapping).startswith("127.0.0.1:"), f"{name}: {mapping}"


def test_s12_redis_and_amqp_are_not_published() -> None:
    services = _services()
    assert "ports" not in services["redis"]
    published = [str(m) for m in services["rabbitmq"].get("ports", [])]
    assert not any(m.endswith(":5672") for m in published), published


def test_s12_redis_and_rabbitmq_require_credentials() -> None:
    services = _services()
    assert "--requirepass" in " ".join(services["redis"]["command"])
    rabbit_env = services["rabbitmq"]["environment"]
    assert rabbit_env["RABBITMQ_DEFAULT_USER"] == "ticketlab"
    assert rabbit_env["RABBITMQ_DEFAULT_VHOST"] == "ticketlab"
    assert rabbit_env["RABBITMQ_DEFAULT_PASS"].startswith("${TICKETLAB_RABBITMQ_PASSWORD:?")


def test_s11_app_containers_never_receive_the_migrator_password() -> None:
    services = _services()
    for name in ("api", "worker-default"):
        assert "TICKETLAB_DB_MIGRATOR_PASSWORD" not in services[name]["environment"], name


def test_s14_only_the_api_receives_the_dev_token_key() -> None:
    holders = {
        name
        for name, service in _services().items()
        if "TICKETLAB_JWT_DEV_SECRET" in service.get("environment", {})
    }
    assert holders == {"api"}
