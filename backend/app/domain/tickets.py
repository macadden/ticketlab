"""Tickets of a confirmed reservation (03-domain.md). Signing and the PDF arrive with F3."""

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from app.domain.ids import new_id
from app.domain.payments import RECOVER_AFTER
from app.domain.reservations import Reservation


class TicketStatus(StrEnum):
    PENDING_PDF = "PENDING_PDF"
    ISSUED = "ISSUED"
    VOID = "VOID"  # iteration 2 (CU-16)


@dataclass(frozen=True, slots=True)
class Ticket:
    id: uuid.UUID
    reservation_id: uuid.UUID
    ticket_type_id: uuid.UUID
    holder_id: uuid.UUID
    jti: uuid.UUID = field(repr=False)  # never returned and never logged (S-09, S-26)
    recover_at: datetime  # when the ticket sweep looks for it if its PDF task was lost (ADR 0019)
    status: TicketStatus = TicketStatus.PENDING_PDF


def tickets_for(reservation: Reservation, now: datetime) -> tuple[Ticket, ...]:
    """One ticket per unit, held by the buyer and waiting for its PDF (F2 step 5)."""
    return tuple(
        Ticket(
            id=new_id(),
            reservation_id=reservation.id,
            ticket_type_id=item.ticket_type_id,
            holder_id=reservation.buyer_id,
            jti=new_id(),
            recover_at=now + RECOVER_AFTER,
        )
        for item in reservation.items
        for _ in range(item.quantity)
    )
