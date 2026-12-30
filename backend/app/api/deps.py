"""FastAPI dependencies: resources, the caller chain and the use cases of each route.

Chain of Responsibility (06-api.md, "Authentication and authorisation"). The request id, the origin
check and the client address are middlewares (app/api/middleware.py). require_caller() then runs, in
this order: IP bucket -> authentication -> identity bucket -> role. Ownership is checked by the
service, which knows the resource. Any failure stops the request (fail closed, S-27).
FastAPI parses the JSON body before any dependency, so malformed JSON answers 400 before the IP
bucket: 06-api.md lists every refusal that comes first.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated

import structlog
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import current_request_id
from app.domain.audit import ActorType
from app.domain.errors import AuthzDenial, Forbidden, TokenRejection, Unauthenticated
from app.domain.ids import parse_id
from app.domain.principal import Principal, Role
from app.domain.users import User
from app.infrastructure.clock import utc_now
from app.infrastructure.container import Infrastructure
from app.infrastructure.db.unit_of_work import SqlTransactions
from app.infrastructure.rate_limit import RateLimitPolicy
from app.ports.persistence import Transactions
from app.services.callers import CompleteDoorAssignments, ResolveCaller
from app.services.guards import AbandonmentGuard
from app.services.organizer_events import (
    AddTicketType,
    CreateEvent,
    DeleteTicketType,
    GetOrganizerEvent,
    ListOrganizerEvents,
    PublishEvent,
    UpdateEvent,
)
from app.services.payments import StartCheckout
from app.services.reservations import CancelReservation, GetReservation, ReserveTickets


def get_infrastructure(request: Request) -> Infrastructure:
    # Stored on app.state by the lifespan; never a module-level singleton (10-design.md).
    infrastructure: Infrastructure = request.app.state.infrastructure
    return infrastructure


InfrastructureDep = Annotated[Infrastructure, Depends(get_infrastructure)]


async def get_session(infrastructure: InfrastructureDep) -> AsyncIterator[AsyncSession]:
    """One session per request; it holds a connection only inside each use case's transaction."""
    async with infrastructure.resources.sessions() as session:
        yield session


def get_transactions(session: Annotated[AsyncSession, Depends(get_session)]) -> Transactions:
    request_id = current_request_id()
    return SqlTransactions(
        session, correlation_id=None if request_id is None else parse_id(request_id)
    )


TransactionsDep = Annotated[Transactions, Depends(get_transactions)]


# --- The caller chain -----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Caller:
    """The resolved user and the roles of this request's token; never the token's claims (S-28)."""

    user: User
    roles: frozenset[Role]


async def limit_ip(
    policy: RateLimitPolicy, request: Request, infrastructure: Infrastructure
) -> None:
    ip_hash = getattr(request.state, "ip_hash", None)
    if ip_hash is None:
        reason = AuthzDenial.CLIENT_ADDRESS_MISSING.value
        raise Forbidden(log_context={"reason": reason})
    await infrastructure.resources.rate_limiter.check_ip(policy, ip_hash)


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None,
    infrastructure: Infrastructure,
    transactions: Transactions,
) -> Caller:
    if credentials is None or not credentials.credentials:
        raise Unauthenticated(TokenRejection.MISSING)
    principal = await infrastructure.token_verifier().verify(credentials.credentials)
    pepper = infrastructure.settings.identity_pepper.get_secret_value().encode()
    resolve = ResolveCaller(transactions, infrastructure.audit_trail, pepper)
    caller = Caller(user=await resolve.execute(principal), roles=_roles(principal))
    actor_type = ActorType.ORGANIZER if Role.ORGANIZER in caller.roles else ActorType.BUYER
    structlog.contextvars.bind_contextvars(
        actor_id=str(caller.user.id), actor_type=actor_type.value
    )
    return caller


def _roles(principal: Principal) -> frozenset[Role]:
    # Unknown groups grant nothing (S-06).
    return frozenset(role for role in Role if role.value in principal.groups)


def require_role(caller: Caller, role: Role) -> None:
    if role not in caller.roles:
        raise Forbidden(log_context={"reason": AuthzDenial.ROLE_MISSING.value})


