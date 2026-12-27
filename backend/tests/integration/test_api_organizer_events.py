"""Events and ticket types of an organizer (CU-02; docs/spec/06-api.md; S-01, S-05, S-09, S-16)."""

import asyncio
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import Response
from sqlalchemy import select, update

from app.domain.audit import AuditAction, Operation
from app.domain.events import EventStatus
from app.infrastructure.db.engine import create_app_engine
from app.infrastructure.db.models import EventRow, OutboxEventRow
from tests.integration.conftest import Api

UNKNOWN_ID = "019a4b7e-6c1d-7f3a-9b2e-5d8c4a1f0e77"
SOON = datetime.now(UTC) + timedelta(days=30)
TICKET_TYPE = {"name": "General", "price_cents": 150000, "capacity": 100}


def _body(**changes: Any) -> dict[str, Any]:
    return {
        "title": "Noche de tango",
        "description": "Primera línea\nSegunda línea",
        "city": "Rosario",
        "venue": "Teatro",
        "starts_at": SOON.isoformat(),
        **changes,
    }


@pytest.fixture
def organizer(api: Api) -> dict[str, str]:
    return api.auth(f"{secrets.token_hex(6)}@example.com", "organizer")


async def _create(api: Api, headers: dict[str, str], **changes: Any) -> dict[str, Any]:
    response = await api.client.post("/api/v1/events", json=_body(**changes), headers=headers)
    assert response.status_code == 201, response.text
    created: dict[str, Any] = response.json()
    return created


async def _set_status(api: Api, event_id: str, status: EventStatus) -> None:
    engine = create_app_engine(api.settings)
    try:
        async with engine.begin() as db:
            await db.execute(
                update(EventRow).where(EventRow.id == uuid.UUID(event_id)).values(status=status)
            )
    finally:
        await engine.dispose()


def _code(response: Response) -> tuple[int, str]:
    return response.status_code, response.json()["code"]


async def test_create_edit_and_read(api: Api, organizer: dict[str, str]) -> None:
    created = await _create(api, organizer, title="  Noche de tango ")
    assert created["title"] == "Noche de tango"
    assert created["status"] == "DRAFT"
    assert created["ticket_types"] == []
    assert not {"organizer_id", "version"} & created.keys()
    url = f"/api/v1/events/{created['id']}"
    ticket_type = await api.client.post(f"{url}/ticket-types", json=TICKET_TYPE, headers=organizer)
    assert ticket_type.status_code == 201
    assert ticket_type.json() == {"id": ticket_type.json()["id"], "currency": "ARS", **TICKET_TYPE}
    on_sale = (SOON - timedelta(days=5)).isoformat()
    edited = await api.client.patch(
        url, json={"city": "Córdoba", "on_sale_at": on_sale}, headers=organizer
    )
    assert edited.status_code == 200
    read = await api.client.get(f"/api/v1/organizer/events/{created['id']}", headers=organizer)
    assert read.json() == edited.json()
    assert read.json()["city"] == "Córdoba"
    assert read.json()["title"] == "Noche de tango"
    assert read.json()["ticket_types"] == [ticket_type.json()]
    cleared = await api.client.patch(url, json={"on_sale_at": None}, headers=organizer)
    assert cleared.json()["on_sale_at"] is None
    gone = await api.client.delete(
        f"{url}/ticket-types/{ticket_type.json()['id']}", headers=organizer
    )
    assert gone.status_code == 204
    actions = [e.event for e in api.audit.events if e.event is not AuditAction.USER_PROVISIONED]
    assert actions == [
        AuditAction.EVENT_CREATED,
        AuditAction.TICKET_TYPE_CREATED,
        AuditAction.EVENT_UPDATED,
        AuditAction.EVENT_UPDATED,
        AuditAction.TICKET_TYPE_DELETED,
    ]


async def test_an_edit_that_changes_nothing_is_not_audited(
    api: Api, organizer: dict[str, str]
) -> None:
    created = await _create(api, organizer)
    for body in ({}, {"city": created["city"]}):
        response = await api.client.patch(
            f"/api/v1/events/{created['id']}", json=body, headers=organizer
        )
        assert response.json() == created
    assert api.audit.of(AuditAction.EVENT_UPDATED) == []


async def test_listing_is_paginated_newest_first_and_only_mine(
    api: Api, organizer: dict[str, str]
) -> None:
    ids = [(await _create(api, organizer))["id"] for _ in range(3)]
    await _create(api, api.auth(f"{secrets.token_hex(6)}@example.com", "organizer"))
    first = await api.client.get("/api/v1/organizer/events?page_size=2", headers=organizer)
    second = await api.client.get("/api/v1/organizer/events?page_size=2&page=2", headers=organizer)
    assert [e["id"] for e in first.json()["items"]] == [ids[2], ids[1]]
    assert [e["id"] for e in second.json()["items"]] == [ids[0]]
    assert (first.json()["total"], second.json()["page"]) == (3, 2)
    for query in ("page=0", "page=51", "page_size=51"):
        response = await api.client.get(f"/api/v1/organizer/events?{query}", headers=organizer)
        assert _code(response) == (422, "validation_error")


