import pytest

from app.infrastructure.settings import Runtime
from tests.conftest import ClientFactory


@pytest.mark.parametrize("runtime", ["local", "aws"])
async def test_health_returns_ok_without_details(
    client_for: ClientFactory, runtime: Runtime
) -> None:
    async with client_for(runtime) as client:
        response = await client.get("/api/v1/health")

    assert response.status_code == 200
    # 06-api.md: no version or dependency details in the body.
    assert response.json() == {"status": "ok"}
