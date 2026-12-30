"""Audit vocabulary (docs/spec/14-logging.md, "Event catalogue"; S-16).

Pure Python. Two enums that must not be mixed up:
- AuditAction is the *event name* of an audit line (the `event` key): what happened.
- Operation is what the caller *attempted* (the `action` key): the same operation can end in
  different events (`event.update` ends in `event.updated` or `event.change_rejected`).
"""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

type AuditLevel = Literal["info", "warning"]


class AuditAction(StrEnum):
    """Event names of the audit stream; every member is a row of the 14-logging.md catalogue."""

    # Business actions (MVP, backend)
    USER_PROVISIONED = "user.provisioned"
    USER_IDENTITY_CONFLICT = "user.identity_conflict"
    USER_EMAIL_MISMATCH = "user.email_mismatch"
    EVENT_CREATED = "event.created"
    EVENT_UPDATED = "event.updated"
    EVENT_CHANGE_REJECTED = "event.change_rejected"
    TICKET_TYPE_CREATED = "ticket_type.created"
    TICKET_TYPE_DELETED = "ticket_type.deleted"
    EVENT_PUBLISHED = "event.published"
    EVENT_PUBLISH_REJECTED = "event.publish_rejected"
    POSTER_REJECTED = "poster.rejected"
    RESERVATION_CREATED = "reservation.created"
    RESERVATION_REPLAYED = "reservation.replayed"
    RESERVATION_EXPIRED = "reservation.expired"
    RESERVATION_CANCELLED = "reservation.cancelled"
    RESERVATION_REJECTED = "reservation.rejected"
    RESERVATION_CONFIRMED = "reservation.confirmed"
    PAYMENT_CHECKOUT_STARTED = "payment.checkout_started"
    PAYMENT_WEBHOOK_ACCEPTED = "payment.webhook_accepted"
    PAYMENT_DECISION_CONFLICT = "payment.decision_conflict"
    PAYMENT_UNKNOWN = "payment.unknown"
    PAYMENT_APPROVED = "payment.approved"
    PAYMENT_REJECTED = "payment.rejected"
    PAYMENT_REFUNDED = "payment.refunded"
    PAYMENT_MISMATCH = "payment.mismatch"
    PAYMENT_LIMIT_EXCEEDED = "payment.limit_exceeded"
    # Security failures
    AUTH_TOKEN_REJECTED = "auth.token_rejected"
    AUTHZ_DENIED = "authz.denied"
    ORIGIN_REJECTED = "origin.rejected"
    WEBHOOK_SIGNATURE_INVALID = "webhook.signature_invalid"
    RATE_LIMIT_EXCEEDED = "rate_limit.exceeded"
    ABANDONMENT_BLOCKED = "abandonment.blocked"
    IDEMPOTENCY_KEY_REUSED = "idempotency.key_reused"
    INPUT_VALIDATION_FAILED = "input.validation_failed"
    # Any operation whose COMMIT was sent and never answered
    COMMIT_OUTCOME_UNKNOWN = "commit.outcome_unknown"


class Operation(StrEnum):
    """What was attempted (the `action` key of the line schema); never an event name."""

    USER_PROVISION = "user.provision"
    EVENT_CREATE = "event.create"
    EVENT_READ = "event.read"
    EVENT_UPDATE = "event.update"
    EVENT_PUBLISH = "event.publish"
    TICKET_TYPE_CREATE = "ticket_type.create"
    TICKET_TYPE_DELETE = "ticket_type.delete"
    POSTER_CONFIRM = "poster.confirm"
    RESERVATION_CREATE = "reservation.create"
    RESERVATION_READ = "reservation.read"
    RESERVATION_EXPIRE = "reservation.expire"
    RESERVATION_CANCEL = "reservation.cancel"
    PAYMENT_CHECKOUT = "payment.checkout"
    PAYMENT_RECEIVE = "payment.receive"
    PAYMENT_PROCESS = "payment.process"
    REQUEST_AUTHENTICATE = "request.authenticate"
    REQUEST_AUTHORIZE = "request.authorize"
    REQUEST_VALIDATE = "request.validate"
    REQUEST_RATE_LIMIT = "request.rate_limit"
    ORIGIN_VERIFY = "origin.verify"
    WEBHOOK_VERIFY = "webhook.verify"


class Outcome(StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"
    ERROR = "error"
    UNKNOWN = "unknown"  # the change may be stored or not; neither a success nor a failure


class ActorType(StrEnum):
    BUYER = "buyer"
    ORGANIZER = "organizer"
    DOOR_STAFF = "door_staff"
    ADMIN = "admin"
    SYSTEM = "system"
    GATEWAY = "gateway"
    ANONYMOUS = "anonymous"


class ResourceType(StrEnum):
    USER = "user"
    EVENT = "event"
    TICKET_TYPE = "ticket_type"
    RESERVATION = "reservation"
    PAYMENT = "payment"
    TICKET = "ticket"


# The only extra fields an unknown outcome keeps: a new field is left out until it is added here.
# subject_hash links the attempts of a caller whose first users.id may never have been stored.
_KEPT_WHEN_UNKNOWN = frozenset({"subject_hash"})


@dataclass(frozen=True, slots=True)
class AuditEvent:
    """One audit line. Never holds personal data, tokens or user-written text (S-16, S-26).

    actor_type and actor_id may be omitted inside a request: the authentication dependency binds
    them to the logging context, and an unbound actor is `anonymous`.
    """

    event: AuditAction
    operation: Operation
    outcome: Outcome
    level: AuditLevel = "info"
    actor_type: ActorType | None = None
    actor_id: uuid.UUID | None = None
    resource_type: ResourceType | None = None
    resource_id: uuid.UUID | None = None
    reason: str | None = None  # a code from a fixed enum, never free text
    fields: Mapping[str, str | int] = field(default_factory=dict)

    def as_unknown(self) -> AuditEvent:
        """The same attempt when nobody knows whether its change was stored."""
        return AuditEvent(
            event=AuditAction.COMMIT_OUTCOME_UNKNOWN,
            operation=self.operation,
            outcome=Outcome.UNKNOWN,
            level="warning",
            actor_type=self.actor_type,
            actor_id=self.actor_id,
            resource_type=self.resource_type,
            resource_id=self.resource_id,
            fields={k: v for k, v in self.fields.items() if k in _KEPT_WHEN_UNKNOWN},
        )
