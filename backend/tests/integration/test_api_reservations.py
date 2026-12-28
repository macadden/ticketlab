"""POST and GET /reservations (CU-06; F1 in 04-flows.md, 06-api.md; S-05, S-09, API1 ownership)."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient, Response

from app.domain.audit import AuditAction, Operation
from app.domain.events import EventStatus
from app.domain.ids import new_id
from app.ports.errors import DependencyUnavailable
from tests.integration.box_office import LATER, PRICE, BoxOffice, now, open_box_office
from tests.integration.conftest import Api, Stack

URL = "/api/v1/reservations"


@pytest.fixture
async def office(migrated_stack: Stack) -> AsyncIterator[BoxOffice]:
    async with open_box_office(migrated_stack.settings) as opened:
        yield opened


@pytest.fixture
def buyer(api: Api) -> dict[str, str]:
    return api.auth(f"{new_id()}@example.com")


def _body(event_id: uuid.UUID, units: dict[uuid.UUID, int]) -> dict[str, Any]:
    items = [{"ticket_type_id": str(t), "quantity": quantity} for t, quantity in units.items()]
    return {"event_id": str(event_id), "items": items}


async def _post(
    client: AsyncClient, headers: dict[str, str], body: dict[str, Any], key: str | None = None
) -> Response:
    return await client.post(
        URL, json=body, headers={**headers, "Idempotency-Key": key or str(new_id())}
    )


def _code(response: Response) -> tuple[int, str]:
    return response.status_code, response.json()["code"]


def _without_ids(response: Response) -> dict[str, Any]:
    body: dict[str, Any] = response.json()
    assert body.pop("request_id") == response.headers["X-Request-ID"]
    return body


@pytest.mark.scenario
@pytest.mark.parametrize("redis_shows", [10, 1000], ids=["redis exact", "redis shows too many"])
async def test_oversell(api: Api, office: BoxOffice, redis_shows: int) -> None:
    event_id, [ticket] = await office.event(10)
    # With 1000 the filter lets everybody through and PostgreSQL alone holds the limit.
    await office.redis.set(f"stock:{ticket}", redis_shows)

    async def reserve() -> Response:
        async with api.from_another_ip() as client:
            headers = api.auth(f"{new_id()}@example.com")
            return await _post(client, headers, _body(event_id, {ticket: 1}))

    responses = await asyncio.gather(*(reserve() for _ in range(50)))
    assert sorted(r.status_code for r in responses) == [201] * 10 + [409] * 40
    refused = {r.json()["code"] for r in responses if r.status_code == 409}
    assert refused == {"stock_unavailable"}
    assert await office.state(ticket) == (10, redis_shows - 10)


async def test_create_replay_and_read(api: Api, office: BoxOffice, buyer: dict[str, str]) -> None:
    event_id, [first, second] = await office.event(10, 10)
    body = _body(event_id, {second: 1, first: 2})
    created = await _post(api.client, buyer, body, "a-Key_1")
    assert created.status_code == 201, created.text
    data = created.json()
    assert data["total_cents"] == 3 * PRICE
    assert (data["event_id"], data["status"], data["currency"]) == (str(event_id), "HELD", "ARS")
    assert data["items"] == [
        {"ticket_type_id": str(id_), "name": name, "quantity": quantity, "unit_price_cents": PRICE}
        for id_, name, quantity in ((first, "Type 0", 2), (second, "Type 1", 1))
    ]
    hold = datetime.fromisoformat(data["expires_at"]) - datetime.fromisoformat(data["created_at"])
    assert hold == timedelta(minutes=10)
    assert data.keys() == {
        "id",
        "event_id",
        "status",
        "expires_at",
        "server_time",
        "created_at",
        "currency",
        "total_cents",
        "items",
    }
    replay = await _post(api.client, buyer, body, "a-Key_1")
    read = await api.client.get(f"{URL}/{data['id']}", headers=buyer)
    for response in (replay, read):
        assert response.status_code == 200
        assert response.json() == {**data, "server_time": response.json()["server_time"]}
    other = await _post(api.client, buyer, _body(event_id, {first: 1}), "a-Key_1")
    assert _code(other) == (422, "idempotency_key_reused")
    assert _code(await _post(api.client, buyer, body)) == (409, "reservation_already_active")
    [audited] = api.audit.of(AuditAction.RESERVATION_CREATED)
    assert audited.fields == {"quantity": 3, "total_cents": 3 * PRICE}
    assert len(api.audit.of(AuditAction.RESERVATION_REPLAYED)) == 1


async def test_a_draft_is_answered_like_an_unknown_event(
    api: Api, office: BoxOffice, buyer: dict[str, str]
) -> None:
    draft, [ticket] = await office.event(10, status=EventStatus.DRAFT.value)
    published, _ = await office.event(10)
    answers = [
        await _post(api.client, buyer, _body(event_id, {ticket: 1}))
        for event_id in (draft, new_id(), published)  # published: a foreign ticket type
    ]
    assert _code(answers[0]) == (422, "unknown_ticket_type")
    bodies = [_without_ids(answer) for answer in answers]
    assert bodies[0] == bodies[1] == bodies[2]
    assert await office.state(ticket) == (0, 10)


@pytest.mark.parametrize(
    "columns",
    [
        {"status": EventStatus.CANCELLED.value},
        {"on_sale_at": now() + timedelta(days=1)},
        {"starts_at": now() - timedelta(minutes=1)},
    ],
    ids=["cancelled", "not open yet", "started"],
)
async def test_a_visible_event_that_is_not_on_sale(
    api: Api, office: BoxOffice, buyer: dict[str, str], columns: dict[str, Any]
) -> None:
    event_id, [ticket] = await office.event(10, **columns)
    response = await _post(api.client, buyer, _body(event_id, {ticket: 1}))
    assert _code(response) == (409, "event_not_on_sale")
    assert await office.state(ticket) == (0, 10)


async def test_the_idempotency_key_is_required_and_bounded(api: Api) -> None:
    body = _body(new_id(), {new_id(): 1})
    headers = api.auth(f"{new_id()}@example.com")
    missing = await api.client.post(URL, json=body, headers=headers)
    assert _code(missing) == (400, "idempotency_key_required")
    for key in ("", "x" * 65, "with space", "ñ".encode()):
        malformed = await api.client.post(
            URL,
            json=body,
            headers={**headers, "Idempotency-Key": key},  # type: ignore[dict-item]
        )
        assert _code(malformed) == (422, "validation_error")


@pytest.mark.parametrize(
    "change",
    [
        {"items": []},
        {"items": [(1, 0)]},
        {"items": [(1, 7)]},
        {"items": [(1, "2")]},
        {"items": [(1, 1), (1, 1)]},
        {"items": [(1, 4), (2, 3)]},
        {"items": [(n, 1) for n in range(7)]},
        {"buyer_id": str(new_id())},
    ],
)
async def test_invalid_bodies(change: dict[str, Any], api: Api) -> None:
    body = _body(new_id(), {new_id(): 1}) | change
    if "items" in change:
        body["items"] = [
            {"ticket_type_id": str(uuid.UUID(int=n)), "quantity": q} for n, q in change["items"]
        ]
    response = await _post(api.client, api.auth(f"{new_id()}@example.com"), body)
    assert _code(response) == (422, "validation_error")


async def test_another_buyer_gets_404(api: Api, office: BoxOffice, buyer: dict[str, str]) -> None:
    event_id, [ticket] = await office.event(10)
    created = (await _post(api.client, buyer, _body(event_id, {ticket: 1}))).json()
    stranger = api.auth(f"{new_id()}@example.com")
    foreign = await api.client.get(f"{URL}/{created['id']}", headers=stranger)
    unknown = await api.client.get(f"{URL}/{new_id()}", headers=stranger)
    assert _code(foreign) == (404, "not_found")
    assert _without_ids(foreign) == _without_ids(unknown)
    [denied] = api.audit.of(AuditAction.AUTHZ_DENIED)  # only for the one that exists
    assert (denied.operation, denied.reason) == (Operation.RESERVATION_READ, "not_owner")
    assert str(denied.resource_id) == created["id"]


async def test_no_token_and_the_reserve_bucket(
    api: Api, office: BoxOffice, buyer: dict[str, str]
) -> None:
    body = _body(new_id(), {new_id(): 1})
    assert _code(await _post(api.client, {}, body)) == (401, "unauthenticated")
    codes = [(await _post(api.client, buyer, body)).status_code for _ in range(6)]
    assert codes == [422] * 5 + [429]  # 5 per minute and user (06-api.md)


async def test_a_broker_down_after_the_commit_still_answers_201(
    api: Api, office: BoxOffice, buyer: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    event_id, [ticket] = await office.event(10, starts_at=now() + LATER)
    app = api.infrastructure.resources.tasks._app  # type: ignore[attr-defined]

    def unreachable(*args: Any, **kwargs: Any) -> None:
        raise ConnectionRefusedError

    monkeypatch.setattr(app, "send_task", unreachable)
    response = await _post(api.client, buyer, _body(event_id, {ticket: 2}))
    assert response.status_code == 201
    assert await office.state(ticket) == (2, 8)
    [absorbed] = api.failures.errors
    assert isinstance(absorbed, DependencyUnavailable)
    assert absorbed.log_context == {"dependency": "rabbitmq"}
