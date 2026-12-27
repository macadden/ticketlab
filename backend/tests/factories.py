"""Test data factories (backend rules, "Testing": factories, no shared mutable fixtures)."""

from typing import Any

import pytest

from app.infrastructure.settings import Runtime, Settings

# Placeholder test passwords: not secrets, never used outside tests.
TEST_PASSWORDS = {
    "db_app_password": "test-app-password",
    "db_migrator_password": "test-migrator-password",
    "redis_password": "test-redis-password",
    "rabbitmq_password": "test-rabbitmq-password",
    "identity_pepper": "test-identity-pepper-0123456789abcdef",
}
TEST_JWT_DEV_SECRET = "test-jwt-dev-secret-0123456789abcdef"
TEST_ORIGIN_SECRET = "test-origin-verify-current"
TEST_API_GATEWAY_HOST = "abc123.execute-api.us-east-1.amazonaws.com"

# Points at a port where nothing listens, so unit tests never reach a real service by accident.
UNREACHABLE = {
    "db_host": "127.0.0.1",
    "db_port": 1,
    "redis_host": "127.0.0.1",
    "redis_port": 1,
    "rabbitmq_host": "127.0.0.1",
    "rabbitmq_port": 1,
}


def make_settings(runtime: Runtime = "local", **overrides: Any) -> Settings:
    values: dict[str, Any] = {**TEST_PASSWORDS, **UNREACHABLE}
    if runtime == "aws":
        values["db_sslmode"] = "verify-full"
        # AwsInfrastructure refuses anything else (docs/spec/14-logging.md, "Implementation").
        values["log_format"] = "json"
        # require_api_settings(): the aws API does not start without them (S-01, S-15).
        values["origin_verify_secret"] = (TEST_ORIGIN_SECRET,)
        values["trusted_hosts"] = ("localhost", "api", TEST_API_GATEWAY_HOST)
    else:
        # The test fixtures are the only place log_strict is on: an unknown log key raises.
        values["log_strict"] = True
        values["jwt_dev_secret"] = TEST_JWT_DEV_SECRET
    values.update(overrides)
    return Settings(runtime=runtime, **values)


def set_required_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide every required variable except TICKETLAB_RUNTIME, so tests isolate that one."""
    for name, value in TEST_PASSWORDS.items():
        monkeypatch.setenv(f"TICKETLAB_{name.upper()}", value)
