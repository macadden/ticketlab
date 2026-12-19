from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.infrastructure.settings import Runtime
from app.main import create_app
from tests.factories import make_settings

type ClientFactory = Callable[[Runtime], AbstractAsyncContextManager[AsyncClient]]


@asynccontextmanager
async def running_client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    """Run the app's lifespan and yield an HTTP client bound to it."""
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://localhost") as client:
            yield client


@pytest.fixture
def client_for() -> ClientFactory:
    """Build a fresh app for the given runtime and yield a client (no real dependencies)."""

    def _client(runtime: Runtime) -> AbstractAsyncContextManager[AsyncClient]:
        return running_client(create_app(make_settings(runtime)))

    return _client
