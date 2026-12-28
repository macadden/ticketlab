"""Request and response of reservations (CU-06; S-05, S-09)."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from app.domain.reservations import MAX_UNITS_PER_RESERVATION, ReservationStatus

IdempotencyKey = Annotated[
    str, StringConstraints(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
]


class ReservationItemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket_type_id: uuid.UUID
    quantity: Annotated[int, Field(strict=True, ge=1, le=MAX_UNITS_PER_RESERVATION)]


def _distinct_and_bounded(items: list[ReservationItemRequest]) -> list[ReservationItemRequest]:
    if len({item.ticket_type_id for item in items}) != len(items):
        raise ValueError("ticket types must be distinct")
    if sum(item.quantity for item in items) > MAX_UNITS_PER_RESERVATION:
        raise ValueError(f"at most {MAX_UNITS_PER_RESERVATION} tickets per reservation")
    return items


class ReservationCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: uuid.UUID
    items: Annotated[
        list[ReservationItemRequest],
        Field(min_length=1, max_length=MAX_UNITS_PER_RESERVATION),
        AfterValidator(_distinct_and_bounded),
    ]


class ReservationItemResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket_type_id: uuid.UUID
    name: str
    quantity: int
    unit_price_cents: int


class ReservationResponse(BaseModel):
    """Never the buyer id, the idempotency key or its fingerprint."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    event_id: uuid.UUID
    status: ReservationStatus
    expires_at: datetime
    server_time: datetime
    created_at: datetime
    currency: Literal["ARS"]
    total_cents: int
    items: list[ReservationItemResponse]