def _requests(event_id: str, ticket_type_id: str) -> list[tuple[str, str, Any]]:
    return [
        ("GET", f"/api/v1/organizer/events/{event_id}", None),
        ("PATCH", f"/api/v1/events/{event_id}", {"title": "x"}),
        ("POST", f"/api/v1/events/{event_id}/ticket-types", TICKET_TYPE),
        ("DELETE", f"/api/v1/events/{event_id}/ticket-types/{ticket_type_id}", None),
    ]


async def test_another_organizers_event_is_404_and_audited(
    api: Api, organizer: dict[str, str]
) -> None:
    created = await _create(api, organizer)
    other = api.auth(f"{secrets.token_hex(6)}@example.com", "organizer")
    for method, path, body in _requests(created["id"], UNKNOWN_ID):
        response = await api.client.request(method, path, json=body, headers=other)
        assert _code(response) == (404, "not_found"), method
    denied = api.audit.of(AuditAction.AUTHZ_DENIED)
    assert [event.reason for event in denied] == ["not_owner"] * 4
    assert [event.operation for event in denied] == [
        Operation.EVENT_READ,
        Operation.EVENT_UPDATE,
        Operation.TICKET_TYPE_CREATE,
        Operation.TICKET_TYPE_DELETE,
    ]
    assert {str(event.resource_id) for event in denied} == {created["id"]}


async def test_unknown_and_malformed_ids(api: Api, organizer: dict[str, str]) -> None:
    for method, path, body in _requests(UNKNOWN_ID, UNKNOWN_ID):
        response = await api.client.request(method, path, json=body, headers=organizer)
        assert _code(response) == (404, "not_found"), method
    for method, path, body in _requests("not-a-uuid", UNKNOWN_ID):
        response = await api.client.request(method, path, json=body, headers=organizer)
        assert _code(response) == (422, "validation_error"), method
    assert api.audit.of(AuditAction.AUTHZ_DENIED) == []


async def test_every_route_needs_a_token_and_the_organizer_role(api: Api) -> None:
    buyer = api.auth(f"{secrets.token_hex(6)}@example.com")
    requests = [
        ("POST", "/api/v1/events", _body()),
        ("GET", "/api/v1/organizer/events", None),
        *_requests(UNKNOWN_ID, UNKNOWN_ID),
    ]
    for method, path, body in requests:
        anonymous = await api.client.request(method, path, json=body)
        assert _code(anonymous) == (401, "unauthenticated"), path
        response = await api.client.request(method, path, json=body, headers=buyer)
        assert _code(response) == (403, "forbidden"), path
    denied = api.audit.of(AuditAction.AUTHZ_DENIED)
    assert [event.reason for event in denied] == ["role_missing"] * len(requests)


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"organizer_id": UNKNOWN_ID}, "organizer_id"),
        ({"status": "PUBLISHED"}, "status"),
        ({"title": "x" * 121}, "title"),
        ({"title": "   "}, "title"),
        ({"title": "a\u0000b"}, "title"),
        ({"title": "a\nb"}, "title"),
        ({"description": "x" * 4001}, "description"),
        ({"starts_at": "2027-06-01T20:00:00"}, "starts_at"),
        ({"starts_at": "0001-01-01T00:00:00+14:00"}, "starts_at"),
        ({"starts_at": "2020-01-01T00:00:00Z"}, "starts_at"),
        ({"on_sale_at": (SOON + timedelta(days=1)).isoformat()}, "on_sale_at"),
    ],
)
async def test_invalid_events_name_the_field(
    api: Api, organizer: dict[str, str], changes: dict[str, Any], field: str
) -> None:
    response = await api.client.post("/api/v1/events", json=_body(**changes), headers=organizer)
    assert _code(response) == (422, "validation_error")
    assert [error["field"] for error in response.json()["errors"]] == [field]


async def test_null_is_refused_for_required_fields(api: Api, organizer: dict[str, str]) -> None:
    created = await _create(api, organizer)
    response = await api.client.patch(
        f"/api/v1/events/{created['id']}", json={"title": None}, headers=organizer
    )
    assert _code(response) == (422, "validation_error")


@pytest.mark.parametrize(
    "changes",
    [
        {"price_cents": -1},
        {"price_cents": 100_000_001},
        {"price_cents": 10.5},
        {"price_cents": True},
        {"capacity": 0},
        {"capacity": 10_001},
        {"sold": 5},
    ],
)
async def test_invalid_ticket_types(
    api: Api, organizer: dict[str, str], changes: dict[str, Any]
) -> None:
    created = await _create(api, organizer)
    response = await api.client.post(
        f"/api/v1/events/{created['id']}/ticket-types",
        json={**TICKET_TYPE, **changes},
        headers=organizer,
    )
    assert _code(response) == (422, "validation_error")


