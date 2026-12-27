"""AuditTrail port (docs/spec/14-logging.md, "Implementation"; S-16)."""

from typing import Protocol

from app.domain.audit import AuditEvent


class AuditTrail(Protocol):
    def record(self, event: AuditEvent) -> None:
        """Record one audit event. Does no I/O that can fail the caller."""
        ...
