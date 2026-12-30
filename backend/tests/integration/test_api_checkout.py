"""POST /reservations/{id}/checkout (CU-07; 06-api.md; S-05, S-09, ownership)."""

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import Response
from sqlalchemy import func, select, update

from app.adapters.fake_payment_gateway import FakePaymentGateway
from app.domain.audit import AuditAction, Operation
from app.domain.ids import new_id
from app.domain.payments import DecisionStatus
from app.infrastructure.db.models import PaymentRow, ReservationRow
from tests.integration.box_office import BoxOffice, open_box_office
from tests.integration.conftest import Api, Stack, random_peer, running_api
from tests.integration.lossy_proxy import lossy_proxy

URL = "/api/v1/reservations"


@pytest.fixture
async def office(migrated_stack: Stack) -> AsyncIterator[BoxOffice]:
    async with open_box_office(migrated_stack.settings) as opened:
        yield opened


@pytest.fixture
async def api(migrated_stack: Stack) -> AsyncIterator[Api]:
    settings = migrated_stack.settings.model_copy(update={"fake_gateway_enabled": True})
    async with running_api(settings, random_peer()) as running:
        yield running


@pytest.fixture
def buyer(api: Api) -> dict[str, str]:
    return api.auth(f"{new_id()}@example.com")


async def _hold(api: Api, office: BoxOffice, buyer: dict[str, str]) -> uuid.UUID:
    event_id, [ticket] = await office.event(10)
    created = await api.client.post(
        URL,
        json={
            "event_id": str(event_id),
            "items": [{"ticket_type_id": str(ticket), "quantity": 2}],
        },
        headers={**buyer, "Idempotency-Key": str(new_id())},
    )
    assert created.status_code == 201, created.text
    return uuid.UUID(created.json()["id"])


async def _checkout(api: Api, headers: dict[str, str], reservation_id: object) -> Response:
    return await api.client.post(f"{URL}/{reservation_id}/checkout", headers=headers)


async def _payments(office: BoxOffice, reservation_id: uuid.UUID) -> int:
    async with office.engine.connect() as db:
        query = select(func.count()).where(PaymentRow.reservation_id == reservation_id)
        return (await db.scalars(query)).one()


def _code(response: Response) -> tuple[int, str]:
    return response.status_code, response.json()["code"]


def _without_id(response: Response) -> dict[str, Any]:
    body: dict[str, Any] = response.json()
    assert body.pop("request_id") == response.headers["X-Request-ID"]
    return body


async def test_a_checkout_answers_201_and_its_repeat_200(
    api: Api, office: BoxOffice, buyer: dict[str, str]
) -> None:
    held = await _hold(api, office, buyer)
    created = await _checkout(api, buyer, held)
    assert created.status_code == 201, created.text
    payment_id = created.json()["payment_id"]
    # S-09: these two fields and no other; never provider_ref.
    assert created.json() == {
        "payment_id": payment_id,
        "redirect_url": f"/fake-gateway/{payment_id}",
    }
    again = await _checkout(api, buyer, held)
    assert (again.status_code, again.json()) == (200, created.json())
    # A decision that nobody has applied yet changes nothing for the buyer.
    decision = await office.approval(uuid.UUID(payment_id), status=DecisionStatus.REJECTED)
    await office.decide(decision)
    decided = await _checkout(api, buyer, held)
    assert (decided.status_code, decided.json()) == (200, created.json())
    assert await _payments(office, held) == 1
    events = api.audit.of(AuditAction.PAYMENT_CHECKOUT_STARTED)
    assert [event.fields for event in events] == [{}, {"replayed": True}, {"replayed": True}]
    assert {str(event.resource_id) for event in events} == {payment_id}


async def test_another_buyer_and_an_unknown_id_get_the_same_404(
    api: Api, office: BoxOffice, buyer: dict[str, str]
) -> None:
    held = await _hold(api, office, buyer)
    stranger = api.auth(f"{new_id()}@example.com")
    foreign = await _checkout(api, stranger, held)
    unknown = await _checkout(api, stranger, new_id())
    assert _code(foreign) == (404, "not_found")
    assert _without_id(foreign) == _without_id(unknown)
    [denied] = api.audit.of(AuditAction.AUTHZ_DENIED)
    assert (denied.operation, denied.reason) == (Operation.PAYMENT_CHECKOUT, "not_owner")
    assert denied.resource_id == held
    assert await _payments(office, held) == 0


async def test_no_token_and_a_malformed_id(api: Api, buyer: dict[str, str]) -> None:
    assert _code(await _checkout(api, {}, new_id())) == (401, "unauthenticated")
    assert _code(await _checkout(api, buyer, "nope")) == (422, "validation_error")


