"""Requests and responses of the organizer's events and ticket types (CU-02; S-09)."""

import uuid
from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.api.v1.schemas.fields import Description, Line80, Line120, UtcDatetime
from app.domain.events import EventStatus


class EventCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Line120
    description: Description
    city: Line80
    venue: Line120
    starts_at: UtcDatetime
    on_sale_at: UtcDatetime | None = None


class EventUpdateRequest(BaseModel):
    """Partial edit: only the fields sent change. Only on_sale_at may be sent as null."""

    model_config = ConfigDict(extra="forbid")

    title: Line120 | None = None
    description: Description | None = None
    city: Line80 | None = None
    venue: Line120 | None = None
    starts_at: UtcDatetime | None = None
    on_sale_at: UtcDatetime | None = None

    @model_validator(mode="after")
    def _null_only_clears_on_sale_at(self) -> Self:
        nulls = {name for name in self.model_fields_set if getattr(self, name) is None}
        if nulls - {"on_sale_at"}:
            raise ValueError("only on_sale_at can be null")
        return self


class TicketTypeCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Line80
    price_cents: Annotated[int, Field(strict=True, ge=0, le=100_000_000)]
    capacity: Annotated[int, Field(strict=True, ge=1, le=10_000)]


class TicketTypeResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    name: str
    price_cents: int
    currency: Literal["ARS"]
    capacity: int


class OrganizerEventSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    title: str
    city: str
    venue: str
    starts_at: datetime
    on_sale_at: datetime | None
    status: EventStatus


class OrganizerEventDetail(OrganizerEventSummary):
    description: str
    poster_key: str | None
    ticket_types: list[TicketTypeResponse]


class OrganizerEventPage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[OrganizerEventSummary]
    page: int
    total: int
