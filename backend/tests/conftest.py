from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import pytest
from httpx import ASGITransport, AsyncClient

from app.infrastructure.settings import Runtime, Settings
from app.main import create_app

type ClientFactory = Callable[[Runtime], AbstractAsyncContextManager[AsyncClient]]


@pytest.fixture
def client_for() -> ClientFactory:
    """Build a fresh app for the given runtime, run its lifespan and yield an HTTP client."""

    @asynccontextmanager
    async def _client(runtime: Runtime) -> AsyncIterator[AsyncClient]:
        app = create_app(Settings(runtime=runtime))
        async with app.router.lifespan_context(app):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://localhost") as client:
                yield client

    return _client
