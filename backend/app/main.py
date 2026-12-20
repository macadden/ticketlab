"""FastAPI app factory.

Run with: uv run uvicorn app.main:create_app --factory --reload
There is no module-level app object: settings and infrastructure are built when the factory runs.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI

from app.api.errors import register_error_handlers
from app.api.middleware import RequestContextMiddleware
from app.api.v1.router import api_router
from app.infrastructure.container import build_infrastructure
from app.infrastructure.errors import ConfigurationError
from app.infrastructure.logging import LogEvent, configure_logging
from app.infrastructure.logging.startup import exit_on_configuration_error
from app.infrastructure.settings import Settings, load_settings

log = structlog.get_logger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    try:
        settings = settings or load_settings()
        configure_logging(settings)
        infrastructure = build_infrastructure(settings)
    except ConfigurationError as exc:
        # Fail closed: one config.invalid line (field names only, never values), then exit.
        exit_on_configuration_error(exc, settings)
    except Exception as exc:  # noqa: BLE001 - last-resort boundary; logging may be unconfigured
        exit_on_configuration_error(
            ConfigurationError(log_context={"reason": "startup_failed"}), settings, cause=exc
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await infrastructure.start()
        app.state.infrastructure = infrastructure
        log.info(LogEvent.APP_STARTED, adapter_family=settings.runtime)
        try:
            yield
        finally:
            await infrastructure.aclose()
            log.info(LogEvent.APP_STOPPED)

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
    # Added last, so it wraps every other user middleware (14-logging.md, "Correlation").
    app.add_middleware(RequestContextMiddleware)
    return app
