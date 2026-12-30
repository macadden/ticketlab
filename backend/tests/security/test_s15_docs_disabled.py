"""S-15: interactive docs and the OpenAPI document are not served when runtime=aws."""

import ast
from pathlib import Path

import pytest

from app.infrastructure.settings import Runtime
from app.main import create_app
from tests.conftest import ClientFactory
from tests.factories import make_settings

DOC_PATHS = ["/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"]

# Every route the aws app may expose. Grows with each endpoint in 06-api.md; dev-only routes
# (/auth/dev-token, /dev/checkin) must never appear here.
AWS_ROUTES = {
    ("/api/v1/health", "get"),
    ("/api/v1/health/ready", "get"),
    ("/api/v1/me", "get"),
    ("/api/v1/events", "post"),
    ("/api/v1/events/{event_id}", "patch"),
    ("/api/v1/events/{event_id}/publish", "post"),
    ("/api/v1/events/{event_id}/ticket-types", "post"),
    ("/api/v1/events/{event_id}/ticket-types/{ticket_type_id}", "delete"),
    ("/api/v1/organizer/events", "get"),
    ("/api/v1/reservations", "post"),
    ("/api/v1/reservations/{reservation_id}", "get"),
    ("/api/v1/reservations/{reservation_id}", "delete"),
    ("/api/v1/reservations/{reservation_id}/checkout", "post"),
    ("/api/v1/organizer/events/{event_id}", "get"),
}
DEV_ROUTES = {("/api/v1/auth/dev-token", "post")}

APP_DIR = Path(__file__).resolve().parents[2] / "app"

# Ways to register a route that app.openapi() would not list. None is allowed under app/.
HIDDEN_ROUTE_CALLS = {
    "mount",
    "add_route",
    "route",
    "websocket",
    "websocket_route",
    "add_websocket_route",
    "add_api_websocket_route",
}


@pytest.mark.parametrize("path", DOC_PATHS)
async def test_s15_docs_not_served_in_aws(client_for: ClientFactory, path: str) -> None:
    async with client_for("aws") as client:
        response = await client.get(path)
    assert response.status_code == 404


@pytest.mark.parametrize("path", DOC_PATHS)
async def test_s15_docs_served_in_local(client_for: ClientFactory, path: str) -> None:
    async with client_for("local") as client:
        response = await client.get(path)
    assert response.status_code == 200


def _routes(runtime: Runtime) -> set[tuple[str, str]]:
    return {
        (path, method)
        for path, operations in create_app(make_settings(runtime)).openapi()["paths"].items()
        for method in operations
    }


def test_s15_dev_routes_exist_only_in_local() -> None:
    assert _routes("local") == AWS_ROUTES | DEV_ROUTES


def test_s15_aws_route_table_is_the_allow_list() -> None:
    # app.openapi() is the public view of the effective routes (FastAPI 0.162 keeps included
    # routers as private lazy objects in app.routes). It builds even with openapi_url=None and
    # lists every route with include_in_schema=True, which every TicketLab route must keep
    # because the frontend types are generated from this document (07-frontend.md).
    assert _routes("aws") == AWS_ROUTES


def test_s15_no_route_can_hide_from_the_allow_list() -> None:
    # The allow-list above only sees schema-listed HTTP routes, so ban the alternatives.
    offences: list[str] = []
    for source in sorted(APP_DIR.rglob("*.py")):
        for node in ast.walk(ast.parse(source.read_text(), filename=str(source))):
            if not isinstance(node, ast.Call):
                continue
            where = f"{source.relative_to(APP_DIR.parent)}:{node.lineno}"
            if isinstance(node.func, ast.Attribute) and node.func.attr in HIDDEN_ROUTE_CALLS:
                offences.append(f"{where} .{node.func.attr}()")
            for keyword in node.keywords:
                if (
                    keyword.arg == "include_in_schema"
                    and isinstance(keyword.value, ast.Constant)
                    and keyword.value.value is False
                ):
                    offences.append(f"{where} include_in_schema=False")
    assert offences == []
