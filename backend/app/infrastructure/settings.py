"""Application settings read from environment variables (prefix TICKETLAB_).

Secret names match the keys of the `ticketlab/app` secret in docs/spec/08-aws.md. Locally they come
from the environment (compose interpolates them from infra/.env); in aws the SecretsProvider port
supplies them (Day 8).
"""

import re
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, Field, SecretStr, ValidationError, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict, SettingsError

from app.infrastructure.errors import ConfigurationError

Runtime = Literal["local", "aws"]
DbSslMode = Literal["disable", "verify-full"]
# The `service` field of every log line (docs/spec/14-logging.md, "Line schema"); compose sets it
# per container. A fixed set, so a typo fails startup instead of producing an unknown stream.
ServiceName = Literal["api", "worker-default", "worker-payments", "worker-tickets", "beat"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
LogFormat = Literal["console", "json"]
AppVersion = Annotated[str, Field(min_length=1, max_length=40, pattern=r"^[0-9A-Za-z._-]+$")]

# Fixed identities (S-11, S-12): never configurable, so a deploy cannot fall back to a superuser.
DB_APP_USER = "ticketlab_app"
DB_MIGRATOR_USER = "ticketlab_migrator"
RABBITMQ_USER = "ticketlab"
RABBITMQ_VHOST = "ticketlab"

Port = Annotated[int, Field(ge=1, le=65535)]

PLACEHOLDER_PASSWORDS = frozenset({"change-me"})


def _strong_secret(value: SecretStr) -> SecretStr:
    # Fail closed on empty, short, placeholder or non-printable-ASCII secrets. ASCII keeps the
    # client-side SCRAM verifier of scripts/bootstrap_db_roles.sql identical to the server's.
    secret = value.get_secret_value()
    if secret.lower() in PLACEHOLDER_PASSWORDS:
        raise ValueError("placeholder secret")
    if not (secret.isascii() and secret.isprintable()):
        raise ValueError("secret must be printable ASCII")
    return value


# At least 16 characters; values are never echoed in errors (hide_input_in_errors below).
Secret = Annotated[SecretStr, Field(min_length=16), AfterValidator(_strong_secret)]

# HMAC keys: at least 32 characters, the 256 bits HS256 needs (RFC 7518 section 3.2).
HmacKey = Annotated[SecretStr, Field(min_length=32), AfterValidator(_strong_secret)]


def _exact_host(value: str) -> str:
    # S-15: exact host names only. A wildcard would switch TrustedHostMiddleware off.
    if not re.fullmatch(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?", value):
        raise ValueError("trusted host must be an exact lower-case host name")
    return value


TrustedHost = Annotated[str, Field(max_length=253), AfterValidator(_exact_host)]
# Internal callers in every runtime: the container healthcheck and the fake gateway task (F2).
INTERNAL_HOSTS = frozenset({"localhost", "api"})


class Settings(BaseSettings):
    # hide_input_in_errors: a validation error must never echo the raw environment (passwords)
    # into a startup traceback, which ends up in container and CloudWatch logs (S-16).
    model_config = SettingsConfigDict(
        env_prefix="TICKETLAB_", extra="forbid", frozen=True, hide_input_in_errors=True
    )

    # Selects the adapter family in app/infrastructure/container.py (02-architecture.md).
    # Required with no default: a deploy that forgets TICKETLAB_RUNTIME must not start with
    # the local family (docs on, dev routes from Day 2). Missing or unknown fails startup.
    runtime: Runtime
    service_name: ServiceName = "api"
    # Git commit SHA baked into the image (Dockerfile ARG GIT_SHA); "dev" when none was passed.
    app_version: AppVersion = "dev"

    # Logging (docs/spec/14-logging.md, "Implementation"). AwsInfrastructure refuses DEBUG, a
    # non-JSON format and log_strict=True. log_strict is turned on only by the test fixtures.
    log_level: LogLevel = "INFO"
    log_format: LogFormat = "console"
    log_strict: bool = False

    db_host: str = "postgres"
    db_port: Port = 5432
    db_name: str = "ticketlab"
    # TB3 in 11-security.md: verify-full is mandatory in aws (checked below).
    db_sslmode: DbSslMode = "disable"
    db_app_password: Secret
    # S-11 least privilege: only Alembic needs the DDL credential. The API and workers never
    # receive it (compose does not pass it); env.py fails closed without it.
    db_migrator_password: Secret | None = None

    redis_host: str = "redis"
    redis_port: Port = 6379
    redis_password: Secret

    rabbitmq_host: str = "rabbitmq"
    rabbitmq_port: Port = 5672
    rabbitmq_password: Secret

    # Keyed hashes of identities and IPs (S-22, S-26). Every process that hashes needs the same one.
    identity_pepper: HmacKey
    # Signs dev tokens (S-14, S-15). Refused in aws below; required by the local API only, so
    # require_api_settings() asks for it and the workers never receive it.
    jwt_dev_secret: HmacKey | None = None

    # S-01: accepted X-Origin-Verify values, current first and previous during a rotation.
    origin_verify_secret: Annotated[tuple[Secret, ...], Field(max_length=2)] = ()
    # S-15: the complete list of accepted Host names; aws adds the API Gateway host.
    trusted_hosts: Annotated[tuple[TrustedHost, ...], Field(min_length=1, max_length=8)] = (
        "localhost",
        "api",
    )

    # The simulated payment provider (F2), in both runtimes. Off unless a deploy asks for it, and
    # then checkout answers 503 and creates nothing (S-27).
    fake_gateway_enabled: bool = False

    # Local only: where compose mounts ../lambdas read-only (02-architecture.md).
    lambda_handlers_dir: Path = Path("/lambdas")

    @model_validator(mode="after")
    def _aws_requires_verified_tls(self) -> Self:
        if self.runtime == "aws" and self.db_sslmode != "verify-full":
            raise ValueError("runtime=aws requires db_sslmode=verify-full (TB3)")
        return self

    @model_validator(mode="after")
    def _aws_refuses_dev_settings(self) -> Self:
        if self.runtime == "aws" and self.jwt_dev_secret is not None:
            raise ValueError("runtime=aws refuses jwt_dev_secret (S-15)")
        return self


def require_api_settings(settings: Settings) -> None:
    """Fail closed on settings only the API needs; the workers and Alembic never hold them."""
    if settings.runtime == "local":
        if settings.jwt_dev_secret is None:
            raise ConfigurationError(log_context={"reason": "jwt_dev_secret_missing"})
        return
    if not settings.origin_verify_secret:
        raise ConfigurationError(log_context={"reason": "origin_verify_secret_missing"})
    if not set(settings.trusted_hosts) - INTERNAL_HOSTS:
        raise ConfigurationError(log_context={"reason": "trusted_hosts_missing_api_gateway"})


def load_settings() -> Settings:
    """Build Settings from the environment for every entry point (API, Celery, Alembic).

    Fail closed with ConfigurationError (config.invalid, 15-errors.md) carrying only the names and
    error types of the offending fields. Raised `from None`: the ValidationError, whose errors()
    still hold the raw input with every password, is never chained into a traceback (S-16).
    """
    try:
        return Settings()
    except SettingsError as exc:
        # A list variable that is not JSON. Its message names the field; its cause holds the value.
        named = sorted(name for name in Settings.model_fields if f'"{name}"' in str(exc))
        raise ConfigurationError(
            log_context={"fields": ",".join(named) or "<settings>", "types": "json_invalid"}
        ) from None
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_context=False, include_url=False)
        fields = sorted({".".join(str(part) for part in e["loc"]) or "<settings>" for e in errors})
        types = sorted({e["type"] for e in errors})
        raise ConfigurationError(
            log_context={"fields": ",".join(fields), "types": ",".join(types)}
        ) from None