_bearer = HTTPBearer(auto_error=False, description="Session access token")


def require_caller(
    policy: RateLimitPolicy, role: Role | None = None
) -> Callable[..., Awaitable[Caller]]:
    async def dependency(
        request: Request,
        infrastructure: InfrastructureDep,
        transactions: TransactionsDep,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    ) -> Caller:
        await limit_ip(policy, request, infrastructure)
        caller = await get_current_user(credentials, infrastructure, transactions)
        limiter = infrastructure.resources.rate_limiter
        await limiter.check_identity(policy, caller.user.identity_hash)
        if role is not None:
            require_role(caller, role)
        return caller

    return dependency


def anonymous_limit(policy: RateLimitPolicy) -> Callable[..., Awaitable[None]]:
    """IP bucket alone, for routes without a caller."""

    async def dependency(request: Request, infrastructure: InfrastructureDep) -> None:
        await limit_ip(policy, request, infrastructure)

    return dependency


ReadingCaller = Annotated[Caller, Depends(require_caller(RateLimitPolicy.READ))]
ReadingOrganizer = Annotated[Caller, Depends(require_caller(RateLimitPolicy.READ, Role.ORGANIZER))]
ReservingCaller = Annotated[Caller, Depends(require_caller(RateLimitPolicy.RESERVE))]
WritingCaller = Annotated[Caller, Depends(require_caller(RateLimitPolicy.WRITE))]
WritingOrganizer = Annotated[Caller, Depends(require_caller(RateLimitPolicy.WRITE, Role.ORGANIZER))]


# --- Use cases ------------------------------------------------------------------------------------


def complete_door_assignments(transactions: TransactionsDep) -> CompleteDoorAssignments:
    return CompleteDoorAssignments(transactions)


def create_event(transactions: TransactionsDep, infra: InfrastructureDep) -> CreateEvent:
    return CreateEvent(transactions, infra.audit_trail, utc_now)


def update_event(transactions: TransactionsDep, infra: InfrastructureDep) -> UpdateEvent:
    return UpdateEvent(transactions, infra.audit_trail, utc_now)


def publish_event(transactions: TransactionsDep, infra: InfrastructureDep) -> PublishEvent:
    return PublishEvent(
        transactions, infra.audit_trail, infra.resources.stock, infra.failure_log, utc_now
    )


def get_organizer_event(
    transactions: TransactionsDep, infra: InfrastructureDep
) -> GetOrganizerEvent:
    return GetOrganizerEvent(transactions, infra.audit_trail)


def list_organizer_events(
    transactions: TransactionsDep, infra: InfrastructureDep
) -> ListOrganizerEvents:
    return ListOrganizerEvents(transactions, infra.audit_trail)


def add_ticket_type(transactions: TransactionsDep, infra: InfrastructureDep) -> AddTicketType:
    return AddTicketType(transactions, infra.audit_trail)


def delete_ticket_type(transactions: TransactionsDep, infra: InfrastructureDep) -> DeleteTicketType:
    return DeleteTicketType(transactions, infra.audit_trail)


def reserve_tickets(transactions: TransactionsDep, infra: InfrastructureDep) -> ReserveTickets:
    resources = infra.resources
    return ReserveTickets(
        transactions,
        infra.audit_trail,
        resources.stock,
        resources.tasks,
        infra.failure_log,
        utc_now,
        guards=(AbandonmentGuard(resources.abandonments),),
    )


def cancel_reservation(
    transactions: TransactionsDep, infra: InfrastructureDep
) -> CancelReservation:
    resources = infra.resources
    return CancelReservation(
        transactions,
        infra.audit_trail,
        resources.stock,
        resources.abandonments,
        infra.failure_log,
    )


def get_reservation(transactions: TransactionsDep, infra: InfrastructureDep) -> GetReservation:
    return GetReservation(transactions, infra.audit_trail, utc_now)


def start_checkout(transactions: TransactionsDep, infra: InfrastructureDep) -> StartCheckout:
    return StartCheckout(transactions, infra.audit_trail, infra.payment_gateway, utc_now)
