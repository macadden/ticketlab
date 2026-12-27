"""Log a TicketLabError once, from its class attributes (15-errors.md, "Handler pipeline").

Used by the API error handler and the worker's process boundary. The line carries the class's
event (validated against the catalogue by LogEvent(...)), level, code and log_context; never
str(exc). A stack trace only for classes with log_stack (error.unhandled). Errors whose event is an
AuditAction go through the AuditTrail port instead (app/api/errors.py).
"""

import logging

import structlog

from app.domain.errors import TicketLabError
from app.infrastructure.logging.events import LogEvent

log = structlog.get_logger(__name__)

LEVELS: dict[str, int] = {
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
}
_ERROR_LEVELS = frozenset({"error", "critical"})


def log_handled_error(exc: TicketLabError) -> None:
    if exc.log_event is None:
        return  # access line only (15-errors.md, "Handler pipeline")
    # The fixed keys are written last, so a log_context that reuses one of them can neither raise
    # (duplicate keyword) nor override the outcome, code or class.
    fields: dict[str, object] = {
        **exc.log_context,
        "outcome": "error" if exc.level in _ERROR_LEVELS else "failure",
        "error_code": exc.code,
        "exc_type": type(exc).__name__,
    }
    if exc.log_stack:
        fields["exc_info"] = exc
    log.log(LEVELS[exc.level], LogEvent(exc.log_event), **fields)
