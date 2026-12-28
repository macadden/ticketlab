from datetime import UTC, datetime, timedelta

import pytest

from app.domain.audit import Operation
from app.domain.errors import (
    EventChangeRejection,
    EventNotEditable,
    EventNotOnSale,
    EventNotPublishable,
    InvalidRequest,
)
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


def _refused(event: Event, ticket_types: int, now: datetime) -> EventNotPublishable:
    status, version = event.status, event.version
    with pytest.raises(EventNotPublishable) as caught:
        event.publish(ticket_types, now)
    assert (event.status, event.version) == (status, version)
    return caught.value


def test_publishing_a_draft_changes_its_status_and_version() -> None:
    event = _event(EventStatus.DRAFT)
    event.publish(1, NOW)
    assert (event.status, event.version) == (EventStatus.PUBLISHED, 2)


@pytest.mark.parametrize(
    ("status", "ticket_types", "now", "expected"),
    [
        (EventStatus.PUBLISHED, 1, NOW, [("status", "not_draft")]),
        (EventStatus.CANCELLED, 1, NOW, [("status", "not_draft")]),
        (EventStatus.DRAFT, 0, NOW, [("ticket_types", "no_ticket_types")]),
        (EventStatus.DRAFT, 1, NOW + HOUR, [("starts_at", "starts_at_past")]),
        (
            EventStatus.PUBLISHED,
            0,
            NOW + HOUR,
            [
                ("status", "not_draft"),
                ("ticket_types", "no_ticket_types"),
                ("starts_at", "starts_at_past"),
            ],
        ),
    ],
)
def test_a_refusal_lists_every_reason_and_logs_the_first(
    status: EventStatus, ticket_types: int, now: datetime, expected: list[tuple[str, str]]
) -> None:
    event = _event(status)
    refusal = _refused(event, ticket_types, now)
    assert [(e.field, e.code) for e in refusal.field_errors] == expected
    assert refusal.log_context == {
        "reason": expected[0][1],
        "resource_type": "event",
        "resource_id": str(event.id),
    }


@pytest.mark.parametrize(
    ("status", "on_sale_at", "now", "on_sale"),
    [
        (EventStatus.PUBLISHED, None, NOW, True),
        (EventStatus.PUBLISHED, NOW, NOW, True),
        (EventStatus.PUBLISHED, NOW + timedelta(seconds=1), NOW, False),
        (EventStatus.PUBLISHED, None, NOW + HOUR, False),
        (EventStatus.DRAFT, None, NOW, False),
        (EventStatus.CANCELLED, None, NOW, False),
    ],
)
def test_on_sale_from_the_opening_until_the_start(
    status: EventStatus, on_sale_at: datetime | None, now: datetime, on_sale: bool
) -> None:
    event = _event(status)
    event.on_sale_at = on_sale_at
    if on_sale:
        event.ensure_on_sale(now)
    else:
        with pytest.raises(EventNotOnSale):
            event.ensure_on_sale(now)
