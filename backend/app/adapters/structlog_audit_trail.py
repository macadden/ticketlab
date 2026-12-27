"""AuditTrail over structlog, stream ticketlab.audit (14-logging.md; S-16).

The same adapter serves both runtimes: stdout locally, CloudWatch through awslogs in aws. It lives
outside adapters/local because an aws process never imports that package (S-15).
"""

import logging

import structlog

from app.domain.audit import ActorType, AuditAction, AuditEvent

audit_log = structlog.get_logger("ticketlab.audit")

_LEVELS = {"info": logging.INFO, "warning": logging.WARNING}

# OWASP Logging Vocabulary names ("sec" in the 14-logging.md catalogue).
SECURITY_EVENTS: dict[AuditAction, str] = {
    AuditAction.USER_PROVISIONED: "user_created",
    AuditAction.POSTER_REJECTED: "upload_validation",
    AuditAction.AUTHZ_DENIED: "authz_fail",
    AuditAction.RATE_LIMIT_EXCEEDED: "excess_rate_limit_exceeded",
    AuditAction.INPUT_VALIDATION_FAILED: "input_validation_fail",
}


class StructlogAuditTrail:
    def record(self, event: AuditEvent) -> None:
        # The fixed schema is written last, so an extra field can never override it.
        fields: dict[str, object] = {
            **event.fields,
            "action": event.operation.value,
            "outcome": event.outcome.value,
        }
        optional = {
            "actor_id": event.actor_id,
            "resource_type": event.resource_type,
            "resource_id": event.resource_id,
            "reason": event.reason,
            "security_event": SECURITY_EVENTS.get(event.event),
        }
        fields.update({key: str(value) for key, value in optional.items() if value is not None})
        if event.actor_type is not None:
            fields["actor_type"] = event.actor_type.value
        elif "actor_type" not in structlog.contextvars.get_contextvars():
            fields["actor_type"] = ActorType.ANONYMOUS.value
        audit_log.log(_LEVELS[event.level], AuditAction(event.event), **fields)
