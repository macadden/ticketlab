"""Sign-in and caller resolution (F0 in docs/spec/04-flows.md; S-06, S-22, S-28)."""

import asyncio
import secrets
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import Response
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.local.dev_tokens import DevTokenIssuer
from app.domain.audit import AuditAction
from app.domain.ids import new_id
from app.domain.principal import Principal
from app.infrastructure.db.engine import create_app_engine
from app.infrastructure.db.models import EventRow, EventStaffRow, UserRow
from app.infrastructure.db.unit_of_work import SqlTransactions
from app.services.callers import ResolveCaller
from tests.fakes.audit import InMemoryAuditTrail
from tests.integration.conftest import Api, Stack


def _email(prefix: str = "user", domain: str = "example.com") -> str:
    return f"{prefix}{secrets.token_hex(6)}@{domain}"


async def _me(api: Api, email: str, *groups: str) -> Response:
    return await api.client.get("/api/v1/me", headers=api.auth(email, *groups))


async def test_dev_token_response(api: Api) -> None:
    email = _email()
    response = await api.client.post(
        "/api/v1/auth/dev-token", json={"email": email.upper(), "groups": ["organizer"]}
    )
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    body = response.json()
    assert (body["token_type"], body["expires_in"]) == ("Bearer", 900)
    me = await api.client.get(
        "/api/v1/me", headers={"Authorization": f"Bearer {body['access_token']}"}
    )
    assert me.json()["email"] == email
    assert me.json()["roles"] == ["organizer"]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"email": "nope"},
        {"email": "a@b.com\u0000"},
        {"email": "a@b.com", "groups": ["admin"]},
        {"email": "a@b.com", "groups": ["organizer", "organizer"]},
        {"email": "a@b.com", "sub": "chosen-by-the-client"},
    ],
)
async def test_dev_token_refuses_other_bodies(api: Api, body: dict[str, object]) -> None:
    response = await api.client.post("/api/v1/auth/dev-token", json=body)
    assert response.status_code == 422
    assert response.json()["code"] == "validation_error"


async def test_first_request_provisions_the_caller_once(api: Api) -> None:
    email = _email()
    first, second = await _me(api, email), await _me(api, email)
    assert first.status_code == 200
    assert first.json() == second.json()
    assert set(first.json()) == {"id", "email", "roles"}
    assert uuid.UUID(first.json()["id"]).version == 7
    assert first.json()["roles"] == []
    [event] = api.audit.of(AuditAction.USER_PROVISIONED)
    assert str(event.actor_id) == first.json()["id"]
    assert email not in repr(event)


async def test_unknown_groups_grant_nothing(api: Api) -> None:
    # S-06: only known roles leave the token.
    assert (await _me(api, _email(), "admin")).json()["roles"] == []


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer "}, {"Authorization": "x"}],
)
async def test_no_token_is_401(api: Api, headers: dict[str, str]) -> None:
    response = await api.client.get("/api/v1/me", headers=headers)
    assert response.status_code == 401
    assert response.json()["code"] == "unauthenticated"
    assert response.headers["WWW-Authenticate"] == "Bearer"
    [event] = api.audit.events
    assert (event.event, event.reason) == (AuditAction.AUTH_TOKEN_REJECTED, "missing")


