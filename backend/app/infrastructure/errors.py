"""Infrastructure branch of the exception hierarchy (docs/spec/15-errors.md).

Unexpected failures: never shown in detail to the client, logged at ERROR with outcome=error.
InfrastructureError, DependencyUnavailable and CommitOutcomeUnknown are declared in
app/ports/errors.py, because services decide about them, and re-exported here for the infrastructure
code (ADR 0015).
"""

from typing import ClassVar

from app.domain.errors import LogLevelName
from app.ports.errors import CommitOutcomeUnknown, DependencyUnavailable, InfrastructureError

__all__ = [
    "CommitOutcomeUnknown",
    "ConfigurationError",
    "DependencyUnavailable",
    "InfrastructureError",
    "IntegrationError",
    "TransactionAborted",
]


class IntegrationError(InfrastructureError):
    """A dependency answered something impossible: a bug or a broken contract, never retried."""

    code: ClassVar[str] = "internal_error"
    http_status: ClassVar[int] = 500
    title: ClassVar[str] = "Internal error"
    log_event: ClassVar[str | None] = "error.unhandled"
    log_stack: ClassVar[bool] = True


class TransactionAborted(InfrastructureError):
    """PostgreSQL 40P01 or 40001: nothing was committed. Retried by Celery, never by the API."""

    code: ClassVar[str] = "internal_error"
    http_status: ClassVar[int] = 500
    title: ClassVar[str] = "Internal error"
    log_event: ClassVar[str | None] = "error.unhandled"
    log_stack: ClassVar[bool] = True
    retryable: ClassVar[bool] = True


class ConfigurationError(InfrastructureError):
    """Missing or contradictory configuration; raised at startup and the process exits.

    It never reaches a client by design; if it ever did, it renders as a generic internal_error.
    """

    code: ClassVar[str] = "internal_error"
    http_status: ClassVar[int] = 500
    title: ClassVar[str] = "Internal error"
    log_event: ClassVar[str | None] = "config.invalid"
    log_level: ClassVar[LogLevelName] = "critical"
