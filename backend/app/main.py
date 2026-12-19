"""FastAPI app factory.

Run with: uv run uvicorn app.main:create_app --factory --reload
There is no module-level app object: settings and infrastructure are built when the factory runs.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.errors import register_error_handlers
from app.api.v1.router import api_router
from app.infrastructure.container import build_infrastructure
from app.infrastructure.settings import Settings, load_settings


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    infrastructure = build_infrastructure(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await infrastructure.start()
        app.state.infrastructure = infrastructure
        try:
            yield
        finally:
            await infrastructure.aclose()

    # S-15: docs and the OpenAPI document exist only when the runtime allows them.
    docs = infrastructure.docs_enabled
    app = FastAPI(
        title="TicketLab API",
        version=settings.app_version,
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
        swagger_ui_oauth2_redirect_url="/docs/oauth2-redirect" if docs else None,
    )
    register_error_handlers(app)
    app.include_router(api_router)
    return app
