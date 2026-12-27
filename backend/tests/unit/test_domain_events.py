from datetime import UTC, datetime, timedelta

import pytest

from app.domain.audit import Operation
from app.domain.errors import EventChangeRejection, EventNotEditable, InvalidRequest
from app.domain.events import (
    Event,
    EventStatus,
    TicketType,
    ensure_ticket_type_slot,
    validate_schedule,
)
from app.domain.ids import new_id

NOW = datetime(2030, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
TEXT_FIELDS = frozenset({"title", "description", "city", "venue"})


def _event(status: EventStatus) -> Event:
    return Event(
        id=new_id(),
        organizer_id=new_id(),
        title="t",
        description="d",
        city="c",
        venue="v",
        starts_at=NOW + HOUR,
        status=status,
    )


def test_a_draft_accepts_every_change() -> None:
    event = _event(EventStatus.DRAFT)
    event.ensure_editable(TEXT_FIELDS | {"starts_at", "on_sale_at"})
    event.ensure_ticket_types_editable(Operation.TICKET_TYPE_CREATE)


def test_a_published_event_keeps_its_texts_editable() -> None:
    _event(EventStatus.PUBLISHED).ensure_editable(TEXT_FIELDS)


@pytest.mark.parametrize("field", ["starts_at", "on_sale_at"])
def test_a_published_event_locks_its_schedule(field: str) -> None:
    with pytest.raises(EventNotEditable) as caught:
        _event(EventStatus.PUBLISHED).ensure_editable(frozenset({"title", field}))
    assert caught.value.reason is EventChangeRejection.SCHEDULE_LOCKED


def test_a_cancelled_event_accepts_nothing() -> None:
    with pytest.raises(EventNotEditable) as caught:
        _event(EventStatus.CANCELLED).ensure_editable(frozenset({"title"}))
    assert caught.value.reason is EventChangeRejection.EVENT_CANCELLED


@pytest.mark.parametrize("status", [EventStatus.PUBLISHED, EventStatus.CANCELLED])
@pytest.mark.parametrize("operation", [Operation.TICKET_TYPE_CREATE, Operation.TICKET_TYPE_DELETE])
def test_ticket_types_are_locked_outside_draft(status: EventStatus, operation: Operation) -> None:
    event = _event(status)
    with pytest.raises(EventNotEditable) as caught:
        event.ensure_ticket_types_editable(operation)
    assert caught.value.log_context == {
        "resource_type": "event",
        "resource_id": str(event.id),
        "reason": "ticket_types_locked",
        "action": operation.value,
    }


@pytest.mark.parametrize(
    ("starts_at", "on_sale_at", "fields"),
    [
        (NOW, None, ["starts_at"]),
        (NOW - HOUR, None, ["starts_at"]),
        (NOW + HOUR, NOW + HOUR, ["on_sale_at"]),
        (NOW - HOUR, NOW, ["starts_at", "on_sale_at"]),
    ],
)
def test_invalid_schedules(
    starts_at: datetime, on_sale_at: datetime | None, fields: list[str]
) -> None:
    with pytest.raises(InvalidRequest) as caught:
        validate_schedule(starts_at, on_sale_at, NOW)
    assert [e.field for e in caught.value.field_errors] == fields


def test_valid_schedules() -> None:
    validate_schedule(NOW + HOUR, None, NOW)
    validate_schedule(NOW + 2 * HOUR, NOW + HOUR, NOW)


def test_the_eleventh_ticket_type_is_refused_with_an_error_item() -> None:
    ensure_ticket_type_slot(9)
    with pytest.raises(InvalidRequest) as caught:
        ensure_ticket_type_slot(10)
    [item] = caught.value.field_errors
    assert (item.field, item.code) == ("ticket_types", "too_many")


def test_available_units() -> None:
    kind = TicketType(new_id(), new_id(), "General", 1000, capacity=10, sold=3, held=2)
    assert kind.available == 5
