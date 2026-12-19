"""GET /api/v1/health/ready against real PostgreSQL, Redis and RabbitMQ."""

from app.main import create_app
from tests.conftest import running_client
from tests.integration.conftest import Stack


async def test_ready_answers_200_with_real_dependencies(stack: Stack) -> None:
    async with running_client(create_app(stack.settings)) as client:
        response = await client.get("/api/v1/health/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}
