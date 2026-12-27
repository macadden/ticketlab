"""InMemoryAuditTrail: lets tests assert audit events (docs/spec/14-logging.md)."""

from app.domain.audit import AuditAction, AuditEvent


class InMemoryAuditTrail:
    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    def record(self, event: AuditEvent) -> None:
        self.events.append(event)

    def of(self, action: AuditAction) -> list[AuditEvent]:
        return [event for event in self.events if event.event is action]
