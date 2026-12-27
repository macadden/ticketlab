"""The single TicketLabError handler renders problem details from class attributes.

See docs/spec/15-errors.md, "Response format".
"""

from fastapi import FastAPI

from app.adapters.structlog_audit_trail import StructlogAuditTrail
from app.api.errors import problem_response, register_error_handlers
from app.infrastructure.errors import ConfigurationError, DependencyUnavailable
from tests.conftest import running_client


async def test_dependency_unavailable_is_a_503_problem_with_retry_after() -> None:
    app = FastAPI()
    register_error_handlers(app, StructlogAuditTrail())

    @app.get("/boom")
    async def boom() -> None:
        raise DependencyUnavailable(log_context={"dependency": "postgres"})

    async with running_client(app) as client:
        response = await client.get("/boom")

    assert response.status_code == 503
    assert response.headers["content-type"] == "application/problem+json"
    assert response.headers["retry-after"] == "5"
    assert response.headers["cache-control"] == "no-store"
    # 503 bodies carry only type, title, status, code and retry_after_s; never log_context.
    assert response.json() == {
        "type": "https://ticketlab.dev/errors/service_unavailable",
        "title": "Service temporarily unavailable",
        "status": 503,
        "code": "service_unavailable",
        "retry_after_s": 5,
    }


def test_configuration_error_renders_as_generic_internal_error() -> None:
    response = problem_response(ConfigurationError(log_context={"reason": "secret-ish"}))
    assert response.status_code == 500
    assert b"secret-ish" not in response.body
    assert b'"code":"internal_error"' in response.body
    assert "retry-after" not in response.headers
