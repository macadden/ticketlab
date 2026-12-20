"""Log a TicketLabError once, from its class attributes (15-errors.md, "Handler pipeline").

Used by the API error handler and the worker's process boundary. The line carries the class's
event (validated against the catalogue by LogEvent(...)), level, code and log_context; never
str(exc) and never a stack trace (stack traces belong to error.unhandled only).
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
    # The fixed keys are written last, so a log_context that reuses one of them can neither raise
    # (duplicate keyword) nor override the outcome, code or class.
    fields: dict[str, object] = {
        **exc.log_context,
        "outcome": "error" if exc.log_level in _ERROR_LEVELS else "failure",
        "error_code": exc.code,
        "exc_type": type(exc).__name__,
    }
    log.log(LEVELS[exc.log_level], LogEvent(exc.log_event), **fields)
