"""Domain events written to the outbox (docs/spec/03-domain.md, "Domain events")."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from app.domain.events import Event, TicketType
from app.domain.payments import Payment
from app.domain.reservations import Reservation
from app.domain.tickets import Ticket


class DomainEventType(StrEnum):
    EVENT_PUBLISHED = "EventPublished"
    EVENT_UPDATED = "EventUpdated"
    RESERVATION_EXPIRED = "ReservationExpired"
    RESERVATION_CONFIRMED = "ReservationConfirmed"
    PAYMENT_REFUNDED = "PaymentRefunded"


@dataclass(frozen=True, slots=True)
class DomainEvent:
    type: DomainEventType
    payload: Mapping[str, str | int | list[str] | None]


def event_published(event: Event, ticket_types: Sequence[TicketType]) -> DomainEvent:
    return _search_document(DomainEventType.EVENT_PUBLISHED, event, ticket_types)


def event_updated(event: Event, ticket_types: Sequence[TicketType]) -> DomainEvent:
    return _search_document(DomainEventType.EVENT_UPDATED, event, ticket_types)


def reservation_expired(reservation: Reservation) -> DomainEvent:
    return DomainEvent(
        type=DomainEventType.RESERVATION_EXPIRED,
        payload={
            "reservation_id": str(reservation.id),
            "buyer_id": str(reservation.buyer_id),
        },
    )


def reservation_confirmed(reservation: Reservation, tickets: Sequence[Ticket]) -> DomainEvent:
    return DomainEvent(
        type=DomainEventType.RESERVATION_CONFIRMED,
        payload={
            "reservation_id": str(reservation.id),
            "buyer_id": str(reservation.buyer_id),
            "ticket_ids": [str(ticket.id) for ticket in tickets],
        },
    )


def payment_refunded(payment: Payment, reservation: Reservation) -> DomainEvent:
    return DomainEvent(
        type=DomainEventType.PAYMENT_REFUNDED,
        payload={
            "payment_id": str(payment.id),
            "reservation_id": str(reservation.id),
            "buyer_id": str(reservation.buyer_id),
        },
    )


def _search_document(
    type_: DomainEventType, event: Event, ticket_types: Sequence[TicketType]
) -> DomainEvent:
    """The full search document, so the indexer never calls back into the API (F5)."""
    return DomainEvent(
        type=type_,
        payload={
            "event_id": str(event.id),
            "version": event.version,
            "title": event.title,
            "description": event.description,
            "city": event.city,
            "venue": event.venue,
            "starts_at": event.starts_at.isoformat(),
            "status": event.status.value,
            "poster_key": event.poster_key,
            "min_price_cents": min((t.price_cents for t in ticket_types), default=None),
        },
    )
