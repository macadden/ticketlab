"""TicketLab exception hierarchy and MVP error catalogue (docs/spec/15-errors.md).

Pure Python: no FastAPI import. Each concrete class declares its metadata as class attributes and
the single handler in app/api/errors.py reads them (open/closed, 10-design.md). The infrastructure
branch is in app/ports/errors.py and app/infrastructure/errors.py.
tests/unit/test_errors_registry.py keeps them in step with the catalogue.
"""

import copyreg
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, ClassVar, Literal, override

from app.domain.audit import AuditAction, Operation

type LogLevelName = Literal["info", "warning", "error", "critical"]


@dataclass(frozen=True, slots=True)
class FieldError:
    """One item of the `errors` extension. Never carries the offending value (S-27)."""

    field: str
    code: str
    message: str


class TicketLabError(Exception):
    code: ClassVar[str]
    http_status: ClassVar[int]
    title: ClassVar[str]  # fixed English title
    detail_template: ClassVar[str | None] = None
    # Event name from 14-logging.md. None means "access line only" and is allowed only for the
    # classes pinned by test_errors_registry.py (some RequestErrors, and NotFound).
    log_event: ClassVar[str | None]
    log_level: ClassVar[LogLevelName]  # level of that line, per branch of the hierarchy
    # What was attempted; required when log_event is an audit event. A raiser overrides it with
    # log_context["action"] when one class serves several operations.
    operation: ClassVar[Operation | None] = None
    log_stack: ClassVar[bool] = False  # stack trace, for failures that mean a bug
    retryable: ClassVar[bool] = False  # Celery autoretry only when True
    retry_after_s: ClassVar[int | None] = None  # Retry-After header and extension (429, 503)

    def __init__(
        self,
        *,
        params: Mapping[str, str | int] | None = None,
        log_context: Mapping[str, str | int] | None = None,
    ) -> None:
        # params fill detail_template and reach the client; log_context reaches only the log.
        # Neither may hold personal data, tokens or user-written text.
        self.params: Mapping[str, str | int] = dict(params or {})
        self.log_context: Mapping[str, str | int] = dict(log_context or {})
        super().__init__(self.code)

    @override
    def __reduce__(self) -> tuple[Any, ...]:
        # Exceptions are pickled as cls(*args), which no constructor here accepts. Celery checks
        # that a task's exception can be pickled and otherwise logs a wrapper in its place.
        return copyreg.__newobj__, (type(self), *self.args), self.__dict__  # type: ignore[attr-defined]

    @property
    def detail(self) -> str | None:
        if self.detail_template is None:
            return None
        return self.detail_template.format_map(self.params)

    @property
    def level(self) -> LogLevelName:
        """Level of this occurrence; the class level unless a subclass refines it."""
        return self.log_level

    @property
    def retry_after(self) -> int | None:
        return self.retry_after_s

    @property
    def field_errors(self) -> tuple[FieldError, ...]:
        return ()

    @property
    def response_headers(self) -> Mapping[str, str]:
        return {}


# --- DomainError: expected business outcome ------------------------------------------------------


class DomainError(TicketLabError):
    log_level: ClassVar[LogLevelName] = "info"


class NotFound(DomainError):
    """Unknown resource, or one the caller may not see (the service then audits authz.denied)."""

    code: ClassVar[str] = "not_found"
    http_status: ClassVar[int] = 404
    title: ClassVar[str] = "Resource not found"
    log_event: ClassVar[str | None] = None


class Conflict(DomainError):
    http_status: ClassVar[int] = 409


class RuleViolation(DomainError):
    http_status: ClassVar[int] = 422


class StockUnavailable(Conflict):
    code: ClassVar[str] = "stock_unavailable"
    title: ClassVar[str] = "Not enough tickets available"
    log_event: ClassVar[str | None] = AuditAction.RESERVATION_REJECTED
    operation: ClassVar[Operation | None] = Operation.RESERVATION_CREATE


