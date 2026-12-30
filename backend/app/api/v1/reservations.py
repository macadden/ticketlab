"""Reservations of the caller and their checkout (CU-06, CU-07; F1 and F2 in 04-flows.md)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Response, status

from app.api import deps
from app.api.deps import ReadingCaller, ReservingCaller, WritingCaller
from app.api.v1.mappers import reservation_response
from app.api.v1.responses import CALLER, problems
from app.api.v1.schemas.payments import CheckoutResponse
from app.api.v1.schemas.reservations import (
    IdempotencyKey,
    ReservationCreateRequest,
    ReservationResponse,
)
from app.domain.errors import IdempotencyKeyRequired
from app.domain.reservations import ReservationLine
from app.services.payments import StartCheckout
from app.services.reservations import (
    CancelReservation,
    GetReservation,
    ReservationRequest,
    ReserveTickets,
)

router = APIRouter(prefix="/reservations", tags=["reservations"])


@router.post(
    "",
    response_model=ReservationResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        **problems(*CALLER, 409, 422),
        200: {"model": ReservationResponse, "description": "Already stored under the same key"},
    },
)
async def create_reservation(
    caller: ReservingCaller,
    body: ReservationCreateRequest,
    service: Annotated[ReserveTickets, Depends(deps.reserve_tickets)],
    response: Response,
    idempotency_key: Annotated[
        IdempotencyKey | None,
        Header(alias="Idempotency-Key", description="Required; a missing header answers 400"),
    ] = None,
) -> ReservationResponse:
    """Hold tickets for 10 minutes, or until the event starts if that is sooner."""
    if idempotency_key is None:
        raise IdempotencyKeyRequired()
    lines = tuple(ReservationLine(item.ticket_type_id, item.quantity) for item in body.items)
    details = await service.execute(
        caller.user, ReservationRequest(body.event_id, lines, idempotency_key)
    )
    if details.replayed:
        response.status_code = status.HTTP_200_OK
    return reservation_response(details)


@router.get(
    "/{reservation_id}",
    response_model=ReservationResponse,
    status_code=status.HTTP_200_OK,
    responses=problems(*CALLER, 404, 422),
)
async def get_reservation(
    caller: ReadingCaller,
    reservation_id: uuid.UUID,
    service: Annotated[GetReservation, Depends(deps.get_reservation)],
) -> ReservationResponse:
    return reservation_response(await service.execute(caller.user.id, reservation_id))


@router.delete(
    "/{reservation_id}",
    response_model=None,
    status_code=status.HTTP_204_NO_CONTENT,
    responses=problems(*CALLER, 404, 409, 422),
)
async def cancel_reservation(
    caller: WritingCaller,
    reservation_id: uuid.UUID,
    service: Annotated[CancelReservation, Depends(deps.cancel_reservation)],
) -> None:
    """Release a held reservation. It counts as abandoned; repeating it changes nothing."""
    await service.execute(caller.user, reservation_id)


@router.post(
    "/{reservation_id}/checkout",
    response_model=CheckoutResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        **problems(*CALLER, 404, 409, 422),
        200: {"model": CheckoutResponse, "description": "The pending payment that already exists"},
    },
)
async def start_checkout(
    caller: WritingCaller,
    reservation_id: uuid.UUID,
    service: Annotated[StartCheckout, Depends(deps.start_checkout)],
    response: Response,
) -> CheckoutResponse:
    """Start paying a held reservation. Repeating it returns the same payment."""
    checkout = await service.execute(caller.user.id, reservation_id)
    if checkout.replayed:
        response.status_code = status.HTTP_200_OK
    return CheckoutResponse(payment_id=checkout.payment_id, redirect_url=checkout.redirect_url)