async def test_at_most_ten_ticket_types_under_concurrency(
    api: Api, organizer: dict[str, str]
) -> None:
    created = await _create(api, organizer)
    url = f"/api/v1/events/{created['id']}"
    responses = await asyncio.gather(
        *(
            api.client.post(f"{url}/ticket-types", json=TICKET_TYPE, headers=organizer)
            for _ in range(13)
        )
    )
    assert sorted(r.status_code for r in responses) == [201] * 10 + [422] * 3
    refused = next(r for r in responses if r.status_code == 422)
    [error] = refused.json()["errors"]
    assert (error["field"], error["code"]) == ("ticket_types", "too_many")


async def test_a_ticket_type_of_another_event_is_404(api: Api, organizer: dict[str, str]) -> None:
    first, second = await _create(api, organizer), await _create(api, organizer)
    ticket_type = await api.client.post(
        f"/api/v1/events/{first['id']}/ticket-types", json=TICKET_TYPE, headers=organizer
    )
    response = await api.client.delete(
        f"/api/v1/events/{second['id']}/ticket-types/{ticket_type.json()['id']}",
        headers=organizer,
    )
    assert _code(response) == (404, "not_found")


async def test_a_published_event_locks_dates_and_ticket_types(
    api: Api, organizer: dict[str, str]
) -> None:
    created = await _create(api, organizer)
    url = f"/api/v1/events/{created['id']}"
    ticket_type = await api.client.post(f"{url}/ticket-types", json=TICKET_TYPE, headers=organizer)
    await _set_status(api, created["id"], EventStatus.PUBLISHED)
    attempts = [
        ("PATCH", url, {"starts_at": SOON.isoformat()}),
        ("PATCH", url, {"title": "new", "on_sale_at": None}),
        ("POST", f"{url}/ticket-types", TICKET_TYPE),
        ("DELETE", f"{url}/ticket-types/{ticket_type.json()['id']}", None),
    ]
    for method, path, body in attempts:
        response = await api.client.request(method, path, json=body, headers=organizer)
        assert _code(response) == (409, "event_not_editable")
    rejected = api.audit.of(AuditAction.EVENT_CHANGE_REJECTED)
    assert [(e.operation, e.reason) for e in rejected] == [
        (Operation.EVENT_UPDATE, "schedule_locked"),
        (Operation.EVENT_UPDATE, "schedule_locked"),
        (Operation.TICKET_TYPE_CREATE, "ticket_types_locked"),
        (Operation.TICKET_TYPE_DELETE, "ticket_types_locked"),
    ]
    await _set_status(api, created["id"], EventStatus.CANCELLED)
    response = await api.client.patch(url, json={"title": "new"}, headers=organizer)
    assert _code(response) == (409, "event_not_editable")
    assert api.audit.of(AuditAction.EVENT_CHANGE_REJECTED)[-1].reason == "event_cancelled"


async def _outbox(api: Api, event_id: str) -> list[OutboxEventRow]:
    engine = create_app_engine(api.settings)
    try:
        async with engine.connect() as db:
            rows = await db.execute(
                select(OutboxEventRow.__table__).where(
                    OutboxEventRow.payload["event_id"].astext == event_id
                )
            )
            return list(rows)  # type: ignore[arg-type]
    finally:
        await engine.dispose()


async def test_editing_a_published_event_writes_the_outbox(
    api: Api, organizer: dict[str, str]
) -> None:
    created = await _create(api, organizer)
    url = f"/api/v1/events/{created['id']}"
    for price in (9000, 5000):
        body = {**TICKET_TYPE, "price_cents": price}
        await api.client.post(f"{url}/ticket-types", json=body, headers=organizer)
    await api.client.patch(url, json={"title": "Draft edit"}, headers=organizer)
    assert await _outbox(api, created["id"]) == []  # drafts are never indexed
    await _set_status(api, created["id"], EventStatus.PUBLISHED)
    response = await api.client.patch(url, json={"title": "Nuevo"}, headers=organizer)
    [row] = await _outbox(api, created["id"])
    assert row.type == "EventUpdated"
    assert str(row.correlation_id) == response.headers["X-Request-ID"]
    assert row.payload == {
        "event_id": created["id"],
        "version": 3,
        "title": "Nuevo",
        "description": created["description"],
        "city": "Rosario",
        "venue": "Teatro",
        "starts_at": row.payload["starts_at"],
        "status": "PUBLISHED",
        "poster_key": None,
        "min_price_cents": 5000,
    }
