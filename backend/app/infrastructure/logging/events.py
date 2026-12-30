"""Log event names and allowed keys (docs/spec/14-logging.md, "Line schema" and "Event catalogue").

S-26: event names are constants (never built from data, CWE-117) and only the keys listed here reach
a log line. A new event or key is added to 14-logging.md and here in the same change; the tests in
tests/logging/ keep both in step. Audit event names are AuditAction (app/domain/audit.py).
"""

from enum import StrEnum

from app.domain.audit import AuditAction


class LogEvent(StrEnum):
    # Application and system
    APP_STARTED = "app.started"
    APP_STOPPED = "app.stopped"
    CONFIG_INVALID = "config.invalid"
    DEPENDENCY_UNAVAILABLE = "dependency.unavailable"
    DEPENDENCY_RECOVERED = "dependency.recovered"
    HTTP_REQUEST_COMPLETED = "http.request.completed"
    ERROR_UNHANDLED = "error.unhandled"
    INVARIANT_VIOLATED = "invariant.violated"
    # Workers and events
    TASK_SUCCEEDED = "task.succeeded"
    TASK_NOOP = "task.noop"
    TASK_RETRY_SCHEDULED = "task.retry_scheduled"
    TASK_FAILED = "task.failed"
    OUTBOX_RELAYED = "outbox.relayed"
    OUTBOX_PUBLISH_FAILED = "outbox.publish_failed"
    OUTBOX_BACKLOG_STALE = "outbox.backlog_stale"
    STOCK_DRIFT_CORRECTED = "stock.drift_corrected"
    RESERVATION_SWEEP_ENQUEUED = "reservation.sweep_enqueued"
    PAYMENT_SWEEP_ENQUEUED = "payment.sweep_enqueued"


# Keys of the line schema, allowed on every line.
SCHEMA_KEYS: frozenset[str] = frozenset(
    {
        "timestamp",
        "level",
        "logger",
        "event",
        "service",
        "env",
        "version",
        "request_id",
        "correlation_id",
        "edge_request_id",
        "actor_type",
        "actor_id",
        "subject_hash",
        "action",
        "resource_type",
        "resource_id",
        "outcome",
        "reason",
        "security_event",
        "ip_hash",
        "http_method",
        "route",
        "status",
        "duration_ms",
        "response_bytes",
        "user_agent",
        "error_code",
        "exc_type",
        "exc_info",
        "task_name",
        "task_id",
        "queue",
        "attempt",
        "max_retries",
        "countdown_s",
        "dependency",
    }
)

# Fields an event may carry on top of the schema keys (its "When" column in the catalogue).
EVENT_FIELDS: dict[LogEvent | AuditAction, frozenset[str]] = {
    LogEvent.APP_STARTED: frozenset({"adapter_family"}),
    # ConfigurationError.log_context: field names and error types, never values (S-16).
    LogEvent.CONFIG_INVALID: frozenset({"fields", "types"}),
    LogEvent.OUTBOX_RELAYED: frozenset({"count"}),
    LogEvent.OUTBOX_PUBLISH_FAILED: frozenset({"attempts"}),
    LogEvent.STOCK_DRIFT_CORRECTED: frozenset({"ticket_type_id", "delta"}),
    LogEvent.RESERVATION_SWEEP_ENQUEUED: frozenset({"count"}),
    LogEvent.PAYMENT_SWEEP_ENQUEUED: frozenset({"count"}),
    # S-28: the first 12 hex characters of the keyed hash, never the email.
    AuditAction.USER_IDENTITY_CONFLICT: frozenset({"identity_hash"}),
    AuditAction.RESERVATION_CREATED: frozenset({"quantity", "total_cents"}),
    AuditAction.PAYMENT_CHECKOUT_STARTED: frozenset({"replayed"}),
    # The only clue to a payment we do not have; logged once it has parsed as a UUID.
    AuditAction.PAYMENT_UNKNOWN: frozenset({"provider_ref"}),
    AuditAction.RATE_LIMIT_EXCEEDED: frozenset({"bucket"}),
    AuditAction.WEBHOOK_SIGNATURE_INVALID: frozenset({"webhook"}),
    AuditAction.INPUT_VALIDATION_FAILED: frozenset({"fields"}),
}


def _catalogued(event: object) -> LogEvent | AuditAction | None:
    if isinstance(event, LogEvent | AuditAction):
        return event
    if isinstance(event, str):
        for catalogue in (LogEvent, AuditAction):
            if event in catalogue:
                return catalogue(event)
    return None


def allowed_keys(event: object) -> frozenset[str]:
    """Schema keys plus the fields declared for `event` (none for third-party lines)."""
    catalogued = _catalogued(event)
    if catalogued is None:
        return SCHEMA_KEYS
    return SCHEMA_KEYS | EVENT_FIELDS.get(catalogued, frozenset())