class ReservationAlreadyActive(Conflict):
    code: ClassVar[str] = "reservation_already_active"
    title: ClassVar[str] = "Active reservation exists"
    log_event: ClassVar[str | None] = AuditAction.RESERVATION_REJECTED
    operation: ClassVar[Operation | None] = Operation.RESERVATION_CREATE


class InvalidReservationTransition(Conflict):
    code: ClassVar[str] = "reservation_not_held"
    title: ClassVar[str] = "Reservation is no longer active"
    log_event: ClassVar[str | None] = AuditAction.RESERVATION_REJECTED
    operation: ClassVar[Operation | None] = Operation.RESERVATION_CREATE


class ReservationExpired(Conflict):
    code: ClassVar[str] = "reservation_expired"
    title: ClassVar[str] = "Reservation expired"
    log_event: ClassVar[str | None] = AuditAction.RESERVATION_REJECTED
    operation: ClassVar[Operation | None] = Operation.RESERVATION_CREATE


class EventNotOnSale(Conflict):
    code: ClassVar[str] = "event_not_on_sale"
    title: ClassVar[str] = "Event is not on sale"
    log_event: ClassVar[str | None] = AuditAction.RESERVATION_REJECTED
    operation: ClassVar[Operation | None] = Operation.RESERVATION_CREATE


class EventChangeRejection(StrEnum):
    """`reason` of event.change_rejected."""

    TICKET_TYPES_LOCKED = "ticket_types_locked"  # ticket types change only while DRAFT
    SCHEDULE_LOCKED = "schedule_locked"  # starts_at and on_sale_at after publishing
    EVENT_CANCELLED = "event_cancelled"


class EventNotEditable(Conflict):
    code: ClassVar[str] = "event_not_editable"
    title: ClassVar[str] = "Event cannot be changed in its current state"
    log_event: ClassVar[str | None] = AuditAction.EVENT_CHANGE_REJECTED
    operation: ClassVar[Operation | None] = Operation.EVENT_UPDATE

    def __init__(
        self,
        reason: EventChangeRejection,
        *,
        operation: Operation = Operation.EVENT_UPDATE,
        log_context: Mapping[str, str | int] | None = None,
    ) -> None:
        self.reason = reason
        super().__init__(
            log_context={**(log_context or {}), "reason": reason.value, "action": operation.value}
        )


class TicketLimitExceeded(RuleViolation):
    code: ClassVar[str] = "ticket_limit_exceeded"
    title: ClassVar[str] = "Ticket limit exceeded"
    log_event: ClassVar[str | None] = AuditAction.RESERVATION_REJECTED
    operation: ClassVar[Operation | None] = Operation.RESERVATION_CREATE


class PublishRejection(StrEnum):
    """`reason` of event.publish_rejected and `code` of each item in `errors`."""

    NOT_DRAFT = "not_draft"
    NO_TICKET_TYPES = "no_ticket_types"
    STARTS_AT_PAST = "starts_at_past"


class EventNotPublishable(RuleViolation):
    code: ClassVar[str] = "event_not_publishable"
    title: ClassVar[str] = "Event cannot be published"
    log_event: ClassVar[str | None] = AuditAction.EVENT_PUBLISH_REJECTED
    operation: ClassVar[Operation | None] = Operation.EVENT_PUBLISH

    def __init__(
        self,
        errors: tuple[FieldError, ...] = (),
        *,
        log_context: Mapping[str, str | int] | None = None,
    ) -> None:
        # The client gets every reason; the log keeps the first one.
        self._errors = errors
        reason = {"reason": errors[0].code} if errors else {}
        super().__init__(log_context={**(log_context or {}), **reason})

    @property
    @override
    def field_errors(self) -> tuple[FieldError, ...]:
        return self._errors


