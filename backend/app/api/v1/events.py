"""Changes to an organizer's events and ticket types (CU-02, CU-04)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, status

from app.api import deps
from app.api.deps import WritingOrganizer
from app.api.v1.mappers import event_detail, ticket_type_response
from app.api.v1.responses import CALLER, problems
from app.api.v1.schemas.events import (
    EventCreateRequest,
    EventUpdateRequest,
    OrganizerEventDetail,
    TicketTypeCreateRequest,
    TicketTypeResponse,
)
from app.services.organizer_events import (
    AddTicketType,
    CreateEvent,
    DeleteTicketType,
    NewEvent,
    NewTicketType,
    PublishEvent,
    UpdateEvent,
)

router = APIRouter(prefix="/events", tags=["events"])


@router.post(
    "",
    response_model=OrganizerEventDetail,
    status_code=status.HTTP_201_CREATED,
    responses=problems(*CALLER, 422),
)
async def create_event(
    caller: WritingOrganizer,
    body: EventCreateRequest,
    service: Annotated[CreateEvent, Depends(deps.create_event)],
) -> OrganizerEventDetail:
    """Create a DRAFT event."""
    created = await service.execute(caller.user.id, NewEvent(**body.model_dump()))
    return event_detail(created)


@router.patch(
    "/{event_id}",
    response_model=OrganizerEventDetail,
    status_code=status.HTTP_200_OK,
    responses=problems(*CALLER, 404, 409, 422),
)
async def update_event(
    caller: WritingOrganizer,
    event_id: uuid.UUID,
    body: EventUpdateRequest,
    service: Annotated[UpdateEvent, Depends(deps.update_event)],
) -> OrganizerEventDetail:
    """Change the fields sent; the dates only while DRAFT."""
    updated = await service.execute(caller.user.id, event_id, body.model_dump(exclude_unset=True))
    return event_detail(updated)


@router.post(
    "/{event_id}/publish",
    response_model=OrganizerEventDetail,
    status_code=status.HTTP_200_OK,
    responses=problems(*CALLER, 404, 422),
)
async def publish_event(
    caller: WritingOrganizer,
    event_id: uuid.UUID,
    service: Annotated[PublishEvent, Depends(deps.publish_event)],
) -> OrganizerEventDetail:
    """Put a DRAFT event with ticket types and a future start on sale."""
    return event_detail(await service.execute(caller.user.id, event_id))


@router.post(
    "/{event_id}/ticket-types",
    response_model=TicketTypeResponse,
    status_code=status.HTTP_201_CREATED,
    responses=problems(*CALLER, 404, 409, 422),
)
async def add_ticket_type(
    caller: WritingOrganizer,
    event_id: uuid.UUID,
    body: TicketTypeCreateRequest,
    service: Annotated[AddTicketType, Depends(deps.add_ticket_type)],
) -> TicketTypeResponse:
    """Only while DRAFT; at most ten per event."""
    new = NewTicketType(**body.model_dump())
    return ticket_type_response(await service.execute(caller.user.id, event_id, new))


@router.delete(
    "/{event_id}/ticket-types/{ticket_type_id}",
    response_model=None,
    status_code=status.HTTP_204_NO_CONTENT,
    responses=problems(*CALLER, 404, 409, 422),
)
async def delete_ticket_type(
    caller: WritingOrganizer,
    event_id: uuid.UUID,
    ticket_type_id: uuid.UUID,
    service: Annotated[DeleteTicketType, Depends(deps.delete_ticket_type)],
) -> None:
    """Only while DRAFT."""
    await service.execute(caller.user.id, event_id, ticket_type_id)
