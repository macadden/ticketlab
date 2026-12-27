"""S-01: in aws only requests that crossed our CloudFront distribution reach the API."""

import json
import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import Response

from app.domain.audit import AuditAction
from app.infrastructure.container import build_infrastructure
from app.main import create_app
from tests.conftest import running_client
from tests.factories import TEST_ORIGIN_SECRET, make_settings
from tests.fakes.audit import InMemoryAuditTrail

PREVIOUS = "test-origin-verify-previous"
REMOTE = ("10.0.3.7", 40000)
LOOPBACKS = [("127.0.0.1", 40000), ("::1", 40000)]
UNKNOWN = "/api/v1/no-such-route"


def _aws_app() -> tuple[FastAPI, InMemoryAuditTrail]:
    settings = make_settings("aws", origin_verify_secret=(TEST_ORIGIN_SECRET, PREVIOUS))
    infrastructure = build_infrastructure(settings)
    audit = infrastructure.audit_trail = InMemoryAuditTrail()
    return create_app(settings, infrastructure=infrastructure), audit


async def _get(
    path: str, headers: dict[str, str] | list[tuple[str, str]], peer: tuple[str, int] = REMOTE
) -> tuple[Response, InMemoryAuditTrail]:
    app, audit = _aws_app()
    async with running_client(app, peer=peer) as client:
        return await client.get(path, headers=headers), audit


@pytest.mark.parametrize("value", [TEST_ORIGIN_SECRET, PREVIOUS])
async def test_both_values_pass_during_a_rotation(value: str) -> None:
    response, audit = await _get(UNKNOWN, {"X-Origin-Verify": value})
    assert response.status_code == 404
    assert audit.events == []


@pytest.mark.parametrize(
    ("headers", "reason"),
    [
        ([], "missing"),
        ([("X-Origin-Verify", "")], "mismatch"),
        ([("X-Origin-Verify", TEST_ORIGIN_SECRET[:-1])], "mismatch"),
        ([("X-Origin-Verify", TEST_ORIGIN_SECRET), ("X-Origin-Verify", "x")], "mismatch"),
    ],
)
async def test_anything_else_is_refused_and_audited_once(
    headers: list[tuple[str, str]], reason: str
) -> None:
    response, audit = await _get(UNKNOWN, headers)
    assert response.status_code == 403
    assert response.json()["code"] == "forbidden"
    assert response.headers["X-Request-ID"] == response.json()["request_id"]
    [event] = audit.events  # origin.rejected only, never a second authz.denied
    assert (event.event, event.reason) == (AuditAction.ORIGIN_REJECTED, reason)


@pytest.mark.parametrize("peer", LOOPBACKS)
async def test_the_container_healthcheck_needs_no_header(peer: tuple[str, int]) -> None:
    response, _ = await _get("/api/v1/health", {}, peer)
    assert response.status_code == 200


@pytest.mark.parametrize("path", ["/api/v1/health", "/api/v1/health/ready"])
async def test_health_does_not_exist_for_any_other_peer(path: str) -> None:
    response, audit = await _get(path, {"X-Origin-Verify": TEST_ORIGIN_SECRET})
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"
    assert audit.events == []


@pytest.mark.parametrize(
    "spoofed",
    [
        {"X-Forwarded-For": "127.0.0.1"},
        {"Forwarded": "for=127.0.0.1"},
        {"X-Real-IP": "127.0.0.1"},
        {"CloudFront-Viewer-Address": "127.0.0.1:1"},
    ],
)
async def test_a_forwarded_loopback_address_is_not_believed(spoofed: dict[str, str]) -> None:
    response, audit = await _get("/api/v1/health", spoofed)
    assert response.status_code == 403
    assert [event.event for event in audit.events] == [AuditAction.ORIGIN_REJECTED]


async def test_the_exemption_covers_only_the_two_routes() -> None:
    for path in (UNKNOWN, "/api/v1/health-x", "/api/v1/health/ready/extra", "/api/v1/me"):
        response, _ = await _get(path, {}, LOOPBACKS[0])
        assert response.status_code == 403, path


def test_uvicorn_never_rewrites_the_peer_from_a_header() -> None:
    # Otherwise X-Forwarded-For would replace scope["client"] for the peers uvicorn trusts.
    dockerfile = (Path(__file__).resolve().parents[2] / "Dockerfile").read_text()
    [command] = re.findall(r"^CMD (\[.*\])$", dockerfile, re.M)
    arguments = json.loads(command)
    assert "--no-proxy-headers" in arguments
    assert "--proxy-headers" not in arguments