class UnknownTicketType(RuleViolation):
    code: ClassVar[str] = "unknown_ticket_type"
    title: ClassVar[str] = "Unknown ticket type for this event"
    log_event: ClassVar[str | None] = AuditAction.RESERVATION_REJECTED
    operation: ClassVar[Operation | None] = Operation.RESERVATION_CREATE


class InvalidUpload(RuleViolation):
    code: ClassVar[str] = "invalid_upload"
    title: ClassVar[str] = "Invalid upload"
    log_event: ClassVar[str | None] = AuditAction.POSTER_REJECTED
    log_level: ClassVar[LogLevelName] = "warning"  # catalogue level (S-07)
    operation: ClassVar[Operation | None] = Operation.POSTER_CONFIRM


class IdempotencyKeyReused(RuleViolation):
    code: ClassVar[str] = "idempotency_key_reused"
    title: ClassVar[str] = "Idempotency-Key reused with a different request"
    log_event: ClassVar[str | None] = AuditAction.IDEMPOTENCY_KEY_REUSED
    log_level: ClassVar[LogLevelName] = "warning"  # catalogue level
    operation: ClassVar[Operation | None] = Operation.RESERVATION_CREATE


# --- AccessError: security-relevant refusal, always audited (S-16, S-27) --------------------------


class AccessError(TicketLabError):
    log_level: ClassVar[LogLevelName] = "warning"


class TokenRejection(StrEnum):
    """`reason` of auth.token_rejected. The client always sees the same `unauthenticated`."""

    MISSING = "missing"
    EXPIRED = "expired"
    SIGNATURE = "signature"
    ALGORITHM = "algorithm"
    CLAIMS = "claims"
    TOKEN_USE = "token_use"
    EMAIL_CLAIM = "email_claim"
    SUBJECT_FORMAT = "subject_format"


_ROUTINE_REJECTIONS = frozenset({TokenRejection.MISSING, TokenRejection.EXPIRED})


class Unauthenticated(AccessError):
    code: ClassVar[str] = "unauthenticated"
    http_status: ClassVar[int] = 401
    title: ClassVar[str] = "Authentication required"
    log_event: ClassVar[str | None] = AuditAction.AUTH_TOKEN_REJECTED
    operation: ClassVar[Operation | None] = Operation.REQUEST_AUTHENTICATE

    def __init__(self, reason: TokenRejection) -> None:
        self.reason = reason
        super().__init__(log_context={"reason": reason.value})

    @property
    @override
    def level(self) -> LogLevelName:
        return "info" if self.reason in _ROUTINE_REJECTIONS else "warning"

    @property
    @override
    def response_headers(self) -> Mapping[str, str]:
        # RFC 6750 section 3: no error attribute when the request carried no token.
        if self.reason is TokenRejection.MISSING:
            return {"WWW-Authenticate": "Bearer"}
        return {"WWW-Authenticate": 'Bearer error="invalid_token"'}


class InvalidSignature(AccessError):
    code: ClassVar[str] = "invalid_signature"
    http_status: ClassVar[int] = 401
    title: ClassVar[str] = "Invalid signature"
    log_event: ClassVar[str | None] = AuditAction.WEBHOOK_SIGNATURE_INVALID
    operation: ClassVar[Operation | None] = Operation.WEBHOOK_VERIFY


class AuthzDenial(StrEnum):
    """`reason` of authz.denied."""

    ROLE_MISSING = "role_missing"
    NOT_OWNER = "not_owner"  # the client sees 404 not_found
    CLIENT_ADDRESS_MISSING = "client_address_missing"  # aws, no usable CloudFront-Viewer-Address


class Forbidden(AccessError):
    code: ClassVar[str] = "forbidden"
    http_status: ClassVar[int] = 403
    title: ClassVar[str] = "Not allowed"
    log_event: ClassVar[str | None] = AuditAction.AUTHZ_DENIED
    operation: ClassVar[Operation | None] = Operation.REQUEST_AUTHORIZE


