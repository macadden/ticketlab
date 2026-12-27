"""Domain entities to response schemas, field by field (S-09)."""

from app.api.v1.schemas.events import (
    OrganizerEventDetail,
    OrganizerEventSummary,
    TicketTypeResponse,
)
from app.domain.events import Event, TicketType
from app.services.organizer_events import EventWithTicketTypes


def ticket_type_response(ticket_type: TicketType) -> TicketTypeResponse:
    return TicketTypeResponse(
        id=ticket_type.id,
        name=ticket_type.name,
        price_cents=ticket_type.price_cents,
        currency="ARS",
        capacity=ticket_type.capacity,
    )


def event_summary(event: Event) -> OrganizerEventSummary:
    return OrganizerEventSummary(
        id=event.id,
        title=event.title,
        city=event.city,
        venue=event.venue,
        starts_at=event.starts_at,
        on_sale_at=event.on_sale_at,
        status=event.status,
    )


def event_detail(found: EventWithTicketTypes) -> OrganizerEventDetail:
    event = found.event
    return OrganizerEventDetail(
        **event_summary(event).model_dump(),
        description=event.description,
        poster_key=event.poster_key,
        ticket_types=[ticket_type_response(t) for t in found.ticket_types],
    )