async def test_expired_and_forged_tokens_look_the_same(api: Api) -> None:
    past = datetime.now(UTC) - timedelta(hours=1)
    expired = api.issuer.issue(_email(), [], now=past)
    forged = DevTokenIssuer("another-secret-0123456789abcdef-xyz").issue(_email(), [])
    bodies = []
    for token in (expired, forged):
        response = await api.client.get("/api/v1/me", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 401
        bodies.append({k: v for k, v in response.json().items() if k != "request_id"})
    assert bodies[0] == bodies[1]
    reasons = [event.reason for event in api.audit.of(AuditAction.AUTH_TOKEN_REJECTED)]
    assert reasons == ["expired", "signature"]


@pytest.mark.scenario
async def test_scenario_cloned_accounts(api: Api) -> None:
    """S-22: the second account of the same person is refused, whatever its spelling."""
    name = secrets.token_hex(5)
    assert (await _me(api, f"ana{name}@gmail.com")).status_code == 200
    clone = await _me(api, f"a.na{name}+2@gmail.com")
    assert clone.status_code == 403
    assert clone.json()["code"] == "identity_conflict"
    [event] = api.audit.of(AuditAction.USER_IDENTITY_CONFLICT)
    assert len(str(event.fields["identity_hash"])) == 12
    assert name not in repr(event)
    assert api.audit.of(AuditAction.AUTHZ_DENIED) == []


def _principal(email: str, subject: str) -> Principal:
    return Principal(
        issuer="https://idp.example",
        subject=subject,
        email=email,
        email_verified=True,
        groups=frozenset(),
    )


async def _resolve(
    stack: Stack, audit: InMemoryAuditTrail, principals: list[Principal]
) -> list[object]:
    """Resolve them concurrently, each in its own session, as parallel requests do."""
    engine = create_app_engine(stack.settings)

    async def one(principal: Principal) -> object:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            pepper = stack.settings.identity_pepper.get_secret_value().encode()
            return await ResolveCaller(SqlTransactions(session), audit, pepper).execute(principal)

    try:
        return await asyncio.gather(*(one(p) for p in principals), return_exceptions=True)
    finally:
        await engine.dispose()


async def test_s28_concurrent_first_requests_end_with_one_user(migrated_stack: Stack) -> None:
    audit, principal = InMemoryAuditTrail(), _principal(_email(), secrets.token_hex(8))
    users = await _resolve(migrated_stack, audit, [principal] * 4)
    assert len({getattr(user, "id", user) for user in users}) == 1
    assert len(audit.of(AuditAction.USER_PROVISIONED)) == 1


async def test_s28_a_new_subject_with_a_known_email_is_never_linked(migrated_stack: Stack) -> None:
    audit, email = InMemoryAuditTrail(), _email()
    results = await _resolve(
        migrated_stack, audit, [_principal(email, "first"), _principal(email, "second")]
    )
    assert sorted(type(result).__name__ for result in results) == ["IdentityConflict", "User"]
    assert len(audit.of(AuditAction.USER_PROVISIONED)) == 1


async def test_s28_an_email_change_keeps_the_stored_identity(migrated_stack: Stack) -> None:
    audit, subject, email = InMemoryAuditTrail(), secrets.token_hex(8), _email()
    [before] = await _resolve(migrated_stack, audit, [_principal(email, subject)])
    [after] = await _resolve(migrated_stack, audit, [_principal(_email("new"), subject)])
    assert before == after
    assert len(audit.of(AuditAction.USER_EMAIL_MISMATCH)) == 1


async def test_pending_door_assignments_get_the_staff_id(api: Api, migrated_stack: Stack) -> None:
    organizer = uuid.UUID((await _me(api, _email())).json()["id"])
    staff_email = _email("door")
    event_id = new_id()
    engine = create_app_engine(migrated_stack.settings)
    try:
        async with engine.begin() as db:
            await db.execute(
                insert(EventRow).values(
                    id=event_id,
                    organizer_id=organizer,
                    title="t",
                    description="d",
                    city="c",
                    venue="v",
                    starts_at=datetime.now(UTC) + timedelta(days=1),
                )
            )
            await db.execute(
                insert(EventStaffRow).values(
                    event_id=event_id, email_normalized=staff_email, granted_by=organizer
                )
            )
        staff_id = (await _me(api, staff_email)).json()["id"]
        async with engine.connect() as db:
            row = (
                await db.execute(
                    select(EventStaffRow.staff_id, EventStaffRow.synced_at).where(
                        EventStaffRow.event_id == event_id
                    )
                )
            ).one()
            stored = await db.scalar(
                select(UserRow.auth_issuer).where(UserRow.id == uuid.UUID(staff_id))
            )
    finally:
        await engine.dispose()
    assert (str(row.staff_id), row.synced_at) == (staff_id, None)  # door_access arrives on Day 5
    assert stored == "urn:ticketlab:dev"
