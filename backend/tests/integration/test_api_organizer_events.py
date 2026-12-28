"""Events and ticket types of an organizer (CU-02, CU-04; 06-api.md; S-01, S-05, S-09, S-16)."""

import asyncio
import dataclasses
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import Response
from sqlalchemy import select, text, update

from app.adapters.redis_stock_counter import RedisStockCounter, stock_key
from app.domain.audit import AuditAction, Operation
from app.domain.events import EventStatus
from app.infrastructure.db.engine import create_app_engine
from app.infrastructure.db.models import EventRow, OutboxEventRow
from app.infrastructure.redis_client import create_redis
from app.ports.errors import DependencyUnavailable
from tests.factories import make_settings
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
        ("POST", f"/api/v1/events/{event_id}/publish", None),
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
    assert [event.reason for event in denied] == ["not_owner"] * 5
    assert [event.operation for event in denied] == [
        Operation.EVENT_READ,
        Operation.EVENT_UPDATE,
        Operation.EVENT_PUBLISH,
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


# --- Publish (CU-04, F5 step 1) ---


async def _add_ticket_type(api: Api, headers: dict[str, str], event_id: str, capacity: int) -> str:
    response = await api.client.post(
        f"/api/v1/events/{event_id}/ticket-types",
        json={**TICKET_TYPE, "capacity": capacity},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    ticket_type_id: str = response.json()["id"]
    return ticket_type_id


async def _publish(api: Api, headers: dict[str, str], event_id: str) -> Response:
    return await api.client.post(f"/api/v1/events/{event_id}/publish", headers=headers)


async def _stock(api: Api, *ticket_type_ids: str) -> list[int | None]:
    redis = api.infrastructure.resources.redis
    values = [await redis.get(stock_key(uuid.UUID(id_))) for id_ in ticket_type_ids]
    return [None if value is None else int(value) for value in values]


async def test_publish_writes_the_outbox_and_the_stock(api: Api, organizer: dict[str, str]) -> None:
    created = await _create(api, organizer)
    small = await _add_ticket_type(api, organizer, created["id"], 5)
    large = await _add_ticket_type(api, organizer, created["id"], 100)
    response = await _publish(api, organizer, created["id"])
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "PUBLISHED"
    assert [t["id"] for t in response.json()["ticket_types"]] == [small, large]
    read = await api.client.get(f"/api/v1/organizer/events/{created['id']}", headers=organizer)
    assert read.json() == response.json()
    [row] = await _outbox(api, created["id"])
    assert row.type == "EventPublished"
    assert str(row.correlation_id) == response.headers["X-Request-ID"]
    assert (row.payload["version"], row.payload["status"]) == (2, "PUBLISHED")
    assert row.payload["min_price_cents"] == TICKET_TYPE["price_cents"]
    assert await _stock(api, small, large) == [5, 100]
    [published] = api.audit.of(AuditAction.EVENT_PUBLISHED)
    assert (published.operation, str(published.resource_id)) == (
        Operation.EVENT_PUBLISH,
        created["id"],
    )
    assert api.failures.errors == []


async def test_a_refused_publish_changes_nothing(api: Api, organizer: dict[str, str]) -> None:
    created = await _create(api, organizer)
    empty = await _publish(api, organizer, created["id"])
    assert _code(empty) == (422, "event_not_publishable")
    assert empty.json()["errors"] == [
        {
            "field": "ticket_types",
            "code": "no_ticket_types",
            "message": "Needs at least one ticket type",
        }
    ]
    assert await _outbox(api, created["id"]) == []
    await _add_ticket_type(api, organizer, created["id"], 1)
    assert (await _publish(api, organizer, created["id"])).status_code == 200
    again = await _publish(api, organizer, created["id"])
    assert [e["code"] for e in again.json()["errors"]] == ["not_draft"]
    assert len(await _outbox(api, created["id"])) == 1
    rejected = api.audit.of(AuditAction.EVENT_PUBLISH_REJECTED)
    assert [e.reason for e in rejected] == ["no_ticket_types", "not_draft"]
    assert {str(e.resource_id) for e in rejected} == {created["id"]}


async def test_redis_failing_after_the_commit_does_not_fail_the_publish(
    api: Api, organizer: dict[str, str]
) -> None:
    created = await _create(api, organizer)
    ticket_type = await _add_ticket_type(api, organizer, created["id"], 5)
    # Only the stock counter loses Redis: the rate limit of the same request needs it.
    unreachable = RedisStockCounter(create_redis(make_settings("local")))
    infra = api.infrastructure
    infra._resources = dataclasses.replace(infra.resources, stock=unreachable)
    response = await _publish(api, organizer, created["id"])
    assert response.status_code == 200
    assert response.json()["status"] == "PUBLISHED"
    assert len(await _outbox(api, created["id"])) == 1
    assert len(api.audit.of(AuditAction.EVENT_PUBLISHED)) == 1
    [absorbed] = api.failures.errors
    assert isinstance(absorbed, DependencyUnavailable)
    assert absorbed.log_context == {"dependency": "redis"}
    assert await _stock(api, ticket_type) == [None]


_WAITING = text(
    "SELECT count(*) FROM pg_stat_activity"
    " WHERE wait_event_type = 'Lock' AND query LIKE '%FROM events%FOR UPDATE%'"
)


async def _in_lock_order(api: Api, event_id: str, *requests: Any) -> list[Response]:
    """Queue the requests behind a held event row lock, in this order, then release it."""
    engine = create_app_engine(api.settings)
    tasks = []
    try:
        async with engine.connect() as holder, engine.connect() as observer:
            await holder.execute(
                select(EventRow.id).where(EventRow.id == uuid.UUID(event_id)).with_for_update()
            )
            for position, request in enumerate(requests, start=1):
                tasks.append(asyncio.create_task(request))
                async with asyncio.timeout(10):
                    while await observer.scalar(_WAITING) != position:
                        await observer.rollback()  # a new snapshot of pg_stat_activity
                        await asyncio.sleep(0.02)
            await holder.rollback()
            return list(await asyncio.gather(*tasks))
    finally:
        await engine.dispose()


@pytest.mark.parametrize("publish_first", [True, False])
async def test_publish_races_a_new_ticket_type(
    api: Api, organizer: dict[str, str], publish_first: bool
) -> None:
    created = await _create(api, organizer)
    existing = await _add_ticket_type(api, organizer, created["id"], 5)
    publish = _publish(api, organizer, created["id"])
    add = api.client.post(
        f"/api/v1/events/{created['id']}/ticket-types", json=TICKET_TYPE, headers=organizer
    )
    if publish_first:
        published, added = await _in_lock_order(api, created["id"], publish, add)
        assert _code(added) == (409, "event_not_editable")
        expected = {existing: 5}
    else:
        added, published = await _in_lock_order(api, created["id"], add, publish)
        assert added.status_code == 201
        expected = {existing: 5, added.json()["id"]: 100}
    assert published.status_code == 200
    # What was announced and what is on sale are exactly the ticket types that exist.
    read = await api.client.get(f"/api/v1/organizer/events/{created['id']}", headers=organizer)
    assert {t["id"] for t in read.json()["ticket_types"]} == set(expected)
    assert published.json() == read.json()
    assert await _stock(api, *expected) == list(expected.values())


@pytest.mark.parametrize("publish_first", [True, False])
async def test_publish_races_the_deletion_of_the_last_ticket_type(
    api: Api, organizer: dict[str, str], publish_first: bool
) -> None:
    created = await _create(api, organizer)
    only = await _add_ticket_type(api, organizer, created["id"], 5)
    publish = _publish(api, organizer, created["id"])
    delete = api.client.delete(
        f"/api/v1/events/{created['id']}/ticket-types/{only}", headers=organizer
    )
    if publish_first:
        published, deleted = await _in_lock_order(api, created["id"], publish, delete)
        assert published.status_code == 200
        assert _code(deleted) == (409, "event_not_editable")
        assert await _stock(api, only) == [5]
    else:
        deleted, published = await _in_lock_order(api, created["id"], delete, publish)
        assert deleted.status_code == 204
        assert _code(published) == (422, "event_not_publishable")
        assert await _outbox(api, created["id"]) == []
        assert await _stock(api, only) == [None]


async def test_two_concurrent_publishes_announce_the_event_once(
    api: Api, organizer: dict[str, str]
) -> None:
    created = await _create(api, organizer)
    await _add_ticket_type(api, organizer, created["id"], 5)
    first, second = await _in_lock_order(
        api,
        created["id"],
        _publish(api, organizer, created["id"]),
        _publish(api, organizer, created["id"]),
    )
    assert first.status_code == 200
    assert _code(second) == (422, "event_not_publishable")
    assert [e["code"] for e in second.json()["errors"]] == ["not_draft"]
    assert len(await _outbox(api, created["id"])) == 1
    assert len(api.audit.of(AuditAction.EVENT_PUBLISHED)) == 1


async def test_publish_after_a_racing_edit_announces_the_edited_event(
    api: Api, organizer: dict[str, str]
) -> None:
    created = await _create(api, organizer)
    await _add_ticket_type(api, organizer, created["id"], 5)
    edit = api.client.patch(
        f"/api/v1/events/{created['id']}", json={"title": "Edited"}, headers=organizer
    )
    edited, published = await _in_lock_order(
        api, created["id"], edit, _publish(api, organizer, created["id"])
    )
    assert (edited.status_code, published.status_code) == (200, 200)
    assert published.json()["title"] == "Edited"
    [row] = await _outbox(api, created["id"])
    assert (row.payload["title"], row.payload["status"]) == ("Edited", "PUBLISHED")


async def test_a_refusal_answers_every_reason(api: Api, organizer: dict[str, str]) -> None:
    created = await _create(api, organizer)
    engine = create_app_engine(api.settings)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                update(EventRow)
                .where(EventRow.id == uuid.UUID(created["id"]))
                .values(status="CANCELLED", starts_at=datetime.now(UTC) - timedelta(hours=1))
            )
    finally:
        await engine.dispose()
    refused = await _publish(api, organizer, created["id"])
    assert _code(refused) == (422, "event_not_publishable")
    assert [(e["field"], e["code"]) for e in refused.json()["errors"]] == [
        ("status", "not_draft"),
        ("ticket_types", "no_ticket_types"),
        ("starts_at", "starts_at_past"),
    ]
