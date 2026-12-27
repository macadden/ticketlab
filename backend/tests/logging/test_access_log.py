"""Access log and correlation (docs/spec/14-logging.md, "Correlation" 1 and "Line schema"; S-26)."""

import uuid
from collections.abc import MutableMapping
from typing import Any

import pytest
from fastapi import APIRouter, FastAPI

from app.main import create_app
from tests.conftest import running_client
from tests.factories import make_settings
from tests.logging.conftest import JsonLineReader

pytestmark = pytest.mark.logging


def _app() -> FastAPI:
    app = create_app(make_settings("local", log_format="json"))

    @app.get("/api/v1/test-things/{thing_id}")
    async def thing(thing_id: str) -> dict[str, str]:
        return {"thing_id": thing_id}

    return app


def _nested_app() -> FastAPI:
    # Same shape as app/api/v1/router.py: a prefixed router that includes a prefixed router.
    app = create_app(make_settings("local", log_format="json"))
    outer = APIRouter(prefix="/api/v1")
    inner = APIRouter(prefix="/nested-things")

    @inner.get("/{thing_id}")
    async def nested_thing(thing_id: str) -> dict[str, str]:
        return {"thing_id": thing_id}

    outer.include_router(inner)
    app.include_router(outer)
    return app


def _access(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [line for line in lines if line["event"] == "http.request.completed"]


async def test_one_access_line_with_the_route_template(json_lines: JsonLineReader) -> None:
    async with running_client(_app()) as client:
        response = await client.get(
            "/api/v1/test-things/ana@example.com", params={"q": "secret-query"}
        )
    assert response.status_code == 200
    [line] = _access(json_lines())
    assert line["route"] == "/api/v1/test-things/{thing_id}"
    assert line["logger"] == "ticketlab.access"
    assert line["http_method"] == "GET"
    assert line["status"] == 200
    assert line["response_bytes"] == len(response.content)
    assert isinstance(line["duration_ms"], float)
    rendered = str(line)
    assert "ana@example.com" not in rendered
    assert "secret-query" not in rendered and "?" not in line["route"]


async def test_request_id_is_echoed_generated_and_never_taken_from_the_client(
    json_lines: JsonLineReader,
) -> None:
    async with running_client(_app()) as client:
        response = await client.get(
            "/api/v1/test-things/1", headers={"X-Request-ID": "client-chosen-id"}
        )
    [line] = _access(json_lines())
    echoed = response.headers["X-Request-ID"]
    assert echoed != "client-chosen-id"
    assert uuid.UUID(echoed).version == 7
    assert line["request_id"] == echoed


async def test_unknown_route_logs_no_path(json_lines: JsonLineReader) -> None:
    async with running_client(_app()) as client:
        response = await client.get("/api/v1/door-staff/ana@example.com")
    assert response.status_code == 404
    assert "X-Request-ID" in response.headers
    [line] = _access(json_lines())
    assert line["route"] == "<unmatched>"
    assert line["status"] == 404
    assert "ana@example.com" not in str(line)


async def test_health_checks_are_not_logged(json_lines: JsonLineReader) -> None:
    async with running_client(_app()) as client:
        response = await client.get("/api/v1/health")
    assert response.status_code == 200
    assert "X-Request-ID" in response.headers
    assert _access(json_lines()) == []


@pytest.mark.parametrize(
    ("header", "kept"),
    [("Root=1-abc=DEF-123", True), ("bad value\r\nInjected: 1", False), ("x" * 65, False)],
)
async def test_edge_request_id_is_kept_only_when_well_formed(
    header: str, kept: bool, json_lines: JsonLineReader
) -> None:
    async with running_client(_app()) as client:
        await client.get("/api/v1/test-things/1", headers={"X-Apigw-Request-Id": header})
    [line] = _access(json_lines())
    assert ("edge_request_id" in line) is kept
    if kept:
        assert line["edge_request_id"] == header


async def test_user_agent_is_truncated(json_lines: JsonLineReader) -> None:
    async with running_client(_app()) as client:
        await client.get("/api/v1/test-things/1", headers={"User-Agent": "a" * 500})
    [line] = _access(json_lines())
    assert line["user_agent"] == "a" * 200


async def test_context_does_not_leak_between_requests(json_lines: JsonLineReader) -> None:
    async with running_client(_app()) as client:
        first = await client.get("/api/v1/test-things/1")
        second = await client.get("/api/v1/test-things/2")
    lines = _access(json_lines())
    assert [line["request_id"] for line in lines] == [
        first.headers["X-Request-ID"],
        second.headers["X-Request-ID"],
    ]


async def test_nested_routers_log_the_full_route_template(json_lines: JsonLineReader) -> None:
    # FastAPI keeps included routers nested; the line must still carry every prefix (S-26).
    async with running_client(_nested_app()) as client:
        response = await client.get("/api/v1/nested-things/ana@example.com")
    assert response.status_code == 200
    [line] = _access(json_lines())
    assert line["route"] == "/api/v1/nested-things/{thing_id}"


async def test_paths_that_only_start_like_health_are_logged(json_lines: JsonLineReader) -> None:
    # The exclusion is by route template, so probes under /api/v1/health-x stay visible.
    async with running_client(_app()) as client:
        await client.get("/api/v1/health-x/probe")
        await client.get("/api/v1/health/ready/extra")
    routes = [line["route"] for line in _access(json_lines())]
    assert routes == ["<unmatched>", "<unmatched>"]


async def test_a_client_that_leaves_is_not_a_500(json_lines: JsonLineReader) -> None:
    async def receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    async def send(_message: MutableMapping[str, Any]) -> None:
        raise AssertionError("nobody is listening")

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/events",
        "headers": [(b"host", b"localhost")],
        "client": ("127.0.0.1", 1),
        "query_string": b"",
    }
    await _app()(scope, receive, send)
    [line] = _access(json_lines())
    assert line["status"] == 499
