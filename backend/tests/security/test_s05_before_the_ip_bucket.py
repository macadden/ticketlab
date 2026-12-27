"""S-05: the complete list of refusals that come before the IP bucket (docs/spec/06-api.md).

make_settings() points Redis at a closed port, so reaching the bucket answers 503. Anything answered
otherwise was refused earlier, without spending any budget.
"""

import pytest
from httpx import AsyncClient, Response

from app.api.middleware import MAX_BODY_BYTES
from tests.conftest import ClientFactory
from tests.factories import TEST_API_GATEWAY_HOST

JSON = {"Content-Type": "application/json"}
EVENTS = "/api/v1/events"


async def _post(client: AsyncClient, content: bytes, headers: dict[str, str]) -> Response:
    return await client.post(EVENTS, content=content, headers=headers)


@pytest.mark.parametrize("content", [b"{}", b"", b'{"title": 1}'])
async def test_a_readable_request_reaches_the_bucket(
    client_for: ClientFactory, content: bytes
) -> None:
    # Neither the missing token nor the invalid fields are looked at before it.
    async with client_for("local") as client:
        response = await _post(client, content, JSON)
    assert (response.status_code, response.json()["code"]) == (503, "service_unavailable")


@pytest.mark.parametrize(
    ("content", "headers", "status", "code"),
    [
        (b"{}", {**JSON, "Host": "evil.example"}, 400, "malformed_request"),
        (b"x" * (MAX_BODY_BYTES + 1), JSON, 413, "payload_too_large"),
        (b"{}", {"Content-Type": "text/plain"}, 415, "unsupported_media_type"),
        (b"{bad", JSON, 400, "malformed_request"),
        (b"\xff\xfe", JSON, 400, "malformed_request"),
    ],
)
async def test_unreadable_requests_are_refused_first(
    client_for: ClientFactory, content: bytes, headers: dict[str, str], status: int, code: str
) -> None:
    async with client_for("local") as client:
        response = await _post(client, content, headers)
    assert (response.status_code, response.json()["code"]) == (status, code)


@pytest.mark.parametrize(
    ("method", "path", "status", "code"),
    [
        ("GET", "/api/v1/no-such-route", 404, "not_found"),
        ("PUT", EVENTS, 405, "method_not_allowed"),
    ],
)
async def test_unmatched_routes_are_refused_first(
    client_for: ClientFactory, method: str, path: str, status: int, code: str
) -> None:
    async with client_for("local") as client:
        response = await client.request(method, path)
    assert (response.status_code, response.json()["code"]) == (status, code)


@pytest.mark.parametrize(
    ("headers", "path", "status", "code"),
    [
        ({"X-Origin-Verify": "wrong"}, EVENTS, 403, "forbidden"),
        ({}, EVENTS, 403, "forbidden"),  # valid origin, no CloudFront-Viewer-Address
        ({"CloudFront-Viewer-Address": "203.0.113.9:1"}, EVENTS, 503, "service_unavailable"),
    ],
)
async def test_edge_checks_in_aws_come_first(
    client_for: ClientFactory, headers: dict[str, str], path: str, status: int, code: str
) -> None:
    async with client_for("aws") as client:
        response = await client.post(
            path, json={}, headers={"Host": TEST_API_GATEWAY_HOST, **headers}
        )
    assert (response.status_code, response.json()["code"]) == (status, code)


BAD_ORIGIN = {"X-Origin-Verify": "wrong"}
BAD_HOST = {"Host": "evil.example"}
TOO_LARGE = b"x" * (MAX_BODY_BYTES + 1)
TEXT = {"Content-Type": "text/plain"}


@pytest.mark.parametrize(
    ("path", "content", "headers", "code"),
    [
        # Each request has the fault of one step and of the next: the earlier one answers.
        ("/api/v1/health", b"", BAD_ORIGIN, "forbidden"),
        ("/api/v1/health", b"", BAD_HOST, "not_found"),
        (EVENTS, TOO_LARGE, {**JSON, **BAD_HOST}, "malformed_request"),
        (EVENTS, TOO_LARGE, TEXT, "payload_too_large"),
        ("/api/v1/no-such-route", b"{}", TEXT, "unsupported_media_type"),
        ("/api/v1/no-such-route", b"{bad", JSON, "not_found"),
        (EVENTS, b"{bad", JSON, "malformed_request"),  # and no viewer address
    ],
)
async def test_the_documented_order(
    client_for: ClientFactory, path: str, content: bytes, headers: dict[str, str], code: str
) -> None:
    async with client_for("aws", ("10.0.3.7", 40000)) as client:
        response = await client.post(
            path, content=content, headers={"Host": TEST_API_GATEWAY_HOST, **headers}
        )
    assert response.json()["code"] == code
