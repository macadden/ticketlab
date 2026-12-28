"""Domain entities to response schemas, field by field (S-09)."""

from app.api.v1.schemas.events import (
    OrganizerEventDetail,
    OrganizerEventSummary,
    TicketTypeResponse,
)
from app.api.v1.schemas.reservations import ReservationItemResponse, ReservationResponse
from app.domain.events import Event, TicketType
from app.services.organizer_events import EventWithTicketTypes
from app.services.reservations import ReservationDetails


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


def reservation_response(details: ReservationDetails) -> ReservationResponse:
    reservation = details.reservation
    return ReservationResponse(
        id=reservation.id,
        event_id=reservation.event_id,
        status=reservation.status,
        expires_at=reservation.expires_at,
        server_time=details.server_time,
        created_at=reservation.created_at,
        currency="ARS",
        total_cents=reservation.total_cents,
        items=[
            ReservationItemResponse(
                ticket_type_id=item.ticket_type_id,
                name=details.ticket_type_names[item.ticket_type_id],
                quantity=item.quantity,
                unit_price_cents=item.unit_price_cents,
            )
            for item in reservation.items
        ],
    )
