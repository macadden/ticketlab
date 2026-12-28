"""Failures a port may raise (docs/spec/15-errors.md, "Exception hierarchy"; S-27; ADR 0015).

They belong to the contract of the ports, so they live next to them: a service may import only
app.domain and app.ports (10-design.md), and it must be able to name the failure it decides about.
A commit whose outcome is unknown is one of them (CommitOutcomeUnknown).
Failures that no port promises stay in app/infrastructure/errors.py, which re-exports those three.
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


class CommitOutcomeUnknown(DependencyUnavailable):
    """COMMIT was sent and its answer never came: the change may be stored or not.

    Only from the moment COMMIT is sent. An earlier failure, statement_timeout and a lost connection
    included, stored nothing and is a plain DependencyUnavailable. The caller must not undo side
    effects made outside the transaction, and the client may repeat the request. It inherits the
    code, so the client sees the same 503 service_unavailable; `exc_type` tells them apart in logs.
    """
