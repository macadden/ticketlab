"""Failures a port may raise (docs/spec/15-errors.md, "Exception hierarchy"; S-27; ADR 0015).

They belong to the contract of the ports, so they live next to them: a service may import only
app.domain and app.ports (10-design.md), and it must be able to name the failure it decides about.
Failures that no port promises stay in app/infrastructure/errors.py, which re-exports these two.
"""

from typing import ClassVar

from app.domain.errors import LogLevelName, TicketLabError


class InfrastructureError(TicketLabError):
    log_level: ClassVar[LogLevelName] = "error"


class DependencyUnavailable(InfrastructureError):
    """A dependency needed by this operation is down or timed out (fail closed, 503)."""

    code: ClassVar[str] = "service_unavailable"
    http_status: ClassVar[int] = 503
    title: ClassVar[str] = "Service temporarily unavailable"
    log_event: ClassVar[str | None] = "dependency.unavailable"
    retryable: ClassVar[bool] = True
    retry_after_s: ClassVar[int | None] = 5
