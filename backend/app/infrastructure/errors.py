"""Infrastructure branch of the exception hierarchy (docs/spec/15-errors.md).

Unexpected failures: never shown in detail to the client, logged at ERROR with outcome=error.
"""

from typing import ClassVar

from app.domain.errors import LogLevelName, TicketLabError


class InfrastructureError(TicketLabError):
    log_level: ClassVar[LogLevelName] = "error"


class DependencyUnavailable(InfrastructureError):
    """A dependency needed by this endpoint is down or timed out (fail closed, 503)."""

    code: ClassVar[str] = "service_unavailable"
    http_status: ClassVar[int] = 503
    title: ClassVar[str] = "Service temporarily unavailable"
    log_event: ClassVar[str] = "dependency.unavailable"
    retryable: ClassVar[bool] = True
    retry_after_s: ClassVar[int | None] = 5


class ConfigurationError(InfrastructureError):
    """Missing or contradictory configuration; raised at startup and the process exits.

    It never reaches a client by design; if it ever did, it renders as a generic internal_error.
    """

    code: ClassVar[str] = "internal_error"
    http_status: ClassVar[int] = 500
    title: ClassVar[str] = "Internal error"
    log_event: ClassVar[str] = "config.invalid"
    log_level: ClassVar[LogLevelName] = "critical"