async def test_checkout_spends_the_write_bucket(api: Api, office: BoxOffice) -> None:
    before = {key async for key in office.redis.scan_iter("rl:*")}
    response = await _checkout(api, api.auth(f"{new_id()}@example.com"), new_id())
    assert _code(response) == (404, "not_found")
    spent = {key.decode() async for key in office.redis.scan_iter("rl:*")} - {
        key.decode() for key in before
    }
    buckets = sorted((key.split(":")[1], key.rsplit(":", 1)[-1]) for key in spent)
    assert buckets == [("id", "write"), ("ip", "write")]  # S-05


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"status": "CONFIRMED"}, "reservation_not_held"),
        ({"status": "EXPIRED"}, "reservation_not_held"),
        ({"status": "CANCELLED"}, "reservation_not_held"),
        ({"expires_at": func.now()}, "reservation_expired"),
    ],
    ids=["confirmed", "expired", "cancelled", "overdue"],
)
async def test_a_reservation_that_cannot_be_paid(
    api: Api, office: BoxOffice, buyer: dict[str, str], change: dict[str, Any], code: str
) -> None:
    held = await _hold(api, office, buyer)
    async with office.engine.begin() as db:
        row = update(ReservationRow).where(ReservationRow.id == held)
        await db.execute(row.values(**change))
    assert _code(await _checkout(api, buyer, held)) == (409, code)
    [refused] = api.audit.of(AuditAction.RESERVATION_REJECTED)
    assert (refused.operation, refused.reason) == (Operation.PAYMENT_CHECKOUT, code)
    assert refused.resource_id == held
    assert await _payments(office, held) == 0


@pytest.mark.parametrize("existing", [False, True], ids=["new", "existing"])
async def test_without_a_gateway_it_answers_503(
    api: Api, office: BoxOffice, buyer: dict[str, str], existing: bool
) -> None:
    held = await _hold(api, office, buyer)
    if existing:
        assert (await _checkout(api, buyer, held)).status_code == 201
    api.infrastructure.payment_gateway = FakePaymentGateway(enabled=False)
    response = await _checkout(api, buyer, held)
    assert _code(response) == (503, "service_unavailable")
    assert "detail" not in response.json()
    assert (response.headers["Retry-After"], response.json()["retry_after_s"]) == ("5", 5)
    assert await _payments(office, held) == int(existing)


@pytest.mark.parametrize("stored", [True, False], ids=["stored", "not stored"])
async def test_a_buyer_repeats_a_checkout_whose_commit_was_lost(
    migrated_stack: Stack, office: BoxOffice, stored: bool
) -> None:
    settings = migrated_stack.settings
    async with lossy_proxy(settings.db_host, settings.db_port) as proxy:
        changes = {"db_host": "127.0.0.1", "db_port": proxy.port, "fake_gateway_enabled": True}
        async with running_api(settings.model_copy(update=changes), random_peer()) as api:
            buyer = api.auth(f"{new_id()}@example.com")
            held = await _hold(api, office, buyer)
            proxy.lose_answer_after(b"INSERT INTO payments", b"COMMIT", deliver=stored)
            assert _code(await _checkout(api, buyer, held)) == (503, "service_unavailable")
            assert proxy.lost.is_set()
            assert await _payments(office, held) == int(stored)
            assert (await _checkout(api, buyer, held)).status_code == (200 if stored else 201)
            assert await _payments(office, held) == 1


async def test_without_a_gateway_the_other_refusals_come_first(
    api: Api, office: BoxOffice, buyer: dict[str, str]
) -> None:
    held = await _hold(api, office, buyer)
    api.infrastructure.payment_gateway = FakePaymentGateway(enabled=False)
    stranger = api.auth(f"{new_id()}@example.com")
    assert _code(await _checkout(api, stranger, held)) == (404, "not_found")
    assert (await api.client.delete(f"{URL}/{held}", headers=buyer)).status_code == 204
    assert _code(await _checkout(api, buyer, held)) == (409, "reservation_not_held")


def test_the_documented_answers(api: Api) -> None:
    # The frontend types come from here, and the 200 is only chosen at run time.
    operation = api.app.openapi()["paths"][f"{URL}/{{reservation_id}}/checkout"]["post"]
    schemas = {
        status: answer["content"]["application/json"]["schema"]["$ref"].rsplit("/", 1)[-1]
        for status, answer in operation["responses"].items()
    }
    problems = {"400", "401", "403", "404", "409", "422", "429", "503"}
    assert schemas == {
        "200": "CheckoutResponse",
        "201": "CheckoutResponse",
        **dict.fromkeys(problems, "Problem"),
    }