class IdentityConflict(Forbidden):
    """The email or canonical identity belongs to another (iss, sub); never linked (S-22, S-28)."""

    code: ClassVar[str] = "identity_conflict"
    title: ClassVar[str] = "Account cannot be linked"
    log_event: ClassVar[str | None] = AuditAction.USER_IDENTITY_CONFLICT
    operation: ClassVar[Operation | None] = Operation.USER_PROVISION


class RateLimited(AccessError):
    code: ClassVar[str] = "rate_limited"
    http_status: ClassVar[int] = 429
    title: ClassVar[str] = "Too many requests"
    log_event: ClassVar[str | None] = AuditAction.RATE_LIMIT_EXCEEDED
    operation: ClassVar[Operation | None] = Operation.REQUEST_RATE_LIMIT

    def __init__(
        self, retry_after_s: int, *, log_context: Mapping[str, str | int] | None = None
    ) -> None:
        self._retry_after = retry_after_s
        super().__init__(log_context=log_context)

    @property
    @override
    def retry_after(self) -> int | None:
        return self._retry_after


class ReservationCooldown(RateLimited):
    code: ClassVar[str] = "reservation_cooldown"
    title: ClassVar[str] = "Reservations paused for this event"
    log_event: ClassVar[str | None] = AuditAction.ABANDONMENT_BLOCKED
    operation: ClassVar[Operation | None] = Operation.RESERVATION_CREATE


# --- RequestError: the request itself is wrong ----------------------------------------------------


class RequestError(TicketLabError):
    log_level: ClassVar[LogLevelName] = "info"


class MalformedRequest(RequestError):
    code: ClassVar[str] = "malformed_request"
    http_status: ClassVar[int] = 400
    title: ClassVar[str] = "Malformed request"
    log_event: ClassVar[str | None] = None


class IdempotencyKeyRequired(RequestError):
    code: ClassVar[str] = "idempotency_key_required"
    http_status: ClassVar[int] = 400
    title: ClassVar[str] = "Idempotency-Key header required"
    log_event: ClassVar[str | None] = None


class MethodNotAllowed(RequestError):
    code: ClassVar[str] = "method_not_allowed"
    http_status: ClassVar[int] = 405
    title: ClassVar[str] = "Method not allowed"
    log_event: ClassVar[str | None] = None

    def __init__(self, allow: str | None = None) -> None:
        self._allow = allow
        super().__init__()

    @property
    @override
    def response_headers(self) -> Mapping[str, str]:
        # RFC 9110 section 15.5.6: a 405 lists the methods the resource supports.
        return {} if self._allow is None else {"Allow": self._allow}


class PayloadTooLarge(RequestError):
    code: ClassVar[str] = "payload_too_large"
    http_status: ClassVar[int] = 413
    title: ClassVar[str] = "Request body too large"
    log_event: ClassVar[str | None] = None


class UnsupportedMediaType(RequestError):
    code: ClassVar[str] = "unsupported_media_type"
    http_status: ClassVar[int] = 415
    title: ClassVar[str] = "Unsupported media type"
    log_event: ClassVar[str | None] = None


class InvalidRequest(RequestError):
    """Invalid input, from Pydantic or from a rule that needs stored data or the clock."""

    code: ClassVar[str] = "validation_error"
    http_status: ClassVar[int] = 422
    title: ClassVar[str] = "Invalid request"
    log_event: ClassVar[str | None] = AuditAction.INPUT_VALIDATION_FAILED
    operation: ClassVar[Operation | None] = Operation.REQUEST_VALIDATE

    def __init__(self, errors: tuple[FieldError, ...], *, logged_fields: str | None = None) -> None:
        # logged_fields replaces the names in the log when one of them was chosen by the client.
        self._errors = errors
        names = ",".join(sorted({e.field for e in errors}))
        super().__init__(log_context={"fields": names if logged_fields is None else logged_fields})

    @property
    @override
    def field_errors(self) -> tuple[FieldError, ...]:
        return self._errors
