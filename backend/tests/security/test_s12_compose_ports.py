"""S-12: in the local stack only loopback ports are published, and Redis and AMQP never are."""

import re

from tests.compose import compose_services, worker_queues


def test_s12_every_published_port_binds_to_loopback() -> None:
    for name, service in compose_services().items():
        for mapping in service.get("ports", []):
            assert str(mapping).startswith("127.0.0.1:"), f"{name}: {mapping}"


def test_s12_redis_and_amqp_are_not_published() -> None:
    services = compose_services()
    assert "ports" not in services["redis"]
    published = [str(m) for m in services["rabbitmq"].get("ports", [])]
    assert not any(m.endswith(":5672") for m in published), published


def test_s12_redis_and_rabbitmq_require_credentials() -> None:
    services = compose_services()
    assert "--requirepass" in " ".join(services["redis"]["command"])
    rabbit_env = services["rabbitmq"]["environment"]
    assert rabbit_env["RABBITMQ_DEFAULT_USER"] == "ticketlab"
    assert rabbit_env["RABBITMQ_DEFAULT_VHOST"] == "ticketlab"
    assert rabbit_env["RABBITMQ_DEFAULT_PASS"].startswith("${TICKETLAB_RABBITMQ_PASSWORD:?")


def test_s11_app_containers_never_receive_the_migrator_password() -> None:
    services = compose_services()
    for name in ("api", "worker-default", "worker-payments", "beat"):
        assert "TICKETLAB_DB_MIGRATOR_PASSWORD" not in services[name]["environment"], name


def test_s11_every_worker_receives_exactly_the_secrets_it_needs() -> None:
    services = compose_services()
    needed = {
        "TICKETLAB_DB_APP_PASSWORD",
        "TICKETLAB_REDIS_PASSWORD",
        "TICKETLAB_RABBITMQ_PASSWORD",
        "TICKETLAB_IDENTITY_PEPPER",
    }
    assert set(worker_queues()) == {"worker-default", "worker-payments"}
    for name in worker_queues():
        # Every ${VAR} of the service, under whatever name the container sees it.
        assert set(re.findall(r"\$\{(\w+)", str(services[name]))) == needed, name


def test_s14_only_the_api_receives_the_dev_token_key() -> None:
    holders = {
        name
        for name, service in compose_services().items()
        if "TICKETLAB_JWT_DEV_SECRET" in service.get("environment", {})
    }
    assert holders == {"api"}
