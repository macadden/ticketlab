"""FastAPI app factory.

Run with: uv run uvicorn app.main:create_app --factory --reload
There is no module-level app object: settings and infrastructure are built when the factory runs.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI

from app.api.errors import register_error_handlers
from app.api.middleware import (
    BodyGuardMiddleware,
    ClientAddressMiddleware,
    OriginVerifyMiddleware,
    RequestContextMiddleware,
    TrustedHostMiddleware,
)
from app.api.v1.router import api_router
from app.infrastructure.container import Infrastructure, build_infrastructure
from app.infrastructure.errors import ConfigurationError
from app.infrastructure.logging import LogEvent, configure_logging
from app.infrastructure.logging.startup import exit_on_configuration_error
from app.infrastructure.settings import Settings, load_settings, require_api_settings

log = structlog.get_logger(__name__)


def create_app(
    settings: Settings | None = None, *, infrastructure: Infrastructure | None = None
) -> FastAPI:
    """Build the app. Tests pass an infrastructure to replace one of its adapters."""
    try:
        settings = settings or load_settings()
        configure_logging(settings)
        require_api_settings(settings)
        infrastructure = infrastructure or build_infrastructure(settings)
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
        # A redirect would answer with the API Gateway host over http:// (S-15): 404 instead.
        redirect_slashes=False,
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
        swagger_ui_oauth2_redirect_url="/docs/oauth2-redirect" if docs else None,
    )
    register_error_handlers(app, infrastructure.audit_trail)
    app.include_router(api_router)
    if infrastructure.dev_routes_enabled:
        # S-15: imported only here, so an aws process never loads the dev token code.
        from app.api.v1.dev import router as dev_router

        app.include_router(dev_router, prefix="/api/v1")
    # Each add_middleware() wraps the previous ones: the last added runs first.
    app.add_middleware(BodyGuardMiddleware, audit_trail=infrastructure.audit_trail)
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=settings.trusted_hosts,
        audit_trail=infrastructure.audit_trail,
    )
    app.add_middleware(
        ClientAddressMiddleware,
        behind_edge=infrastructure.behind_edge,
        identity_pepper=settings.identity_pepper.get_secret_value().encode(),
    )
    if infrastructure.behind_edge:
        app.add_middleware(
            OriginVerifyMiddleware,
            accepted_values=[s.get_secret_value() for s in settings.origin_verify_secret],
            audit_trail=infrastructure.audit_trail,
        )
    # Outermost: every line and response of the others carries the request id (14-logging.md).
    app.add_middleware(RequestContextMiddleware)
    return app
