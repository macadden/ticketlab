"""Every error leaves the API as problem details (docs/spec/15-errors.md; S-09, S-27)."""

import json
from collections.abc import AsyncIterator, Callable
from typing import Annotated, Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException

from app.api.error_codes import concrete_errors, error_codes
from app.api.middleware import MAX_BODY_BYTES
from app.domain import errors as domain
from app.domain.audit import AuditAction
from app.domain.errors import TicketLabError
from app.infrastructure.errors import TransactionAborted
from app.main import create_app
from tests.conftest import running_client
from tests.factories import make_settings

ALWAYS = {"type", "title", "status", "code", "request_id"}
JSON = {"Content-Type": "application/json"}


class _Item(BaseModel):
    model_config = ConfigDict(extra="forbid")
    quantity: Annotated[int, Field(le=6)]


class _Order(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[_Item]


def _instance(cls: type[TicketLabError]) -> TicketLabError:
    """Build any registered error; the ones with their own constructor are listed here."""
    item = domain.FieldError("title", "string_too_long", "Too long")
    special: dict[type[TicketLabError], Callable[[], TicketLabError]] = {
        domain.EventNotEditable: lambda: domain.EventNotEditable(
            domain.EventChangeRejection.SCHEDULE_LOCKED
        ),
        domain.EventNotPublishable: lambda: domain.EventNotPublishable((item,)),
        domain.Unauthenticated: lambda: domain.Unauthenticated(domain.TokenRejection.MISSING),
        domain.RateLimited: lambda: domain.RateLimited(7),
        domain.ReservationCooldown: lambda: domain.ReservationCooldown(1800),
        domain.InvalidRequest: lambda: domain.InvalidRequest((item,)),
        domain.MethodNotAllowed: lambda: domain.MethodNotAllowed("GET"),
    }
    return special.get(cls, cls)()


def _app() -> FastAPI:
    app = create_app(make_settings("local", log_format="json"))

    @app.get("/raise/{name}")
    async def raise_by_name(name: str) -> None:
        raise _instance({cls.__name__: cls for cls in concrete_errors()}[name])

    @app.get("/teapot")
    async def teapot() -> None:
        raise HTTPException(418, detail="internal detail")

    @app.post("/orders")
    async def orders(order: _Order) -> dict[str, int]:
        return {"items": len(order.items)}

    return app


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with running_client(_app()) as running:
        yield running


def _lines(capsys: pytest.CaptureFixture[str], event: str) -> list[dict[str, Any]]:
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    return [line for line in lines if line["event"] == event]


@pytest.mark.parametrize("cls", concrete_errors(), ids=lambda c: c.__name__)
async def test_every_registered_error_renders_its_contract(
    client: AsyncClient, cls: type[TicketLabError]
) -> None:
    response = await client.get(f"/raise/{cls.__name__}")
    body = response.json()
    assert response.status_code == body["status"] == cls.http_status
    assert response.headers["Content-Type"] == "application/problem+json"
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Request-ID"] == body["request_id"]
    assert body["type"] == f"https://ticketlab.dev/errors/{cls.code}"
    assert (body["code"], body["title"]) == (cls.code, cls.title)
    extensions = set(body) - ALWAYS
    if cls.http_status in {429, 503}:
        assert extensions == {"retry_after_s"}
        assert response.headers["Retry-After"] == str(body["retry_after_s"])
    elif cls.code in {"validation_error", "event_not_publishable"}:
        assert extensions == {"errors"}
    else:
        assert extensions == set()


async def test_unknown_route_and_method(client: AsyncClient) -> None:
    missing = await client.get("/api/v1/nope")
    assert (missing.status_code, missing.json()["code"]) == (404, "not_found")
    wrong = await client.post("/api/v1/health")
    assert (wrong.status_code, wrong.json()["code"]) == (405, "method_not_allowed")
    assert wrong.headers["Allow"] == "GET"


async def test_s27_validation_errors_never_echo_the_input(
    client: AsyncClient, capsys: pytest.CaptureFixture[str]
) -> None:
    order = {"items": [{"quantity": 987654}], "ana@example.com": 1}
    response = await client.post("/orders", json=order)
    assert (response.status_code, response.json()["code"]) == (422, "validation_error")
    assert "987654" not in response.text
    errors = {e["field"]: e for e in response.json()["errors"]}
    assert errors["items[0].quantity"] == {
        "field": "items[0].quantity",
        "code": "less_than_equal",
        "message": "Input should be less than or equal to 6",
    }
    # S-26: the unknown key was written by the client, so the log names only its place.
    [line] = _lines(capsys, AuditAction.INPUT_VALIDATION_FAILED)
    assert line["fields"] == "<extra>,items[0].quantity"
    assert (line["level"], line["security_event"]) == ("info", "input_validation_fail")


async def test_a_body_that_is_not_json_is_malformed(client: AsyncClient) -> None:
    response = await client.post("/orders", content=b"{not json", headers=JSON)
    assert (response.status_code, response.json()["code"]) == (400, "malformed_request")
    assert "errors" not in response.json()


@pytest.mark.parametrize("media_type", ["text/plain", "multipart/form-data; boundary=x", None])
async def test_other_media_types_are_refused(client: AsyncClient, media_type: str | None) -> None:
    headers = {} if media_type is None else {"Content-Type": media_type}
    response = await client.post("/orders", content=b'{"items": []}', headers=headers)
    assert (response.status_code, response.json()["code"]) == (415, "unsupported_media_type")
    assert response.headers["X-Request-ID"] == response.json()["request_id"]


async def test_json_with_a_charset_is_accepted(client: AsyncClient) -> None:
    headers = {"Content-Type": "application/json; charset=utf-8"}
    response = await client.post("/orders", content=b'{"items": []}', headers=headers)
    assert response.json() == {"items": 0}


async def test_the_body_limit_counts_bytes_not_the_header(client: AsyncClient) -> None:
    async def chunks(total: int) -> AsyncIterator[bytes]:
        yield b'{"items": []}'
        yield b" " * (total - 13)

    at_limit = await client.post("/orders", content=chunks(MAX_BODY_BYTES), headers=JSON)
    assert at_limit.status_code == 200
    over = await client.post("/orders", content=chunks(MAX_BODY_BYTES + 1), headers=JSON)
    assert (over.status_code, over.json()["code"]) == (413, "payload_too_large")


async def test_an_unmapped_http_exception_is_an_internal_error(client: AsyncClient) -> None:
    response = await client.get("/teapot")
    assert (response.status_code, response.json()["code"]) == (500, "internal_error")
    assert "internal detail" not in response.text


async def test_transaction_aborted_logs_one_stack_trace(
    client: AsyncClient, capsys: pytest.CaptureFixture[str]
) -> None:
    await client.get(f"/raise/{TransactionAborted.__name__}")
    [line] = _lines(capsys, "error.unhandled")
    assert line["level"] == "error"
    assert "TransactionAborted" in line["exc_info"]


@pytest.mark.parametrize(
    ("reason", "challenge", "level"),
    [
        (domain.TokenRejection.MISSING, "Bearer", "info"),
        (domain.TokenRejection.EXPIRED, 'Bearer error="invalid_token"', "info"),
        (domain.TokenRejection.SIGNATURE, 'Bearer error="invalid_token"', "warning"),
    ],
)
def test_unauthenticated_challenge_and_level(
    reason: domain.TokenRejection, challenge: str, level: str
) -> None:
    error = domain.Unauthenticated(reason)
    assert error.response_headers == {"WWW-Authenticate": challenge}
    assert error.level == level


def test_openapi_declares_the_code_enum() -> None:
    schema = create_app(make_settings("local")).openapi()["components"]["schemas"]["Problem"]
    assert schema["properties"]["code"]["enum"] == error_codes()
