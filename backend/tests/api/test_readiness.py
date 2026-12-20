"""GET /api/v1/health/ready (06-api.md): 200 when every dependency answers, 503 otherwise."""

import pytest

from app.infrastructure.container import Infrastructure
from app.infrastructure.settings import Runtime
from app.main import create_app
from tests.conftest import running_client
from tests.factories import make_settings


async def test_ready_answers_200_when_dependencies_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def all_ready(self: Infrastructure) -> None:
        return None

    monkeypatch.setattr(Infrastructure, "check_ready", all_ready)
    async with running_client(create_app(make_settings("local"))) as client:
        response = await client.get("/api/v1/health/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


@pytest.mark.parametrize("runtime", ["local", "aws"])
async def test_ready_fails_closed_with_real_unreachable_dependencies(runtime: Runtime) -> None:
    # No stub: the real drivers fail against ports where nothing listens (tests/factories.py).
    async with running_client(create_app(make_settings(runtime))) as client:
        response = await client.get("/api/v1/health/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["code"] == "service_unavailable"
    # No driver message, host, port or dependency name reaches the client (S-27, CWE-209).
    # 15-errors.md: 503 bodies carry request_id (Day 1C), equal to the X-Request-ID header.
    assert set(body) == {"type", "title", "status", "code", "retry_after_s", "request_id"}
    assert body["request_id"] == response.headers["X-Request-ID"]
    assert "127.0.0.1" not in response.text
    assert "postgres" not in response.text
