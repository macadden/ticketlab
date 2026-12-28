"""S-27: a security check that cannot run refuses the request; it is never skipped."""

import time

import pytest

from app.adapters.local.dev_tokens import DevTokenIssuer
from app.domain.audit import AuditAction
from app.infrastructure.container import build_infrastructure
from app.main import create_app
from tests.conftest import running_client
from tests.factories import TEST_JWT_DEV_SECRET, TEST_ORIGIN_SECRET, make_settings
from tests.fakes.audit import InMemoryAuditTrail

AUTH = {"Authorization": f"Bearer {DevTokenIssuer(TEST_JWT_DEV_SECRET).issue('a@b.com', [])}"}


async def test_redis_down_during_rate_limiting_answers_503() -> None:
    # make_settings() points Redis at a closed port.
    async with running_client(create_app(make_settings("local"))) as client:
        response = await client.get("/api/v1/me", headers=AUTH)
    assert response.status_code == 503
    assert response.json()["code"] == "service_unavailable"
    assert response.headers["Retry-After"] == "5"
    assert "redis" not in response.text.lower()


async def test_a_refused_redis_connection_is_not_retried() -> None:
    # The client's default ten retries took 3 to 5 s to answer (S-05).
    async with running_client(create_app(make_settings("local"))) as client:
        started = time.monotonic()
        response = await client.get("/api/v1/me", headers=AUTH)
        elapsed = time.monotonic() - started
    assert response.status_code == 503
    assert elapsed < 1


@pytest.mark.parametrize(
    "viewer",
    [
        [],
        ["203.0.113.9"],
        ["not-an-ip:443"],
        ["203.0.113.9:port"],
        ["203.0.113.9:443", "203.0.113.8:443"],
    ],
)
async def test_an_unknown_client_address_in_aws_answers_403(viewer: list[str]) -> None:
    settings = make_settings("aws")
    infrastructure = build_infrastructure(settings)
    audit = infrastructure.audit_trail = InMemoryAuditTrail()
    headers = [("X-Origin-Verify", TEST_ORIGIN_SECRET), ("X-Forwarded-For", "203.0.113.9")]
    headers += [("CloudFront-Viewer-Address", value) for value in viewer]
    async with running_client(create_app(settings, infrastructure=infrastructure)) as client:
        response = await client.get("/api/v1/me", headers=headers)
    assert response.status_code == 403
    [event] = audit.events
    assert (event.event, event.reason) == (AuditAction.AUTHZ_DENIED, "client_address_missing")
