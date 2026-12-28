"""Events and ticket types (docs/spec/03-domain.md; CU-02)."""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from app.domain.audit import Operation
from app.domain.errors import (
    EventChangeRejection,
    EventNotEditable,
    EventNotOnSale,
    EventNotPublishable,
    FieldError,
    InvalidRequest,
    PublishRejection,
)

MAX_TICKET_TYPES_PER_EVENT = 10
# Issued QR codes embed the start time (business rule 16).
SCHEDULE_FIELDS = frozenset({"starts_at", "on_sale_at"})
EDITABLE_FIELDS = SCHEDULE_FIELDS | {"title", "description", "city", "venue"}

type EventChanges = Mapping[str, str | datetime | None]


class EventStatus(StrEnum):
    DRAFT = "DRAFT"
    PUBLISHED = "PUBLISHED"
    CANCELLED = "CANCELLED"


@dataclass(slots=True)
class Event:
    id: uuid.UUID
    organizer_id: uuid.UUID
    title: str
    description: str
    city: str
    venue: str
    starts_at: datetime
    on_sale_at: datetime | None = None
    status: EventStatus = EventStatus.DRAFT
    poster_key: str | None = None
    version: int = 1

    def ensure_editable(self, fields: frozenset[str]) -> None:
        """Raise EventNotEditable unless these fields may change in the current status."""
        if self.status is EventStatus.CANCELLED:
            raise self._rejection(EventChangeRejection.EVENT_CANCELLED, Operation.EVENT_UPDATE)
        if self.status is EventStatus.PUBLISHED and fields & SCHEDULE_FIELDS:
            raise self._rejection(EventChangeRejection.SCHEDULE_LOCKED, Operation.EVENT_UPDATE)

    def edit(self, changes: EventChanges, now: datetime) -> bool:
        """Apply a partial edit; False when nothing differs. Every change bumps the version."""
        fields = frozenset(changes)
        if not fields <= EDITABLE_FIELDS:
            raise ValueError("not an editable field")
        self.ensure_editable(fields)
        changed = {name: value for name, value in changes.items() if getattr(self, name) != value}
        if not changed:
            return False
        for name, value in changed.items():
            setattr(self, name, value)
        if changed.keys() & SCHEDULE_FIELDS:
            validate_schedule(self.starts_at, self.on_sale_at, now)
        self.version += 1
        return True

    def ensure_ticket_types_editable(self, operation: Operation) -> None:
        """Ticket types are created and deleted only while DRAFT."""
        if self.status is not EventStatus.DRAFT:
            raise self._rejection(EventChangeRejection.TICKET_TYPES_LOCKED, operation)

    def publish(self, ticket_types: int, now: datetime) -> None:
        """DRAFT to PUBLISHED (CU-04). `ticket_types` is counted under the event row lock."""
        errors: list[FieldError] = []
        if self.status is not EventStatus.DRAFT:
            errors.append(FieldError("status", PublishRejection.NOT_DRAFT.value, "Must be DRAFT"))
        if ticket_types == 0:
            errors.append(
                FieldError(
                    "ticket_types",
                    PublishRejection.NO_TICKET_TYPES.value,
                    "Needs at least one ticket type",
                )
            )
        if self.starts_at <= now:
            errors.append(
                FieldError(
                    "starts_at", PublishRejection.STARTS_AT_PAST.value, "Must be in the future"
                )
            )
        if errors:
            raise EventNotPublishable(
                tuple(errors),
                log_context={"resource_type": "event", "resource_id": str(self.id)},
            )
        self.status = EventStatus.PUBLISHED
        self.version += 1

    @property
    def visible_to_buyers(self) -> bool:
        """A buyer must not learn that a draft exists: it is answered like an unknown event."""
        return self.status is not EventStatus.DRAFT

    def ensure_on_sale(self, now: datetime) -> None:
        """PUBLISHED, already open and not started yet (F1 step 5)."""
        opened = self.on_sale_at is None or now >= self.on_sale_at
        if self.status is not EventStatus.PUBLISHED or not opened or now >= self.starts_at:
            raise EventNotOnSale(
                log_context={"resource_type": "event", "resource_id": str(self.id)}
            )

    def _rejection(self, reason: EventChangeRejection, operation: Operation) -> EventNotEditable:
        return EventNotEditable(
            reason,
            operation=operation,
            log_context={"resource_type": "event", "resource_id": str(self.id)},
        )


@dataclass(slots=True)
class TicketType:
    id: uuid.UUID
    event_id: uuid.UUID
    name: str
    price_cents: int
    capacity: int
    sold: int = 0
    held: int = 0

    @property
    def available(self) -> int:
        return self.capacity - self.sold - self.held


def validate_schedule(starts_at: datetime, on_sale_at: datetime | None, now: datetime) -> None:
    """starts_at in the future and on_sale_at before it (06-api.md, POST /events)."""
    errors: list[FieldError] = []
    if starts_at <= now:
        errors.append(FieldError("starts_at", "not_in_future", "Must be in the future"))
    if on_sale_at is not None and on_sale_at >= starts_at:
        errors.append(FieldError("on_sale_at", "not_before_start", "Must be before starts_at"))
    if errors:
        raise InvalidRequest(tuple(errors))


def ensure_ticket_type_slot(current: int) -> None:
    """At most 10 ticket types per event. `current` is counted under the event row lock."""
    if current >= MAX_TICKET_TYPES_PER_EVENT:
        raise InvalidRequest(
            (
                FieldError(
                    "ticket_types",
                    "too_many",
                    f"An event can have at most {MAX_TICKET_TYPES_PER_EVENT} ticket types",
                ),
            )
        )
