"""Who is calling (F0 in docs/spec/04-flows.md; S-22, S-28; ADR 0010)."""

from app.domain.audit import (
    ActorType,
    AuditAction,
    AuditEvent,
    Operation,
    Outcome,
    ResourceType,
)
from app.domain.errors import IdentityConflict
from app.domain.identity import identity_hash, subject_hash
from app.domain.ids import new_id
from app.domain.principal import Principal
from app.domain.users import User
from app.ports.audit import AuditTrail
from app.ports.persistence import Transactions

# An email reaches a log only as the start of its keyed hash (14-logging.md).
_LOGGED_IDENTITY_CHARS = 12


class ResolveCaller:
    """Turn a verified Principal into our own user, provisioning it on first sight."""

    def __init__(
        self, transactions: Transactions, audit_trail: AuditTrail, identity_pepper: bytes
    ) -> None:
        self._transactions = transactions
        self._audit_trail = audit_trail
        self._pepper = identity_pepper

    async def execute(self, principal: Principal) -> User:
        issuer, subject = principal.issuer, principal.subject
        provisioned = False
        async with self._transactions() as uow:
            user = await uow.users.by_subject(issuer, subject)
            if user is None:
                new_user = User(
                    id=new_id(),
                    email=principal.email,
                    identity_hash=identity_hash(self._pepper, principal.email),
                )
                provisioned = await uow.users.add_if_absent(new_user, issuer, subject)
                if provisioned:
                    user = new_user
                    await uow.users.link_door_staff(user)
                else:
                    # Either a concurrent first request of this caller won (its row is visible
                    # now), or the email or identity belongs to somebody else.
                    user = await uow.users.by_subject(issuer, subject)
        subject_ref = subject_hash(self._pepper, issuer, subject)
        if user is None:
            # S-28: never link accounts by email; an administrator resolves it by hand.
            identity = identity_hash(self._pepper, principal.email)[:_LOGGED_IDENTITY_CHARS]
            raise IdentityConflict(
                log_context={"subject_hash": subject_ref, "identity_hash": identity}
            )
        if provisioned:
            self._record(AuditAction.USER_PROVISIONED, Outcome.SUCCESS, user, subject_ref)
        elif user.email != principal.email:
            # The stored email and identity_hash are kept: limits never move with an email change.
            self._record(AuditAction.USER_EMAIL_MISMATCH, Outcome.FAILURE, user, subject_ref)
        return user

    def _record(self, event: AuditAction, outcome: Outcome, user: User, subject_ref: str) -> None:
        self._audit_trail.record(
            AuditEvent(
                event=event,
                operation=Operation.USER_PROVISION,
                outcome=outcome,
                level="info" if outcome is Outcome.SUCCESS else "warning",
                actor_type=ActorType.BUYER,
                actor_id=user.id,
                resource_type=ResourceType.USER,
                resource_id=user.id,
                fields={"subject_hash": subject_ref},
            )
        )


class CompleteDoorAssignments:
    """GET /me repeats the pending door-assignment check, idempotently (F6 step 4).

    Day 2 fills staff_id only; Day 5 adds the door_access write and synced_at.
    """

    def __init__(self, transactions: Transactions) -> None:
        self._transactions = transactions

    async def execute(self, user: User) -> None:
        async with self._transactions() as uow:
            await uow.users.link_door_staff(user)
