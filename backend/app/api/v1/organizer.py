"""The organizer's own events, in any status, always from PostgreSQL (CU-02)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.api import deps
from app.api.deps import ReadingOrganizer
from app.api.v1.mappers import event_detail, event_summary
from app.api.v1.responses import CALLER, problems
from app.api.v1.schemas.events import OrganizerEventDetail, OrganizerEventPage
from app.services.organizer_events import GetOrganizerEvent, ListOrganizerEvents

router = APIRouter(prefix="/organizer", tags=["organizer"])


@router.get(
    "/events",
    response_model=OrganizerEventPage,
    status_code=status.HTTP_200_OK,
    responses=problems(*CALLER, 422),
)
async def list_events(
    caller: ReadingOrganizer,
    service: Annotated[ListOrganizerEvents, Depends(deps.list_organizer_events)],
    page: Annotated[int, Query(ge=1, le=50)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 20,
) -> OrganizerEventPage:
    """Newest first."""
    found = await service.execute(caller.user.id, page=page, page_size=page_size)
    return OrganizerEventPage(
        items=[event_summary(event) for event in found.items], page=page, total=found.total
    )


@router.get(
    "/events/{event_id}",
    response_model=OrganizerEventDetail,
    status_code=status.HTTP_200_OK,
    responses=problems(*CALLER, 404, 422),
)
async def get_event(
    caller: ReadingOrganizer,
    event_id: uuid.UUID,
    service: Annotated[GetOrganizerEvent, Depends(deps.get_organizer_event)],
) -> OrganizerEventDetail:
    return event_detail(await service.execute(caller.user.id, event_id))
