from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.infrastructure.settings import Runtime
from app.main import create_app
from tests.factories import TEST_ORIGIN_SECRET, make_settings

type ClientFactory = Callable[..., AbstractAsyncContextManager[AsyncClient]]


@asynccontextmanager
async def running_client(
    app: FastAPI,
    *,
    headers: Mapping[str, str] | None = None,
    peer: tuple[str, int] = ("127.0.0.1", 50000),
) -> AsyncIterator[AsyncClient]:
    """Run the app's lifespan and yield an HTTP client bound to it, seen as socket peer `peer`."""
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app, client=peer)
        async with AsyncClient(
            transport=transport, base_url="http://localhost", headers=headers
        ) as client:
            yield client


@pytest.fixture
def client_for() -> ClientFactory:
    """Build a fresh app for the given runtime and yield a client (no real dependencies)."""

    def _client(
        runtime: Runtime, peer: tuple[str, int] = ("127.0.0.1", 50000)
    ) -> AbstractAsyncContextManager[AsyncClient]:
        # In aws every request crosses CloudFront, which adds the origin secret (S-01).
        headers = {"X-Origin-Verify": TEST_ORIGIN_SECRET} if runtime == "aws" else None
        return running_client(create_app(make_settings(runtime)), headers=headers, peer=peer)

    return _client
