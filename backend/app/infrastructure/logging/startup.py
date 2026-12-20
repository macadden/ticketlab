"""config.invalid at startup (docs/spec/14-logging.md, "Application and system"; 15-errors.md).

A process whose configuration is missing or contradictory logs one config.invalid line at CRITICAL
with field names, error types and a reason code only (never values, S-16) and exits with EX_CONFIG
(fail closed, S-27). The line is always written directly as JSON, with the same redaction and
escaping as the chain: at this point logging may be unconfigured (settings not loaded) or
configured wrongly (the configuration is what was refused), so it must not depend on either.
"""

import json
import sys
from typing import NoReturn

from app.infrastructure.errors import ConfigurationError
from app.infrastructure.logging.events import LogEvent
from app.infrastructure.logging.processors import Redact, add_timestamp, sanitize
from app.infrastructure.settings import Settings

# sysexits EX_CONFIG, as the worker uses when its runtime cannot be built.
EXIT_CONFIG = 78


def _bootstrap_line(
    exc: ConfigurationError, settings: Settings | None, cause: BaseException | None
) -> str:
    line: dict[str, object] = {
        "level": "critical",
        "logger": "ticketlab.startup",
        "event": LogEvent.CONFIG_INVALID.value,
        "outcome": "error",
        # The class of the unexpected error when there was one (never its message: it may hold
        # values), otherwise ConfigurationError.
        "exc_type": type(cause if cause is not None else exc).__name__,
    }
    if settings is not None:
        line |= {
            "service": settings.service_name,
            "env": settings.runtime,
            "version": settings.app_version,
        }
    for key in ("fields", "types", "reason"):
        if key in exc.log_context:
            line[key] = exc.log_context[key]
    add_timestamp(None, "critical", line)
    Redact()(None, "critical", line)
    sanitize(None, "critical", line)
    return json.dumps(line)


def exit_on_configuration_error(
    exc: ConfigurationError, settings: Settings | None, *, cause: BaseException | None = None
) -> NoReturn:
    try:
        sys.stdout.write(_bootstrap_line(exc, settings, cause) + "\n")
        sys.stdout.flush()
    finally:
        # Exit even if the line could not be written (fail closed).
        raise SystemExit(EXIT_CONFIG) from None
