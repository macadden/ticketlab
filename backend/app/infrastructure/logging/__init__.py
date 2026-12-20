"""Logging foundation (docs/spec/14-logging.md, ADR 0009)."""

from app.infrastructure.logging.configure import configure_logging
from app.infrastructure.logging.events import LogEvent

__all__ = ["LogEvent", "configure_logging"]
