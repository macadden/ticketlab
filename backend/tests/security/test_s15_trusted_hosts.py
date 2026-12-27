"""S-15: the Host header must be one of the exact trusted names."""

import pytest

from app.main import create_app
from tests.conftest import ClientFactory, running_client
from tests.factories import TEST_API_GATEWAY_HOST, make_settings


@pytest.mark.parametrize("host", ["localhost", "localhost:8000", "api:8000", "LOCALHOST"])
async def test_trusted_hosts_pass(client_for: ClientFactory, host: str) -> None:
    async with client_for("local") as client:
        response = await client.get("/api/v1/health", headers={"Host": host})
    assert response.status_code == 200


async def test_the_api_gateway_host_passes_in_aws(client_for: ClientFactory) -> None:
    async with client_for("aws") as client:
        response = await client.get("/api/v1/nope", headers={"Host": TEST_API_GATEWAY_HOST})
    assert response.status_code == 404


@pytest.mark.parametrize("host", ["evil.example", "localhost.evil.example", "", "[::1]:8000"])
async def test_other_hosts_get_the_problem_document(host: str) -> None:
    async with running_client(create_app(make_settings("local"))) as client:
        response = await client.get("/api/v1/health", headers={"Host": host})
    assert response.status_code == 400
    assert response.headers["Content-Type"] == "application/problem+json"
    assert response.json()["code"] == "malformed_request"
    assert "X-Request-ID" in response.headers
    assert "evil" not in response.text


@pytest.mark.parametrize(
    "path", ["/api/v1/me/", "/api/v1/organizer/events/", "/api/v1/health/", "/api/v1/events/"]
)
async def test_a_trailing_slash_never_redirects(client_for: ClientFactory, path: str) -> None:
    # The Location would show the API Gateway host over http://.
    async with client_for("aws") as client:
        response = await client.get(path, headers={"Host": TEST_API_GATEWAY_HOST})
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"
    assert "Location" not in response.headers
