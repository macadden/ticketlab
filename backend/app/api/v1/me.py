from typing import Annotated

from fastapi import APIRouter, Depends, status

from app.api.deps import ReadingCaller, complete_door_assignments
from app.api.v1.responses import CALLER, problems
from app.api.v1.schemas.me import MeResponse
from app.services.callers import CompleteDoorAssignments

router = APIRouter(tags=["me"])


@router.get(
    "/me",
    response_model=MeResponse,
    status_code=status.HTTP_200_OK,
    responses=problems(*CALLER),
)
async def get_me(
    caller: ReadingCaller,
    door_assignments: Annotated[CompleteDoorAssignments, Depends(complete_door_assignments)],
) -> MeResponse:
    """The caller, provisioned on the first request (CU-01, F0)."""
    await door_assignments.execute(caller.user)
    return MeResponse(id=caller.user.id, email=caller.user.email, roles=sorted(caller.roles))
